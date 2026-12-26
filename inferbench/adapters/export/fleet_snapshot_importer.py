"""Safe streaming importer for inferbench.fleet_snapshot.v1 archives into isolated mirror.db."""

from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.domain.fleet_snapshot import (
    CONFLICT_POLICIES,
    FLEET_SNAPSHOT_SCHEMA_VERSION,
    sanitize_telemetry_row,
    strip_credentials_from_value,
)
from inferbench.domain.protocol import generate_id
from inferbench.ports.fleet_snapshot import (
    FleetSnapshotConflictError,
    FleetSnapshotValidationError,
)

MAX_ARCHIVE_MEMBERS = 2000
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_SINGLE_MEMBER_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_DECOMPRESSED_TELEMETRY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB streaming cap per .jsonl.gz
MAX_JSON_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB for in-memory JSON docs
_STREAM_CHUNK_BYTES = 1024 * 1024
_SHA256_RE_LEN = 64


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(_STREAM_CHUNK_BYTES), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_member_path(raw_name: str) -> str:
    if not raw_name or "\x00" in raw_name:
        raise FleetSnapshotValidationError("Archive contains empty or NUL-byte entry name")
    cleaned = raw_name.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        raise FleetSnapshotValidationError(f"Archive entry must be relative: {raw_name!r}")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise FleetSnapshotValidationError(f"Unsafe archive entry path: {raw_name!r}")
    return "/".join(parts)


