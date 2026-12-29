"""Node management, heartbeat, and bootstrap-command routes for Control Plane FastAPI."""

from __future__ import annotations

import re
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.application.cache_cleanup import CacheCleanupLeaseConflictError
from inferbench.interfaces.control_api.schemas import (
    BootstrapCommandRequest,
    EnrollmentCodeCreateRequest,
    FlushCacheRequest,
    NodeDeployAgentRequest,
    NodeHeartbeatRequest,
    NodeRegisterRequest,
    NodeSshTestRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService

_PACKAGE_ID_RE = re.compile(r"^[a-f0-9]{16}$")


def build_agent_package_download_router(
    service: ControlPlaneService,
    *,
    cluster_token_dependency: list[Any],
) -> Any:
    """Download canonical Agent packages without polluting the node auth router.

    A 16-hex identifier is a package-id OTA download and requires the raw
    cluster token plus ``X-Protocol-Version``. A legacy filename keeps the
    enrollment-code/personal-token path used by bootstrap and SSH tooling.
    """

    from fastapi import APIRouter, Header, HTTPException
    from fastapi.responses import FileResponse, StreamingResponse

    if not cluster_token_dependency:
        raise ValueError("cluster_token_dependency is required")
    router = APIRouter()

    @router.get("/v1/nodes/agent-packages/{package_id}/download")
    def download_agent_package(
        request: Request,
        package_id: str,
        x_cluster_token: str | None = Header(default=None, alias="X-Cluster-Token"),
        authorization: str | None = Header(default=None),
        x_enrollment_code: str | None = Header(default=None, alias="X-Enrollment-Code"),
        x_protocol_version: str | None = Header(default=None, alias="X-Protocol-Version"),
        range_header: str | None = Header(default=None, alias="Range"),
    ) -> Any:
        if _PACKAGE_ID_RE.fullmatch(package_id):
            candidate = x_cluster_token or ""
            if not candidate and authorization:
                scheme, _, value = authorization.partition(" ")
                if scheme.lower() == "bearer":
                    candidate = value.strip()
            if not (
                service.verify_cluster_token(candidate)
                or service.authenticate_node_token(candidate) is not None
            ):
                raise HTTPException(
                    status_code=401,
                    detail="Valid X-Cluster-Token or bound node token is required for OTA package download",
                )
            from inferbench import PROTOCOL_VERSION
            from inferbench.domain.protocol import is_protocol_compatible

            if not x_protocol_version or not is_protocol_compatible(x_protocol_version, PROTOCOL_VERSION):
                raise HTTPException(
                    status_code=422,
                    detail="Valid X-Protocol-Version is required for OTA package download",
                )
            pkg = service.get_agent_package_by_id(package_id)
            if pkg is None:
                raise HTTPException(status_code=404, detail="Agent package not found")
            from pathlib import Path

            path = Path(str(pkg.get("path") or "")).resolve()
            if not path.is_file():
                raise HTTPException(status_code=404, detail="Agent package file is missing")
            size = int(path.stat().st_size)
            start = 0
            end = size - 1
            status_code = 200
            if range_header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                if match is None:
                    raise HTTPException(status_code=416, detail="Unsupported Range header")
                raw_start, raw_end = match.groups()
                if not raw_start and not raw_end:
                    raise HTTPException(status_code=416, detail="Invalid Range header")
                if not raw_start:
                    suffix = int(raw_end)
                    if suffix <= 0:
                        raise HTTPException(status_code=416, detail="Invalid Range suffix")
                    start = max(0, size - suffix)
                    end = size - 1
                else:
                    start = int(raw_start)
                    end = int(raw_end) if raw_end else size - 1
                if start >= size or end < start:
                    raise HTTPException(
                        status_code=416,
                        detail="Requested Range Not Satisfiable",
                        headers={"Content-Range": f"bytes */{size}"},
                    )
                end = min(end, size - 1)
                status_code = 206
            length = max(0, end - start + 1)

            def _iter_file() -> Any:
                remaining = length
                with path.open("rb") as stream:
                    stream.seek(start)
                    while remaining > 0:
                        chunk = stream.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            headers = {
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
                "X-Package-Sha256": str(pkg.get("sha256") or ""),
                "X-InferBench-Version": str(pkg.get("inferbench_version") or ""),
            }
            if status_code == 206:
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            return StreamingResponse(
                _iter_file(),
                status_code=status_code,
                media_type="application/gzip",
                headers=headers,
            )

        authorized = bool(
            x_enrollment_code and service.verify_enrollment_code(x_enrollment_code) is not None
        )
        if not authorized:
            candidate = x_cluster_token or ""
            if not candidate and authorization:
                scheme, _, value = authorization.partition(" ")
                if scheme.lower() == "bearer":
                    candidate = value.strip()
            authorized = bool(
                service.authenticate_token(candidate) is not None
                or service.authenticate_node_token(candidate) is not None
            )
        if not authorized:
            raise HTTPException(
                status_code=401,
                detail="Valid X-Enrollment-Code or access token is required to download agent packages",
            )
        try:
            pkg_path, sha256_hex = service.resolve_agent_package_download(package_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(pkg_path),
            filename=pkg_path.name,
            media_type="application/octet-stream",
            headers={"X-Package-SHA256": sha256_hex},
        )

    return router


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
        if target_name.lower().startswith("inferbench-installer-"):
            raise HTTPException(
                status_code=422,
                detail="All-in-One installer packages must be uploaded via /v1/system/installer-packages/upload",
            )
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

    @router.post("/v1/nodes/{node_id}/flush-cache")
    def flush_node_cache(
        node_id: str,
        body: FlushCacheRequest | None = None,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        from inferbench.domain.models import ActorKind, ErrorEnvelope, ErrorLayer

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
            detail = ErrorEnvelope(
                layer=ErrorLayer.CONTROL_PLANE,
                code="CACHE_CLEANUP_LEASE_CONFLICT",
                message=str(exc),
                retryable=True,
                hint="Wait for the active benchmark run to finish or abort it before flushing cache.",
            ).to_dict()
            detail["lease"] = {
                "node_id": exc.node_id,
                "holder": exc.holder,
                "run_id": exc.run_id,
                "expires_at": exc.expires_at,
            }
            raise HTTPException(status_code=409, detail=detail) from exc
        except ValueError as exc:
            detail = ErrorEnvelope(
                layer=ErrorLayer.CONTROL_PLANE,
                code="CACHE_CLEANUP_INVALID_REQUEST",
                message=str(exc),
                retryable=False,
            ).to_dict()
            raise HTTPException(status_code=422, detail=detail) from exc

    @router.get("/v1/nodes/{node_id}/models")
    def probe_node_models(node_id: str, ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        try:
            return service.probe_node_models(node_id, ports=parsed)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    def _upgrade_error(exc: Exception) -> Any:
        from fastapi.responses import JSONResponse

        from inferbench.application.agent_upgrade import AgentUpgradeError
        from inferbench.domain.models import ErrorEnvelope, ErrorLayer

        if not isinstance(exc, AgentUpgradeError):
            raise exc
        envelope = ErrorEnvelope(
            layer=ErrorLayer.CONTROL_PLANE,
            code=exc.code,
            message=exc.message,
            retryable=exc.code
            in {
                "NODE_UPGRADE_IN_PROGRESS",
                "AGENT_BUSY",
                "UPGRADE_IN_PROGRESS",
            },
            hint=exc.hint,
        )
        return JSONResponse(status_code=exc.status_code, content=envelope.to_dict())

    @router.get("/v1/nodes/upgrade-plan", dependencies=admin_deps)
    def get_upgrade_plan(target_version: str | None = None, allow_downgrade: bool = False) -> dict[str, Any]:
        try:
            return service.upgrade_plan(
                target_version=target_version,
                allow_downgrade=bool(allow_downgrade),
            )
        except Exception as exc:
            return _upgrade_error(exc)

    @router.post("/v1/nodes/upgrade-rollouts", dependencies=admin_deps)
    def create_upgrade_rollout(
        request: Request,
        body: dict[str, Any],
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> Any:
        from fastapi.responses import JSONResponse

        if not str(idempotency_key or "").strip():
            from inferbench.domain.models import ErrorEnvelope, ErrorLayer

            return JSONResponse(
                status_code=422,
                content=ErrorEnvelope(
                    layer=ErrorLayer.CONTROL_PLANE,
                    code="IDEMPOTENCY_KEY_REQUIRED",
                    message="Idempotency-Key header is required",
                ).to_dict(),
            )
        actor_name = str(x_actor or "").strip() or "human"
        try:
            result, created = service.create_upgrade_rollout(
                body,
                actor_name=actor_name,
                idempotency_key=str(idempotency_key),
            )
        except Exception as exc:
            return _upgrade_error(exc)
        return JSONResponse(status_code=202 if created else 200, content=result)

    @router.get("/v1/nodes/upgrade-rollouts", dependencies=admin_deps)
    def list_upgrade_rollouts(limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return service.list_upgrade_rollouts(limit=limit, offset=offset)

    @router.get("/v1/nodes/upgrade-rollouts/{rollout_id}", dependencies=admin_deps)
    def get_upgrade_rollout(rollout_id: str) -> dict[str, Any]:
        try:
            return service.get_upgrade_rollout(rollout_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/nodes/upgrade-rollouts/{rollout_id}/{action}", dependencies=admin_deps)
    def upgrade_rollout_action(
        request: Request,
        rollout_id: str,
        action: str,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> Any:
        actor_name = str(x_actor or "").strip() or "human"
        try:
            return service.upgrade_rollout_action(rollout_id, action, actor_name=actor_name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            return _upgrade_error(exc)

    return router
