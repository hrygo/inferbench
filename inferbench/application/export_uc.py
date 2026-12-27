"""ExportMirrorBundleUseCase: wraps MirrorExporterPort with preview and audit logging."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.models import ActorKind, AuditEvent
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import (
    MirrorExportScope,
    MirrorExporterPort,
    MirrorPreviewResult,
)
from inferbench.ports.storage import AuditRepoPort


class ExportMirrorBundleUseCase:
    def __init__(self, repo: AuditRepoPort, exporter: MirrorExporterPort) -> None:
        self._repo = repo
        self._exporter = exporter

    def preview(self, scope: MirrorExportScope) -> MirrorPreviewResult:
        return self._exporter.preview_export(scope)

    def execute(
        self,
        scope: MirrorExportScope,
        *,
        output_dir: Path,
        actor: ActorKind = ActorKind.HUMAN,
        export_id: str | None = None,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        eff_export_id = export_id or generate_id("mirror")
        archive_path, manifest = self._exporter.export_to_tar(
            scope,
            output_dir=output_dir,
            export_id=eff_export_id,
            progress_cb=progress_cb,
        )
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                actor=actor,
                action="export_mirror",
                target_type="mirror_export",
                target_id=eff_export_id,
                detail={
                    "archive": archive_path.name,
                    "file_count": len(manifest.get("files") or ()),
                    "schema_version": manifest.get("schema_version"),
                    "scope": scope.to_dict(),
                },
            )
        )
        return archive_path, manifest
