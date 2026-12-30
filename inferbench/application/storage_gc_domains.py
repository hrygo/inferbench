"""Domain-specific GC executors for exports/ ledger sync and artifacts/ cold-stream slimming (Issue #210)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.retention_policy import (
    COLD_STREAM_SUFFIX,
    ProtectedRunSet,
    StorageRetentionPolicy,
)
from inferbench.ports.storage import StorageLifecycleRepoPort

RESERVED_ARTIFACT_DIRS = frozenset({"_preflight", ".staging", "_mirrors"})


def parse_iso_epoch(raw: str | None) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def is_temp_artifact_name(name: str) -> bool:
    return (
        name.endswith(".part")
        or name.endswith(".tmp")
        or (name.startswith(".") and ".tmp." in name)
        or name.startswith(".tmp_")
    )


def gc_exports_domain(
    *,
    exports_dir: Path,
    lifecycle_repo: StorageLifecycleRepoPort,
    on_export_expired: Callable[[str, Mapping[str, Any]], None],
    now_iso: str,
    now_epoch: float,
    policy: StorageRetentionPolicy,
    dry_run: bool,
) -> dict[str, Any]:
    """Reclaim expired/over-quota export tarballs and atomically transition `control_exports` to `expired`."""
    records = lifecycle_repo.list_export_records()
    active_refs = lifecycle_repo.list_active_stage_references(now_iso=now_iso)
    any_running_export = any(
        str(r.get("status") or "").strip().lower() in ("running", "pending", "queued")
        for r in records
    )

    temp_deleted = 0
    bytes_reclaimed = 0
    if exports_dir.is_dir():
        tmp_age_floor = max(policy.staging_part_max_age_sec, 3600 if any_running_export else 0)
        for entry in list(exports_dir.iterdir()):
            if not is_temp_artifact_name(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                st = entry.stat()
            except OSError:
                continue
            if tmp_age_floor > 0 and (now_epoch - st.st_mtime) < tmp_age_floor:
                continue
            if not dry_run:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    continue
            temp_deleted += 1
            bytes_reclaimed += int(st.st_size)

    rec_by_path: dict[Path, dict[str, Any]] = {}
    rec_by_name: dict[str, dict[str, Any]] = {}
    missing_healed = 0
    expired_ids: list[str] = []

    for rec in records:
        eid = str(rec.get("export_id") or "").strip()
        st_str = str(rec.get("status") or "").strip().lower()
        raw_ap = str(rec.get("archive_path") or "").strip()
        fname = str(rec.get("filename") or "").strip()
        resolved_ap: Path | None = None
        if raw_ap:
            cand = Path(raw_ap).resolve()
            if cand.is_relative_to(exports_dir):
                resolved_ap = cand
        if resolved_ap is None and fname and exports_dir.is_dir():
            cand = (exports_dir / Path(fname).name).resolve()
            if cand.is_relative_to(exports_dir):
                resolved_ap = cand

        if resolved_ap is not None and not resolved_ap.is_symlink() and resolved_ap.is_file():
            rec_by_path[resolved_ap] = rec
            if fname:
                rec_by_name[fname] = rec
        elif st_str == "completed" and eid:
            if dry_run:
                missing_healed += 1
                expired_ids.append(eid)
            else:
                updated = lifecycle_repo.mark_export_expired(
                    eid, now_iso=now_iso, reason="archive_missing_on_disk"
                )
                if updated is not None:
                    missing_healed += 1
                    expired_ids.append(eid)
                    on_export_expired(eid, updated)

    if not exports_dir.is_dir():
        return {
            "expired": 0,
            "missing_healed": missing_healed,
            "orphan_deleted": 0,
            "temp_deleted": temp_deleted,
            "protected": 0,
            "bytes_reclaimed": bytes_reclaimed,
            "expired_ids": expired_ids,
        }

    protected_count = 0
    reclaim_plan: list[tuple[Path, int, dict[str, Any] | None, str]] = []
    quota_entries: list[dict[str, Any]] = []
    orphan_grace_sec = max(policy.staging_part_max_age_sec, 300)
    active_sha_refs = active_refs.get("sha256", set())
    active_fname_refs = active_refs.get("filenames", set())
    active_fpath_refs = active_refs.get("file_paths", set())

    for entry in list(exports_dir.iterdir()):
        if entry.name.startswith(".") or not entry.name.endswith(".tar.gz"):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        resolved = entry.resolve()
        rec = rec_by_path.get(resolved) or rec_by_name.get(entry.name)
        rec_status = str((rec or {}).get("status") or "").strip().lower()
        db_ts = parse_iso_epoch((rec or {}).get("updated_at") or (rec or {}).get("started_at"))
        eff_ts = min(float(st.st_mtime), db_ts) if db_ts is not None else float(st.st_mtime)

        is_running = rec_status in ("running", "pending", "queued")
        is_hardlinked = int(st.st_nlink) > 1
        is_staged_ref = entry.name in active_fname_refs or str(resolved) in active_fpath_refs
        if not is_staged_ref and active_sha_refs:
            rec_sha = str((rec or {}).get("sha256") or "").strip().lower()
            if rec_sha and rec_sha in active_sha_refs:
                is_staged_ref = True
        is_fresh_orphan = rec is None and orphan_grace_sec > 0 and (now_epoch - float(st.st_mtime)) < orphan_grace_sec

        if is_running or is_hardlinked or is_staged_ref or is_fresh_orphan:
            protected_count += 1
            quota_entries.append(
                {
                    "path": entry,
                    "size": int(st.st_size),
                    "eff_ts": eff_ts,
                    "name": entry.name,
                    "rec": rec,
                    "is_protected": True,
                }
            )
            continue

        if rec is not None and rec_status in ("expired", "failed", "cancelled"):
            reclaim_plan.append((entry, int(st.st_size), rec, f"db_status_{rec_status}"))
            continue

        if policy.export_ttl_sec > 0 and (now_epoch - eff_ts) >= policy.export_ttl_sec:
            reclaim_plan.append((entry, int(st.st_size), rec, "ttl_expired"))
            continue

        quota_entries.append(
            {
                "path": entry,
                "size": int(st.st_size),
                "eff_ts": eff_ts,
                "name": entry.name,
                "rec": rec,
                "is_protected": False,
            }
        )

    # Evaluate count & byte quotas newest-first so older protected exports never starve brand-new exports
    quota_entries.sort(key=lambda x: (x["eff_ts"], x["name"]), reverse=True)
    kept_count = 0
    kept_bytes = 0
    for item in quota_entries:
        if item["is_protected"]:
            kept_count += 1
            kept_bytes += item["size"]
            continue
        over_count = policy.export_max_count > 0 and kept_count >= policy.export_max_count
        over_bytes = policy.export_max_bytes > 0 and (kept_bytes + item["size"]) > policy.export_max_bytes
        if over_count:
            reclaim_plan.append((item["path"], item["size"], item["rec"], "max_count_exceeded"))
        elif over_bytes:
            reclaim_plan.append((item["path"], item["size"], item["rec"], "max_bytes_exceeded"))
        else:
            kept_count += 1
            kept_bytes += item["size"]

    expired_count = 0
    orphan_deleted = 0
    for fpath, fsize, rec, reason in reclaim_plan:
        eid = str((rec or {}).get("export_id") or "").strip()
        prev_status = str((rec or {}).get("status") or "").strip().lower()
        need_db_expire = bool(eid and prev_status not in ("expired", "failed", "cancelled"))
        if not dry_run:
            if need_db_expire:
                updated = lifecycle_repo.mark_export_expired(eid, now_iso=now_iso, reason=reason)
                if updated is None:
                    # Fail-closed: concurrent state transition refused expiration; keep archive untouched
                    protected_count += 1
                    continue
                on_export_expired(eid, updated)
            try:
                fpath.unlink(missing_ok=True)
            except OSError:
                continue
        bytes_reclaimed += fsize
        if need_db_expire:
            expired_count += 1
            expired_ids.append(eid)
        else:
            orphan_deleted += 1

    return {
        "expired": expired_count,
        "missing_healed": missing_healed,
        "orphan_deleted": orphan_deleted,
        "temp_deleted": temp_deleted,
        "protected": protected_count,
        "bytes_reclaimed": bytes_reclaimed,
        "expired_ids": expired_ids,
    }


def gc_run_artifacts_domain(
    *,
    artifacts_dir: Path,
    lifecycle_repo: StorageLifecycleRepoPort,
    now_epoch: float,
    policy: StorageRetentionPolicy,
    protected_runs: ProtectedRunSet,
    dry_run: bool,
) -> dict[str, Any]:
    """Slim cold `*.jsonl.gz` streams in unreferenced terminal run directories while preserving ledger & `.json`."""
    if not artifacts_dir.is_dir():
        return {
            "runs_slimmed": 0,
            "cold_files_deleted": 0,
            "temp_files_deleted": 0,
            "runs_protected": 0,
            "bytes_reclaimed": 0,
            "slimmed_run_ids": [],
        }

    run_records = lifecycle_repo.list_local_run_records()
    seen_dirs: set[Path] = set()
    candidates: list[dict[str, Any]] = []

    for rec in run_records:
        rid = rec["run_id"]
        eid = rec["experiment_id"]
        raw_dir = rec["artifact_dir"]
        rdir = Path(raw_dir).resolve() if raw_dir else (artifacts_dir / eid / rid).resolve()
        seen_dirs.add((artifacts_dir / eid / rid).resolve())
        if not rdir.is_dir() or not rdir.is_relative_to(artifacts_dir):
            continue
        rel_parts = rdir.relative_to(artifacts_dir).parts
        if rel_parts and (rel_parts[0] in RESERVED_ARTIFACT_DIRS or rel_parts[0].startswith(".")):
            continue
        seen_dirs.add(rdir)
        if str(rec.get("exp_origin") or "local").strip().lower() == "imported":
            continue
        db_ts = parse_iso_epoch(rec.get("ended_at") or rec.get("started_at") or rec.get("exp_created_at"))
        candidates.append({"run_id": rid, "experiment_id": eid, "dir": rdir, "db_ts": db_ts})

    orphan_grace_sec = max(policy.staging_part_max_age_sec, 3600)
    for exp_dir in list(artifacts_dir.iterdir()):
        if not exp_dir.is_dir() or exp_dir.name in RESERVED_ARTIFACT_DIRS or exp_dir.name.startswith("."):
            continue
        for rdir in list(exp_dir.iterdir()):
            if not rdir.is_dir():
                continue
            resolved = rdir.resolve()
            if resolved in seen_dirs or not resolved.is_relative_to(artifacts_dir):
                continue
            try:
                if (now_epoch - resolved.stat().st_mtime) < orphan_grace_sec:
                    continue
            except OSError:
                continue
            seen_dirs.add(resolved)
            candidates.append({"run_id": rdir.name, "experiment_id": exp_dir.name, "dir": resolved, "db_ts": None})

    runs_protected = 0
    preserved_meta_bytes = 0
    temp_files_deleted = 0
    bytes_reclaimed = 0
    to_slim: list[dict[str, Any]] = []
    quota_runs: list[dict[str, Any]] = []

    for item in candidates:
        rid = item["run_id"]
        eid = item["experiment_id"]
        rdir = item["dir"]
        is_prot = protected_runs.is_protected(rid, eid)

        cold_files: list[tuple[Path, int, float]] = []
        temp_files: list[tuple[Path, int, float]] = []
        preserved_bytes = 0
        for f in list(rdir.rglob("*")):
            try:
                if not f.is_file() or f.is_symlink():
                    continue
                st = f.stat()
            except OSError:
                continue
            sz = int(st.st_size)
            if is_temp_artifact_name(f.name):
                temp_files.append((f, sz, float(st.st_mtime)))
            elif f.name.endswith(COLD_STREAM_SUFFIX):
                cold_files.append((f, sz, float(st.st_mtime)))
            else:
                preserved_bytes += sz

        if is_prot:
            runs_protected += 1
            preserved_meta_bytes += preserved_bytes + sum(sz for _, sz, _ in temp_files)
            if cold_files:
                file_ts = max(mt for _, _, mt in cold_files)
                eff_ts = min(file_ts, item["db_ts"]) if item["db_ts"] is not None else file_ts
                quota_runs.append(
                    {
                        "run_id": rid,
                        "experiment_id": eid,
                        "eff_ts": eff_ts,
                        "cold_files": cold_files,
                        "cold_bytes": sum(sz for _, sz, _ in cold_files),
                        "is_protected": True,
                    }
                )
            continue

        preserved_meta_bytes += preserved_bytes
        for tf, tsz, tmtime in temp_files:
            if policy.staging_part_max_age_sec > 0 and (now_epoch - tmtime) < policy.staging_part_max_age_sec:
                preserved_meta_bytes += tsz
                continue
            if not dry_run:
                try:
                    tf.unlink(missing_ok=True)
                except OSError:
                    continue
            temp_files_deleted += 1
            bytes_reclaimed += tsz

        if not cold_files:
            continue

        file_ts = max(mt for _, _, mt in cold_files)
        eff_ts = min(file_ts, item["db_ts"]) if item["db_ts"] is not None else file_ts
        run_entry = {
            "run_id": rid,
            "experiment_id": eid,
            "eff_ts": eff_ts,
            "cold_files": cold_files,
            "cold_bytes": sum(sz for _, sz, _ in cold_files),
            "is_protected": False,
        }
        if policy.artifact_cold_stream_ttl_sec > 0 and (now_epoch - eff_ts) >= policy.artifact_cold_stream_ttl_sec:
            to_slim.append(run_entry)
        else:
            quota_runs.append(run_entry)

    # Evaluate max-runs and byte quotas newest-first so older protected runs never starve brand-new runs
    quota_runs.sort(key=lambda x: (x["eff_ts"], x["run_id"]), reverse=True)
    kept_runs = 0
    kept_bytes = preserved_meta_bytes
    for s_item in quota_runs:
        if s_item["is_protected"]:
            kept_runs += 1
            kept_bytes += s_item["cold_bytes"]
            continue
        over_runs = policy.artifact_cold_stream_max_runs > 0 and kept_runs >= policy.artifact_cold_stream_max_runs
        over_bytes = policy.artifact_max_bytes > 0 and (kept_bytes + s_item["cold_bytes"]) > policy.artifact_max_bytes
        if over_runs or over_bytes:
            to_slim.append(s_item)
        else:
            kept_runs += 1
            kept_bytes += s_item["cold_bytes"]

    runs_slimmed = 0
    cold_files_deleted = 0
    slimmed_ids: list[str] = []
    for s_item in to_slim:
        deleted_in_run = 0
        for cf, csz, _ in s_item["cold_files"]:
            if not dry_run:
                try:
                    cf.unlink(missing_ok=True)
                except OSError:
                    continue
            deleted_in_run += 1
            cold_files_deleted += 1
            bytes_reclaimed += csz
        if deleted_in_run > 0:
            runs_slimmed += 1
            slimmed_ids.append(s_item["run_id"])

    return {
        "runs_slimmed": runs_slimmed,
        "cold_files_deleted": cold_files_deleted,
        "temp_files_deleted": temp_files_deleted,
        "runs_protected": runs_protected,
        "bytes_reclaimed": bytes_reclaimed,
        "slimmed_run_ids": slimmed_ids,
    }
