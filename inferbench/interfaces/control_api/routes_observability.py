"""Control Plane observability routes: cluster overview, node metrics/cards/processes, sampler & events."""

from __future__ import annotations

from typing import Any

from inferbench.interfaces.control_api.schemas import NodeSamplerStartRequest, model_to_dict
from inferbench.interfaces.control_api.service import ControlPlaneService


def build_observability_router(
    service: ControlPlaneService,
    *,
    auth_dependencies: list[Any],
    admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, HTTPException, Query

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])

    @router.get("/v1/observability/overview")
    def get_observability_overview() -> dict[str, Any]:
        return service.get_observability_overview()

    @router.get("/v1/observability/events")
    def list_observability_events(
        node_id: str | None = Query(default=None),
        run_id: str | None = Query(default=None),
        experiment_id: str | None = Query(default=None),
        severity: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return service.list_observability_events(
            node_id=node_id,
            run_id=run_id,
            experiment_id=experiment_id,
            severity=severity,
            limit=limit,
        )

    @router.get("/v1/nodes/{node_id}/observability")
    def get_node_observability(node_id: str) -> dict[str, Any]:
        try:
            return service.get_node_observability(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/nodes/{node_id}/telemetry")
    def get_node_telemetry(
        node_id: str,
        window: str = Query(default="1h"),
        since_ts_ns: int | None = Query(default=None),
        until_ts_ns: int | None = Query(default=None),
        granularity: str = Query(default="auto"),
        limit: int = Query(default=240, ge=10, le=1000),
    ) -> dict[str, Any]:
        try:
            return service.get_node_telemetry(
                node_id,
                window=window,
                since_ts_ns=since_ts_ns,
                until_ts_ns=until_ts_ns,
                granularity=granularity,
                limit=limit,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/nodes/{node_id}/processes")
    def probe_node_processes(node_id: str, ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        try:
            return service.probe_node_processes(node_id, ports=parsed)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/v1/nodes/{node_id}/telemetry/sampler/start", dependencies=admin_deps)
    def start_node_sampler(node_id: str, body: NodeSamplerStartRequest | None = None) -> dict[str, Any]:
        data = model_to_dict(body)
        urls_raw = data.get("metrics_urls")
        urls = tuple(str(u) for u in urls_raw) if isinstance(urls_raw, list) else None
        interval = float(data["interval_sec"]) if data.get("interval_sec") is not None else None
        idle_interval = (
            float(data["idle_interval_sec"]) if data.get("idle_interval_sec") is not None else None
        )
        try:
            return service.start_node_sampler(
                node_id,
                interval_sec=interval,
                idle_interval_sec=idle_interval,
                metrics_urls=urls,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/v1/nodes/{node_id}/telemetry/sampler/stop", dependencies=admin_deps)
    def stop_node_sampler(node_id: str) -> dict[str, Any]:
        try:
            return service.stop_node_sampler(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return router
