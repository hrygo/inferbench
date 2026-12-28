"""Node management, heartbeat, and bootstrap-command routes for Control Plane FastAPI."""

from __future__ import annotations

from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.application.cache_cleanup import CacheCleanupLeaseConflictError
from inferbench.interfaces.control_api.schemas import (
    BootstrapCommandRequest,
    FlushCacheRequest,
    NodeDeployAgentRequest,
    NodeHeartbeatRequest,
    NodeRegisterRequest,
    NodeSshTestRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


def build_nodes_router(
    service: ControlPlaneService,
    *,
    auth_dependencies: list[Any],
    admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, Header, HTTPException

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])

    @router.get("/v1/nodes")
    def list_nodes() -> list[dict[str, Any]]:
        return service.list_nodes()

    @router.post("/v1/nodes/register", dependencies=admin_deps)
    def register_node(body: NodeRegisterRequest) -> dict[str, Any]:
        try:
            return service.register_node(model_to_dict(body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/nodes/{node_id}/heartbeat", dependencies=admin_deps)
    def heartbeat_node(node_id: str, body: NodeHeartbeatRequest) -> dict[str, Any]:
        try:
            return service.heartbeat_node(node_id, model_to_dict(body))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/nodes/agent-packages")
    def list_agent_packages(arch: str | None = None) -> dict[str, Any]:
        return service.list_agent_packages(arch=arch)

    @router.post("/v1/nodes/agent-packages/upload", dependencies=admin_deps)
    async def upload_agent_package(
        request: Request,
        filename: str = "",
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        from inferbench.domain.models import ActorKind

        actor = ActorKind.HUMAN
        if x_actor:
            try:
                actor = ActorKind(x_actor.lower())
            except ValueError:
                actor = ActorKind.HUMAN
        target_name = (filename or x_filename or "").strip()
        raw = await request.body()
        try:
            return service.save_agent_package(target_name, raw, actor=actor)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/nodes/ssh-test", dependencies=admin_deps)
    def test_node_ssh(body: NodeSshTestRequest) -> dict[str, Any]:
        try:
            return service.test_node_ssh(model_to_dict(body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.post("/v1/nodes/deploy-agent", dependencies=admin_deps)
    def deploy_node_agent(
        body: NodeDeployAgentRequest,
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
            return service.start_node_agent_deploy(model_to_dict(body), actor=actor)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/nodes/deploy-agent/{deploy_id}")
    def get_node_agent_deploy(deploy_id: str) -> dict[str, Any]:
        try:
            return service.get_node_agent_deploy(deploy_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/nodes/bootstrap-command", dependencies=admin_deps)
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

    @router.delete("/v1/nodes/{node_id}", dependencies=admin_deps)
    def delete_node(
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
            return service.delete_node(node_id, actor=actor)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/v1/nodes/{node_id}/flush-cache")
    def flush_node_cache(
        node_id: str,
        body: FlushCacheRequest | None = None,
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
            return service.flush_node_cache(node_id, model_to_dict(body), actor=actor)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CacheCleanupLeaseConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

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
