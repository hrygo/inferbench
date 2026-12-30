"""StorageGarbageCollector: control-plane local file artifact lifecycle governance (Issue #210)."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.application.storage_gc_domains import (
    RESERVED_ARTIFACT_DIRS,
    gc_exports_domain,
    gc_run_artifacts_domain,
    is_temp_artifact_name,
)
from inferbench.domain.retention_policy import (
    COLD_STREAM_SUFFIX,
    StorageGCReport,
    StorageRetentionPolicy,
    attribute_preflight_filename,
)
from inferbench.ports.storage import StorageLifecycleRepoPort

logger = logging.getLogger(__name__)

_INSTALLER_RE = re.compile(r"^inferbench-installer-(x86_64|aarch64)-[A-Za-z0-9._-]+\.tar\.gz$")
_ACTIVE_PLATFORM_UPGRADE_STATUSES = frozenset({"launching", "running", "restarting"})


def _epoch_to_iso(epoch_sec: float) -> str:
    return datetime.fromtimestamp(epoch_sec, tz=timezone.utc).isoformat(timespec="seconds")


def _dir_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    if root.is_file():
        try:
            return int(root.stat().st_size)
        except OSError:
            return 0
    total = 0
    for p in root.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += int(p.stat().st_size)
        except OSError:
            continue
    return total


class StorageGarbageCollector:
    """Enforces TTL, count, and byte quotas across control-plane file directories with 4-way reference guards."""

    def __init__(
        self,
        *,
        state_dir: Path,
        lifecycle_repo: StorageLifecycleRepoPort,
        policy: StorageRetentionPolicy | None = None,
        cleanup_staging_fn: Callable[[str, int], int] | None = None,
        active_export_scopes_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        on_export_expired: Callable[[str, Mapping[str, Any]], None] | None = None,
        list_offline_snapshots_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        delete_offline_snapshot_fn: Callable[[str], Any] | None = None,
        disk_usage_fn: Callable[[Path], Any] | None = None,
    ) -> None:
        self._state_dir = Path(state_dir).resolve()
        self._artifacts_dir = (self._state_dir / "artifacts").resolve()
        self._preflight_dir = (self._artifacts_dir / "_preflight").resolve()
        self._staging_dir = (self._artifacts_dir / ".staging").resolve()
        self._mirrors_tmp_dir = (self._artifacts_dir / "_mirrors").resolve()
        self._exports_dir = (self._state_dir / "exports").resolve()
        self._installers_dir = (self._state_dir / "installers").resolve()
        self._kits_dir = (self._state_dir / "kits").resolve()
        self._snapshots_dir = (self._state_dir / "offline_snapshots").resolve()
        self._lifecycle_repo = lifecycle_repo
        self._policy = policy or StorageRetentionPolicy()
        self._cleanup_staging_fn = cleanup_staging_fn
        self._active_export_scopes_fn = active_export_scopes_fn or (lambda: ())
        self._on_export_expired = on_export_expired or (lambda _eid, _rec: None)
        self._list_offline_snapshots_fn = list_offline_snapshots_fn
        self._delete_offline_snapshot_fn = delete_offline_snapshot_fn
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._lock = threading.RLock()
        self._last_report: StorageGCReport | None = None
        self._last_evicted_snapshots: list[str] = []

    @property
    def policy(self) -> StorageRetentionPolicy:
        return self._policy

    def run_once(
        self,
        *,
        dry_run: bool = False,
        force: bool = False,
        now_epoch: float | None = None,
        policy_override: StorageRetentionPolicy | None = None,
    ) -> StorageGCReport:
        with self._lock:
            eff_now = float(now_epoch) if now_epoch is not None else time.time()
            now_iso = _epoch_to_iso(eff_now)
            eff_policy = policy_override or self._policy

            free_bytes, low_disk = self._check_disk_free(eff_policy)
            if not eff_policy.enabled and not force and policy_override is None:
                skipped = StorageGCReport(
                    executed_at=now_iso,
                    dry_run=dry_run,
                    skipped_disabled=True,
                    free_disk_bytes=free_bytes,
                    low_disk_warning=low_disk,
                )
                self._last_report = skipped
                return skipped

            # Domain A: .staging/ & _mirrors/.tmp-* FIRST so expired hardlinks into exports/ drop st_nlink to 1
            stg_files, stg_bytes = self._gc_staging_and_mirrors_tmp(
                now_iso=now_iso, now_epoch=eff_now, policy=eff_policy, dry_run=dry_run
            )

            extra_scopes = list(self._active_export_scopes_fn() or ())
            protected_runs, active_pf_export = self._lifecycle_repo.collect_protected_runs(
                now_iso=now_iso,
                extra_export_scopes=extra_scopes,
            )

            # Domain B: artifacts/_preflight/
            pf_del, pf_tmp_del, pf_bytes, pf_skipped = self._gc_preflight(
                now_epoch=eff_now,
                policy=eff_policy,
                active_preflight_export=active_pf_export,
                dry_run=dry_run,
            )

            # Domain C: exports/ + control_exports atomic 'expired' transition
            exp_stats = gc_exports_domain(
                exports_dir=self._exports_dir,
                lifecycle_repo=self._lifecycle_repo,
                on_export_expired=self._on_export_expired,
                now_iso=now_iso,
                now_epoch=eff_now,
                policy=eff_policy,
                dry_run=dry_run,
            )

            # Refresh 4-way protection snapshot before slimming run artifacts to close TOCTOU window
            refreshed_iso = _epoch_to_iso(time.time()) if now_epoch is None else now_iso
            protected_runs, _ = self._lifecycle_repo.collect_protected_runs(
                now_iso=refreshed_iso,
                extra_export_scopes=list(self._active_export_scopes_fn() or ()),
            )

            # Domain D: artifacts/<experiment_id>/<run_id>/ cold *.jsonl.gz slimming
            art_stats = gc_run_artifacts_domain(
                artifacts_dir=self._artifacts_dir,
                lifecycle_repo=self._lifecycle_repo,
                now_epoch=eff_now,
                policy=eff_policy,
                protected_runs=protected_runs,
                dry_run=dry_run,
            )

            # Domain E: installers/ + kits/ temp files + optional offline_snapshots/ quota
            inst_del, inst_bytes = self._gc_installers_and_kits(
                now_epoch=eff_now,
                policy=eff_policy,
                dry_run=dry_run,
            )
            snap_evicted, snap_bytes = self._gc_offline_snapshots(
                policy=eff_policy,
                dry_run=dry_run,
            )

            free_bytes_after, low_disk_after = self._check_disk_free(eff_policy)
            report = StorageGCReport(
                executed_at=now_iso,
                dry_run=dry_run,
                skipped_disabled=False,
                staging_files_reaped=stg_files,
                staging_bytes_reclaimed=stg_bytes,
                preflight_files_deleted=pf_del,
                preflight_temp_files_deleted=pf_tmp_del,
                preflight_bytes_reclaimed=pf_bytes,
                preflight_skipped_active_export=pf_skipped,
                exports_expired=exp_stats["expired"],
                exports_missing_healed=exp_stats["missing_healed"],
                export_orphan_files_deleted=exp_stats["orphan_deleted"],
                export_temp_files_deleted=exp_stats["temp_deleted"],
                exports_protected=exp_stats["protected"],
                export_bytes_reclaimed=exp_stats["bytes_reclaimed"],
                artifact_runs_slimmed=art_stats["runs_slimmed"],
                artifact_cold_files_deleted=art_stats["cold_files_deleted"],
                artifact_temp_files_deleted=art_stats["temp_files_deleted"],
                artifact_runs_protected=art_stats["runs_protected"],
                artifact_bytes_reclaimed=art_stats["bytes_reclaimed"],
                installer_files_deleted=inst_del,
                installer_bytes_reclaimed=inst_bytes,
                offline_snapshots_evicted=snap_evicted,
                offline_snapshot_bytes_reclaimed=snap_bytes,
                free_disk_bytes=free_bytes_after,
                low_disk_warning=low_disk_after,
                protected_summary=protected_runs.to_summary_dict(),
                details={
                    "expired_export_ids": exp_stats["expired_ids"],
                    "slimmed_run_ids": art_stats["slimmed_run_ids"],
                    "evicted_snapshot_ids": list(self._last_evicted_snapshots),
                },
            )
            if not dry_run:
                self._last_report = report
            return report

    def inspect_status(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        eff_now = float(now_epoch) if now_epoch is not None else time.time()
        now_iso = _epoch_to_iso(eff_now)
        extra_scopes = list(self._active_export_scopes_fn() or ())
        protected_runs, active_pf_export = self._lifecycle_repo.collect_protected_runs(
            now_iso=now_iso,
            extra_export_scopes=extra_scopes,
        )
        known_nodes = self._lifecycle_repo.list_known_node_identities()

        pf_files, pf_bytes = 0, 0
        pf_groups: set[str] = set()
        if self._preflight_dir.is_dir():
            for p in self._preflight_dir.iterdir():
                if p.is_symlink() or not p.is_file():
                    continue
                attr = attribute_preflight_filename(p.name, known_nodes)
                if attr is not None:
                    pf_files += 1
                    pf_groups.add(attr.group_key)
                    try:
                        pf_bytes += int(p.stat().st_size)
                    except OSError:
                        pass

        exp_records = self._lifecycle_repo.list_export_records()
        exp_status_counts: dict[str, int] = {}
        for r in exp_records:
            st = str(r.get("status") or "unknown").lower()
            exp_status_counts[st] = exp_status_counts.get(st, 0) + 1
        exp_disk_files, exp_disk_bytes = 0, 0
        if self._exports_dir.is_dir():
            for p in self._exports_dir.iterdir():
                if not p.is_symlink() and p.is_file() and p.name.endswith(".tar.gz") and not p.name.startswith("."):
                    exp_disk_files += 1
                    try:
                        exp_disk_bytes += int(p.stat().st_size)
                    except OSError:
                        pass

        cold_files, cold_bytes, meta_files, meta_bytes, run_dirs = 0, 0, 0, 0, 0
        if self._artifacts_dir.is_dir():
            for exp_dir in self._artifacts_dir.iterdir():
                if exp_dir.is_symlink() or not exp_dir.is_dir() or exp_dir.name in RESERVED_ARTIFACT_DIRS or exp_dir.name.startswith("."):
                    continue
                for rdir in exp_dir.iterdir():
                    if rdir.is_symlink() or not rdir.is_dir():
                        continue
                    run_dirs += 1
                    for f in rdir.rglob("*"):
                        if f.is_symlink() or not f.is_file():
                            continue
                        try:
                            sz = int(f.stat().st_size)
                        except OSError:
                            continue
                        if f.name.endswith(COLD_STREAM_SUFFIX):
                            cold_files += 1
                            cold_bytes += sz
                        else:
                            meta_files += 1
                            meta_bytes += sz

        stg_refs = self._lifecycle_repo.list_active_stage_references(now_iso=now_iso)
        snaps = list(self._list_offline_snapshots_fn() or ()) if self._list_offline_snapshots_fn else []
        active_snap = next((str(s.get("batch_id") or s.get("snapshot_id")) for s in snaps if s.get("is_active")), None)

        free_bytes, low_disk = self._check_disk_free(self._policy)
        total_disk: int | None = None
        used_disk: int | None = None
        try:
            usage = self._disk_usage_fn(self._state_dir)
            total_disk = int(getattr(usage, "total", 0))
            used_disk = int(getattr(usage, "used", 0))
        except OSError:
            pass

        return {
            "state_dir": str(self._state_dir),
            "checked_at": now_iso,
            "policy": self._policy.to_dict(),
            "disk": {
                "total_bytes": total_disk,
                "used_bytes": used_disk,
                "free_bytes": free_bytes,
                "min_free_disk_bytes": self._policy.min_free_disk_bytes,
                "low_disk_warning": low_disk,
            },
            "domains": {
                "preflight": {
                    "archive_count": pf_files,
                    "node_group_count": len(pf_groups),
                    "total_bytes": pf_bytes,
                    "active_export_in_progress": active_pf_export,
                },
                "exports": {
                    "archive_files_on_disk": exp_disk_files,
                    "total_bytes": exp_disk_bytes,
                    "db_status_counts": exp_status_counts,
                },
                "artifacts": {
                    "run_dir_count": run_dirs,
                    "cold_stream_file_count": cold_files,
                    "cold_stream_bytes": cold_bytes,
                    "preserved_meta_file_count": meta_files,
                    "preserved_meta_bytes": meta_bytes,
                    "total_bytes": cold_bytes + meta_bytes,
                    "protected": protected_runs.to_summary_dict(),
                },
                "staging": {
                    "active_stage_count": len(stg_refs["sha256"]) or len(stg_refs["file_paths"]),
                    "total_bytes": _dir_bytes(self._staging_dir),
                },
                "offline_snapshots": {
                    "batch_count": len(snaps),
                    "active_batch_id": active_snap,
                    "total_bytes": _dir_bytes(self._snapshots_dir),
                },
                "installers": {
                    "active_upgrade_package": self._active_platform_upgrade_package(),
                    "total_bytes": _dir_bytes(self._installers_dir),
                },
            },
            "last_gc_report": self._last_report.to_dict() if self._last_report is not None else None,
        }

    def _check_disk_free(self, policy: StorageRetentionPolicy) -> tuple[int | None, bool]:
        try:
            target = self._state_dir if self._state_dir.exists() else self._state_dir.parent
            usage = self._disk_usage_fn(target)
            free_b = int(getattr(usage, "free", 0))
            return free_b, bool(policy.min_free_disk_bytes > 0 and free_b < policy.min_free_disk_bytes)
        except OSError:
            return None, False

    @staticmethod
    def _non_hardlinked_dir_bytes(directory: Path) -> int:
        if not directory.is_dir():
            return 0
        total = 0
        for p in directory.iterdir():
            try:
                if not p.is_symlink() and p.is_file():
                    st = p.stat()
                    if st.st_nlink <= 1:
                        total += int(st.st_size)
            except OSError:
                continue
        return total

    def _gc_staging_and_mirrors_tmp(
        self,
        *,
        now_iso: str,
        now_epoch: float,
        policy: StorageRetentionPolicy,
        dry_run: bool,
    ) -> tuple[int, int]:
        reaped, reclaimed = 0, 0
        active_refs = self._lifecycle_repo.list_active_stage_references(now_iso=now_iso)

        if dry_run:
            if self._staging_dir.is_dir():
                active_paths = {Path(p).resolve() for p in active_refs.get("file_paths", set()) if p}
                active_tokens = set(active_refs.get("staged_tokens", set()))
                orphan_grace = 0 if policy.staging_part_max_age_sec <= 0 else max(policy.staging_part_max_age_sec, 300)
                for entry in self._staging_dir.iterdir():
                    try:
                        if entry.is_symlink() or not entry.is_file():
                            continue
                        st = entry.stat()
                    except OSError:
                        continue
                    if entry.name.endswith(".tar.gz"):
                        token = entry.name[:-7]
                        if (
                            token not in active_tokens
                            and entry.resolve() not in active_paths
                            and (orphan_grace <= 0 or (now_epoch - st.st_mtime) >= orphan_grace)
                        ):
                            reaped += 1
                            reclaimed += max(0, int(st.st_size) if st.st_nlink <= 1 else 0)
                    elif entry.name.endswith(".part"):
                        if policy.staging_part_max_age_sec <= 0 or (now_epoch - st.st_mtime) >= policy.staging_part_max_age_sec:
                            reaped += 1
                            reclaimed += int(st.st_size)
        elif self._cleanup_staging_fn is not None:
            before_bytes = self._non_hardlinked_dir_bytes(self._staging_dir)
            reaped += int(self._cleanup_staging_fn(now_iso, policy.staging_part_max_age_sec))
            after_bytes = self._non_hardlinked_dir_bytes(self._staging_dir)
            reclaimed += max(0, before_bytes - after_bytes)

        tmp_age_floor = max(policy.staging_part_max_age_sec, 3600)
        if self._mirrors_tmp_dir.is_dir():
            for child in list(self._mirrors_tmp_dir.iterdir()):
                if not child.name.startswith(".tmp-"):
                    continue
                try:
                    mtime = child.stat().st_mtime
                except OSError:
                    continue
                if (now_epoch - mtime) < tmp_age_floor:
                    continue
                sz = _dir_bytes(child)
                if not dry_run:
                    shutil.rmtree(child, ignore_errors=True)
                reaped += 1
                reclaimed += sz
        return reaped, reclaimed

    def _gc_preflight(
        self,
        *,
        now_epoch: float,
        policy: StorageRetentionPolicy,
        active_preflight_export: bool,
        dry_run: bool,
    ) -> tuple[int, int, int, bool]:
        if not self._preflight_dir.is_dir():
            return 0, 0, 0, False

        temp_deleted, bytes_reclaimed = 0, 0
        for entry in list(self._preflight_dir.iterdir()):
            if not is_temp_artifact_name(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                st = entry.stat()
            except OSError:
                continue
            if policy.staging_part_max_age_sec > 0 and (now_epoch - st.st_mtime) < policy.staging_part_max_age_sec:
                continue
            if not dry_run:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    continue
            temp_deleted += 1
            bytes_reclaimed += int(st.st_size)

        if active_preflight_export:
            return 0, temp_deleted, bytes_reclaimed, True

        known_nodes = self._lifecycle_repo.list_known_node_identities()
        candidates: list[dict[str, Any]] = []
        newest_for_registered: dict[str, tuple[int, str, Path]] = {}
        for entry in list(self._preflight_dir.iterdir()):
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                st = entry.stat()
            except OSError:
                continue
            attr = attribute_preflight_filename(entry.name, known_nodes)
            if attr is None:
                continue
            mtime_ns = int(st.st_mtime_ns)
            if attr.matched_node_id is not None:
                prev = newest_for_registered.get(attr.matched_node_id)
                if prev is None or (mtime_ns, entry.name) > (prev[0], prev[1]):
                    newest_for_registered[attr.matched_node_id] = (mtime_ns, entry.name, entry)
            candidates.append(
                {
                    "path": entry,
                    "name": entry.name,
                    "group_key": attr.group_key,
                    "matched_node_id": attr.matched_node_id,
                    "size": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "mtime_ns": mtime_ns,
                }
            )

        ttl_exempt_paths = {p for _ns, _nm, p in newest_for_registered.values()}
        to_delete: dict[Path, int] = {}
        if policy.preflight_ttl_sec > 0:
            for item in candidates:
                if item["path"] in ttl_exempt_paths:
                    continue
                if (now_epoch - item["mtime"]) >= policy.preflight_ttl_sec:
                    to_delete[item["path"]] = item["size"]

        if policy.preflight_keep_per_node > 0:
            by_group: dict[str, list[dict[str, Any]]] = {}
            for item in candidates:
                if item["path"] not in to_delete:
                    by_group.setdefault(item["group_key"], []).append(item)
            for grp_items in by_group.values():
                grp_items.sort(key=lambda x: (x["mtime_ns"], x["name"]), reverse=True)
                for old_item in grp_items[policy.preflight_keep_per_node :]:
                    to_delete[old_item["path"]] = old_item["size"]

        if policy.preflight_max_bytes > 0:
            remaining = [item for item in candidates if item["path"] not in to_delete]
            remaining_bytes = sum(item["size"] for item in remaining)
            if remaining_bytes > policy.preflight_max_bytes:
                remaining.sort(key=lambda x: (x["mtime_ns"], x["name"]))
                for old_item in remaining:
                    if remaining_bytes <= policy.preflight_max_bytes:
                        break
                    to_delete[old_item["path"]] = old_item["size"]
                    remaining_bytes -= old_item["size"]

        files_deleted = 0
        for fpath, fsize in to_delete.items():
            if not dry_run:
                try:
                    fpath.unlink(missing_ok=True)
                except OSError:
                    continue
            files_deleted += 1
            bytes_reclaimed += fsize
        return files_deleted, temp_deleted, bytes_reclaimed, False

    def _active_platform_upgrade_package(self) -> str:
        state_file = self._state_dir / "platform_upgrade_state.json"
        if not state_file.is_file():
            return ""
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if isinstance(data, Mapping) and str(data.get("status") or "").strip().lower() in _ACTIVE_PLATFORM_UPGRADE_STATUSES:
            return str(data.get("package_filename") or "").strip()
        return ""

    def _gc_installers_and_kits(
        self,
        *,
        now_epoch: float,
        policy: StorageRetentionPolicy,
        dry_run: bool,
    ) -> tuple[int, int]:
        deleted, reclaimed = 0, 0
        active_pkg = self._active_platform_upgrade_package()

        for pkg_dir in (self._installers_dir, self._kits_dir):
            if not pkg_dir.is_dir():
                continue
            for entry in list(pkg_dir.iterdir()):
                if not is_temp_artifact_name(entry.name):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                if policy.staging_part_max_age_sec > 0 and (now_epoch - st.st_mtime) < policy.staging_part_max_age_sec:
                    continue
                if not dry_run:
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        continue
                deleted += 1
                reclaimed += int(st.st_size)

        if policy.installer_keep_per_arch > 0 and self._installers_dir.is_dir():
            by_arch: dict[str, list[tuple[int, str, Path, int]]] = {}
            for entry in list(self._installers_dir.iterdir()):
                m = _INSTALLER_RE.fullmatch(entry.name)
                if m is None:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                by_arch.setdefault(m.group(1), []).append(
                    (int(st.st_mtime_ns), entry.name, entry, int(st.st_size))
                )
            for items in by_arch.values():
                items.sort(key=lambda x: (x[0], x[1]), reverse=True)
                kept = 0
                for _mt_ns, fname, fpath, fsize in items:
                    if fname == active_pkg:
                        kept += 1
                        continue
                    if kept < policy.installer_keep_per_arch:
                        kept += 1
                        continue
                    meta_sidecar = fpath.with_name(fpath.name + ".meta.json")
                    sidecar_sz = 0
                    if not meta_sidecar.is_symlink() and meta_sidecar.is_file():
                        try:
                            sidecar_sz = int(meta_sidecar.stat().st_size)
                        except OSError:
                            sidecar_sz = 0
                    if not dry_run:
                        try:
                            fpath.unlink(missing_ok=True)
                            meta_sidecar.unlink(missing_ok=True)
                        except OSError:
                            continue
                    deleted += 1
                    reclaimed += fsize + sidecar_sz
        return deleted, reclaimed

    def _gc_offline_snapshots(
        self,
        *,
        policy: StorageRetentionPolicy,
        dry_run: bool,
    ) -> tuple[int, int]:
        self._last_evicted_snapshots = []
        if (
            (policy.offline_snapshot_max_count <= 0 and policy.offline_snapshot_max_bytes <= 0)
            or self._list_offline_snapshots_fn is None
            or self._delete_offline_snapshot_fn is None
        ):
            return 0, 0

        raw_snaps = list(self._list_offline_snapshots_fn() or ())
        if not raw_snaps:
            return 0, 0

        enriched: list[dict[str, Any]] = []
        for s in raw_snaps:
            bid = str(s.get("batch_id") or s.get("snapshot_id") or "").strip()
            if not bid:
                continue
            sdir = (self._snapshots_dir / bid).resolve()
            disk_sz = _dir_bytes(sdir) if (sdir.is_dir() and sdir.is_relative_to(self._snapshots_dir)) else int(s.get("size_bytes") or 0)
            enriched.append(
                {
                    "batch_id": bid,
                    "is_active": bool(s.get("is_active")),
                    "imported_at": str(s.get("imported_at") or ""),
                    "bytes": disk_sz,
                }
            )

        total_count = len(enriched)
        total_bytes = sum(item["bytes"] for item in enriched)
        non_active = [item for item in enriched if not item["is_active"]]
        non_active.sort(key=lambda x: (x["imported_at"], x["batch_id"]))

        evicted, reclaimed = 0, 0
        for cand in non_active:
            over_count = policy.offline_snapshot_max_count > 0 and total_count > policy.offline_snapshot_max_count
            over_bytes = policy.offline_snapshot_max_bytes > 0 and total_bytes > policy.offline_snapshot_max_bytes
            if not over_count and not over_bytes:
                break
            if not dry_run:
                try:
                    self._delete_offline_snapshot_fn(cand["batch_id"])
                except Exception as exc:
                    logger.warning("Failed to evict offline snapshot %s during GC: %s", cand["batch_id"], exc)
                    continue
            evicted += 1
            reclaimed += cand["bytes"]
            total_count -= 1
            total_bytes -= cand["bytes"]
            self._last_evicted_snapshots.append(cand["batch_id"])
        return evicted, reclaimed
