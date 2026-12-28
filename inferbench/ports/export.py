"""Mirror export/import scope, result models, errors, and port contracts (inferbench.mirror.v2)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class MirrorValidationError(ValueError):
    """Raised when an uploaded mirror archive fails format, safety, or integrity checks (HTTP 422)."""

    def __init__(self, message: str, *, error_code: str = "MIRROR_VALIDATION_FAILED") -> None:
        super().__init__(message)
        self.error_code = error_code


class MirrorConflictError(RuntimeError):
    """Raised when conflict_policy='error' encounters already-existing records (HTTP 409)."""


class MirrorArchiveTooLargeError(ValueError):
    """Raised when an uploaded mirror archive exceeds MAX_ARCHIVE_COMPRESSED_BYTES (HTTP 413)."""


class MirrorStageGoneError(KeyError):
    """Raised when a staged_token does not exist or its TTL has expired (HTTP 410)."""


class MirrorStageBusyError(RuntimeError):
    """Raised when a staged_token is currently committing and cannot be deleted or re-committed (HTTP 409)."""


class SecretLeakBlockedError(MirrorValidationError):
    """Raised when auto_redact=False and sensitive credentials are detected during export (HTTP 422)."""

    def __init__(self, message: str, *, hits: tuple[str, ...] = ()) -> None:
        super().__init__(message, error_code="SECRET_LEAK_BLOCKED")
        self.hits = hits


# Clean aliases for internal callers migrating during refactor
SnapshotImportValidationError = MirrorValidationError
SnapshotImportConflictError = MirrorConflictError


@dataclass(frozen=True)
class MirrorExportScope:
    """Unified scope for inferbench.mirror.v2 full-dimensional mirror export."""

    mode: str = "recent_or_all"  # recent_or_all | studies | experiments | cluster_metrics_only
    profile: str = "standard"  # standard | lightweight
    bundle_label: str = ""
    experiment_ids: tuple[str, ...] = ()
    exclude_experiment_ids: tuple[str, ...] = ()
    study_ids: tuple[str, ...] = ()
    node_ids: tuple[str, ...] = ()
    since: str | None = None
    until: str | None = None
    recent_days: int | None = 7
    origin: str | None = "local"
    statuses: tuple[str, ...] = ()
    include_cluster_state: bool = True
    include_metrics: bool = True
    include_experiments: bool = True
    include_preflight: bool = True
    metrics_window: str = "24h"
    metrics_since_ns: int | None = None
    metrics_until_ns: int | None = None
    metrics_granularity: str = "auto"  # auto | raw | rollup
    include_instance_wide_table: bool = True
    auto_redact: bool = True
    max_rate_gap_sec: float = 120.0
    sensitivity_mode: str = "internal_raw"  # internal_raw | redacted
    include_offline_nodes: bool = False
    include_stale_services: bool = False

    def effective_domains(self) -> tuple[str, ...]:
        domains: list[str] = []
        if self.include_cluster_state:
            domains.append("cluster_state")
        if self.include_metrics:
            domains.append("metrics")
        if self.include_experiments and self.mode != "cluster_metrics_only":
            domains.append("experiments")
            domains.append("studies")
        if self.include_preflight and self.profile != "lightweight":
            domains.append("preflight")
        return tuple(domains)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "profile": self.profile,
            "bundle_label": self.bundle_label,
            "experiment_ids": list(self.experiment_ids),
            "exclude_experiment_ids": list(self.exclude_experiment_ids),
            "study_ids": list(self.study_ids),
            "node_ids": list(self.node_ids),
            "since": self.since,
            "until": self.until,
            "recent_days": self.recent_days,
            "origin": self.origin,
            "statuses": list(self.statuses),
            "include_cluster_state": self.include_cluster_state,
            "include_metrics": self.include_metrics,
            "include_experiments": self.include_experiments and self.mode != "cluster_metrics_only",
            "include_preflight": self.include_preflight and self.profile != "lightweight",
            "metrics_window": self.metrics_window,
            "metrics_since_ns": self.metrics_since_ns,
            "metrics_until_ns": self.metrics_until_ns,
            "metrics_granularity": self.metrics_granularity,
            "include_instance_wide_table": self.include_instance_wide_table,
            "auto_redact": self.auto_redact,
            "sensitivity_mode": self.sensitivity_mode,
            "include_offline_nodes": self.include_offline_nodes,
            "include_stale_services": self.include_stale_services,
        }


@dataclass(frozen=True)
class MirrorPreviewResult:
    """Fast dry_run preview returned without scanning full telemetry or reading artifact files."""

    schema_version: str
    profile: str
    domains: tuple[str, ...]
    counts: dict[str, int]
    estimated_bytes: int
    estimated_duration_sec: float
    matched_experiments: tuple[dict[str, Any], ...] = ()
    matched_studies: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profile": self.profile,
            "domains": list(self.domains),
            "counts": dict(self.counts),
            "estimated_bytes": self.estimated_bytes,
            "estimated_duration_sec": round(self.estimated_duration_sec, 2),
            "matched_experiments": list(self.matched_experiments),
            "matched_studies": list(self.matched_studies),
        }


@dataclass(frozen=True)
class MirrorStageResult:
    """Result returned by Upload-Once Step A (POST /v1/mirrors/import/stage)."""

    status: str  # staged | duplicate
    archive_sha256: str
    filename: str
    size_bytes: int
    staged_token: str | None = None
    expires_at: str | None = None
    already_imported: bool = False
    duplicate_of_batch_id: str | None = None
    header: dict[str, Any] = field(default_factory=dict)
    domains: tuple[str, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "archive_sha256": self.archive_sha256,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "staged_token": self.staged_token,
            "expires_at": self.expires_at,
            "already_imported": self.already_imported,
            "duplicate_of_batch_id": self.duplicate_of_batch_id,
            "header": dict(self.header),
            "domains": list(self.domains),
            "counts": dict(self.counts),
        }


@dataclass(frozen=True)
class MirrorImportResult:
    """Result returned by Upload-Once Step B (POST /v1/mirrors/import/commit)."""

    batch_id: str
    source_export_id: str
    archive_sha256: str
    schema_version: str
    profile: str
    bundle_label: str
    source_generated_at: str
    imported_at: str
    conflict_policy: str
    is_active: bool
    artifact_dir: str
    domains: tuple[str, ...]
    counts: dict[str, int]
    imported_experiments: tuple[str, ...] = ()
    skipped_experiments: tuple[str, ...] = ()
    imported_runs: tuple[str, ...] = ()
    skipped_runs: tuple[str, ...] = ()
    imported_studies: tuple[str, ...] = ()
    skipped_studies: tuple[str, ...] = ()
    restored_cluster_state: bool = False
    restored_metrics: bool = False
    analysis_summary: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "source_export_id": self.source_export_id,
            "archive_sha256": self.archive_sha256,
            "schema_version": self.schema_version,
            "profile": self.profile,
            "bundle_label": self.bundle_label,
            "source_generated_at": self.source_generated_at,
            "imported_at": self.imported_at,
            "conflict_policy": self.conflict_policy,
            "is_active": self.is_active,
            "artifact_dir": self.artifact_dir,
            "domains": list(self.domains),
            "counts": dict(self.counts),
            "imported_experiments": list(self.imported_experiments),
            "skipped_experiments": list(self.skipped_experiments),
            "imported_runs": list(self.imported_runs),
            "skipped_runs": list(self.skipped_runs),
            "imported_studies": list(self.imported_studies),
            "skipped_studies": list(self.skipped_studies),
            "restored_cluster_state": self.restored_cluster_state,
            "restored_metrics": self.restored_metrics,
            "analysis_summary": dict(self.analysis_summary),
            "warnings": list(self.warnings),
        }


class MirrorExporterPort(Protocol):
    """Port for previewing and streaming inferbench.mirror.v2 archives."""

    def preview_export(self, scope: MirrorExportScope) -> MirrorPreviewResult: ...

    def export_to_tar(
        self,
        scope: MirrorExportScope,
        *,
        output_dir: Path,
        export_id: str | None = None,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> tuple[Path, dict[str, Any]]: ...


class MirrorImporterPort(Protocol):
    """Port for Upload-Once staged verification and crash-safe atomic commit of mirror archives."""

    def stage_stream(
        self,
        chunks: Iterable[bytes],
        *,
        filename: str,
    ) -> MirrorStageResult: ...

    def stage_file(
        self,
        source_path: Path,
        *,
        filename: str = "",
        precomputed_sha256: str = "",
        consume_source: bool = False,
    ) -> MirrorStageResult: ...

    def commit_staged(
        self,
        staged_token: str,
        *,
        conflict_policy: str = "skip",
        runtime_mode: str = "offline",
        imported_by: str = "human",
    ) -> MirrorImportResult: ...

    def delete_stage(self, staged_token: str) -> None: ...

    def inspect_archive(self, archive_path: Path) -> MirrorStageResult: ...
