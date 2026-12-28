"""REST API routes for logical InferenceService CRUD and topology sync."""

from __future__ import annotations

from typing import Any

from inferbench.application.cache_cleanup import CacheCleanupLeaseConflictError
from inferbench.interfaces.control_api.schemas import FlushCacheRequest, model_to_dict
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.services import ServiceConflictError


def build_services_router(
    service: ControlPlaneService,
    *,
    auth_dependencies: list[Any],
    admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, Header, HTTPException

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])

    @router.get("/v1/services")
    def list_services(
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any]:
        items = service.list_services(
            source=source,
            target_kind=target_kind,
            status=status,
            node_id=node_id,
        )
        return {"services": items, "count": len(items)}

    @router.post("/v1/services/sync", dependencies=admin_deps)
    def sync_services() -> dict[str, Any]:
        return service.sync_services_from_topology()

    @router.post("/v1/services/{service_id}/rediscover", dependencies=admin_deps)
    @router.post("/api/v1/services/{service_id}/rediscover", dependencies=admin_deps)
    def rediscover_service(service_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            api_key = str((body or {}).get("api_key") or "").strip()
            return service.rediscover_service(service_id, api_key=api_key)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ServiceConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/v1/services/{service_id}")
    def get_service(service_id: str) -> dict[str, Any]:
        try:
            return service.get_service(service_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/services", status_code=201, dependencies=admin_deps)
    def create_service(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.create_service(body)
        except ServiceConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.patch("/v1/services/{service_id}", dependencies=admin_deps)
    def update_service(service_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.update_service(service_id, body)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ServiceConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/v1/services/{service_id}/flush-cache")
    def flush_service_cache(
        service_id: str,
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
            return service.flush_service_cache(service_id, model_to_dict(body), actor=actor)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CacheCleanupLeaseConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/v1/services/{service_id}", dependencies=admin_deps)
    def delete_service(service_id: str) -> dict[str, Any]:
        try:
            return service.delete_service(service_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ServiceConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return router
