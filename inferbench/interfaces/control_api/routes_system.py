"""System platform upgrade and All-in-One installer package routes."""

from __future__ import annotations

from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.application.platform_upgrade import PlatformUpgradeError
from inferbench.domain.models import ErrorEnvelope, ErrorLayer
from inferbench.interfaces.control_api.service import ControlPlaneService


def build_system_router(
    service: ControlPlaneService,
    *,
    admin_dependencies: list[Any],
    cluster_token_dependency: list[Any],
) -> Any:
    """Build `/v1/system/*` routes for All-in-One installer upload and platform upgrade."""

    from fastapi import APIRouter, Header
    from fastapi.responses import JSONResponse

    router = APIRouter()
    admin_deps = list(admin_dependencies)
    cluster_deps = list(cluster_token_dependency)

    def _error_response(exc: Exception) -> Any:
        if not isinstance(exc, PlatformUpgradeError):
            raise exc
        envelope = ErrorEnvelope(
            layer=ErrorLayer.CONTROL_PLANE,
            code=exc.code,
            message=exc.message,
            retryable=exc.code in {"PLATFORM_UPGRADE_IN_PROGRESS", "AGENT_UPGRADE_IN_PROGRESS"},
            hint=exc.hint,
        )
        return JSONResponse(status_code=exc.status_code, content=envelope.to_dict())

    def _reject_if_offline() -> Any | None:
        if str(getattr(service, "runtime_mode", "online") or "online").lower() == "offline":
            envelope = ErrorEnvelope(
                layer=ErrorLayer.CONTROL_PLANE,
                code="OFFLINE_MODE_UNSUPPORTED",
                message="Platform upgrade and installer management are disabled in offline analysis mode",
                retryable=False,
            )
            return JSONResponse(status_code=409, content=envelope.to_dict())
        return None

    def _resolve_actor_name(request: Request, x_actor: str | None) -> str:
        principal = getattr(getattr(request, "state", None), "principal", None)
        p_name = str(getattr(principal, "name", "") or "").strip() if principal is not None else ""
        if p_name:
            return p_name
        return str(x_actor or "").strip() or "human"

    @router.get("/v1/system/installer-packages", dependencies=admin_deps)
    def list_installer_packages() -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        return service.list_installer_packages()

    @router.delete("/v1/system/installer-packages/{filename}", dependencies=admin_deps)
    def delete_installer_package(
        filename: str,
        request: Request,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        actor_name = _resolve_actor_name(request, x_actor)
        try:
            return service.delete_installer_package(filename, actor_name=actor_name)
        except Exception as exc:
            return _error_response(exc)

    @router.post("/v1/system/installer-packages/upload", dependencies=admin_deps)
    async def upload_installer_package(
        request: Request,
        filename: str = "",
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        content_length: str | None = Header(default=None, alias="Content-Length"),
    ) -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        target_name = (filename or x_filename or "").strip()
        actor_name = _resolve_actor_name(request, x_actor)
        declared_size: int | None = None
        if content_length is not None and str(content_length).strip().isdigit():
            declared_size = int(str(content_length).strip())
        try:
            return await service.save_installer_package_stream(
                target_name,
                request.stream(),
                actor_name=actor_name,
                content_length=declared_size,
                is_disconnected_fn=request.is_disconnected,
            )
        except Exception as exc:
            return _error_response(exc)

    @router.post("/v1/system/platform-upgrade", dependencies=admin_deps)
    def start_platform_upgrade(
        body: dict[str, Any],
        request: Request,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        actor_name = _resolve_actor_name(request, x_actor)
        try:
            result = service.start_platform_upgrade(body, actor_name=actor_name)
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(status_code=202, content=result)

    @router.post("/v1/system/platform-upgrade/finalize", dependencies=cluster_deps)
    def finalize_platform_upgrade(body: dict[str, Any]) -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        try:
            return service.finalize_platform_upgrade(body)
        except Exception as exc:
            return _error_response(exc)

    @router.get("/v1/system/platform-upgrade/status", dependencies=admin_deps)
    def platform_upgrade_status() -> Any:
        blocked = _reject_if_offline()
        if blocked is not None:
            return blocked
        return service.get_platform_upgrade_status()

    return router
