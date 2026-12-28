"""Node topology ingestion and global inference topology graph routes."""

from __future__ import annotations

from typing import Any

from inferbench.interfaces.control_api.schemas import NodeTopologyReportRequest, model_to_dict
from inferbench.interfaces.control_api.service import ControlPlaneService


def build_topology_router(
    service: ControlPlaneService,
    *,
    auth_dependencies: list[Any],
    admin_dependencies: list[Any] | None = None,
    node_or_admin_dependencies: list[Any] | None = None,
) -> Any:
    from fastapi import APIRouter, HTTPException

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])
    node_or_admin_deps = list(node_or_admin_dependencies if node_or_admin_dependencies is not None else admin_deps)

    @router.post("/v1/nodes/{node_id}/topology", dependencies=node_or_admin_deps)
    def post_node_topology(node_id: str, body: NodeTopologyReportRequest) -> dict[str, Any]:
        try:
            return service.ingest_node_topology(node_id, model_to_dict(body))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/nodes/{node_id}/topology")
    def get_node_topology(node_id: str) -> dict[str, Any]:
        try:
            return service.get_node_topology(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/nodes/{node_id}/topology/refresh", dependencies=admin_deps)
    def refresh_node_topology(node_id: str) -> dict[str, Any]:
        try:
            return service.refresh_node_topology(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/v1/topology/global")
    def get_global_topology() -> dict[str, Any]:
        return service.get_global_topology()

    @router.get("/v1/topology/changes")
    def get_topology_changes(node_id: str | None = None, limit: int = 50) -> dict[str, Any]:
        bounded = max(1, min(200, int(limit)))
        return {"events": service.list_topology_changes(node_id=node_id, limit=bounded)}

    @router.post("/v1/topology/refresh-all", dependencies=admin_deps)
    def refresh_all_topologies() -> dict[str, Any]:
        return service.refresh_all_topologies()

    return router
