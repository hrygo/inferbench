"""Isolated read-only offline fleet snapshot API routes (ALL authenticated users)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import tempfile
from pathlib import Path
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.export import SnapshotImportConflictError, SnapshotImportValidationError
from inferbench.ports.fleet_snapshot import (
    FleetSnapshotConflictError,
    FleetSnapshotValidationError,
    OfflineSnapshotNotFoundError,
)

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB streaming guard


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def build_offline_snapshots_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    def _require_snapshot_control(snapshot: dict[str, Any], request: Request, action: str) -> None:
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "is_admin", False):
            return
        owner = str(snapshot.get("imported_by") or "").strip()
        pname = str(getattr(principal, "name", "") or "").strip()
        if owner and pname and hmac.compare_digest(owner.encode("utf-8"), pname.encode("utf-8")):
            return
        raise HTTPException(
            status_code=403,
            detail=f"Only the snapshot importer ({owner or 'unknown'}) or an administrator may {action} this offline snapshot",
        )

    _UPLOAD_FLUSH_BYTES = 2 * 1024 * 1024  # 2 MiB write buffer to minimize thread-pool hops

    async def _stream_upload_to_tempfile(request: Request, *, prefix: str, limit_detail: str) -> tuple[Path, int, str]:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix=prefix, suffix=".tar.gz", delete=False) as tf:
                tmp_path = Path(tf.name)
                total = 0
                hasher = hashlib.sha256()
                buf = bytearray()
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail=limit_detail)
                    hasher.update(chunk)
                    buf.extend(chunk)
                    if len(buf) >= _UPLOAD_FLUSH_BYTES:
                        payload = bytes(buf)
                        buf.clear()
                        await asyncio.to_thread(tf.write, payload)
                if buf:
                    await asyncio.to_thread(tf.write, bytes(buf))
            return tmp_path, total, hasher.hexdigest()
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    router = APIRouter(dependencies=auth_dependencies)

    @router.post("/v1/offline/import")
    async def import_offline_auto(
        request: Request,
        filename: str = Query(default=""),
        conflict_policy: str = Query(default="skip"),
        display_name: str = Query(default=""),
        source_cluster: str = Query(default=""),
        notes: str = Query(default=""),
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        eff_name = (filename or x_filename or "offline_bundle.tar.gz").strip()
        principal = getattr(request.state, "principal", None)
        imported_by = str(getattr(principal, "name", "") or "human")
        tmp_path: Path | None = None
        try:
            tmp_path, total, archive_sha256 = await _stream_upload_to_tempfile(
                request,
                prefix="ib_offauto_",
                limit_detail="Offline bundle exceeds 1 GiB upload limit",
            )
            if total == 0:
                raise HTTPException(status_code=400, detail="Empty upload payload")
            return await asyncio.to_thread(
                service.fleet_snapshots.import_auto,
                tmp_path,
                imported_by=imported_by,
                actor=_parse_actor(x_actor),
                conflict_policy=conflict_policy,
                display_name=display_name,
                source_cluster=source_cluster,
                notes=notes,
                source_filename=eff_name,
                precomputed_archive_sha256=archive_sha256,
            )
        except (FleetSnapshotConflictError, SnapshotImportConflictError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (FleetSnapshotValidationError, SnapshotImportValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @router.post("/v1/offline-snapshots/import")
    async def import_offline_snapshot(
        request: Request,
        filename: str = Query(default=""),
        conflict_policy: str = Query(default="skip"),
        display_name: str = Query(default=""),
        source_cluster: str = Query(default=""),
        notes: str = Query(default=""),
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        eff_name = (filename or x_filename or "fleet_snapshot.tar.gz").strip()
        principal = getattr(request.state, "principal", None)
        imported_by = str(getattr(principal, "name", "") or "human")
        tmp_path: Path | None = None
        try:
            tmp_path, total, archive_sha256 = await _stream_upload_to_tempfile(
                request,
                prefix="ib_offimp_",
                limit_detail="Offline snapshot archive exceeds 1 GiB upload limit",
            )
            if total == 0:
                raise HTTPException(status_code=400, detail="Empty upload payload")
            return await asyncio.to_thread(
                service.fleet_snapshots.import_archive,
                tmp_path,
                imported_by=imported_by,
                actor=_parse_actor(x_actor),
                conflict_policy=conflict_policy,
                display_name=display_name,
                source_cluster=source_cluster,
                notes=notes,
                source_filename=eff_name,
                precomputed_archive_sha256=archive_sha256,
            )
        except FleetSnapshotConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (FleetSnapshotValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @router.get("/v1/offline-snapshots")
    def list_offline_snapshots() -> dict[str, Any]:
        items = service.fleet_snapshots.list_snapshots()
        return {"data_scope": "offline_snapshot", "readonly": True, "snapshots": items, "count": len(items)}

    @router.get("/v1/offline-snapshots/compare")
    def compare_offline_snapshots(
        left: str = Query(...),
        right: str = Query(...),
    ) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.compare_snapshots(left, right)
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}")
    def get_offline_snapshot(snapshot_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_snapshot(snapshot_id)
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.patch("/v1/offline-snapshots/{snapshot_id}")
    def update_offline_snapshot(
        snapshot_id: str,
        body: dict[str, Any],
        request: Request,
    ) -> dict[str, Any]:
        try:
            snap = service.fleet_snapshots.get_snapshot(snapshot_id)
            _require_snapshot_control(snap, request, "update")
            return service.fleet_snapshots.update_snapshot(
                snapshot_id,
                display_name=body.get("display_name") if "display_name" in body else None,
                notes=body.get("notes") if "notes" in body else None,
            )
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/v1/offline-snapshots/{snapshot_id}")
    def delete_offline_snapshot(
        snapshot_id: str,
        request: Request,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            snap = service.fleet_snapshots.get_snapshot(snapshot_id)
            _require_snapshot_control(snap, request, "delete")
            return service.fleet_snapshots.delete_snapshot(snapshot_id, actor=_parse_actor(x_actor))
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/overview")
    def get_offline_overview(snapshot_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_overview(snapshot_id)
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/nodes")
    def list_offline_nodes(snapshot_id: str) -> dict[str, Any]:
        try:
            nodes = service.fleet_snapshots.list_nodes(snapshot_id)
            return {"data_scope": "offline_snapshot", "snapshot_id": snapshot_id, "readonly": True, "nodes": nodes}
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/nodes/{node_id}/observability")
    def get_offline_node_obs(snapshot_id: str, node_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_node_observability(snapshot_id, node_id)
        except (OfflineSnapshotNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/nodes/{node_id}/telemetry")
    def get_offline_node_telemetry(
        snapshot_id: str,
        node_id: str,
        window: str = Query(default="all"),
        since_ts_ns: int | None = Query(default=None),
        until_ts_ns: int | None = Query(default=None),
        granularity: str = Query(default="auto"),
        limit: int = Query(default=360, ge=10, le=2000),
    ) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.query_node_telemetry(
                snapshot_id,
                node_id,
                window=window,
                since_ts_ns=since_ts_ns,
                until_ts_ns=until_ts_ns,
                granularity=granularity,
                limit=limit,
            )
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/services")
    def list_offline_services(snapshot_id: str) -> dict[str, Any]:
        try:
            svcs = service.fleet_snapshots.list_services(snapshot_id)
            return {"data_scope": "offline_snapshot", "snapshot_id": snapshot_id, "readonly": True, "services": svcs}
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/services/{service_id}")
    def get_offline_service(snapshot_id: str, service_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_service(snapshot_id, service_id)
        except (OfflineSnapshotNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/services/{service_id}/telemetry")
    def get_offline_service_telemetry(
        snapshot_id: str,
        service_id: str,
        window: str = Query(default="all"),
        since_ts_ns: int | None = Query(default=None),
        until_ts_ns: int | None = Query(default=None),
        granularity: str = Query(default="auto"),
        limit: int = Query(default=360, ge=10, le=2000),
    ) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.query_service_telemetry(
                snapshot_id,
                service_id,
                window=window,
                since_ts_ns=since_ts_ns,
                until_ts_ns=until_ts_ns,
                granularity=granularity,
                limit=limit,
            )
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/topology/global")
    def get_offline_global_topology(snapshot_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_global_topology(snapshot_id)
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/topology/changes")
    def get_offline_topology_changes(
        snapshot_id: str,
        node_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            events = service.fleet_snapshots.list_topology_changes(snapshot_id, node_id=node_id, limit=limit)
            return {"data_scope": "offline_snapshot", "snapshot_id": snapshot_id, "readonly": True, "events": events}
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/nodes/{node_id}/topology")
    def get_offline_node_topology(snapshot_id: str, node_id: str) -> dict[str, Any]:
        try:
            return service.fleet_snapshots.get_node_topology(snapshot_id, node_id)
        except (OfflineSnapshotNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/events")
    def list_offline_events(
        snapshot_id: str,
        node_id: str | None = Query(default=None),
        severity: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        try:
            events = service.fleet_snapshots.list_events(snapshot_id, node_id=node_id, severity=severity, limit=limit)
            return {"data_scope": "offline_snapshot", "snapshot_id": snapshot_id, "readonly": True, "events": events}
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/offline-snapshots/{snapshot_id}/linked-experiments")
    def list_offline_linked_experiments(
        snapshot_id: str,
        service_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            items = service.fleet_snapshots.list_linked_experiments(snapshot_id, service_id=service_id)
            cand_ids = [str(item.get("experiment_id") or "") for item in items if item.get("experiment_id")]
            if hasattr(service.repo, "list_existing_experiment_ids"):
                local_ids = service.repo.list_existing_experiment_ids(cand_ids)
            else:
                local_ids = {e.experiment_id for e in service.repo.list_experiments()}
            enriched = [{**item, "exists_locally": str(item.get("experiment_id") or "") in local_ids} for item in items]
            return {
                "data_scope": "offline_snapshot",
                "snapshot_id": snapshot_id,
                "readonly": True,
                "experiments": enriched,
            }
        except OfflineSnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
