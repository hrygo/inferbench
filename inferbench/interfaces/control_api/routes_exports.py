"""Scoped export creation, polling, and streaming download routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from fastapi.responses import FileResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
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
        if async_mode:
            return service.create_export_async(payload, actor=_parse_actor(x_actor))
        return service.create_export(payload, actor=_parse_actor(x_actor))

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

    return router
