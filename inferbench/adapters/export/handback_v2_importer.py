"""Symmetric importer for inferbench.export.v1 (handback_v2) tar.gz snapshot bundles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from inferbench.domain.models import (
    ActorKind,
    ErrorEnvelope,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
)
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import (
    SnapshotImportConflictError,
    SnapshotImportResult,
    SnapshotImportValidationError,
)
from inferbench.ports.storage import ArtifactStorePort

EXPORT_SCHEMA_VERSION = "inferbench.export.v1"
MAX_ARCHIVE_ENTRIES = 5000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_JSON_ENTRY_BYTES = 32 * 1024 * 1024  # 32 MiB
VALID_CONFLICT_POLICIES = frozenset({"skip", "error"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_READ_CHUNK_BYTES = 1024 * 1024


class ImportWriteRepoPort(Protocol):
    """Narrow repository subset required to restore exported experiment snapshots."""

    def get_experiment(self, experiment_id: str) -> Experiment | None: ...
    def create_experiment(self, exp: Experiment, plan: ExperimentPlan) -> Experiment: ...
    def get_latest_plan(self, experiment_id: str) -> ExperimentPlan | None: ...
    def append_plan(self, plan: ExperimentPlan, *, expected_experiment_version: int) -> ExperimentPlan: ...
    def get_run(self, run_id: str) -> Run | None: ...
    def get_run_by_idempotency_key(self, idempotency_key: str) -> Run | None: ...
    def create_run(self, run: Run) -> Run: ...
    def upsert_run_stage(self, stage: RunStage) -> RunStage: ...


def _normalize_member_path(raw_name: str) -> str:
    if not raw_name or "\x00" in raw_name:
        raise SnapshotImportValidationError("Archive contains an empty or NUL-byte entry name")
    cleaned = raw_name.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        raise SnapshotImportValidationError(f"Archive entry must be a relative path: {raw_name!r}")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise SnapshotImportValidationError(f"Unsafe archive entry path: {raw_name!r}")
    return "/".join(parts)


def _safe_enum(enum_cls: type[Any], raw: Any, default: Any) -> Any:
    try:
        return enum_cls(str(raw))
    except (ValueError, TypeError):
        return default


def _parse_int(raw: Any, field_name: str, *, default: int | None = None, minimum: int | None = None) -> int:
    if raw is None or raw == "":
        if default is not None:
            return default
        raise SnapshotImportValidationError(f"Missing required integer field {field_name!r}")
    if isinstance(raw, bool):
        raise SnapshotImportValidationError(f"Invalid integer field {field_name!r}: {raw!r}")
    try:
        val = int(raw)
    except (ValueError, TypeError) as exc:
        raise SnapshotImportValidationError(f"Invalid integer field {field_name!r}: {raw!r}") from exc
    if minimum is not None:
        return max(minimum, val)
    return val


def _parse_experiment(raw: dict[str, Any], expected_exp_id: str) -> Experiment:
    exp_id = str(raw.get("experiment_id") or "").strip()
    if not exp_id or exp_id != expected_exp_id:
        raise SnapshotImportValidationError(
            f"experiment.json experiment_id mismatch: expected {expected_exp_id!r}, got {exp_id!r}"
        )
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return Experiment(
        experiment_id=exp_id,
        name=str(raw.get("name") or exp_id),
        description=str(raw.get("description") or ""),
        created_by=_safe_enum(ActorKind, raw.get("created_by"), ActorKind.HUMAN),
        status=_safe_enum(ExperimentStatus, raw.get("status"), ExperimentStatus.COMPLETED),
        resource_version=_parse_int(raw.get("resource_version"), "experiment.resource_version", default=1, minimum=1),
        created_at=str(raw.get("created_at") or now_iso),
        confirmed_at=str(raw["confirmed_at"]) if raw.get("confirmed_at") else None,
        finished_at=str(raw["finished_at"]) if raw.get("finished_at") else None,
        owner_name=str(raw.get("owner_name") or ""),
    )


def _parse_plan(
    raw: dict[str, Any] | None,
    *,
    experiment_id: str,
    fallback_plan_id: str,
    created_at: str,
) -> ExperimentPlan:
    if not isinstance(raw, dict) or not raw.get("plan_id"):
        payload = {"plan_id": fallback_plan_id, "experiment_id": experiment_id, "stages": []}
        checksum = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        return ExperimentPlan(
            plan_id=fallback_plan_id,
            experiment_id=experiment_id,
            plan_version=1,
            stages=(),
            estimated_duration_sec=0,
            checksum_sha256=checksum,
            created_at=created_at,
            notes="synthesized placeholder plan for imported snapshot",
        )
    stages_raw = raw.get("stages") or []
    stages = tuple(StageSpec.from_dict(s) for s in stages_raw if isinstance(s, dict))
    return ExperimentPlan(
        plan_id=str(raw["plan_id"]),
        experiment_id=experiment_id,
        plan_version=_parse_int(raw.get("plan_version"), "plan.plan_version", default=1, minimum=1),
        stages=stages,
        estimated_duration_sec=_parse_int(
            raw.get("estimated_duration_sec"), "plan.estimated_duration_sec", default=0, minimum=0
        ),
        checksum_sha256=str(raw.get("checksum_sha256") or ""),
        created_at=str(raw.get("created_at") or created_at),
        notes=str(raw.get("notes") or ""),
        execution_policy=dict(raw.get("execution_policy") or {}),
    )


def _parse_run(raw: dict[str, Any], *, expected_exp_id: str, expected_run_id: str) -> Run:
    run_id = str(raw.get("run_id") or "").strip()
    exp_id = str(raw.get("experiment_id") or "").strip()
    if run_id != expected_run_id or exp_id != expected_exp_id:
        raise SnapshotImportValidationError(
            f"run.json identity mismatch: expected ({expected_exp_id}, {expected_run_id}), got ({exp_id}, {run_id})"
        )
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary = raw.get("summary")
    return Run(
        run_id=run_id,
        experiment_id=exp_id,
        plan_id=str(raw.get("plan_id") or "").strip(),
        idempotency_key=str(raw.get("idempotency_key") or f"import-{run_id}"),
        load_mode=_safe_enum(LoadMode, raw.get("load_mode"), LoadMode.REMOTE),
        engine=_safe_enum(LoadGenEngine, raw.get("engine"), LoadGenEngine.HTTPX),
        status=_safe_enum(ExperimentStatus, raw.get("status"), ExperimentStatus.COMPLETED),
        artifact_dir=str(raw.get("artifact_dir") or ""),
        summary=dict(summary) if isinstance(summary, dict) else {},
        started_at=str(raw.get("started_at") or now_iso),
        ended_at=str(raw["ended_at"]) if raw.get("ended_at") else None,
    )


def _parse_stage(raw: dict[str, Any], *, run_id: str, index: int) -> RunStage:
    err_raw = raw.get("error")
    err = ErrorEnvelope.from_dict(err_raw) if isinstance(err_raw, dict) else None
    metrics = raw.get("metrics")
    return RunStage(
        stage_id=str(raw.get("stage_id") or f"{run_id}_s{index:02d}"),
        run_id=run_id,
        seq_no=_parse_int(raw.get("seq_no"), "stage.seq_no", default=index, minimum=1),
        stage_name=str(raw.get("stage_name") or f"stage_{index:02d}"),
        node_id=str(raw.get("node_id") or ""),
        status=_safe_enum(StageStatus, raw.get("status"), StageStatus.COMPLETED),
        retry_count=_parse_int(raw.get("retry_count"), "stage.retry_count", default=0, minimum=0),
        gate_verdict=_safe_enum(GateVerdict, raw.get("gate_verdict"), GateVerdict.PASS),
        metrics=dict(metrics) if isinstance(metrics, dict) else {},
        error=err,
        started_at=str(raw["started_at"]) if raw.get("started_at") else None,
        ended_at=str(raw["ended_at"]) if raw.get("ended_at") else None,
    )


class HandbackV2Importer:
    """Imports inferbench.export.v1 tar.gz snapshot bundles into a Control Plane store."""

    def __init__(self, repo: ImportWriteRepoPort, artifacts: ArtifactStorePort) -> None:
        self._repo = repo
        self._artifacts = artifacts

    def import_from_tar(
        self,
        archive_path: Path,
        *,
        import_id: str | None = None,
        conflict_policy: str = "skip",
        source_filename: str = "",
        extra_import_meta: Mapping[str, Any] | None = None,
    ) -> SnapshotImportResult:
        policy = str(conflict_policy or "skip").strip().lower()
        if policy not in VALID_CONFLICT_POLICIES:
            raise SnapshotImportValidationError(
                f"Invalid conflict_policy {conflict_policy!r}; expected one of: skip, error"
            )
        src = Path(archive_path)
        if not src.is_file():
            raise SnapshotImportValidationError(f"Snapshot archive not found: {src}")

        eff_import_id = import_id or generate_id("impbundle")
        warnings: list[str] = []

        try:
            tf = tarfile.open(src, mode="r:gz")
        except (tarfile.TarError, OSError) as exc:
            raise SnapshotImportValidationError(f"Invalid .tar.gz snapshot archive: {exc}") from exc

        with tf:
            members = self._scan_and_validate_members(tf)
            manifest = self._read_and_verify_manifest(tf, members)
            parsed_exps, parsed_runs, run_artifact_members, preflight_members = self._parse_bundle_records(
                tf, members, warnings
            )

            if policy == "error":
                self._assert_no_conflicts(parsed_exps, parsed_runs)

            return self._persist_bundle(
                tf=tf,
                import_id=eff_import_id,
                source_filename=source_filename or src.name,
                manifest=manifest,
                conflict_policy=policy,
                parsed_exps=parsed_exps,
                parsed_runs=parsed_runs,
                run_artifact_members=run_artifact_members,
                preflight_members=preflight_members,
                warnings=warnings,
                extra_import_meta=extra_import_meta,
            )

    def _scan_and_validate_members(self, tf: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
        members: dict[str, tarfile.TarInfo] = {}
        total_bytes = 0
        count = 0
        for info in tf.getmembers():
            count += 1
            if count > MAX_ARCHIVE_ENTRIES:
                raise SnapshotImportValidationError(
                    f"Archive exceeds maximum entry limit ({MAX_ARCHIVE_ENTRIES})"
                )
            if info.isdir():
                continue
            if not info.isfile() or info.issym() or info.islnk():
                raise SnapshotImportValidationError(
                    f"Archive contains unsupported non-regular entry: {info.name!r}"
                )
            norm = _normalize_member_path(info.name)
            if norm in members:
                raise SnapshotImportValidationError(f"Archive contains duplicate entry: {norm!r}")
            if info.size < 0:
                raise SnapshotImportValidationError(f"Archive entry has negative size: {norm!r}")
            total_bytes += info.size
            if total_bytes > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise SnapshotImportValidationError(
                    f"Archive uncompressed size exceeds limit ({MAX_ARCHIVE_UNCOMPRESSED_BYTES} bytes)"
                )
            members[norm] = info
        return members

    def _read_member_bytes(
        self,
        tf: tarfile.TarFile,
        info: tarfile.TarInfo,
        *,
        max_bytes: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    ) -> bytes:
        limit = min(int(max_bytes), MAX_ARCHIVE_UNCOMPRESSED_BYTES)
        if info.size > limit:
            raise SnapshotImportValidationError(
                f"Archive entry {info.name!r} exceeds allowed size ({limit} bytes)"
            )
        fh = tf.extractfile(info)
        if fh is None:
            raise SnapshotImportValidationError(f"Unable to read archive entry: {info.name!r}")
        chunks: list[bytes] = []
        total = 0
        hard_cap = min(limit, info.size)
        while True:
            chunk = fh.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > hard_cap:
                raise SnapshotImportValidationError(
                    f"Archive entry {info.name!r} exceeded bounded read limit ({hard_cap} bytes)"
                )
            chunks.append(chunk)
        if total != info.size:
            raise SnapshotImportValidationError(
                f"Archive entry {info.name!r} size mismatch: header={info.size}, actual={total}"
            )
        return b"".join(chunks)

    def _stream_member_to_file(
        self,
        tf: tarfile.TarFile,
        info: tarfile.TarInfo,
        dest: Path,
        *,
        max_bytes: int = MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    ) -> None:
        limit = min(int(max_bytes), MAX_ARCHIVE_UNCOMPRESSED_BYTES)
        if info.size > limit:
            raise SnapshotImportValidationError(
                f"Archive entry {info.name!r} exceeds allowed size ({limit} bytes)"
            )
        fh = tf.extractfile(info)
        if fh is None:
            raise SnapshotImportValidationError(f"Unable to read archive entry: {info.name!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        total = 0
        hard_cap = min(limit, info.size)
        try:
            with open(tmp, "wb") as out_fh:
                while True:
                    chunk = fh.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > hard_cap:
                        raise SnapshotImportValidationError(
                            f"Archive entry {info.name!r} exceeded bounded read limit ({hard_cap} bytes)"
                        )
                    out_fh.write(chunk)
            if total != info.size:
                raise SnapshotImportValidationError(
                    f"Archive entry {info.name!r} size mismatch: header={info.size}, actual={total}"
                )
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def _read_and_verify_manifest(
        self,
        tf: tarfile.TarFile,
        members: dict[str, tarfile.TarInfo],
    ) -> dict[str, Any]:
        manifest_info = members.get("manifest.json")
        if manifest_info is None:
            raise SnapshotImportValidationError("Snapshot archive is missing manifest.json")
        try:
            manifest = json.loads(
                self._read_member_bytes(tf, manifest_info, max_bytes=MAX_JSON_ENTRY_BYTES).decode("utf-8")
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotImportValidationError(f"Corrupted manifest.json: {exc}") from exc

        if not isinstance(manifest, dict):
            raise SnapshotImportValidationError("manifest.json must be a JSON object")
        schema_version = str(manifest.get("schema_version") or "")
        if schema_version != EXPORT_SCHEMA_VERSION:
            raise SnapshotImportValidationError(
                f"Unsupported snapshot schema_version {schema_version!r}; expected {EXPORT_SCHEMA_VERSION!r}"
            )
        files = manifest.get("files")
        if not isinstance(files, list):
            raise SnapshotImportValidationError("manifest.json is missing a valid 'files' list")

        verified_paths: set[str] = set()
        total_verified_bytes = 0
        for entry in files:
            if not isinstance(entry, dict):
                raise SnapshotImportValidationError("Invalid file entry in manifest.json")
            rel = _normalize_member_path(str(entry.get("path") or ""))
            expected_size = _parse_int(entry.get("size"), f"manifest.files[{rel}].size")
            if expected_size < 0:
                raise SnapshotImportValidationError(f"Invalid negative size for {rel} in manifest.json")
            expected_sha = str(entry.get("sha256") or "").strip().lower()
            if not _SHA256_RE.match(expected_sha):
                raise SnapshotImportValidationError(
                    f"Missing or invalid sha256 for {rel} in manifest.json"
                )
            info = members.get(rel)
            if info is None:
                raise SnapshotImportValidationError(f"Manifest file missing from archive: {rel}")
            if info.size != expected_size:
                raise SnapshotImportValidationError(
                    f"Size mismatch for {rel}: manifest={expected_size}, archive={info.size}"
                )
            fh = tf.extractfile(info)
            if fh is None:
                raise SnapshotImportValidationError(f"Unable to read manifest file: {rel}")
            hasher = hashlib.sha256()
            actual_size = 0
            while True:
                chunk = fh.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                actual_size += len(chunk)
                total_verified_bytes += len(chunk)
                if actual_size > expected_size:
                    raise SnapshotImportValidationError(
                        f"Streamed size exceeded manifest limit for {rel}: manifest={expected_size}"
                    )
                if total_verified_bytes > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise SnapshotImportValidationError(
                        f"Archive uncompressed size exceeds limit ({MAX_ARCHIVE_UNCOMPRESSED_BYTES} bytes)"
                    )
                hasher.update(chunk)
            if actual_size != expected_size:
                raise SnapshotImportValidationError(
                    f"Streamed size mismatch for {rel}: manifest={expected_size}, actual={actual_size}"
                )
            actual_sha = hasher.hexdigest().lower()
            if actual_sha != expected_sha:
                raise SnapshotImportValidationError(
                    f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
                )
            verified_paths.add(rel)

        # Reject unverified experiment/preflight payloads smuggled outside manifest.files
        for path in members:
            if path == "manifest.json":
                continue
            if (path.startswith("experiments/") or path.startswith("preflight/")) and path not in verified_paths:
                raise SnapshotImportValidationError(f"Unverified file not listed in manifest.json: {path}")

        return manifest

    def _parse_bundle_records(
        self,
        tf: tarfile.TarFile,
        members: dict[str, tarfile.TarInfo],
        warnings: list[str],
    ) -> tuple[
        dict[str, tuple[Experiment, ExperimentPlan]],
        dict[str, list[tuple[Run, list[RunStage]]]],
        dict[tuple[str, str], list[tuple[str, tarfile.TarInfo]]],
        list[tuple[str, tarfile.TarInfo]],
    ]:
        raw_exps: dict[str, dict[str, Any]] = {}
        parsed_runs: dict[str, list[tuple[Run, list[RunStage]]]] = {}
        run_artifact_members: dict[tuple[str, str], list[tuple[str, tarfile.TarInfo]]] = {}
        preflight_members: list[tuple[str, tarfile.TarInfo]] = []

        for path, info in sorted(members.items()):
            parts = path.split("/")
            if parts[0] == "experiments":
                if len(parts) == 3 and parts[2] == "experiment.json":
                    exp_id = parts[1]
                    try:
                        payload = json.loads(
                            self._read_member_bytes(tf, info, max_bytes=MAX_JSON_ENTRY_BYTES).decode("utf-8")
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise SnapshotImportValidationError(f"Corrupted {path}: {exc}") from exc
                    if not isinstance(payload, dict) or not isinstance(payload.get("experiment"), dict):
                        raise SnapshotImportValidationError(f"Invalid structure in {path}")
                    raw_exps[exp_id] = payload
                elif len(parts) >= 5 and parts[2] == "runs":
                    exp_id, run_id = parts[1], parts[3]
                    rel = "/".join(parts[4:])
                    if rel == "run.json":
                        try:
                            payload = json.loads(
                                self._read_member_bytes(tf, info, max_bytes=MAX_JSON_ENTRY_BYTES).decode("utf-8")
                            )
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            raise SnapshotImportValidationError(f"Corrupted {path}: {exc}") from exc
                        if not isinstance(payload, dict) or not isinstance(payload.get("run"), dict):
                            raise SnapshotImportValidationError(f"Invalid structure in {path}")
                        run_obj = _parse_run(payload["run"], expected_exp_id=exp_id, expected_run_id=run_id)
                        stages_raw = payload.get("stages") or []
                        stages = [
                            _parse_stage(s, run_id=run_id, index=idx)
                            for idx, s in enumerate(stages_raw, start=1)
                            if isinstance(s, dict)
                        ]
                        parsed_runs.setdefault(exp_id, []).append((run_obj, stages))
                    else:
                        run_artifact_members.setdefault((exp_id, run_id), []).append((rel, info))
            elif parts[0] == "preflight" and len(parts) == 2:
                preflight_members.append((parts[1], info))

        parsed_exps: dict[str, tuple[Experiment, ExperimentPlan]] = {}
        for exp_id, payload in raw_exps.items():
            exp = _parse_experiment(payload["experiment"], expected_exp_id=exp_id)
            exp_runs = parsed_runs.get(exp_id, [])
            fallback_plan_id = (
                exp_runs[0][0].plan_id
                if exp_runs and exp_runs[0][0].plan_id
                else generate_id("plan")
            )
            plan = _parse_plan(
                payload.get("plan"),
                experiment_id=exp_id,
                fallback_plan_id=fallback_plan_id,
                created_at=exp.created_at,
            )
            if payload.get("plan") is None:
                warnings.append(f"Experiment {exp_id} had no plan in snapshot; synthesized placeholder plan {plan.plan_id}.")
            parsed_exps[exp_id] = (exp, plan)

        for exp_id in parsed_runs:
            if exp_id not in parsed_exps:
                raise SnapshotImportValidationError(
                    f"Snapshot contains runs for experiment {exp_id!r} without experiments/{exp_id}/experiment.json"
                )

        if not parsed_exps and not preflight_members:
            warnings.append("Snapshot archive contained no experiments or preflight files.")

        return parsed_exps, parsed_runs, run_artifact_members, preflight_members

    def _assert_no_conflicts(
        self,
        parsed_exps: dict[str, tuple[Experiment, ExperimentPlan]],
        parsed_runs: dict[str, list[tuple[Run, list[RunStage]]]],
    ) -> None:
        existing_exps = [exp_id for exp_id in parsed_exps if self._repo.get_experiment(exp_id) is not None]
        existing_runs = [
            run.run_id
            for runs in parsed_runs.values()
            for run, _stages in runs
            if self._repo.get_run(run.run_id) is not None
        ]
        if existing_exps or existing_runs:
            bits: list[str] = []
            if existing_exps:
                bits.append(f"experiments={','.join(existing_exps[:5])}")
            if existing_runs:
                bits.append(f"runs={','.join(existing_runs[:5])}")
            raise SnapshotImportConflictError(
                f"Snapshot import conflict ({'; '.join(bits)}). Retry with conflict_policy='skip' to ignore existing records."
            )

    def _ensure_plan_exists_for_run(
        self,
        exp: Experiment,
        base_plan: ExperimentPlan,
        run_plan_id: str,
    ) -> str:
        if not run_plan_id:
            return base_plan.plan_id
        if run_plan_id == base_plan.plan_id:
            return run_plan_id
        latest = self._repo.get_latest_plan(exp.experiment_id)
        if latest is not None and latest.plan_id == run_plan_id:
            return run_plan_id
        current_exp = self._repo.get_experiment(exp.experiment_id) or exp
        placeholder = _parse_plan(
            None,
            experiment_id=exp.experiment_id,
            fallback_plan_id=run_plan_id,
            created_at=current_exp.created_at,
        )
        try:
            self._repo.append_plan(placeholder, expected_experiment_version=current_exp.resource_version)
        except sqlite3.IntegrityError:
            # If the plan_id already exists in an earlier revision, FK will succeed as-is.
            pass
        finally:
            # Imported experiments must never hold local plan_targets (even if DRAFT).
            if hasattr(self._repo, "release_plan_targets"):
                self._repo.release_plan_targets(exp.experiment_id)  # type: ignore[attr-defined]
        return run_plan_id

    def _persist_bundle(
        self,
        *,
        tf: tarfile.TarFile,
        import_id: str,
        source_filename: str,
        manifest: dict[str, Any],
        conflict_policy: str,
        parsed_exps: dict[str, tuple[Experiment, ExperimentPlan]],
        parsed_runs: dict[str, list[tuple[Run, list[RunStage]]]],
        run_artifact_members: dict[tuple[str, str], list[tuple[str, tarfile.TarInfo]]],
        preflight_members: list[tuple[str, tarfile.TarInfo]],
        warnings: list[str],
        extra_import_meta: Mapping[str, Any] | None = None,
    ) -> SnapshotImportResult:
        imported_exps: list[str] = []
        skipped_exps: list[str] = []
        imported_runs: list[str] = []
        skipped_runs: list[str] = []
        imported_stages_count = 0
        restored_artifact_files = 0
        restored_preflight_files = 0
        imported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        import_meta = {
            "import_id": import_id,
            "source_export_id": str(manifest.get("export_id") or ""),
            "source_filename": source_filename,
            "source_generated_at": str(manifest.get("generated_at") or ""),
            "imported_at": imported_at,
        }
        if isinstance(extra_import_meta, Mapping):
            for k, v in extra_import_meta.items():
                if v not in (None, ""):
                    import_meta[str(k)] = v

        created_run_dirs: list[Path] = []
        created_preflight_files: list[Path] = []
        remaining_budget = MAX_ARCHIVE_UNCOMPRESSED_BYTES
        try:
            for exp_id in sorted(parsed_exps):
                exp, plan = parsed_exps[exp_id]
                tagged_exp = Experiment(
                    experiment_id=exp.experiment_id,
                    name=exp.name,
                    description=exp.description,
                    created_by=exp.created_by,
                    status=exp.status,
                    resource_version=exp.resource_version,
                    created_at=exp.created_at,
                    confirmed_at=exp.confirmed_at,
                    finished_at=exp.finished_at,
                    owner_name=exp.owner_name,
                    origin="imported",
                    import_meta=dict(import_meta),
                )
                existing_exp = self._repo.get_experiment(exp_id)
                if existing_exp is None:
                    self._repo.create_experiment(tagged_exp, plan)
                    # Imported experiments belong to an external environment and must never hold local plan_targets.
                    if hasattr(self._repo, "release_plan_targets"):
                        self._repo.release_plan_targets(exp_id)  # type: ignore[attr-defined]
                    imported_exps.append(exp_id)
                else:
                    skipped_exps.append(exp_id)

                for run_obj, stages in parsed_runs.get(exp_id, []):
                    if self._repo.get_run(run_obj.run_id) is not None:
                        skipped_runs.append(run_obj.run_id)
                        continue

                    eff_plan_id = self._ensure_plan_exists_for_run(exp, plan, run_obj.plan_id)
                    eff_idem = run_obj.idempotency_key
                    existing_by_idem = self._repo.get_run_by_idempotency_key(eff_idem)
                    if existing_by_idem is not None and existing_by_idem.run_id != run_obj.run_id:
                        eff_idem = f"{eff_idem}:import:{import_id[-8:]}"
                        warnings.append(
                            f"Run {run_obj.run_id} idempotency_key collided with {existing_by_idem.run_id}; remapped for import."
                        )

                    run_dir = self._artifacts.init_run_dir(exp_id, run_obj.run_id)
                    created_run_dirs.append(Path(run_dir))
                    for rel, info in run_artifact_members.get((exp_id, run_obj.run_id), []):
                        data = self._read_member_bytes(tf, info, max_bytes=remaining_budget)
                        remaining_budget = max(0, remaining_budget - len(data))
                        self._artifacts.write_raw_bytes(run_dir, rel, data)
                        restored_artifact_files += 1

                    hydrated_run = Run(
                        run_id=run_obj.run_id,
                        experiment_id=exp_id,
                        plan_id=eff_plan_id,
                        idempotency_key=eff_idem,
                        load_mode=run_obj.load_mode,
                        engine=run_obj.engine,
                        status=run_obj.status,
                        artifact_dir=str(run_dir),
                        summary=run_obj.summary,
                        started_at=run_obj.started_at,
                        ended_at=run_obj.ended_at,
                    )
                    self._repo.create_run(hydrated_run)
                    for stage in stages:
                        self._repo.upsert_run_stage(stage)
                        imported_stages_count += 1
                    imported_runs.append(run_obj.run_id)

            root_dir = getattr(self._artifacts, "root_dir", None)
            if preflight_members and root_dir is not None:
                pf_dir = Path(root_dir) / "_preflight"
                pf_dir.mkdir(parents=True, exist_ok=True)
                for pf_name, info in preflight_members:
                    target = pf_dir / Path(pf_name).name
                    if target.exists():
                        continue
                    self._stream_member_to_file(tf, info, target, max_bytes=remaining_budget)
                    remaining_budget = max(0, remaining_budget - info.size)
                    created_preflight_files.append(target)
                    restored_preflight_files += 1
        except Exception:
            for pf_file in created_preflight_files:
                pf_file.unlink(missing_ok=True)
            for rdir in created_run_dirs:
                shutil.rmtree(rdir, ignore_errors=True)
            raise

        return SnapshotImportResult(
            import_id=import_id,
            source_export_id=str(manifest.get("export_id") or ""),
            schema_version=str(manifest.get("schema_version") or EXPORT_SCHEMA_VERSION),
            compat_mode=str(manifest.get("compat_mode") or ""),
            source_generated_at=str(manifest.get("generated_at") or ""),
            conflict_policy=conflict_policy,
            imported_experiments=tuple(imported_exps),
            skipped_experiments=tuple(skipped_exps),
            imported_runs=tuple(imported_runs),
            skipped_runs=tuple(skipped_runs),
            imported_stages_count=imported_stages_count,
            restored_artifact_files=restored_artifact_files,
            restored_preflight_files=restored_preflight_files,
            warnings=tuple(warnings),
        )
