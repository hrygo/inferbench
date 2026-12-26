"""Scoped export creation, polling, and streaming download routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
    from fastapi.responses import FileResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any
    FileResponse = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.schemas import ExportCreateRequest, model_to_dict
from inferbench.interfaces.control_api.service import ControlPlaneService


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def build_exports_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    router = APIRouter(dependencies=auth_dependencies)

    @router.post("/v1/exports")
    def create_export(
        body: ExportCreateRequest | None = None,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        async_mode: bool = Query(default=False, alias="async"),
    ) -> dict[str, Any]:
        payload = model_to_dict(body)
        try:
            if bool(payload.get("dry_run")):
                return service.create_export(payload, actor=_parse_actor(x_actor))
            if async_mode:
                return service.create_export_async(payload, actor=_parse_actor(x_actor))
            return service.create_export(payload, actor=_parse_actor(x_actor))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/exports/{export_id}")
    def get_export(export_id: str) -> dict[str, Any]:
        try:
            return service.get_export(export_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/exports/{export_id}/download")
    def download_export(export_id: str) -> FileResponse:
        try:
            rec = service.get_export(export_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if rec.get("status") != "completed":
            raise HTTPException(status_code=409, detail=f"Export not ready: {rec.get('status')}")
        exports_root = service.exports_dir.resolve()
        target = Path(str(rec.get("archive_path") or "")).resolve()
        if not target.is_relative_to(exports_root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Export archive not found on disk")
        return FileResponse(path=str(target), filename=rec["filename"], media_type="application/gzip")

    @router.post("/v1/exports/import")
    async def import_snapshot(
        request: Request,
        filename: str = Query(default=""),
        conflict_policy: str = Query(default="skip"),
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        content_length: str | None = Header(default=None, alias="Content-Length"),
    ) -> dict[str, Any]:
        from inferbench.ports.export import SnapshotImportConflictError, SnapshotImportValidationError

        eff_name = (filename or x_filename or "snapshot.tar.gz").strip()
        try:
            declared_len = int(content_length) if content_length else None
        except ValueError:
            declared_len = None
        try:
            return await service.import_snapshot_stream(
                request.stream(),
                filename=eff_name,
                conflict_policy=conflict_policy,
                actor=_parse_actor(x_actor),
                content_length=declared_len,
            )
        except SnapshotImportConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (SnapshotImportValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
