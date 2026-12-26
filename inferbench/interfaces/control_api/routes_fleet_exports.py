"""Filtered fleet/service/topology/telemetry export routes (available to all authenticated users)."""

from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path
from typing import Any

try:
    from fastapi.responses import FileResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    FileResponse = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.service import ControlPlaneService

_DOWNLOAD_TICKET_TTL_SEC = 120.0
_MAX_DOWNLOAD_TICKETS = 64


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def build_fleet_exports_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    router = APIRouter()
    ticket_lock = threading.Lock()
    tickets: dict[str, tuple[str, float]] = {}

    def _resolve_export_archive(export_id: str) -> tuple[dict[str, Any], Path]:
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
        return rec, target

    @router.post("/v1/fleet-exports/preview", dependencies=auth_dependencies)
    def preview_fleet_export(body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.preview_export(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/fleet-exports", dependencies=auth_dependencies)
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

    @router.get("/v1/fleet-exports/{export_id}", dependencies=auth_dependencies)
    def get_fleet_export(export_id: str) -> dict[str, Any]:
        try:
            rec = service.fleet_snapshots.get_export(export_id)
            return service.fleet_snapshots.public_export_record(rec)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/fleet-exports/{export_id}/download-ticket", dependencies=auth_dependencies)
    def issue_fleet_export_download_ticket(export_id: str) -> dict[str, Any]:
        rec, _target = _resolve_export_archive(export_id)
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        with ticket_lock:
            expired = [k for k, (_eid, exp) in tickets.items() if exp <= now]
            for k in expired:
                tickets.pop(k, None)
            while len(tickets) >= _MAX_DOWNLOAD_TICKETS:
                oldest = next(iter(tickets))
                tickets.pop(oldest, None)
            tickets[token] = (export_id, now + _DOWNLOAD_TICKET_TTL_SEC)
        return {
            "export_id": export_id,
            "filename": rec["filename"],
            "ticket": token,
            "expires_in_sec": int(_DOWNLOAD_TICKET_TTL_SEC),
        }

    @router.get("/v1/fleet-exports/{export_id}/stream")
    def stream_fleet_export_by_ticket(export_id: str, ticket: str = Query(...)) -> FileResponse:
        now = time.monotonic()
        with ticket_lock:
            entry = tickets.pop(ticket, None)
        if entry is None or entry[0] != export_id or entry[1] <= now:
            raise HTTPException(status_code=401, detail="Invalid or expired fleet export download ticket")
        rec, target = _resolve_export_archive(export_id)
        return FileResponse(path=str(target), filename=rec["filename"], media_type="application/gzip")

    @router.get("/v1/fleet-exports/{export_id}/download", dependencies=auth_dependencies)
    def download_fleet_export(export_id: str) -> FileResponse:
        rec, target = _resolve_export_archive(export_id)
        return FileResponse(path=str(target), filename=rec["filename"], media_type="application/gzip")

    return router
