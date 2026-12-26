"""Bundle export/import scope, result models, errors, and port contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from inferbench.domain.models import ExportManifest


class SnapshotImportValidationError(ValueError):
    """Raised when an uploaded snapshot bundle fails format, safety, or integrity checks."""


class SnapshotImportConflictError(RuntimeError):
    """Raised when conflict_policy='error' encounters already-existing experiments or runs."""


@dataclass(frozen=True)
class ExportScope:
    experiment_ids: tuple[str, ...] = ()
    study_ids: tuple[str, ...] = ()
    node_ids: tuple[str, ...] = ()
    since: str | None = None
    until: str | None = None
    recent_days: int | None = None
    origin: str | None = None
    statuses: tuple[str, ...] = ()
    include_study_arms: bool | None = None
    include_handback_compat: bool = True
    auto_redact: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "experiment_ids": list(self.experiment_ids),
            "node_ids": list(self.node_ids),
            "since": self.since,
            "until": self.until,
            "include_handback_compat": self.include_handback_compat,
        }
        if self.study_ids:
            out["study_ids"] = list(self.study_ids)
        if self.recent_days is not None:
            out["recent_days"] = self.recent_days
        if self.origin:
            out["origin"] = self.origin
        if self.statuses:
            out["statuses"] = list(self.statuses)
        if self.include_study_arms is not None:
            out["include_study_arms"] = self.include_study_arms
        return out


class BundleExporterPort(Protocol):
    """Narrow interface for exporting scoped experiment bundles to tar.gz."""

    def export_to_tar(
        self,
        scope: ExportScope,
        *,
        output_dir: Path,
        export_id: str | None = None,
    ) -> tuple[Path, ExportManifest]: ...


@dataclass(frozen=True)
class SnapshotImportResult:
    """Structured summary returned after importing an exported snapshot bundle."""

    import_id: str
    source_export_id: str
    schema_version: str
    compat_mode: str
    source_generated_at: str
    conflict_policy: str
    imported_experiments: tuple[str, ...]
    skipped_experiments: tuple[str, ...]
    imported_runs: tuple[str, ...]
    skipped_runs: tuple[str, ...]
    imported_stages_count: int
    restored_artifact_files: int
    restored_preflight_files: int
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "import_id": self.import_id,
            "source_export_id": self.source_export_id,
            "schema_version": self.schema_version,
            "compat_mode": self.compat_mode,
            "source_generated_at": self.source_generated_at,
            "conflict_policy": self.conflict_policy,
            "imported_experiments": list(self.imported_experiments),
            "skipped_experiments": list(self.skipped_experiments),
            "imported_runs": list(self.imported_runs),
            "skipped_runs": list(self.skipped_runs),
            "imported_experiment_count": len(self.imported_experiments),
            "skipped_experiment_count": len(self.skipped_experiments),
            "imported_run_count": len(self.imported_runs),
            "skipped_run_count": len(self.skipped_runs),
            "imported_stages_count": self.imported_stages_count,
            "restored_artifact_files": self.restored_artifact_files,
            "restored_preflight_files": self.restored_preflight_files,
            "warnings": list(self.warnings),
        }


class BundleImporterPort(Protocol):
    """Narrow interface for importing exported experiment snapshot bundles (.tar.gz)."""

    def import_from_tar(
        self,
        archive_path: Path,
        *,
        import_id: str | None = None,
        conflict_policy: str = "skip",
        source_filename: str = "",
        extra_import_meta: Mapping[str, Any] | None = None,
    ) -> SnapshotImportResult: ...
