"""Node management, heartbeat, and bootstrap-command routes for Control Plane FastAPI."""

from __future__ import annotations

from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.interfaces.control_api.schemas import (
    BootstrapCommandRequest,
    EnrollmentCodeCreateRequest,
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
    node_or_admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, Header, HTTPException

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])
    node_or_admin_deps = list(node_or_admin_dependencies if node_or_admin_dependencies is not None else admin_deps)

    @router.get("/v1/nodes")
    def list_nodes() -> list[dict[str, Any]]:
        return service.list_nodes()

    @router.post("/v1/nodes/register", dependencies=node_or_admin_deps)
    def register_node(
        request: Request,
        body: NodeRegisterRequest,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        data = model_to_dict(body)
        bound_node_id = getattr(request.state, "node_token_node_id", None)
        node_id = str(data.get("node_id") or "").strip()
        if bound_node_id and node_id != bound_node_id:
            raise HTTPException(
                status_code=403,
                detail="Node agent token can only register its own bound node_id",
            )
        try:
            res = service.register_node(data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # If an agent registers itself using the shared admin cluster token (legacy or
        # reinstalled without enrollment code), clear any stale per-node token so
        # outbound control-plane -> agent calls use the matching cluster token.
        if not bound_node_id and (x_actor or "").strip().lower() != "human" and node_id:
            service.node_token_store.revoke_node(node_id)
        return res

    @router.post("/v1/nodes/{node_id}/heartbeat", dependencies=node_or_admin_deps)
    def heartbeat_node(node_id: str, body: NodeHeartbeatRequest) -> dict[str, Any]:
        try:
            return service.heartbeat_node(node_id, model_to_dict(body))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/nodes/enrollment-codes", dependencies=admin_deps)
    def create_enrollment_code(
        request: Request,
        body: EnrollmentCodeCreateRequest | None = None,
    ) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.create_enrollment_code(
                model_to_dict(body) if body is not None else {},
                actor=principal,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/nodes/enrollment-codes", dependencies=admin_deps)
    def list_enrollment_codes(include_inactive: bool = True) -> dict[str, Any]:
        return {"codes": service.list_enrollment_codes(include_inactive=include_inactive)}

    @router.delete("/v1/nodes/enrollment-codes/{code_id}", dependencies=admin_deps)
    def revoke_enrollment_code(request: Request, code_id: str) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.revoke_enrollment_code(code_id, actor=principal)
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

    @router.post("/v1/nodes/deploy-agent/{deploy_id}/cancel", dependencies=admin_deps)
    def cancel_node_agent_deploy(deploy_id: str) -> dict[str, Any]:
        try:
            return service.cancel_node_agent_deploy(deploy_id)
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
