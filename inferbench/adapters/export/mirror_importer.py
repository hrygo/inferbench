"""Upload-Once staged verifier & four-step crash-safe atomic importer for inferbench.mirror.v2."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import uuid
from collections.abc import Iterable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

from inferbench import MIRROR_SCHEMA_VERSION
from inferbench.adapters.export.cluster_metrics_io import compute_metrics_coverage
from inferbench.adapters.export.cluster_metrics_mirror import read_summary_csv
from inferbench.adapters.export.mirror_import_db import (
    _collect_linked_experiments,
    _dict_to_import_result,
    _insert_experiment_and_plan,
    _insert_run_and_stages,
    _iso,
    _iter_jsonl_gz,
    _normalize_member_path,
    _parse_iso,
    _utc_now,
)
from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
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
        mirror_repo: Any,
        mirror_store: SqliteOfflineSnapshotStore,
        *,
        artifact_root: Path,
        max_compressed_bytes: int = MAX_ARCHIVE_COMPRESSED_BYTES,
        max_entries: int = MAX_ARCHIVE_ENTRIES,
        max_uncompressed_bytes: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
        max_decompression_ratio: float = MAX_DECOMPRESSION_RATIO,
        decompression_ratio_threshold: int = DECOMPRESSION_RATIO_THRESHOLD_BYTES,
    ) -> None:
        self._repo = repo
        self._control_db_path = Path(getattr(repo, "db_path", getattr(repo, "_db_path", "")))
        self._mirror_repo = mirror_repo
        self._mirror_store = mirror_store
        self._artifact_root = Path(artifact_root)
        self._staging_dir = self._artifact_root / ".staging"
        self._mirrors_dir = self._artifact_root / "_mirrors"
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

    @staticmethod
    def _sha256_file(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                buf = fh.read(_STREAM_CHUNK)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest()

    def stage_file(
        self,
        source_path: Path,
        *,
        filename: str = "",
        precomputed_sha256: str = "",
        consume_source: bool = False,
    ) -> MirrorStageResult:
        """Upload-Once Step A from an existing disk file (zero double-spooling via atomic rename/hardlink)."""
        self._check_same_device()
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"Mirror archive not found: {src}")
        clean_name = filename or src.name
        token = f"stg-{uuid.uuid4().hex[:16]}"
        staged_path = self._staging_dir / f"{token}.tar.gz"
        keep_file = False
        try:
            total_bytes = src.stat().st_size
            if total_bytes <= 0:
                raise MirrorValidationError("Uploaded mirror archive is empty")
            if total_bytes > self._max_compressed_bytes:
                raise MirrorArchiveTooLargeError(
                    f"Uploaded archive exceeds MAX_ARCHIVE_COMPRESSED_BYTES ({self._max_compressed_bytes})"
                )
            archive_sha256 = str(precomputed_sha256 or "").strip().lower() or self._sha256_file(src)
            dup = self._mirror_store.find_by_archive_sha256(archive_sha256)
            if dup is not None:
                return MirrorStageResult(
                    status="duplicate",
                    archive_sha256=archive_sha256,
                    filename=clean_name,
                    size_bytes=total_bytes,
                    staged_token=None,
                    expires_at=None,
                    already_imported=True,
                    duplicate_of_batch_id=str(dup["batch_id"]),
                    header={},
                    domains=tuple(dup.get("domains") or ()),
                    counts=dict(dup.get("summary") or {}),
                )

            header_obj, _manifest = self._scan_and_verify_archive(src, total_bytes)
            self._enforce_staging_lru_quota(total_bytes)
            if consume_source:
                os.replace(src, staged_path)
            else:
                try:
                    os.link(src, staged_path)
                except OSError:
                    shutil.copy2(src, staged_path)

            now = _utc_now()
            expires_at = _iso(now + timedelta(seconds=STAGE_TTL_SEC))
            self._mirror_repo.create_stage(
                staged_token=token,
                archive_sha256=archive_sha256,
                filename=clean_name,
                file_path=str(staged_path),
                size_bytes=total_bytes,
                expires_at=expires_at,
                now_iso=_iso(now),
            )
            keep_file = True
            return MirrorStageResult(
                status="staged",
                archive_sha256=archive_sha256,
                filename=clean_name,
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
            if not keep_file:
                staged_path.unlink(missing_ok=True)
                if consume_source:
                    src.unlink(missing_ok=True)

    def stage_stream(self, chunks: Iterable[bytes], *, filename: str) -> MirrorStageResult:
        """Upload-Once Step A: stream to .part file with inline SHA-256, then delegate to stage_file."""
        self._check_same_device()
        part_path = self._staging_dir / f".stream_{uuid.uuid4().hex[:16]}.part"
        hasher = hashlib.sha256()
        total_bytes = 0
        try:
            with part_path.open("wb") as fh:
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
            return self.stage_file(
                part_path,
                filename=filename,
                precomputed_sha256=hasher.hexdigest(),
                consume_source=True,
            )
        finally:
            part_path.unlink(missing_ok=True)

    def inspect_archive(self, archive_path: Path) -> MirrorStageResult:
        """Read-only single-pass validation & preview for CLI `inferbench mirror inspect`."""
        path = Path(archive_path)
        if not path.is_file():
            raise FileNotFoundError(f"Mirror archive not found: {path}")
        size = path.stat().st_size
        if size > self._max_compressed_bytes:
            raise MirrorArchiveTooLargeError(f"Archive exceeds {self._max_compressed_bytes} bytes")
        sha = self._sha256_file(path)
        header_obj, _manifest = self._scan_and_verify_archive(path, size)
        dup = self._mirror_store.find_by_archive_sha256(sha)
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
        runtime_mode: str = "offline",
        imported_by: str = "human",
        _inject_db_error: Exception | None = None,
    ) -> MirrorImportResult:
        """Two-phase commit: isolated mirror.db + read-only ledger import + stage state."""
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

            self._mirror_repo.update_stage_status(staged_token, status="committing")
            batch_id = f"MB-{uuid.uuid4().hex[:10].upper()}"
            tmp_extract_dir = self._mirrors_dir / f".tmp-{batch_id}"
            committed = False
            try:
                tmp_extract_dir.mkdir(parents=True, exist_ok=True)
                self._extract_verified_archive(staged_file, tmp_extract_dir)
                result = self._commit_mirror(
                    batch_id=batch_id,
                    staged_token=staged_token,
                    archive_sha256=stage["archive_sha256"],
                    filename=stage["filename"],
                    extract_dir=tmp_extract_dir,
                    conflict_policy=policy,
                    runtime_mode=runtime_mode,
                    imported_by=imported_by,
                    _inject_db_error=_inject_db_error,
                )
                committed = True
            except Exception:
                if tmp_extract_dir.exists():
                    shutil.rmtree(tmp_extract_dir, ignore_errors=True)
                raise
            finally:
                if tmp_extract_dir.exists():
                    shutil.rmtree(tmp_extract_dir, ignore_errors=True)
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
                if member.isdir() or not member.isfile():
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

    def _commit_mirror(
        self,
        *,
        batch_id: str,
        staged_token: str,
        archive_sha256: str,
        filename: str,
        extract_dir: Path,
        conflict_policy: str,
        runtime_mode: str,
        imported_by: str,
        _inject_db_error: Exception | None = None,
    ) -> MirrorImportResult:
        header = json.loads((extract_dir / "header.json").read_text(encoding="utf-8"))
        domains = tuple(header.get("domains") or ())
        scope_doc = header.get("scope") if isinstance(header.get("scope"), Mapping) else {}
        source_meta = header.get("source_meta") if isinstance(header.get("source_meta"), Mapping) else {}
        sensitivity_mode = str(scope_doc.get("sensitivity_mode") or "internal_raw")
        since_ns = int(source_meta.get("metrics_since_ns") or 0)
        until_ns = int(source_meta.get("metrics_until_ns") or 0)

        cs_dir = extract_dir / "cluster_state"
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

        summary_csv_path = extract_dir / "metrics" / "instance_metrics_summary.csv"
        summary_rows = read_summary_csv(summary_csv_path.read_bytes()) if summary_csv_path.is_file() else []
        wide_gz_candidate = extract_dir / "metrics" / "instance_metrics_wide.jsonl.gz"
        wide_gz_path = wide_gz_candidate if wide_gz_candidate.is_file() else None
        profile_str = str(header.get("profile") or "standard")
        metrics_coverage = compute_metrics_coverage(
            summary_rows, has_wide_series=wide_gz_path is not None, profile=profile_str
        )
        raw_iter = _iter_jsonl_gz(extract_dir / "metrics" / "node_telemetry_raw.jsonl.gz")
        rollup_iter = _iter_jsonl_gz(extract_dir / "metrics" / "node_telemetry_rollup.jsonl.gz")
        event_iter = _iter_jsonl_gz(extract_dir / "metrics" / "observability_events.jsonl.gz")
        linked_experiments = _collect_linked_experiments(extract_dir)

        activate_batch = (str(runtime_mode or "").strip().lower() == "offline") or (self._mirror_store.get_active_snapshot() is None)
        manifest = {
            "schema_version": str(header.get("schema_version") or MIRROR_SCHEMA_VERSION),
            "profile": profile_str,
            "generated_at": str(header.get("generated_at") or ""),
            "source_cluster": str(scope_doc.get("source_cluster") or header.get("source_cluster") or "production"),
            "display_name": str(header.get("bundle_label") or filename),
            "export_id": str(header.get("export_id") or ""),
            "source_export_id": str(header.get("export_id") or ""),
            "domains": list(domains),
            "counts": dict(header.get("counts") or {}),
            "warnings": [],
            "sensitivity_mode": sensitivity_mode,
            "contains_real_ips": sensitivity_mode != "redacted",
            "window_start_ns": since_ns,
            "window_end_ns": until_ns,
            "data_min_ts_ns": since_ns,
            "data_max_ts_ns": until_ns,
            "filter_stats": {},
            "scope": dict(scope_doc),
            "metrics_coverage": metrics_coverage,
        }

        # Pre-read study bundles + optional scorecard snapshots so they live isolated in mirror.db.
        mirror_study_records: list[dict[str, Any]] = []
        ext_studies_root = extract_dir / "studies"
        if ext_studies_root.is_dir():
            for sb_path in sorted(ext_studies_root.glob("*/study_bundle.json")):
                try:
                    sb = json.loads(sb_path.read_text(encoding="utf-8"))
                    st = sb.get("study") or {}
                    sid = str(st.get("study_id") or "")
                    if not sid:
                        continue
                    sc_path = sb_path.parent / "scorecard_snapshot.json"
                    sc_obj = json.loads(sc_path.read_text(encoding="utf-8")) if sc_path.is_file() else None
                    mirror_study_records.append({"study_id": sid, "study": st, "bundle": sb, "scorecard": sc_obj})
                except Exception:
                    continue

        # 1) Build catalog + isolated read-only mirror.db (never touches production tables).
        try:
            self._mirror_store.create_snapshot_from_parsed(
                snapshot_id=batch_id,
                manifest=manifest,
                archive_sha256=archive_sha256,
                source_filename=filename,
                imported_by=imported_by,
                nodes=cluster_state_payload.get("nodes") or [],
                runtime_snapshots=cluster_state_payload.get("node_runtime_snapshots") or [],
                services=cluster_state_payload.get("services") or [],
                service_snapshots=[],
                node_topologies=cluster_state_payload.get("node_topologies") or [],
                topology_revisions=[],
                topology_changes=cluster_state_payload.get("topology_changes") or [],
                global_topology=cluster_state_payload.get("global_topology") or {},
                rollup_rows=rollup_iter,
                raw_rows=raw_iter,
                service_rollup_rows=[],
                highlight_windows=[],
                events=list(event_iter),
                linked_experiments=linked_experiments,
                analysis_summary={"counts": dict(header.get("counts") or {}), "metrics_coverage": metrics_coverage},
                instance_metrics_rows=summary_rows,
                wide_gz_path=wide_gz_path,
                studies=mirror_study_records,
                make_active=activate_batch,
            )
        except Exception:
            raise
        snapshot_dir = self._mirror_store.snapshot_dir(batch_id)

        def _rollback_snapshot() -> None:
            try:
                self._mirror_store.delete_snapshot(batch_id)
            except Exception:
                pass

        result: MirrorImportResult | None = None
        imported_exps: list[str] = []
        skipped_exps: list[str] = []
        imported_runs: list[str] = []
        skipped_runs: list[str] = []
        imported_studies: list[str] = []
        skipped_studies: list[str] = []
        try:
            # 2) Move extracted artifacts into the snapshot dir (kept alongside read-only mirror.db).
            for child in list(extract_dir.iterdir()):
                dest = snapshot_dir / child.name
                if dest.exists():
                    if dest.is_dir():
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        dest.unlink(missing_ok=True)
                shutil.move(str(child), str(dest))
            extract_dir.mkdir(parents=True, exist_ok=True)

            imported_at = _iso(_utc_now())
            idempotency_expires = _iso(_utc_now() + timedelta(seconds=COMMIT_IDEMPOTENCY_TTL_SEC))
            conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                conn.execute("BEGIN IMMEDIATE")
                exp_root = snapshot_dir / "experiments"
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
                # Imported studies are physically isolated inside mirror.db (mirror_studies), never online studies.
                imported_studies.extend(rec["study_id"] for rec in mirror_study_records)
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
                    artifact_dir=str(snapshot_dir),
                    domains=domains,
                    counts=counts,
                    imported_experiments=tuple(imported_exps),
                    skipped_experiments=tuple(skipped_exps),
                    imported_runs=tuple(imported_runs),
                    skipped_runs=tuple(skipped_runs),
                    imported_studies=tuple(imported_studies),
                    skipped_studies=tuple(skipped_studies),
                    restored_cluster_state=bool(cluster_state_payload),
                    restored_metrics=bool(summary_rows),
                    analysis_summary={"metrics_coverage": metrics_coverage},
                    warnings=tuple(),
                )
                self._mirror_repo.update_stage_status(
                    staged_token,
                    status="committed",
                    expires_at=idempotency_expires,
                    file_path="",
                    result=result.to_dict(),
                    conn=conn,
                )
                if _inject_db_error is not None:
                    raise _inject_db_error
                conn.commit()
            except Exception:
                conn.rollback()
                _rollback_snapshot()
                raise
            finally:
                conn.close()
            return result
        except Exception:
            _rollback_snapshot()
            raise
