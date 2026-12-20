"""ExportScopedBundleUseCase: wraps a BundleExporterPort with audit logging."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from inferbench.domain.models import ActorKind, AuditEvent, ExportManifest
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import BundleExporterPort, ExportScope
from inferbench.ports.storage import ExperimentRepoPort


class ExportScopedBundleUseCase:
    def __init__(self, repo: ExperimentRepoPort, exporter: BundleExporterPort) -> None:
        self._repo = repo
        self._exporter = exporter

    def execute(
        self,
        scope: ExportScope,
        *,
        output_dir: Path,
        actor: ActorKind = ActorKind.HUMAN,
    ) -> tuple[Path, ExportManifest]:
        export_id = generate_id("expbundle")
        archive_path, manifest = self._exporter.export_to_tar(
            scope, output_dir=output_dir, export_id=export_id
        )
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                actor=actor,
                action="export_bundle",
                target_type="export",
                target_id=export_id,
                detail={"archive": archive_path.name, "file_count": len(manifest.files), "scope": scope.to_dict()},
            )
        )
        return archive_path, manifest