def _stream_member_to_file(tf: tarfile.TarFile, member: tarfile.TarInfo, dest: Path) -> tuple[int, str]:
    """Stream a single tar member to disk while enforcing size limit and computing SHA-256."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fp = tf.extractfile(member)
    if fp is None:
        dest.write_bytes(b"")
        return 0, hashlib.sha256(b"").hexdigest()
    h = hashlib.sha256()
    written = 0
    with dest.open("wb") as out:
        while True:
            chunk = fp.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_SINGLE_MEMBER_BYTES:
                raise FleetSnapshotValidationError(f"Archive member exceeds limit: {member.name!r}")
            h.update(chunk)
            out.write(chunk)
    return written, h.hexdigest()


def _parse_json_file(path: Path | None, fallback: Any) -> Any:
    if path is None or not path.is_file():
        return fallback
    size = path.stat().st_size
    if size == 0:
        return fallback
    if size > MAX_JSON_FILE_BYTES:
        raise FleetSnapshotValidationError(f"JSON member exceeds {MAX_JSON_FILE_BYTES} bytes: {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FleetSnapshotValidationError(f"Invalid JSON payload in {path.name}: {exc}") from exc


def _iter_jsonl_file(path: Path | None) -> Iterator[dict[str, Any]]:
    if path is None or not path.is_file():
        return
    try:
        with path.open("rb") as fp:
            total = 0
            for raw_line in fp:
                total += len(raw_line)
                if total > MAX_SINGLE_MEMBER_BYTES:
                    raise FleetSnapshotValidationError(f"JSONL member exceeds size limit: {path.name}")
                text = raw_line.decode("utf-8").strip()
                if not text:
                    continue
                item = json.loads(text)
                if isinstance(item, dict):
                    yield strip_credentials_from_value(item)
    except FleetSnapshotValidationError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FleetSnapshotValidationError(f"Invalid JSONL payload in {path.name}: {exc}") from exc


def _iter_jsonl_gz_file(
    path: Path | None,
    *,
    max_decompressed_bytes: int | None = None,
    telemetry_fast_path: bool = False,
) -> Iterator[dict[str, Any]]:
    """Bounded streaming gzip reader that enforces decompressed byte limit on the fly (anti-gzip-bomb)."""
    if path is None or not path.is_file() or path.stat().st_size == 0:
        return
    cap = int(max_decompressed_bytes if max_decompressed_bytes is not None else MAX_DECOMPRESSED_TELEMETRY_BYTES)
    line_limit = min(cap, MAX_JSON_FILE_BYTES)
    sanitize_fn = sanitize_telemetry_row if telemetry_fast_path else strip_credentials_from_value
    try:
        with gzip.GzipFile(filename=path, mode="rb") as gz:
            decompressed_bytes = 0
            while True:
                raw_line = gz.readline(line_limit + 1)
                if not raw_line:
                    break
                if len(raw_line) > line_limit:
                    raise FleetSnapshotValidationError("Decompressed jsonl.gz member exceeds size limit")
                decompressed_bytes += len(raw_line)
                if decompressed_bytes > cap:
                    raise FleetSnapshotValidationError("Decompressed jsonl.gz member exceeds size limit")
                text = raw_line.decode("utf-8").strip()
                if not text:
                    continue
                item = json.loads(text)
                if isinstance(item, dict):
                    yield sanitize_fn(item)
    except FleetSnapshotValidationError:
        raise
    except (OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FleetSnapshotValidationError(f"Invalid gzip/JSONL stream in {path.name}: {exc}") from exc


class FleetSnapshotImporter:
    """Validates and imports inferbench.fleet_snapshot.v1 archives into isolated read-only mirrors."""

    def __init__(self, store: SqliteOfflineSnapshotStore) -> None:
        self._store = store

    def import_from_tar(
        self,
        archive_path: Path,
        *,
        imported_by: str = "human",
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        source_filename: str = "",
        extract_embedded_to: Path | None = None,
        precomputed_archive_sha256: str | None = None,
    ) -> dict[str, Any]:
        policy = str(conflict_policy or "skip").strip().lower()
        if policy not in CONFLICT_POLICIES:
            raise FleetSnapshotValidationError(
                f"Invalid conflict_policy {conflict_policy!r}; expected one of: {sorted(CONFLICT_POLICIES)}"
            )
        src = Path(archive_path)
        if not src.is_file():
            raise FleetSnapshotValidationError(f"Fleet snapshot archive not found: {src}")

        cleaned_sha = str(precomputed_archive_sha256 or "").strip().lower()
        archive_sha256 = cleaned_sha if len(cleaned_sha) == _SHA256_RE_LEN else _sha256_file(src)
        existing = self._store.find_by_archive_sha256(archive_sha256)
        if existing is not None:
            if policy == "skip":
                return {"status": "skipped", "reason": "duplicate_archive", "snapshot": existing}
            if policy == "error":
                raise FleetSnapshotConflictError(
                    f"Duplicate offline snapshot archive already imported as {existing['snapshot_id']}"
                )

        try:
            tf = tarfile.open(src, mode="r:gz")
        except (tarfile.TarError, OSError) as exc:
            raise FleetSnapshotValidationError(f"Invalid .tar.gz fleet snapshot archive: {exc}") from exc

        staging_dir = Path(tempfile.mkdtemp(prefix="ib_offstage_"))
        try:
            staged_files: dict[str, Path] = {}
            staged_hashes: dict[str, str] = {}
            total_bytes = 0
            with tf:
                for member in tf:
                    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                        raise FleetSnapshotValidationError(f"Unsafe archive entry type rejected: {member.name!r}")
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise FleetSnapshotValidationError(f"Unsupported archive entry type: {member.name!r}")
                    norm = _normalize_member_path(member.name)
                    if len(staged_files) >= MAX_ARCHIVE_MEMBERS:
                        raise FleetSnapshotValidationError(f"Archive exceeds {MAX_ARCHIVE_MEMBERS} entries")
                    if member.size > MAX_SINGLE_MEMBER_BYTES:
                        raise FleetSnapshotValidationError(f"Archive entry exceeds size limit: {norm}")
                    dest = (staging_dir / norm).resolve()
                    if not dest.is_relative_to(staging_dir.resolve()):
                        raise FleetSnapshotValidationError(f"Unsafe archive entry path: {member.name!r}")
                    written, digest = _stream_member_to_file(tf, member, dest)
                    total_bytes += written
                    if total_bytes > MAX_UNCOMPRESSED_BYTES:
                        raise FleetSnapshotValidationError("Archive uncompressed size exceeds 2 GiB limit")
                    staged_files[norm] = dest
                    staged_hashes[norm] = digest

            if "manifest.json" not in staged_files:
                raise FleetSnapshotValidationError("Missing manifest.json in fleet snapshot archive")
            manifest = _parse_json_file(staged_files["manifest.json"], {})
            if not isinstance(manifest, dict) or manifest.get("schema_version") != FLEET_SNAPSHOT_SCHEMA_VERSION:
                raise FleetSnapshotValidationError(
                    f"Unsupported fleet snapshot schema_version: {manifest.get('schema_version')!r}"
                )

            # Verify SHA-256 of every file listed in manifest.json using hashes computed during streaming extraction.
            declared_files = manifest.get("files") or []
            if not isinstance(declared_files, list):
                raise FleetSnapshotValidationError("manifest.json 'files' must be a list")
            verified_files: dict[str, Path] = {}
            for entry in declared_files:
                if not isinstance(entry, dict):
                    raise FleetSnapshotValidationError("Invalid entry in manifest.json 'files'")
                epath = _normalize_member_path(str(entry.get("path") or ""))
                expected_sha = str(entry.get("sha256") or "").lower()
                if len(expected_sha) != _SHA256_RE_LEN:
                    raise FleetSnapshotValidationError(f"Invalid sha256 in manifest for {epath}")
                if epath not in staged_files:
                    raise FleetSnapshotValidationError(f"Manifest entry missing from archive: {epath}")
                actual_sha = staged_hashes[epath]
                if actual_sha != expected_sha:
                    raise FleetSnapshotValidationError(
                        f"SHA-256 mismatch for {epath}: expected {expected_sha}, got {actual_sha}"
                    )
                verified_files[epath] = staged_files[epath]

            embedded_extracted = False
            if extract_embedded_to is not None and "embedded_experiments.tar.gz" in verified_files:
                shutil.move(str(verified_files["embedded_experiments.tar.gz"]), str(extract_embedded_to))
                embedded_extracted = True

            def _get_json(rel: str, fallback: Any) -> Any:
                return strip_credentials_from_value(_parse_json_file(verified_files.get(rel), fallback))

            rollup_rows = itertools.chain(
                _iter_jsonl_gz_file(verified_files.get("telemetry/rollup_15m.jsonl.gz"), telemetry_fast_path=True),
                _iter_jsonl_gz_file(verified_files.get("telemetry/rollup_1m.jsonl.gz"), telemetry_fast_path=True),
            )
            service_rollup_rows = itertools.chain(
                _iter_jsonl_gz_file(
                    verified_files.get("telemetry/service_rollup_15m.jsonl.gz"), telemetry_fast_path=True
                ),
                _iter_jsonl_gz_file(
                    verified_files.get("telemetry/service_rollup_1m.jsonl.gz"), telemetry_fast_path=True
                ),
            )
            snapshot_id = generate_id("offsnap")
            record = self._store.create_snapshot_from_parsed(
                snapshot_id=snapshot_id,
                manifest=strip_credentials_from_value(manifest),
                archive_sha256=archive_sha256,
                source_filename=source_filename or src.name,
                imported_by=imported_by,
                nodes=_get_json("nodes/nodes.json", []),
                runtime_snapshots=_get_json("nodes/runtime_snapshots.json", []),
                services=_get_json("services/services.json", []),
                service_snapshots=_get_json("services/service_telemetry_snapshots.json", []),
                node_topologies=_get_json("topology/node_topologies.json", []),
                topology_revisions=list(_iter_jsonl_file(verified_files.get("topology/topology_revisions.jsonl"))),
                topology_changes=list(_iter_jsonl_file(verified_files.get("topology/topology_changes.jsonl"))),
                global_topology=_get_json("topology/global_topology.json", {}),
                rollup_rows=rollup_rows,
                raw_rows=_iter_jsonl_gz_file(
                    verified_files.get("telemetry/raw_highlights.jsonl.gz"), telemetry_fast_path=True
                ),
                service_rollup_rows=service_rollup_rows,
                highlight_windows=_get_json("telemetry/highlight_windows.json", []),
                events=list(_iter_jsonl_gz_file(verified_files.get("telemetry/events.jsonl.gz"))),
                linked_experiments=_get_json("linked_experiments.json", []),
                analysis_summary=_get_json("analysis_summary.json", {}),
                display_name_override=display_name,
                source_cluster_override=source_cluster,
                notes=notes,
            )
            res: dict[str, Any] = {"status": "imported", "reason": "", "snapshot": record}
            if embedded_extracted:
                res["embedded_experiments_extracted"] = True
            return res
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
