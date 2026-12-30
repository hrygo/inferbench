"""Unified /v1/mirrors/* HTTP routes for mirror export, Upload-Once import, batches, and instance metrics."""

from __future__ import annotations

import csv
import hashlib
import io
from pathlib import Path
from typing import Any

try:
    from fastapi import Request, Response  # type: ignore[import-not-found]
    from fastapi.responses import FileResponse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any
    Response = Any
    FileResponse = Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.control_api.schemas import (
    MirrorExportCreateRequest,
    MirrorImportCommitRequest,
    model_to_dict,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.export import (
    MirrorArchiveTooLargeError,
    MirrorConflictError,
    MirrorStageBusyError,
    MirrorStageGoneError,
    MirrorValidationError,
    SecretLeakBlockedError,
)


def _parse_actor(raw: str | None) -> ActorKind:
    if not raw:
        return ActorKind.HUMAN
    try:
        return ActorKind(raw.lower())
    except ValueError:
        return ActorKind.HUMAN


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_mirrors_router(service: ControlPlaneService, *, auth_dependencies: list[Any]) -> Any:
    from fastapi import APIRouter, Header, HTTPException, Query

    router = APIRouter(dependencies=auth_dependencies)

    def _require_batch_control(request: Request, batch_id: str, action: str) -> None:
        principal = getattr(request.state, "principal", None)
        if principal is None or getattr(principal, "is_admin", False):
            return
        try:
            batch = service.get_mirror_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        owner = str(batch.get("owner") or batch.get("imported_by") or "").strip()
        pname = str(getattr(principal, "name", "") or "").strip()
        if owner and pname and owner == pname:
            return
        raise HTTPException(status_code=403, detail=f"Only the mirror importer or an administrator may {action} this mirror batch")

    @router.get("/v1/mirrors")
    def list_mirrors(
        kind: str = Query(default="all"),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        try:
            return service.list_mirrors(kind=kind, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/mirrors/export")
    def create_mirror_export(
        body: MirrorExportCreateRequest | None = None,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        async_mode: bool = Query(default=False, alias="async"),
    ) -> dict[str, Any]:
        payload = model_to_dict(body)
        actor = _parse_actor(x_actor)
        try:
            if bool(payload.get("dry_run")):
                return service.preview_mirror_export(payload)
            if async_mode:
                return service.create_mirror_export_async(payload, actor=actor)
            return service.create_mirror_export(payload, actor=actor)
        except SecretLeakBlockedError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": exc.error_code, "message": str(exc), "hits": list(exc.hits)},
            ) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (MirrorValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _get_export_impl(export_id: str) -> dict[str, Any]:
        try:
            rec = service.get_mirror_export(export_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        out = dict(rec)
        out.setdefault("stage_label", str(out.get("stage") or ""))
        if out.get("status") == "completed":
            exports_root = service.exports_dir.resolve()
            raw_archive = str(out.get("archive_path") or "")
            target = Path(raw_archive).resolve() if raw_archive else None
            if target is not None and target.is_relative_to(exports_root) and not target.is_file():
                out = dict(service.expire_missing_mirror_export(export_id))
                out.setdefault("stage_label", str(out.get("stage") or ""))
                out.pop("download_url", None)
            elif raw_archive == "":
                out = dict(service.expire_missing_mirror_export(export_id))
                out.setdefault("stage_label", str(out.get("stage") or ""))
                out.pop("download_url", None)
            else:
                out.setdefault("download_url", f"/v1/mirrors/exports/{export_id}/download")
        else:
            out.pop("download_url", None)
        return out

    def _download_export_impl(export_id: str) -> FileResponse:
        try:
            rec = service.get_mirror_export(export_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        status = str(rec.get("status") or "")
        if status == "expired":
            raise HTTPException(status_code=410, detail=f"Mirror export expired and archive reclaimed: {export_id}")
        if status != "completed":
            raise HTTPException(status_code=409, detail=f"Mirror export not ready: {status}")
        exports_root = service.exports_dir.resolve()
        raw_archive = str(rec.get("archive_path") or "")
        if not raw_archive:
            service.expire_missing_mirror_export(export_id)
            raise HTTPException(status_code=410, detail=f"Mirror export expired and archive reclaimed: {export_id}")
        target = Path(raw_archive).resolve()
        if not target.is_relative_to(exports_root):
            raise HTTPException(status_code=404, detail="Mirror archive not found on disk")
        if not target.is_file():
            service.expire_missing_mirror_export(export_id)
            raise HTTPException(status_code=410, detail=f"Mirror export expired and archive reclaimed: {export_id}")
        sha = str(rec.get("sha256") or "") or _file_sha256(target)
        return FileResponse(
            path=str(target),
            filename=rec["filename"],
            media_type="application/gzip",
            headers={"X-Mirror-SHA256": sha},
        )

    @router.get("/v1/mirrors/exports/{export_id}")
    def get_mirror_export_plural(export_id: str) -> dict[str, Any]:
        return _get_export_impl(export_id)

    @router.get("/v1/mirrors/export/{export_id}")
    def get_mirror_export(export_id: str) -> dict[str, Any]:
        return _get_export_impl(export_id)

    @router.get("/v1/mirrors/exports/{export_id}/download")
    def download_mirror_export_plural(export_id: str) -> FileResponse:
        return _download_export_impl(export_id)

    @router.get("/v1/mirrors/export/{export_id}/download")
    def download_mirror_export(export_id: str) -> FileResponse:
        return _download_export_impl(export_id)

    @router.post("/v1/mirrors/import/stage")
    async def stage_mirror_import(
        request: Request,
        filename: str = Query(default=""),
        export_id: str | None = Query(default=None),
        x_filename: str | None = Header(default=None, alias="X-Filename"),
        content_length: str | None = Header(default=None, alias="Content-Length"),
    ) -> dict[str, Any]:
        if export_id:
            try:
                return await service.stage_mirror_from_export(str(export_id).strip())
            except MirrorStageGoneError as exc:
                raise HTTPException(status_code=410, detail=str(exc)) from exc
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except (MirrorValidationError, ValueError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail={"code": getattr(exc, "error_code", "MIRROR_VALIDATION_FAILED"), "message": str(exc)},
                ) from exc
        eff_name = (filename or x_filename or "mirror.tar.gz").strip()
        try:
            declared_len = int(content_length) if content_length else None
        except ValueError:
            declared_len = None
        try:
            return await service.stage_mirror_stream(
                request.stream(),
                filename=eff_name,
                content_length=declared_len,
            )
        except MirrorArchiveTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (MirrorValidationError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": getattr(exc, "error_code", "MIRROR_VALIDATION_FAILED"), "message": str(exc)},
            ) from exc

    @router.post("/v1/mirrors/import/commit")
    def commit_mirror_import(
        body: MirrorImportCommitRequest,
        request: Request,
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        payload = model_to_dict(body)
        principal = getattr(request.state, "principal", None)
        imported_by = str(getattr(principal, "name", "") or "").strip() or _parse_actor(x_actor).value
        try:
            return service.commit_mirror_staged(
                str(payload.get("staged_token") or ""),
                conflict_policy=str(payload.get("conflict_policy") or "skip"),
                actor=_parse_actor(x_actor),
                imported_by=imported_by,
            )
        except MirrorStageGoneError as exc:
            raise HTTPException(status_code=410, detail=str(exc)) from exc
        except (MirrorConflictError, MirrorStageBusyError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (MirrorValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/v1/mirrors/import/stage/{staged_token}", status_code=204)
    def delete_mirror_stage(staged_token: str) -> Response:
        try:
            service.delete_mirror_stage(staged_token)
            return Response(status_code=204)
        except MirrorStageBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches")
    def list_mirror_batches(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return service.list_mirror_batches(limit=limit, offset=offset)

    @router.get("/v1/mirrors/batches/{batch_id}")
    def get_mirror_batch(batch_id: str) -> dict[str, Any]:
        try:
            return service.get_mirror_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/mirrors/batches/{batch_id}/activate")
    def activate_mirror_batch(batch_id: str, request: Request) -> dict[str, Any]:
        _require_batch_control(request, batch_id, "activate")
        try:
            return service.activate_mirror_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/v1/mirrors/batches/{batch_id}")
    def delete_mirror_batch(batch_id: str, request: Request) -> dict[str, Any]:
        _require_batch_control(request, batch_id, "delete")
        try:
            return service.delete_mirror_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/metrics/instances")
    def query_mirror_instance_metrics(
        batch_id: str,
        service_id: str | None = Query(default=None),
        role: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
        q: str | None = Query(default=None),
        sort: str | None = Query(default=None),
        sort_by: str = Query(default="output_tok_s_avg"),
        sort_dir: str = Query(default="desc"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        fmt: str = Query(default="json", alias="format"),
    ) -> Any:
        try:
            data = service.query_mirror_instance_metrics(
                batch_id,
                service_id=service_id,
                role=role,
                node_id=node_id,
                q=q,
                sort=sort,
                sort_by=sort_by,
                sort_dir=sort_dir,
                page=page,
                page_size=page_size,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if str(fmt or "json").strip().lower() == "csv":
            rows = data.get("items") or []
            buf = io.StringIO()
            fieldnames = list(rows[0].keys()) if rows else ["service_id", "instance_id", "node_id", "role"]
            writer = csv.DictWriter(buf, fieldnames=fieldnames)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
            return Response(
                content=buf.getvalue(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{batch_id}_instances.csv"'},
            )
        return data

    @router.get("/v1/mirrors/batches/{batch_id}/metrics/instances/series")
    def query_mirror_instance_series(
        batch_id: str,
        instance_id: str = Query(..., min_length=1),
        service_id: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
        role: str | None = Query(default=None),
        from_ns: int | None = Query(default=None),
        to_ns: int | None = Query(default=None),
        max_points: int = Query(default=300, ge=1, le=1000),
    ) -> dict[str, Any]:
        try:
            return service.query_mirror_instance_series(
                batch_id,
                instance_id,
                service_id=service_id,
                node_id=node_id,
                role=role,
                from_ns=from_ns,
                to_ns=to_ns,
                max_points=max_points,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id:path}/series")
    def query_mirror_instance_series_compat(
        batch_id: str,
        instance_id: str,
        service_id: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
        role: str | None = Query(default=None),
        from_ns: int | None = Query(default=None),
        to_ns: int | None = Query(default=None),
        max_points: int = Query(default=300, ge=1, le=1000),
    ) -> dict[str, Any]:
        try:
            return service.query_mirror_instance_series(
                batch_id,
                instance_id,
                service_id=service_id,
                node_id=node_id,
                role=role,
                from_ns=from_ns,
                to_ns=to_ns,
                max_points=max_points,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


    @router.get("/v1/mirrors/compare")
    def compare_mirror_batches(left: str = Query(...), right: str = Query(...)) -> dict[str, Any]:
        try:
            return service.compare_mirror_batches(left, right)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/overview")
    def get_mirror_overview(batch_id: str) -> dict[str, Any]:
        try:
            return service.mirror_overview(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/nodes")
    def list_mirror_nodes(batch_id: str) -> dict[str, Any]:
        try:
            nodes = service.mirror_nodes(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "nodes": nodes, "count": len(nodes)}

    @router.get("/v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability")
    def get_mirror_node_obs(batch_id: str, node_id: str) -> dict[str, Any]:
        try:
            return service.mirror_node_observability(batch_id, node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/nodes/{node_id}/telemetry")
    def get_mirror_node_telemetry(
        batch_id: str,
        node_id: str,
        window: str = Query(default="all"),
        since_ts_ns: int | None = Query(default=None),
        until_ts_ns: int | None = Query(default=None),
        granularity: str = Query(default="auto"),
        limit: int = Query(default=360, ge=1, le=2000),
    ) -> dict[str, Any]:
        try:
            return service.mirror_node_telemetry(
                batch_id, node_id, window=window, since_ts_ns=since_ts_ns,
                until_ts_ns=until_ts_ns, granularity=granularity, limit=limit,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/services")
    def list_mirror_services(batch_id: str) -> dict[str, Any]:
        try:
            services = service.mirror_services(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "services": services, "count": len(services)}

    @router.get("/v1/mirrors/batches/{batch_id}/services/{service_id}")
    def get_mirror_service(batch_id: str, service_id: str) -> dict[str, Any]:
        try:
            return service.mirror_service(batch_id, service_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/services/{service_id}/telemetry")
    def get_mirror_service_telemetry(
        batch_id: str,
        service_id: str,
        window: str = Query(default="all"),
        since_ts_ns: int | None = Query(default=None),
        until_ts_ns: int | None = Query(default=None),
        granularity: str = Query(default="auto"),
        limit: int = Query(default=360, ge=1, le=2000),
    ) -> dict[str, Any]:
        try:
            return service.mirror_service_telemetry(
                batch_id, service_id, window=window, since_ts_ns=since_ts_ns,
                until_ts_ns=until_ts_ns, granularity=granularity, limit=limit,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/topology/global")
    def get_mirror_global_topology(batch_id: str) -> dict[str, Any]:
        try:
            return service.mirror_global_topology(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/nodes/{node_id}/topology")
    def get_mirror_node_topology(batch_id: str, node_id: str) -> dict[str, Any]:
        try:
            return service.mirror_node_topology(batch_id, node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/topology/changes")
    def get_mirror_topology_changes(
        batch_id: str,
        node_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            events = service.mirror_topology_changes(batch_id, node_id=node_id, limit=limit)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "data_scope": "offline_mirror",
            "readonly": True,
            "batch_id": batch_id,
            "changes": events,
            "events": events,
            "count": len(events),
        }

    @router.get("/v1/mirrors/batches/{batch_id}/events")
    def list_mirror_events(
        batch_id: str,
        node_id: str | None = Query(default=None),
        severity: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        try:
            events = service.mirror_events(batch_id, node_id=node_id, severity=severity, limit=limit)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "events": events, "count": len(events)}

    @router.get("/v1/mirrors/batches/{batch_id}/linked-experiments")
    def list_mirror_linked_experiments(
        batch_id: str,
        service_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            items = service.mirror_linked_experiments(batch_id, service_id=service_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            local_ids = {
                str(e.experiment_id)
                for e in service.repo.list_experiments()
                if str(e.experiment_id) in {str(i.get("experiment_id") or "") for i in items}
            }
        except Exception:
            local_ids = set()
        enriched = [{**item, "exists_locally": str(item.get("experiment_id") or "") in local_ids} for item in items]
        return {
            "data_scope": "offline_mirror",
            "readonly": True,
            "batch_id": batch_id,
            "experiments": enriched,
            "count": len(enriched),
        }


    @router.get("/v1/mirrors/batches/{batch_id}/studies")
    def list_mirror_studies(batch_id: str) -> dict[str, Any]:
        try:
            items = service.mirror_studies(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "studies": items, "count": len(items)}

    @router.get("/v1/mirrors/batches/{batch_id}/studies/{study_id}")
    def get_mirror_study(batch_id: str, study_id: str) -> dict[str, Any]:
        try:
            return service.mirror_study(batch_id, study_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard")
    def get_mirror_study_scorecard(
        batch_id: str,
        study_id: str,
        baseline_arm_ref: str | None = Query(default=None),
        stage_filter: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            return service.mirror_study_scorecard(
                batch_id, study_id, baseline_arm_ref=baseline_arm_ref, stage_filter=stage_filter
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
