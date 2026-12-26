"""ImportSnapshotBundleUseCase: wraps a BundleImporterPort with audit logging."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.models import ActorKind, AuditEvent
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import BundleImporterPort, SnapshotImportResult
from inferbench.ports.storage import AuditRepoPort


class ImportSnapshotBundleUseCase:
    def __init__(self, repo: AuditRepoPort, importer: BundleImporterPort) -> None:
        self._repo = repo
        self._importer = importer

    def execute(
        self,
        archive_path: Path,
        *,
        conflict_policy: str = "skip",
        actor: ActorKind | str = ActorKind.HUMAN,
        source_filename: str = "",
        extra_import_meta: Mapping[str, Any] | None = None,
    ) -> SnapshotImportResult:
        eff_actor = actor if isinstance(actor, ActorKind) else ActorKind.HUMAN
        if isinstance(actor, str):
            try:
                eff_actor = ActorKind(actor.strip().lower())
            except ValueError:
                eff_actor = ActorKind.HUMAN
        import_id = generate_id("impbundle")
        eff_filename = source_filename or archive_path.name
        result = self._importer.import_from_tar(
            archive_path,
            import_id=import_id,
            conflict_policy=conflict_policy,
            source_filename=eff_filename,
            extra_import_meta=extra_import_meta,
        )
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                actor=eff_actor,
                action="import_snapshot",
                target_type="export",
                target_id=import_id,
                detail={
                    "filename": source_filename or archive_path.name,
                    "source_export_id": result.source_export_id,
                    "conflict_policy": result.conflict_policy,
                    "imported_experiments": len(result.imported_experiments),
                    "skipped_experiments": len(result.skipped_experiments),
                    "imported_runs": len(result.imported_runs),
                    "skipped_runs": len(result.skipped_runs),
                    "restored_artifact_files": result.restored_artifact_files,
                },
            )
        )
        return result
