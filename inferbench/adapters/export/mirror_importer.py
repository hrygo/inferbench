"""Upload-Once staged verifier & four-step crash-safe atomic importer for inferbench.mirror.v2."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import posixpath
import shutil
import sqlite3
import tarfile
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from inferbench import MIRROR_SCHEMA_VERSION
from inferbench.adapters.export.cluster_metrics_mirror import read_summary_csv
from inferbench.adapters.storage.mirror_sqlite_repo import SqliteMirrorRepo
from inferbench.adapters.export.mirror_import_db import (
    _delete_study_cascade,
    _dict_to_import_result,
    _insert_experiment_and_plan,
    _insert_run_and_stages,
    _insert_study_bundle,
    _iso,
    _normalize_member_path,
    _parse_iso,
    _restore_cluster_state,
    _utc_now,
)
from inferbench.ports.export import (
    MirrorArchiveTooLargeError,
    MirrorConflictError,
    MirrorImportResult,
    MirrorStageBusyError,
    MirrorStageGoneError,
    MirrorStageResult,
    MirrorValidationError,
)

# OpenSSF pyscg-0012 hard archive safety limits
MAX_ARCHIVE_COMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_DECOMPRESSION_RATIO = 100.0
DECOMPRESSION_RATIO_THRESHOLD_BYTES = 64 * 1024 * 1024  # 64 MiB

# Upload-Once staging TTL & quota constants
STAGE_TTL_SEC = 30 * 60  # 30 min
COMMIT_IDEMPOTENCY_TTL_SEC = 24 * 3600  # 24 h
MAX_STAGED_FILES = 3
MAX_STAGED_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB

_STREAM_CHUNK = 1024 * 1024  # 1 MiB
_VALID_CONFLICT_POLICIES = frozenset({"skip", "overwrite", "error"})


class MirrorImporter:
    """Implements Upload-Once staging + OpenSSF verification + 4-step crash-safe atomic commit."""

    def __init__(
        self,
        repo: Any,
        mirror_repo: SqliteMirrorRepo,
        *,
        artifact_root: Path,
        telemetry_db_path: Path | None = None,
        max_compressed_bytes: int = MAX_ARCHIVE_COMPRESSED_BYTES,
        max_entries: int = MAX_ARCHIVE_ENTRIES,
        max_uncompressed_bytes: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
        max_decompression_ratio: float = MAX_DECOMPRESSION_RATIO,
        decompression_ratio_threshold: int = DECOMPRESSION_RATIO_THRESHOLD_BYTES,
    ) -> None:
        self._repo = repo
        self._control_db_path = Path(getattr(repo, "db_path", getattr(repo, "_db_path", "")))
        self._mirror_repo = mirror_repo
        self._artifact_root = Path(artifact_root)
        self._staging_dir = self._artifact_root / ".staging"
        self._mirrors_dir = self._artifact_root / "_mirrors"
        self._telemetry_db_path = Path(telemetry_db_path) if telemetry_db_path else None
        self._max_compressed_bytes = int(max_compressed_bytes)
        self._max_entries = int(max_entries)
        self._max_uncompressed_bytes = int(max_uncompressed_bytes)
        self._max_decompression_ratio = float(max_decompression_ratio)
        self._decompression_ratio_threshold = int(decompression_ratio_threshold)
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        self._mirrors_dir.mkdir(parents=True, exist_ok=True)

    @property
    def staging_dir(self) -> Path:
        return self._staging_dir

    @property
    def mirrors_dir(self) -> Path:
        return self._mirrors_dir

    def _check_same_device(self) -> None:
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        self._mirrors_dir.mkdir(parents=True, exist_ok=True)
        if os.stat(self._staging_dir).st_dev != os.stat(self._mirrors_dir).st_dev:
            raise MirrorValidationError(
                "Staging dir and mirror target dir must reside on the same filesystem for atomic os.replace",
                error_code="STAGING_CROSS_DEVICE",
            )

    def _enforce_staging_lru_quota(self, incoming_bytes: int) -> None:
        """Under write_lock, evict oldest 'staged' entries (NEVER 'committing') to stay within 3 files / 4 GiB."""
        with self._mirror_repo.write_lock:
            active = self._mirror_repo.list_active_stages()
            total_files = len(active)
            total_bytes = sum(int(s["size_bytes"] or 0) for s in active)
            for item in active:
                if total_files < MAX_STAGED_FILES and (total_bytes + incoming_bytes) <= MAX_STAGED_BYTES:
                    break
                if item["status"] == "committing":
                    continue  # Never evict committing!
                tok = item["staged_token"]
                fpath = item.get("file_path") or ""
                self._mirror_repo.update_stage_status(tok, status="expired", file_path="")
                if fpath:
                    try:
                        p = Path(fpath)
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
                total_files -= 1
                total_bytes -= int(item["size_bytes"] or 0)

    def _scan_and_verify_archive(self, archive_path: Path, compressed_bytes: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """Single-pass streaming verification of header.json, OpenSSF limits, and manifest.json SHA-256."""
        seen_paths: set[str] = set()
        actual_hashes: dict[str, tuple[int, str]] = {}
        entry_count = 0
        uncompressed_total = 0
        header_obj: dict[str, Any] | None = None
        header_sha256: str | None = None
        manifest_obj: dict[str, Any] | None = None

        try:
            with tarfile.open(archive_path, mode="r:*") as tar:
                for member in tar:
                    entry_count += 1
                    if entry_count > self._max_entries:
                        raise MirrorValidationError(
                            f"Archive exceeds MAX_ARCHIVE_ENTRIES ({self._max_entries})",
                            error_code="ARCHIVE_TOO_MANY_ENTRIES",
                        )
                    if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                        raise MirrorValidationError(
                            f"Blocked unsafe tar member type: {member.name!r}",
                            error_code="UNSAFE_ARCHIVE_MEMBER",
                        )
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise MirrorValidationError(
                            f"Blocked non-regular tar member: {member.name!r}",
                            error_code="UNSAFE_ARCHIVE_MEMBER",
                        )
                    norm_path = _normalize_member_path(member.name)
                    if norm_path in seen_paths:
                        raise MirrorValidationError(
                            f"Duplicate archive entry rejected: {norm_path!r}",
                            error_code="DUPLICATE_ARCHIVE_ENTRY",
                        )
                    seen_paths.add(norm_path)

                    if len(seen_paths) == 1 and norm_path != "header.json":
                        raise MirrorValidationError(
                            f"First entry must be header.json, got {norm_path!r}",
                            error_code="INVALID_HEADER_POSITION",
                        )

                    fh = tar.extractfile(member)
                    if fh is None:
                        raise MirrorValidationError(f"Cannot stream archive entry: {norm_path!r}")

                    h = hashlib.sha256()
                    entry_bytes = 0
                    buf_chunks: list[bytes] | None = [] if norm_path in ("header.json", "manifest.json") else None
                    while True:
                        chunk = fh.read(_STREAM_CHUNK)
                        if not chunk:
                            break
                        h.update(chunk)
                        entry_bytes += len(chunk)
                        uncompressed_total += len(chunk)
                        if uncompressed_total > self._max_uncompressed_bytes:
                            raise MirrorValidationError(
                                f"Archive exceeds MAX_ARCHIVE_UNCOMPRESSED_BYTES ({self._max_uncompressed_bytes})",
                                error_code="ARCHIVE_UNCOMPRESSED_LIMIT",
                            )
                        if (
                            uncompressed_total > self._decompression_ratio_threshold
                            and compressed_bytes > 0
                            and (uncompressed_total / compressed_bytes) > self._max_decompression_ratio
                        ):
                            raise MirrorValidationError(
                                f"Archive decompression ratio exceeds {self._max_decompression_ratio}x",
                                error_code="DECOMPRESSION_BOMB",
                            )
                        if buf_chunks is not None:
                            if entry_bytes > 16 * 1024 * 1024:
                                raise MirrorValidationError(f"Metadata file {norm_path} exceeds 16 MiB")
                            buf_chunks.append(chunk)

                    digest = h.hexdigest()
                    if norm_path == "header.json":
                        header_sha256 = digest
                        try:
                            header_obj = json.loads(b"".join(buf_chunks or ()).decode("utf-8"))
                        except (UnicodeDecodeError, ValueError) as exc:
                            raise MirrorValidationError(f"Invalid header.json: {exc}") from exc
                        actual_hashes[norm_path] = (entry_bytes, digest)
                    elif norm_path == "manifest.json":
                        try:
                            manifest_obj = json.loads(b"".join(buf_chunks or ()).decode("utf-8"))
                        except (UnicodeDecodeError, ValueError) as exc:
                            raise MirrorValidationError(f"Invalid manifest.json: {exc}") from exc
                    else:
                        actual_hashes[norm_path] = (entry_bytes, digest)
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise MirrorValidationError(f"Corrupted or unreadable tar.gz archive: {exc}") from exc

        if not isinstance(header_obj, dict) or not header_sha256:
            raise MirrorValidationError("Missing header.json in archive")
        if header_obj.get("schema_version") != MIRROR_SCHEMA_VERSION:
            raise MirrorValidationError(
                f"Unsupported schema_version {header_obj.get('schema_version')!r}; expected {MIRROR_SCHEMA_VERSION!r}",
                error_code="UNSUPPORTED_SCHEMA",
            )
        if not isinstance(manifest_obj, dict):
            raise MirrorValidationError("Missing trailing manifest.json in archive")
        if manifest_obj.get("schema_version") != MIRROR_SCHEMA_VERSION:
            raise MirrorValidationError("Manifest schema_version mismatch")
        if str(manifest_obj.get("header_sha256") or "").lower() != header_sha256:
            raise MirrorValidationError(
                "header.json SHA-256 does not match manifest.json header_sha256",
                error_code="CHECKSUM_MISMATCH",
            )

        declared: dict[str, tuple[int, str]] = {}
        for item in manifest_obj.get("files") or ():
            if not isinstance(item, dict):
                raise MirrorValidationError("Malformed manifest file entry")
            p = _normalize_member_path(str(item.get("path") or ""))
            declared[p] = (int(item.get("size") or 0), str(item.get("sha256") or "").lower())

        # Verify every declared file exists and matches SHA-256
        for path, (exp_size, exp_sha) in declared.items():
            if path not in actual_hashes:
                raise MirrorValidationError(f"Manifest file missing in archive: {path}", error_code="MISSING_FILE")
            act_size, act_sha = actual_hashes[path]
            if act_size != exp_size or act_sha != exp_sha:
                raise MirrorValidationError(
                    f"Checksum mismatch for {path}: expected {exp_sha[:12]}, got {act_sha[:12]}",
                    error_code="CHECKSUM_MISMATCH",
                )

        # Reject unregistered files
        unregistered = set(actual_hashes.keys()) - set(declared.keys())
        if unregistered:
            raise MirrorValidationError(
                f"Unregistered files found in archive: {sorted(unregistered)[:5]}",
                error_code="UNREGISTERED_FILE",
            )

        return header_obj, manifest_obj

    def stage_stream(self, chunks: Iterable[bytes], *, filename: str) -> MirrorStageResult:
        """Upload-Once Step A: stream to disk, check duplicate short-circuit, single-pass verify."""
        self._check_same_device()
        token = f"stg-{uuid.uuid4().hex[:16]}"
        staged_path = self._staging_dir / f"{token}.tar.gz"
        hasher = hashlib.sha256()
        total_bytes = 0
        keep_file = False

        try:
            with staged_path.open("wb") as fh:
                for chunk in chunks:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > self._max_compressed_bytes:
                        raise MirrorArchiveTooLargeError(
                            f"Uploaded archive exceeds MAX_ARCHIVE_COMPRESSED_BYTES ({self._max_compressed_bytes})"
                        )
                    hasher.update(chunk)
                    fh.write(chunk)

            archive_sha256 = hasher.hexdigest()

            # Duplicate short-circuit BEFORE full scan
            dup = self._mirror_repo.get_batch_by_sha256(archive_sha256)
            if dup is not None:
                return MirrorStageResult(
                    status="duplicate",
                    archive_sha256=archive_sha256,
                    filename=filename,
                    size_bytes=total_bytes,
                    staged_token=None,
                    expires_at=None,
                    already_imported=True,
                    duplicate_of_batch_id=str(dup["batch_id"]),
                    header={},
                    domains=tuple(dup.get("domains") or ()),
                    counts=dict(dup.get("summary") or {}),
                )

            header_obj, _manifest = self._scan_and_verify_archive(staged_path, total_bytes)
            self._enforce_staging_lru_quota(total_bytes)

            now = _utc_now()
            expires_at = _iso(now + timedelta(seconds=STAGE_TTL_SEC))
            self._mirror_repo.create_stage(
                staged_token=token,
                archive_sha256=archive_sha256,
                filename=filename,
                file_path=str(staged_path),
                size_bytes=total_bytes,
                expires_at=expires_at,
                now_iso=_iso(now),
            )
            keep_file = True
            return MirrorStageResult(
                status="staged",
                archive_sha256=archive_sha256,
                filename=filename,
                size_bytes=total_bytes,
                staged_token=token,
                expires_at=expires_at,
                already_imported=False,
                duplicate_of_batch_id=None,
                header=header_obj,
                domains=tuple(header_obj.get("domains") or ()),
                counts=dict(header_obj.get("counts") or {}),
            )
        finally:
            if not keep_file and staged_path.exists():
                try:
                    staged_path.unlink()
                except OSError:
                    pass

    def inspect_archive(self, archive_path: Path) -> MirrorStageResult:
        """Read-only single-pass validation & preview for CLI `inferbench mirror inspect`."""
        path = Path(archive_path)
        if not path.is_file():
            raise FileNotFoundError(f"Mirror archive not found: {path}")
        size = path.stat().st_size
        if size > self._max_compressed_bytes:
            raise MirrorArchiveTooLargeError(f"Archive exceeds {self._max_compressed_bytes} bytes")
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                buf = fh.read(_STREAM_CHUNK)
                if not buf:
                    break
                h.update(buf)
        sha = h.hexdigest()
        header_obj, _manifest = self._scan_and_verify_archive(path, size)
        dup = self._mirror_repo.get_batch_by_sha256(sha)
        return MirrorStageResult(
            status="duplicate" if dup else "valid",
            archive_sha256=sha,
            filename=path.name,
            size_bytes=size,
            staged_token=None,
            expires_at=None,
            already_imported=dup is not None,
            duplicate_of_batch_id=str(dup["batch_id"]) if dup else None,
            header=header_obj,
            domains=tuple(header_obj.get("domains") or ()),
            counts=dict(header_obj.get("counts") or {}),
        )

    def delete_stage(self, staged_token: str) -> None:
        """Cancel a staged upload; idempotent for missing & committed (preserves 24h result_json), 409 for committing."""
        with self._mirror_repo.write_lock:
            stage = self._mirror_repo.get_stage(staged_token)
            if stage is None:
                return
            if stage["status"] == "committed":
                return  # Preserve 24h idempotency cache
            if stage["status"] == "committing":
                raise MirrorStageBusyError(f"Stage {staged_token} is currently committing")
            fpath = stage.get("file_path") or ""
            self._mirror_repo.update_stage_status(staged_token, status="expired", file_path="")
            if fpath:
                try:
                    p = Path(fpath)
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

    def commit_staged(
        self,
        staged_token: str,
        *,
        conflict_policy: str = "skip",
        restore_cluster_state: bool = True,
        restore_metrics: bool = True,
        auto_analyze: bool = True,
        runtime_mode: str = "offline",
        _inject_db_error: Exception | None = None,
    ) -> MirrorImportResult:
        """Four-step crash-safe atomic commit of a staged mirror archive."""
        policy = str(conflict_policy or "skip").strip().lower()
        if policy not in _VALID_CONFLICT_POLICIES:
            raise MirrorValidationError(f"Invalid conflict_policy: {conflict_policy!r}")

        with self._mirror_repo.write_lock:
            now = _utc_now()
            stage = self._mirror_repo.get_stage(staged_token)
            if stage is None:
                raise MirrorStageGoneError(f"Staged token not found: {staged_token}")
            if stage["status"] == "committed":
                exp_dt = _parse_iso(stage["expires_at"])
                if exp_dt and exp_dt > now and isinstance(stage.get("result"), dict):
                    return _dict_to_import_result(stage["result"])
                raise MirrorStageGoneError(f"Committed stage idempotency window expired: {staged_token}")
            if stage["status"] == "committing":
                raise MirrorStageBusyError(f"Staged token is already committing: {staged_token}")
            exp_dt = _parse_iso(stage["expires_at"])
            if stage["status"] == "expired" or exp_dt is None or exp_dt <= now:
                fpath = stage.get("file_path") or ""
                self._mirror_repo.update_stage_status(staged_token, status="expired", file_path="")
                if fpath and Path(fpath).exists():
                    try:
                        Path(fpath).unlink()
                    except OSError:
                        pass
                raise MirrorStageGoneError(f"Staged token expired: {staged_token}")

            staged_file = Path(stage["file_path"])
            if not staged_file.is_file():
                self._mirror_repo.update_stage_status(staged_token, status="expired", file_path="")
                raise MirrorStageGoneError(f"Staged archive file missing on disk: {staged_token}")

            # Transition to committing
            self._mirror_repo.update_stage_status(staged_token, status="committing")

            batch_id = f"MB-{uuid.uuid4().hex[:10].upper()}"
            tmp_extract_dir = self._mirrors_dir / f".tmp-{batch_id}"
            final_batch_dir = self._mirrors_dir / batch_id
            committed = False

            try:
                # Step 1: Extract to .tmp-<batch_id>/ and atomic os.replace -> <batch_id>/ (keep staged_file intact!)
                tmp_extract_dir.mkdir(parents=True, exist_ok=True)
                self._extract_verified_archive(staged_file, tmp_extract_dir)
                os.replace(tmp_extract_dir, final_batch_dir)

                # Step 2: Single SQLite transaction writes mirror_batches + domain tables + stage committed
                result = self._commit_db_transaction(
                    batch_id=batch_id,
                    staged_token=staged_token,
                    archive_sha256=stage["archive_sha256"],
                    filename=stage["filename"],
                    final_batch_dir=final_batch_dir,
                    conflict_policy=policy,
                    restore_cluster_state=restore_cluster_state,
                    restore_metrics=restore_metrics,
                    runtime_mode=runtime_mode,
                    _inject_db_error=_inject_db_error,
                )
                committed = True
            except Exception:
                # Step 3: Cleanup extracted dirs, keep staged_file intact for retry (unless TTL passed)
                for d in (tmp_extract_dir, final_batch_dir):
                    if d.exists():
                        shutil.rmtree(d, ignore_errors=True)
                raise
            finally:
                if not committed:
                    now_after = _utc_now()
                    if exp_dt is None or exp_dt <= now_after:
                        self._mirror_repo.update_stage_status(staged_token, status="expired", file_path="")
                        if staged_file.exists():
                            try:
                                staged_file.unlink()
                            except OSError:
                                pass
                    else:
                        self._mirror_repo.update_stage_status(staged_token, status="staged")

            # Step 4: After DB commit succeeds, best-effort delete staged .tar.gz
            if staged_file.exists():
                try:
                    staged_file.unlink()
                except OSError:
                    pass

            return result

    def _extract_verified_archive(self, staged_file: Path, dest_dir: Path) -> None:
        base = dest_dir.resolve()
        with tarfile.open(staged_file, mode="r:*") as tar:
            for member in tar:
                if member.isdir():
                    continue
                if not member.isfile():
                    continue
                rel = _normalize_member_path(member.name)
                target = (base / rel).resolve()
                if not target.is_relative_to(base):
                    raise MirrorValidationError(f"Blocked path traversal during extract: {rel}")
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if src is None:
                    continue
                with target.open("wb") as out:
                    shutil.copyfileobj(src, out, length=_STREAM_CHUNK)

    def _commit_db_transaction(
        self,
        *,
        batch_id: str,
        staged_token: str,
        archive_sha256: str,
        filename: str,
        final_batch_dir: Path,
        conflict_policy: str,
        restore_cluster_state: bool,
        restore_metrics: bool,
        runtime_mode: str,
        _inject_db_error: Exception | None = None,
    ) -> MirrorImportResult:
        header = json.loads((final_batch_dir / "header.json").read_text(encoding="utf-8"))
        imported_at = _iso(_utc_now())
        idempotency_expires = _iso(_utc_now() + timedelta(seconds=COMMIT_IDEMPOTENCY_TTL_SEC))
        domains = tuple(header.get("domains") or ())

        # Read cluster_state JSONs if present
        cs_dir = final_batch_dir / "cluster_state"
        cluster_state_payload: dict[str, Any] = {}
        if cs_dir.is_dir():
            for fname, key in (
                ("nodes.json", "nodes"),
                ("node_runtime_snapshots.json", "node_runtime_snapshots"),
                ("services.json", "services"),
                ("node_topologies.json", "node_topologies"),
                ("global_topology.json", "global_topology"),
                ("topology_changes.json", "topology_changes"),
            ):
                fp = cs_dir / fname
                if fp.is_file():
                    cluster_state_payload[key] = json.loads(fp.read_text(encoding="utf-8"))

        # Read instance metrics summary CSV if present
        summary_csv_path = final_batch_dir / "metrics" / "instance_metrics_summary.csv"
        summary_rows = read_summary_csv(summary_csv_path.read_bytes()) if summary_csv_path.is_file() else []

        imported_exps: list[str] = []
        skipped_exps: list[str] = []
        imported_runs: list[str] = []
        skipped_runs: list[str] = []
        imported_studies: list[str] = []
        skipped_studies: list[str] = []
        warnings: list[str] = []

        # In online mode, default to NOT overwriting real cluster state unless explicitly requested
        eff_restore_cluster = bool(restore_cluster_state) and bool(cluster_state_payload)
        activate_batch = (runtime_mode == "offline") or (self._mirror_repo.get_active_batch() is None)

        conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            conn.execute("BEGIN IMMEDIATE")

            # 1. Experiments & Runs
            exp_root = final_batch_dir / "experiments"
            if exp_root.is_dir():
                for exp_json in sorted(exp_root.glob("*/experiment.json")):
                    payload = json.loads(exp_json.read_text(encoding="utf-8"))
                    exp = payload.get("experiment") or payload
                    plan = payload.get("plan")
                    eid = str(exp["experiment_id"])
                    exists = conn.execute("SELECT 1 FROM experiments WHERE experiment_id = ?", (eid,)).fetchone()
                    if exists:
                        if conflict_policy == "error":
                            raise MirrorConflictError(f"Experiment already exists: {eid}")
                        if conflict_policy == "skip":
                            skipped_exps.append(eid)
                        else:
                            conn.execute("DELETE FROM experiment_plans WHERE experiment_id = ?", (eid,))
                            conn.execute("DELETE FROM experiments WHERE experiment_id = ?", (eid,))
                            _insert_experiment_and_plan(conn, exp, plan, batch_id)
                            imported_exps.append(eid)
                    else:
                        _insert_experiment_and_plan(conn, exp, plan, batch_id)
                        imported_exps.append(eid)

                    # Runs under this experiment
                    runs_dir = exp_json.parent / "runs"
                    if runs_dir.is_dir():
                        for run_json in sorted(runs_dir.glob("*/run.json")):
                            rpayload = json.loads(run_json.read_text(encoding="utf-8"))
                            run_d = rpayload.get("run") or rpayload
                            stages = rpayload.get("stages") or []
                            rid = str(run_d["run_id"])
                            rexists = conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (rid,)).fetchone()
                            if rexists:
                                if conflict_policy == "error":
                                    raise MirrorConflictError(f"Run already exists: {rid}")
                                if conflict_policy == "skip":
                                    skipped_runs.append(rid)
                                    continue
                                conn.execute("DELETE FROM run_stages WHERE run_id = ?", (rid,))
                                conn.execute("DELETE FROM runs WHERE run_id = ?", (rid,))
                            _insert_run_and_stages(conn, run_d, stages, str(run_json.parent))
                            imported_runs.append(rid)

            # 2. Studies
            studies_root = final_batch_dir / "studies"
            if studies_root.is_dir():
                for sb_path in sorted(studies_root.glob("*/study_bundle.json")):
                    sb = json.loads(sb_path.read_text(encoding="utf-8"))
                    study = sb.get("study") or {}
                    sid = str(study.get("study_id") or "")
                    if not sid:
                        continue
                    sexists = conn.execute("SELECT 1 FROM studies WHERE study_id = ?", (sid,)).fetchone()
                    if sexists:
                        if conflict_policy == "error":
                            raise MirrorConflictError(f"Study already exists: {sid}")
                        if conflict_policy == "skip":
                            skipped_studies.append(sid)
                            continue
                        _delete_study_cascade(conn, sid)
                    _insert_study_bundle(conn, sb)
                    imported_studies.append(sid)

            # 3. Cluster state restoration (when enabled)
            if eff_restore_cluster:
                _restore_cluster_state(conn, cluster_state_payload)

            # 4. Insert mirror_batches & mirror_instance_metrics_summary
            counts = {
                **dict(header.get("counts") or {}),
                "imported_experiments": len(imported_exps),
                "skipped_experiments": len(skipped_exps),
                "imported_runs": len(imported_runs),
                "skipped_runs": len(skipped_runs),
                "imported_studies": len(imported_studies),
                "skipped_studies": len(skipped_studies),
                "instance_metrics_rows": len(summary_rows),
            }
            self._mirror_repo.insert_batch(
                conn,
                {
                    "batch_id": batch_id,
                    "source_export_id": str(header.get("export_id") or ""),
                    "archive_sha256": archive_sha256,
                    "filename": filename,
                    "bundle_label": str(header.get("bundle_label") or filename),
                    "schema_version": str(header.get("schema_version") or MIRROR_SCHEMA_VERSION),
                    "profile": str(header.get("profile") or "standard"),
                    "artifact_dir": str(final_batch_dir),
                    "source_generated_at": str(header.get("generated_at") or ""),
                    "imported_at": imported_at,
                    "domains": list(domains),
                    "summary": counts,
                    "cluster_state": cluster_state_payload,
                    "analysis_summary": {},
                    "warnings": warnings,
                },
                activate=activate_batch,
            )
            if summary_rows:
                self._mirror_repo.insert_instance_metrics(conn, batch_id, summary_rows)

            if _inject_db_error is not None:
                raise _inject_db_error

            result = MirrorImportResult(
                batch_id=batch_id,
                source_export_id=str(header.get("export_id") or ""),
                archive_sha256=archive_sha256,
                schema_version=str(header.get("schema_version") or MIRROR_SCHEMA_VERSION),
                profile=str(header.get("profile") or "standard"),
                bundle_label=str(header.get("bundle_label") or filename),
                source_generated_at=str(header.get("generated_at") or ""),
                imported_at=imported_at,
                conflict_policy=conflict_policy,
                is_active=activate_batch,
                artifact_dir=str(final_batch_dir),
                domains=domains,
                counts=counts,
                imported_experiments=tuple(imported_exps),
                skipped_experiments=tuple(skipped_exps),
                imported_runs=tuple(imported_runs),
                skipped_runs=tuple(skipped_runs),
                imported_studies=tuple(imported_studies),
                skipped_studies=tuple(skipped_studies),
                restored_cluster_state=eff_restore_cluster,
                restored_metrics=bool(restore_metrics),
                analysis_summary={},
                warnings=tuple(warnings),
            )

            # Update mirror_import_stages inside the same transaction: committed + 24h TTL + file_path=''
            self._mirror_repo.update_stage_status(
                staged_token,
                status="committed",
                expires_at=idempotency_expires,
                file_path="",
                result=result.to_dict(),
                conn=conn,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # Restore telemetry DB (best-effort separate WAL DB when restore_metrics=True)
        if restore_metrics and self._telemetry_db_path:
            self._restore_telemetry_db(final_batch_dir, cluster_state_payload)

        return result

    def _restore_telemetry_db(self, batch_dir: Path, cs: Mapping[str, Any]) -> None:
        if not self._telemetry_db_path or not self._telemetry_db_path.is_file():
            return
        tconn = sqlite3.connect(str(self._telemetry_db_path), timeout=30.0)
        tconn.row_factory = sqlite3.Row
        try:
            tables = {str(r["name"]) for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            with tconn:
                if "node_runtime_snapshot" in tables:
                    valid = {str(r["name"]) for r in tconn.execute("PRAGMA table_info(node_runtime_snapshot)").fetchall()}
                    for snap in cs.get("node_runtime_snapshots") or ():
                        cols = [k for k in snap.keys() if k in valid]
                        if cols:
                            ph = ",".join("?" for _ in cols)
                            tconn.execute(
                                f"INSERT OR REPLACE INTO node_runtime_snapshot ({', '.join(cols)}) VALUES ({ph})",
                                tuple(snap[c] for c in cols),
                            )
                for fname, table in (
                    ("node_telemetry_raw.jsonl.gz", "node_telemetry_raw"),
                    ("node_telemetry_rollup.jsonl.gz", "node_telemetry_rollup"),
                    ("run_progress_samples.jsonl.gz", "run_progress_samples"),
                    ("observability_events.jsonl.gz", "observability_events"),
                ):
                    fp = batch_dir / "metrics" / fname
                    if not fp.is_file() or table not in tables:
                        continue
                    valid = {str(r["name"]) for r in tconn.execute(f"PRAGMA table_info({table})").fetchall()}
                    with gzip.open(fp, "rt", encoding="utf-8") as fh:
                        for line in fh:
                            if not line.strip():
                                continue
                            row = json.loads(line)
                            cols = [k for k in row.keys() if k in valid]
                            if cols:
                                ph = ",".join("?" for _ in cols)
                                tconn.execute(
                                    f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({ph})",
                                    tuple(row[c] for c in cols),
                                )
        finally:
            tconn.close()
