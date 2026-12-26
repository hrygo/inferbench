"""Filtered fleet/service/topology/telemetry export routes (available to all authenticated users)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from fastapi.responses import FileResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    FileResponse = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.service import ControlPlaneService


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def build_fleet_exports_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    router = APIRouter(dependencies=auth_dependencies)

    @router.post("/v1/fleet-exports/preview")
    def preview_fleet_export(body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.preview_export(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/fleet-exports")
    def create_fleet_export(
        body: dict[str, Any] | None = None,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        async_mode: bool = Query(default=True, alias="async"),
    ) -> dict[str, Any]:
        try:
            rec = service.fleet_snapshots.create_export(body, actor=_parse_actor(x_actor), async_mode=async_mode)
            return service.fleet_snapshots.public_export_record(rec)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/fleet-exports/{export_id}")
    def get_fleet_export(export_id: str) -> dict[str, Any]:
        try:
            rec = service.fleet_snapshots.get_export(export_id)
            return service.fleet_snapshots.public_export_record(rec)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/fleet-exports/{export_id}/download")
    def download_fleet_export(export_id: str) -> FileResponse:
        try:
            rec = service.fleet_snapshots.get_export(export_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if rec.get("status") != "completed":
            raise HTTPException(status_code=409, detail=f"Fleet export not ready: {rec.get('status')}")
        root = service.fleet_snapshots.exports_dir.resolve()
        target = Path(str(rec.get("archive_path") or "")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Fleet export archive not found on disk")
        return FileResponse(path=str(target), filename=rec["filename"], media_type="application/gzip")

    return router
