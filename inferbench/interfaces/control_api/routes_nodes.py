"""Node management, heartbeat, and bootstrap-command routes for Control Plane FastAPI."""

from __future__ import annotations

from typing import Any

from inferbench.interfaces.control_api.schemas import (
    BootstrapCommandRequest,
    NodeHeartbeatRequest,
    NodeRegisterRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


def build_nodes_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException

    router = APIRouter(dependencies=auth_dependencies)

    @router.get("/v1/nodes")
    def list_nodes() -> list[dict[str, Any]]:
        return service.list_nodes()

    @router.post("/v1/nodes/register")
    def register_node(body: NodeRegisterRequest) -> dict[str, Any]:
        return service.register_node(model_to_dict(body))

    @router.post("/v1/nodes/{node_id}/heartbeat")
    def heartbeat_node(node_id: str, body: NodeHeartbeatRequest) -> dict[str, Any]:
        try:
            return service.heartbeat_node(node_id, model_to_dict(body))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/nodes/bootstrap-command")
    def bootstrap_command(body: BootstrapCommandRequest) -> dict[str, Any]:
        return service.build_bootstrap_command(model_to_dict(body))

    @router.post("/v1/nodes/{node_id}/preflight")
    def collect_preflight(
        node_id: str,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        from inferbench.domain.models import ActorKind

        actor = ActorKind.HUMAN
        if x_actor:
            try:
                actor = ActorKind(x_actor.lower())
            except ValueError:
                actor = ActorKind.HUMAN
        try:
            return service.collect_node_preflight(node_id, actor=actor)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/v1/nodes/{node_id}/models")
    def probe_node_models(node_id: str, ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        try:
            return service.probe_node_models(node_id, ports=parsed)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return router
