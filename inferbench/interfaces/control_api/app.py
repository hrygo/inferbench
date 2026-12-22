"""FastAPI HTTP & SSE entrypoint for the Control Plane (optional dependency)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench import __version__
from inferbench.interfaces.control_api.routes_agent import build_agent_router
from inferbench.interfaces.control_api.routes_experiments import build_experiments_router
from inferbench.interfaces.control_api.routes_exports import build_exports_router
from inferbench.interfaces.control_api.routes_nodes import build_nodes_router
from inferbench.interfaces.control_api.routes_observability import build_observability_router
from inferbench.interfaces.control_api.routes_topology import build_topology_router
from inferbench.interfaces.control_api.service import ControlPlaneService


def create_control_fastapi_app(
    service: ControlPlaneService,
    *,
    web_ui_dir: Path | None = None,
    skills_dir: Path | None = None,
) -> Any:
    try:
        from fastapi import Depends, FastAPI, Header, HTTPException
        from fastapi.staticfiles import StaticFiles
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("FastAPI is required to run the HTTP control plane server") from exc

    @asynccontextmanager
    async def _lifespan(_app: Any) -> Any:
        if service.auto_start_fleet_observer:
            service.fleet_observer.start()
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
        return response

    def _verify_token(
        request: Request,
        x_cluster_token: str | None = Header(default=None, alias="X-Cluster-Token"),
        authorization: str | None = Header(default=None),
    ) -> None:
        candidate = x_cluster_token or ""
        if not candidate and authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                candidate = value.strip()
        if not candidate and request.url.path == "/v1/events":
            candidate = request.query_params.get("token") or ""
        principal = service.authenticate_token(candidate)
        if principal is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing access token (X-Cluster-Token or Authorization: Bearer)",
            )
        request.state.principal = principal

    auth_deps = [Depends(_verify_token)]

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return service.health()

    app.include_router(build_nodes_router(service, auth_dependencies=auth_deps))
    app.include_router(build_observability_router(service, auth_dependencies=auth_deps))
    app.include_router(build_topology_router(service, auth_dependencies=auth_deps))
    app.include_router(build_experiments_router(service, auth_dependencies=auth_deps))
    app.include_router(build_exports_router(service, auth_dependencies=auth_deps))
    app.include_router(build_agent_router(auth_dependencies=auth_deps, skills_dir=skills_dir))

    if ui_dir.is_dir():
        class _RevalidatingStaticFiles(StaticFiles):
            async def get_response(self, path: str, scope: Any) -> Any:
                response = await super().get_response(path, scope)
                response.headers.setdefault("Cache-Control", "no-cache")
                return response

        app.mount("/", _RevalidatingStaticFiles(directory=str(ui_dir), html=True), name="web_ui")

    return app
