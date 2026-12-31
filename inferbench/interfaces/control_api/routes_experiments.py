"""Experiment planning, confirmation, abort, run, wait, and SSE event routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
    from fastapi.responses import StreamingResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any
    StreamingResponse = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.schemas import (
    ExperimentComposeRequest,
    ExperimentPlanRequest,
    WaitJobRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.errors import LeaseConflictError, NodeDrainingError, OptimisticLockError
from inferbench.ports.transport import NodeTransportError


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def _principal_name(request: Request) -> str:
    principal = getattr(request.state, "principal", None)
    return str(getattr(principal, "name", "") or "local")


def _principal(request: Request) -> Any:
    return getattr(request.state, "principal", None)


def _parse_event_limit(raw_limit: str | None) -> int:
    """SSE page size: default 100, clamped to 1..200; malformed values fall back."""
    try:
        parsed = int(raw_limit) if raw_limit is not None and raw_limit != "" else 100
    except (TypeError, ValueError):
        return 100
    return max(1, min(200, parsed))


def build_experiments_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    router = APIRouter(dependencies=auth_dependencies)

    @router.get("/v1/catalog/atoms")
    def list_atom_catalog(category: str | None = Query(default=None)) -> dict[str, Any]:
        return service.list_atom_catalog(category=category)

    @router.get("/v1/experiments")
    def list_experiments(
        include_study_arms: bool = Query(default=False),
        origin: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        return service.list_experiments(include_study_arms=include_study_arms, origin=origin)

    @router.post("/v1/experiments/plan")
    def plan_experiment(
        request: Request,
        body: ExperimentPlanRequest,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            return service.plan_experiment(
                model_to_dict(body),
                actor=_parse_actor(x_actor),
                owner_name=_principal_name(request),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/experiments/compose")
    def compose_experiment(
        request: Request,
        body: ExperimentComposeRequest,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            return service.compose_experiment(
                model_to_dict(body),
                actor=_parse_actor(x_actor),
                owner_name=_principal_name(request),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/experiments/{experiment_id}")
    def get_experiment(experiment_id: str) -> dict[str, Any]:
        try:
            return service.get_experiment(experiment_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/experiments/{experiment_id}/confirm")
    def confirm_experiment(
        request: Request,
        experiment_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        x_lease_ttl_seconds: str | None = Header(default=None, alias="X-Lease-TTL-Seconds"),
    ) -> dict[str, Any]:
        try:
            expected_ver = int(if_match.strip().strip('"'))
            lease_ttl_sec = 600
            if x_lease_ttl_seconds is not None:
                lease_ttl_sec = int(x_lease_ttl_seconds)
                if not 5 <= lease_ttl_sec <= 3600:
                    raise ValueError("X-Lease-TTL-Seconds must be between 5 and 3600")
            return service.confirm_experiment_async(
                experiment_id,
                expected_version=expected_ver,
                idempotency_key=idempotency_key,
                actor=_parse_actor(x_actor),
                lease_ttl_sec=lease_ttl_sec,
                principal=_principal(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (OptimisticLockError, LeaseConflictError, NodeDrainingError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except NodeTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/experiments/{experiment_id}/abort")
    def abort_experiment(
        request: Request,
        experiment_id: str,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            return service.abort_experiment(
                experiment_id,
                actor=_parse_actor(x_actor),
                principal=_principal(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (OptimisticLockError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/v1/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        try:
            return service.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/runs/{run_id}/environment")
    def get_run_environment(run_id: str) -> dict[str, Any]:
        try:
            return service.get_run_environment(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/runs/{run_id}/telemetry")
    def get_run_telemetry(
        run_id: str,
        limit: int = Query(default=240, ge=10, le=1000),
        include_progress: bool = Query(default=True),
        pad_sec: int = Query(default=0, ge=0, le=3600),
        stage_seq: int | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            return service.get_run_telemetry(
                run_id,
                limit=limit,
                include_progress=include_progress,
                pad_sec=pad_sec,
                stage_seq=stage_seq,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        try:
            return service.get_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/jobs/{job_id}/wait")
    def wait_job_get(job_id: str, max_wait: float = Query(default=90.0, ge=0.1, le=95.0)) -> dict[str, Any]:
        try:
            return service.wait_job(job_id, max_wait_sec=min(95.0, max_wait))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/jobs/{job_id}/wait")
    def wait_job_post(job_id: str, body: WaitJobRequest | None = None) -> dict[str, Any]:
        data = model_to_dict(body)
        max_wait = min(95.0, max(0.1, float(data.get("max_wait_sec", 90.0))))
        try:
            return service.wait_job(job_id, max_wait_sec=max_wait)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/events")
    async def stream_events(request: Request) -> StreamingResponse:
        raw_last = request.headers.get("last-event-id") or request.query_params.get("after_seq") or "0"
        initial_seq = int(raw_last) if raw_last.isdigit() else 0
        req_boot_id = str(request.query_params.get("boot_id") or "").strip()
        if (req_boot_id and req_boot_id != service.events_boot_id()) or initial_seq > service.events_current_seq():
            initial_seq = 0
        event_limit = _parse_event_limit(request.query_params.get("limit"))

        async def _gen():
            last_seq = initial_seq
            idle_ticks = 0
            while True:
                if await request.is_disconnected():
                    break
                events = service.events_since(after_seq=last_seq, limit=event_limit)
                if events:
                    idle_ticks = 0
                    for ev in events:
                        seq = int(ev.get("seq", last_seq))
                        last_seq = max(last_seq, seq)
                        yield f"id: {seq}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                else:
                    idle_ticks += 1
                    if idle_ticks >= 30:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @router.post("/v1/events/ticket")
    def create_events_ticket(request: Request) -> dict[str, Any]:
        try:
            return service.issue_sse_ticket(_principal(request))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    return router
