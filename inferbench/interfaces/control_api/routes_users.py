"""Authenticated identity and admin user-management routes for Control Plane FastAPI."""

from __future__ import annotations

from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.interfaces.control_api.service import ControlPlaneService


def build_users_router(
    service: ControlPlaneService,
    *,
    auth_dependencies: list[Any],
    admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, HTTPException

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])

    @router.get("/v1/me")
    def get_me(request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return principal.to_public_dict()

    @router.get("/v1/users", dependencies=admin_deps)
    def list_users() -> dict[str, Any]:
        return {"users": service.list_users()}

    @router.post("/v1/users", dependencies=admin_deps)
    def create_user(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        name = str(payload.get("name") or "").strip()
        note = str(payload.get("note") or "").strip()
        delivery = str(payload.get("delivery") or "inline").strip().lower()
        try:
            return service.create_user(name=name, note=note, delivery=delivery, actor=principal)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/users/{user_id}/rotate-token", dependencies=admin_deps)
    def rotate_user_token(user_id: str, request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.rotate_user_token(user_id, actor=principal)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/users/{user_id}/disable", dependencies=admin_deps)
    def disable_user(user_id: str, request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.disable_user(user_id, actor=principal)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/users/{user_id}/enable", dependencies=admin_deps)
    def enable_user(user_id: str, request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.enable_user(user_id, actor=principal)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/v1/users/{user_id}", dependencies=admin_deps)
    def delete_user(user_id: str, request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        try:
            return service.delete_user(user_id, actor=principal)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
