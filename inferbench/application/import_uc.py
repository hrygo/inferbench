"""ImportMirrorBundleUseCase: wraps MirrorImporterPort with Upload-Once staging, commit, and audit logging."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from inferbench.domain.models import ActorKind, AuditEvent
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import (
    MirrorImporterPort,
    MirrorImportResult,
    MirrorStageResult,
)
from inferbench.ports.storage import AuditRepoPort


def _coerce_actor(actor: ActorKind | str) -> ActorKind:
    if isinstance(actor, ActorKind):
        return actor
    try:
        return ActorKind(str(actor).strip().lower())
    except ValueError:
        return ActorKind.HUMAN


class ImportMirrorBundleUseCase:
    def __init__(self, repo: AuditRepoPort, importer: MirrorImporterPort) -> None:
        self._repo = repo
        self._importer = importer

    def stage_stream(
        self,
        chunks: Iterable[bytes],
        *,
        filename: str,
    ) -> MirrorStageResult:
        return self._importer.stage_stream(chunks, filename=filename)

    def stage_file(
        self,
        source_path: Path,
        *,
        filename: str = "",
        precomputed_sha256: str = "",
        consume_source: bool = False,
    ) -> MirrorStageResult:
        return self._importer.stage_file(
            source_path,
            filename=filename,
            precomputed_sha256=precomputed_sha256,
            consume_source=consume_source,
        )

    def delete_stage(self, staged_token: str) -> None:
        self._importer.delete_stage(staged_token)

    def inspect_archive(self, archive_path: Path) -> MirrorStageResult:
        return self._importer.inspect_archive(archive_path)

    def commit_staged(
        self,
        staged_token: str,
        *,
        conflict_policy: str = "skip",
        runtime_mode: str = "offline",
        actor: ActorKind | str = ActorKind.HUMAN,
        imported_by: str = "human",
    ) -> MirrorImportResult:
        eff_actor = _coerce_actor(actor)
        result = self._importer.commit_staged(
            staged_token,
            conflict_policy=conflict_policy,
            runtime_mode=runtime_mode,
            imported_by=imported_by,
        )
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                actor=eff_actor,
                action="import_mirror",
                target_type="mirror_batch",
                target_id=result.batch_id,
                detail={
                    "source_export_id": result.source_export_id,
                    "archive_sha256": result.archive_sha256,
                    "bundle_label": result.bundle_label,
                    "conflict_policy": result.conflict_policy,
                    "domains": list(result.domains),
                    "counts": dict(result.counts),
                    "restored_cluster_state": result.restored_cluster_state,
                    "restored_metrics": result.restored_metrics,
                },
            )
        )
        return result
