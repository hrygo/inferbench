"""Safe streaming importer for inferbench.fleet_snapshot.v1 archives into isolated mirror.db."""

from __future__ import annotations

import gzip
import hashlib
import json
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any

from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.domain.fleet_snapshot import (
    CONFLICT_POLICIES,
    FLEET_SNAPSHOT_SCHEMA_VERSION,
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
_SHA256_RE_LEN = 64


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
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


def _read_member_bytes(tf: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    fp = tf.extractfile(member)
    if fp is None:
        return b""
    data = fp.read(MAX_SINGLE_MEMBER_BYTES + 1)
    if len(data) > MAX_SINGLE_MEMBER_BYTES:
        raise FleetSnapshotValidationError(f"Archive member exceeds limit: {member.name!r}")
    return data


def _parse_json(raw: bytes, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FleetSnapshotValidationError(f"Invalid JSON payload: {exc}") from exc


def _parse_jsonl(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        item = json.loads(text)
        if isinstance(item, dict):
            out.append(item)
    return out


def _parse_jsonl_gz(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        decompressed = gzip.decompress(raw)
    except OSError as exc:
        raise FleetSnapshotValidationError(f"Invalid gzip stream: {exc}") from exc
    if len(decompressed) > MAX_SINGLE_MEMBER_BYTES:
        raise FleetSnapshotValidationError("Decompressed jsonl.gz member exceeds size limit")
    return _parse_jsonl(decompressed)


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
    ) -> dict[str, Any]:
        policy = str(conflict_policy or "skip").strip().lower()
        if policy not in CONFLICT_POLICIES:
            raise FleetSnapshotValidationError(
                f"Invalid conflict_policy {conflict_policy!r}; expected one of: {sorted(CONFLICT_POLICIES)}"
            )
        src = Path(archive_path)
        if not src.is_file():
            raise FleetSnapshotValidationError(f"Fleet snapshot archive not found: {src}")

        archive_sha256 = _sha256_file(src)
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

        with tf:
            members: dict[str, tarfile.TarInfo] = {}
            total_bytes = 0
            for member in tf:
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise FleetSnapshotValidationError(f"Unsafe archive entry type rejected: {member.name!r}")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise FleetSnapshotValidationError(f"Unsupported archive entry type: {member.name!r}")
                norm = _normalize_member_path(member.name)
                if len(members) >= MAX_ARCHIVE_MEMBERS:
                    raise FleetSnapshotValidationError(f"Archive exceeds {MAX_ARCHIVE_MEMBERS} entries")
                if member.size > MAX_SINGLE_MEMBER_BYTES:
                    raise FleetSnapshotValidationError(f"Archive entry exceeds size limit: {norm}")
                total_bytes += int(member.size)
                if total_bytes > MAX_UNCOMPRESSED_BYTES:
                    raise FleetSnapshotValidationError("Archive uncompressed size exceeds 2 GiB limit")
                members[norm] = member

            if "manifest.json" not in members:
                raise FleetSnapshotValidationError("Missing manifest.json in fleet snapshot archive")
            manifest = _parse_json(_read_member_bytes(tf, members["manifest.json"]), {})
            if not isinstance(manifest, dict) or manifest.get("schema_version") != FLEET_SNAPSHOT_SCHEMA_VERSION:
                raise FleetSnapshotValidationError(
                    f"Unsupported fleet snapshot schema_version: {manifest.get('schema_version')!r}"
                )

            # Verify SHA-256 of every file listed in manifest.json.
            file_blobs: dict[str, bytes] = {}
            declared_files = manifest.get("files") or []
            if not isinstance(declared_files, list):
                raise FleetSnapshotValidationError("manifest.json 'files' must be a list")
            for entry in declared_files:
                if not isinstance(entry, dict):
                    raise FleetSnapshotValidationError("Invalid entry in manifest.json 'files'")
                epath = _normalize_member_path(str(entry.get("path") or ""))
                expected_sha = str(entry.get("sha256") or "").lower()
                if len(expected_sha) != _SHA256_RE_LEN:
                    raise FleetSnapshotValidationError(f"Invalid sha256 in manifest for {epath}")
                if epath not in members:
                    raise FleetSnapshotValidationError(f"Manifest entry missing from archive: {epath}")
                raw = _read_member_bytes(tf, members[epath])
                actual_sha = hashlib.sha256(raw).hexdigest()
                if actual_sha != expected_sha:
                    raise FleetSnapshotValidationError(
                        f"SHA-256 mismatch for {epath}: expected {expected_sha}, got {actual_sha}"
                    )
                file_blobs[epath] = raw

        def _get_json(rel: str, fallback: Any) -> Any:
            return strip_credentials_from_value(_parse_json(file_blobs.get(rel, b""), fallback))

        def _get_jsonl(rel: str) -> list[dict[str, Any]]:
            return [strip_credentials_from_value(x) for x in _parse_jsonl(file_blobs.get(rel, b""))]

        def _get_jsonl_gz(rel: str) -> list[dict[str, Any]]:
            return [strip_credentials_from_value(x) for x in _parse_jsonl_gz(file_blobs.get(rel, b""))]

        rollup_rows = _get_jsonl_gz("telemetry/rollup_15m.jsonl.gz") + _get_jsonl_gz("telemetry/rollup_1m.jsonl.gz")
        service_rollup_rows = _get_jsonl_gz("telemetry/service_rollup_15m.jsonl.gz") + _get_jsonl_gz(
            "telemetry/service_rollup_1m.jsonl.gz"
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
            topology_revisions=_get_jsonl("topology/topology_revisions.jsonl"),
            topology_changes=_get_jsonl("topology/topology_changes.jsonl"),
            global_topology=_get_json("topology/global_topology.json", {}),
            rollup_rows=rollup_rows,
            raw_rows=_get_jsonl_gz("telemetry/raw_highlights.jsonl.gz"),
            service_rollup_rows=service_rollup_rows,
            highlight_windows=_get_json("telemetry/highlight_windows.json", []),
            events=_get_jsonl_gz("telemetry/events.jsonl.gz"),
            linked_experiments=_get_json("linked_experiments.json", []),
            analysis_summary=_get_json("analysis_summary.json", {}),
            display_name_override=display_name,
            source_cluster_override=source_cluster,
            notes=notes,
        )
        return {"status": "imported", "reason": "", "snapshot": record}
