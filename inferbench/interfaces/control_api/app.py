"""FastAPI HTTP & SSE entrypoint for the Control Plane (optional dependency)."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench import __version__
from inferbench.domain.models import ErrorEnvelope, ErrorLayer
from inferbench.interfaces.control_api.routes_agent import (
    build_agent_router,
    get_skills_version_headers,
)
from inferbench.interfaces.control_api.routes_experiments import build_experiments_router
from inferbench.interfaces.control_api.routes_mirrors import build_mirrors_router
from inferbench.interfaces.control_api.routes_nodes import (
    build_agent_package_download_router,
    build_nodes_router,
)
from inferbench.interfaces.control_api.routes_observability import build_observability_router
from inferbench.interfaces.control_api.routes_services import build_services_router
from inferbench.interfaces.control_api.routes_studies import build_studies_router
from inferbench.interfaces.control_api.routes_system import build_system_router
from inferbench.interfaces.control_api.routes_topology import build_topology_router
from inferbench.interfaces.control_api.routes_users import build_users_router
from inferbench.interfaces.control_api.schemas import (
    EnrollmentCodeVerifyRequest,
    NodeEnrollRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


def create_control_fastapi_app(
    service: ControlPlaneService,
    *,
    web_ui_dir: Path | None = None,
    skills_dir: Path | None = None,
) -> Any:
    try:
        from fastapi import Depends, FastAPI, Header, HTTPException
        from fastapi.responses import JSONResponse
        from fastapi.staticfiles import StaticFiles
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("FastAPI is required to run the HTTP control plane server") from exc

    @asynccontextmanager
    async def _lifespan(_app: Any) -> Any:
        service.reconcile_platform_upgrade_on_startup()
        service.recover_mirror_zombie_tasks()
        service.reconcile_orphaned_jobs()
        if getattr(service, "study_runner", None) is not None and hasattr(service.study_runner, "recover"):
            try:
                service.study_runner.recover()
            except Exception:
                pass
        if getattr(service, "study_scheduler", None) is not None:
            try:
                service.study_scheduler.recover_in_flight()
            except Exception:
                pass
        if service.auto_start_fleet_observer:
            service.fleet_observer.start()
        if getattr(service, "auto_start_study_gate_watcher", False):
            service.study_gate_watcher.start()
        try:
            yield
        finally:
            service.shutdown()

    app = FastAPI(title="InferBench Control Plane", version=__version__, lifespan=_lifespan)
    ui_dir = web_ui_dir or (Path(__file__).resolve().parents[1] / "web_ui")

    @app.middleware("http")
    async def _identity_header(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        principal = getattr(request.state, "principal", None)
        if principal is not None:
            response.headers["X-InferBench-User"] = quote(principal.name, safe="")
        if request.url.path.startswith("/v1/"):
            try:
                for header_name, header_val in get_skills_version_headers(skills_dir).items():
                    if header_name not in response.headers:
                        response.headers[header_name] = header_val
            except Exception:
                pass
        return response

    def _extract_token(
        x_cluster_token: str | None,
        authorization: str | None,
    ) -> str:
        candidate = x_cluster_token or ""
        if not candidate and authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                candidate = value.strip()
        return candidate

    def _verify_token(
        request: Request,
        x_cluster_token: str | None = Header(default=None, alias="X-Cluster-Token"),
        authorization: str | None = Header(default=None),
    ) -> None:
        from inferbench.interfaces.control_api.auth import Principal

        candidate = _extract_token(x_cluster_token, authorization)
        principal = None
        if candidate:
            principal = service.authenticate_token(candidate)
            if principal is None:
                bound_node_id = service.authenticate_node_token(candidate)
                if bound_node_id is not None:
                    quoted_nid = quote(bound_node_id, safe="")
                    allowed_paths = {
                        "/v1/nodes/register",
                        f"/v1/nodes/{bound_node_id}/heartbeat",
                        f"/v1/nodes/{quoted_nid}/heartbeat",
                        f"/v1/nodes/{bound_node_id}/topology",
                        f"/v1/nodes/{quoted_nid}/topology",
                    }
                    if request.method != "POST" or request.url.path not in allowed_paths:
                        raise HTTPException(
                            status_code=403,
                            detail="Node agent token is restricted to its own registration, heartbeat, and topology endpoints",
                        )
                    principal = Principal(
                        name=f"node:{bound_node_id}",
                        is_admin=False,
                        token_kind="node",
                        role="node",
                        user_id=f"node:{bound_node_id}",
                        status="active",
                    )
                    request.state.node_token_node_id = bound_node_id
        elif request.url.path == "/v1/events":
            # EventSource cannot set custom headers. Accept only a short-lived ticket
            # so long-lived personal tokens never appear in URLs or access logs.
            ticket = request.query_params.get("ticket") or ""
            principal = (
                service.authenticate_sse_ticket(ticket)
                if ticket
                else service.authenticate_token("")
            )
        else:
            principal = service.authenticate_token("")
        if principal is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing access token (X-Cluster-Token or Authorization: Bearer)",
            )
        request.state.principal = principal

    auth_deps = [Depends(_verify_token)]

    def _verify_cluster_token(
        x_cluster_token: str | None = Header(default=None, alias="X-Cluster-Token"),
        authorization: str | None = Header(default=None),
    ) -> None:
        candidate = _extract_token(x_cluster_token, authorization)
        if not service.verify_cluster_token(candidate):
            raise HTTPException(
                status_code=401,
                detail="Valid raw cluster token is required for this internal operation",
            )

    cluster_token_dependency = [Depends(_verify_cluster_token)]

    def _require_admin(request: Request, _verified: None = Depends(_verify_token)) -> None:
        principal = getattr(request.state, "principal", None)
        if principal is None or not getattr(principal, "is_admin", False):
            raise HTTPException(
                status_code=403,
                detail="Administrator token required for this operation",
            )

    def _require_admin_or_node(request: Request, _verified: None = Depends(_verify_token)) -> None:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        if getattr(principal, "is_admin", False):
            return
        if getattr(principal, "token_kind", "") == "node":
            return
        raise HTTPException(
            status_code=403,
            detail="Administrator or bound node agent token required for this operation",
        )

    admin_deps = [Depends(_require_admin)]
    node_or_admin_deps = [Depends(_require_admin_or_node)]

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return service.health()

    @app.get("/v1/system/upgrade-readiness", dependencies=admin_deps)
    def upgrade_readiness() -> Any:
        if str(getattr(service, "runtime_mode", "online") or "online").lower() == "offline":
            envelope = ErrorEnvelope(
                layer=ErrorLayer.CONTROL_PLANE,
                code="OFFLINE_MODE_UNSUPPORTED",
                message="Platform upgrade and installer management are disabled in offline analysis mode",
                retryable=False,
            )
            return JSONResponse(status_code=409, content=envelope.to_dict())
        return service.upgrade_readiness()

    @app.post("/v1/nodes/enrollment-codes/verify")
    def verify_enrollment_code(
        body: EnrollmentCodeVerifyRequest | None = None,
        x_enrollment_code: str | None = Header(default=None, alias="X-Enrollment-Code"),
    ) -> dict[str, Any]:
        raw_body = model_to_dict(body) if body is not None else {}
        code = str(x_enrollment_code or raw_body.get("enrollment_code") or "").strip()
        meta = service.verify_enrollment_code(code)
        if meta is None:
            raise HTTPException(status_code=401, detail="Invalid, expired, exhausted, or revoked enrollment code")
        return {"valid": True, **meta}

    @app.post("/v1/nodes/enroll")
    def enroll_node(
        body: NodeEnrollRequest,
        x_enrollment_code: str | None = Header(default=None, alias="X-Enrollment-Code"),
    ) -> dict[str, Any]:
        raw_body = model_to_dict(body)
        code = str(x_enrollment_code or raw_body.get("enrollment_code") or "").strip()
        try:
            return service.enroll_node(code, raw_body)
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.include_router(
        build_agent_package_download_router(
            service,
            cluster_token_dependency=cluster_token_dependency,
        )
    )

    app.include_router(
        build_nodes_router(
            service,
            auth_dependencies=auth_deps,
            admin_dependencies=admin_deps,
            node_or_admin_dependencies=node_or_admin_deps,
        )
    )
    app.include_router(
        build_observability_router(service, auth_dependencies=auth_deps, admin_dependencies=admin_deps)
    )
    app.include_router(
        build_topology_router(
            service,
            auth_dependencies=auth_deps,
            admin_dependencies=admin_deps,
            node_or_admin_dependencies=node_or_admin_deps,
        )
    )
    app.include_router(
        build_services_router(service, auth_dependencies=auth_deps, admin_dependencies=admin_deps)
    )
    app.include_router(build_experiments_router(service, auth_dependencies=auth_deps))
    app.include_router(build_studies_router(service, auth_dependencies=auth_deps, admin_dependencies=admin_deps))
    app.include_router(build_mirrors_router(service, auth_dependencies=auth_deps))
    app.include_router(
        build_users_router(service, auth_dependencies=auth_deps, admin_dependencies=admin_deps)
    )
    app.include_router(
        build_system_router(
            service,
            admin_dependencies=admin_deps,
            cluster_token_dependency=cluster_token_dependency,
        )
    )
    app.include_router(build_agent_router(auth_dependencies=auth_deps, skills_dir=skills_dir))

    if ui_dir.is_dir():
        from fastapi.responses import HTMLResponse

        index_path = ui_dir / "index.html"

        def _versioned_index_html() -> str:
            raw = index_path.read_text(encoding="utf-8")
            pattern = re.compile(
                r'(?P<attr>src|href)=(?P<quote>["\'])(?P<url>\./[^"\'?#]+\.(?:js|css|svg))'
                r'(?:\?(?P<query>[^"\']*))?(?P=quote)'
            )

            def _replace(match: re.Match[str]) -> str:
                existing_v = ""
                params: list[str] = []
                for part in (match.group("query") or "").split("&"):
                    if not part:
                        continue
                    if part.lower().startswith("v="):
                        existing_v = part.split("=", 1)[1].strip()
                    else:
                        params.append(part)
                version_tag = f"{__version__}-{existing_v}" if existing_v else __version__
                params.append(f"v={version_tag}")
                quote_char = match.group("quote")
                return (
                    f'{match.group("attr")}={quote_char}{match.group("url")}'
                    f'?{"&".join(params)}{quote_char}'
                )

            return pattern.sub(_replace, raw)

        @app.get("/", include_in_schema=False)
        @app.get("/index.html", include_in_schema=False)
        def index_html() -> Any:
            return HTMLResponse(
                _versioned_index_html(),
                headers={"Cache-Control": "no-cache"},
            )

        class _RevalidatingStaticFiles(StaticFiles):
            async def get_response(self, path: str, scope: Any) -> Any:
                response = await super().get_response(path, scope)
                response.headers.setdefault("Cache-Control", "no-cache")
                return response

        app.mount("/", _RevalidatingStaticFiles(directory=str(ui_dir), html=True), name="web_ui")

    return app
