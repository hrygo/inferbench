"""REST routes for multi-arm Study lifecycle under /v1/studies."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[misc,assignment]

from inferbench.domain.models import ErrorEnvelope, ErrorLayer
from inferbench.domain.study import ParetoAxisSpec, StudyStatus, StudyTopologyMode, new_study_id
from inferbench.ports.errors import LeaseConflictError, OptimisticLockError


def _parse_actor(raw: str | None) -> str:
    return (raw or "human").strip().lower() or "human"


def _if_match(raw: str) -> int:
    return int(str(raw).strip().strip('"'))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_JOB_LOCK = threading.RLock()


def _lease_ttl(raw: str | None) -> int | None:
    if raw is None:
        return None
    ttl = int(raw)
    if not 5 <= ttl <= 3600:
        raise ValueError("X-Lease-TTL-Seconds must be between 5 and 3600")
    return ttl


def _fail(exc: Exception) -> Any:
    from fastapi import HTTPException

    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, KeyError):
        status, code = 404, "NOT_FOUND"
    elif isinstance(exc, PermissionError):
        status, code = 403, "FORBIDDEN"
    elif isinstance(exc, (OptimisticLockError, LeaseConflictError)):
        status, code = 409, "LEASE_CONFLICT"
    elif isinstance(exc, ValueError):
        status = 400
        msg = str(exc).lower()
        if "spawn" in msg or "rule" in msg:
            code = "UNSAFE_SPAWN_RULE"
        elif "valid waiver" in msg or "waivercode" in msg:
            code = "VALIDATION"
        elif any(k in msg for k in ("comparab", "waiver", "suite_checksum", "suite mismatch")):
            code = "COMPARABILITY_GUARD_BLOCKED"
        elif "fingerprint" in msg or "param drift" in msg:
            code = "PREFLIGHT_PARAM_DRIFT"
        elif "gate0" in msg or "gate-0" in msg or "protocol" in msg:
            code = "GATE0_PROTOCOL_MISMATCH"
        elif "cache" in msg or "flush" in msg:
            code = "CACHE_NOT_FLUSHED"
        else:
            code = "VALIDATION"
    elif "Transport" in type(exc).__name__ or "Timeout" in type(exc).__name__:
        status, code = 503, "NODE_UNAVAILABLE"
    else:
        status, code = 500, "STUDY_OPERATION_FAILED"
    message = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
    layer = (
        ErrorLayer.EXECUTION
        if code in ("PREFLIGHT_PARAM_DRIFT", "GATE0_PROTOCOL_MISMATCH", "CACHE_NOT_FLUSHED")
        else ErrorLayer.VALIDATION
        if code in ("UNSAFE_SPAWN_RULE", "COMPARABILITY_GUARD_BLOCKED", "VALIDATION")
        else ErrorLayer.CONTROL_PLANE
    )
    envelope = ErrorEnvelope(
        layer,
        code,
        message,
        status in (409, 503),
        hint="refresh resource_version and inspect current Study state",
        trace_id="study-" + uuid.uuid4().hex[:12],
    )
    raise HTTPException(status_code=status, detail=envelope.to_dict()) from exc


def _json_body(body: Any) -> dict[str, Any]:
    if body is None:
        return {}
    if isinstance(body, dict):
        return body
    raise ValueError("request body must be a JSON object")


def _pareto_axes(raw: str | None) -> list[ParetoAxisSpec] | None:
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            parsed = parsed.get("pareto_axes", [parsed])
        if not isinstance(parsed, list):
            raise ValueError("pareto_axes must be a JSON list")
        return [
            ParetoAxisSpec.from_dict(x) if isinstance(x, dict) else ParetoAxisSpec(metric=str(x)) for x in parsed
        ]
    except json.JSONDecodeError as err:
        out: list[ParetoAxisSpec] = []
        for item in text.split(","):
            parts = [p.strip() for p in item.split(":") if p.strip()]
            if not parts:
                raise ValueError("pareto_axes must be JSON or metric[:direction] pairs") from err
            if len(parts) == 1:
                out.append(ParetoAxisSpec(metric=parts[0]))
            elif parts[1] in ("maximize", "minimize"):
                out.append(ParetoAxisSpec(metric=parts[0], direction=parts[1]))
            else:
                out.append(ParetoAxisSpec(metric=parts[1], direction=parts[2] if len(parts) > 2 else "maximize"))
        return out


def _find_existing_job(service: Any, study_id: str, action: str, idempotency_key: str | None) -> dict[str, Any] | None:
    if not idempotency_key:
        return None
    for rec in service.repo.list_jobs():
        if (
            str(rec.get("study_id") or "") == study_id
            and rec.get("action") == action
            and str(rec.get("idempotency_key") or "") == idempotency_key
        ):
            return dict(rec)
    return None


def _job_response(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    result = out.get("result")
    if isinstance(result, dict):
        for k, v in result.items():
            out.setdefault(k, v)
    return out


def _run_job(
    service: Any, study_id: str, action: str, idempotency_key: str | None, fn: Any, *,
    actor: str = "human", lease_ttl_sec: int | None = None,
) -> dict[str, Any]:
    with getattr(service, "_lock", _JOB_LOCK):
        prior = _find_existing_job(service, study_id, action, idempotency_key)
        if prior is not None:
            prior["idempotent"] = True
            return _job_response(prior)
        result = fn()
        job_id = new_study_id("STJ")
        rec = {
            "job_id": job_id,
            "study_id": study_id,
            "action": action,
            "experiment_id": "",
            "idempotency_key": str(idempotency_key or ""),
            "actor": actor,
            "lease_ttl_sec": lease_ttl_sec,
            "status": "completed",
            "result": result,
            "created_at": _now(),
            "updated_at": _now(),
        }
        service.repo.upsert_job(job_id, rec, updated_at=_now())
        return _job_response(
            {
                **rec,
                **(
                    {"resource_version": result.get("resource_version")}
                    if isinstance(result, dict) and "resource_version" in result
                    else {}
                ),
            }
        )


def build_studies_router(service: Any, *, auth_dependencies: list[Any], admin_dependencies: list[Any] | None = None) -> Any:
    from fastapi import APIRouter, Body, Header, Query

    router = APIRouter(dependencies=auth_dependencies)
    admin_deps = list(admin_dependencies or [])

    @router.post("/v1/studies", status_code=201, dependencies=admin_deps)
    def create_study(
        request: Request, body: dict[str, Any] = Body(...), x_actor: str | None = Header(default=None, alias="X-Actor")  # noqa: B008
    ) -> dict[str, Any]:
        try:
            principal = getattr(request.state, "principal", None)
            owner = str(getattr(principal, "name", "") or "")
            validate = bool(body.pop("validate", False)) if isinstance(body, dict) else False
            created = service.study_service.create(body, owner_name=owner, validate=validate)
            service._publish_event({"event_type": "study.created", "study_id": created.get("study_id", ""), "actor": _parse_actor(x_actor)})
            return created
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/aggregate", status_code=201, dependencies=admin_deps)
    def aggregate_study(
        request: Request, body: dict[str, Any] = Body(...), x_actor: str | None = Header(default=None, alias="X-Actor")  # noqa: B008
    ) -> dict[str, Any]:
        try:
            principal = getattr(request.state, "principal", None)
            aggregated = service.study_service.aggregate(body, owner_name=str(getattr(principal, "name", "") or ""))
            service._publish_event({"event_type": "study.aggregated", "study_id": aggregated.get("study_id", ""), "actor": _parse_actor(x_actor)})
            return aggregated
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies")
    def list_studies(
        status: str | None = Query(default=None),
        topology_mode: str | None = Query(default=None),
        owner_name: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            st = StudyStatus(status) if status else None
            tm = StudyTopologyMode(topology_mode) if topology_mode else None
            rows = service.study_service.list(status=st, topology_mode=tm, owner_name=owner_name)
            return {"studies": rows, "count": len(rows)}
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies/{study_id}")
    def get_study(study_id: str) -> dict[str, Any]:
        try:
            return service.study_service.get(study_id)
        except Exception as exc:
            _fail(exc)

    @router.patch("/v1/studies/{study_id}", dependencies=admin_deps)
    def patch_study(
        request: Request,
        study_id: str,
        body: dict[str, Any] = Body(...),  # noqa: B008
        if_match: str = Header(..., alias="If-Match"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            patched = service.study_service.patch(study_id, _json_body(body), expected_version=_if_match(if_match))
            service._publish_event({"event_type": "study.patched", "study_id": study_id, "actor": _parse_actor(x_actor)})
            return patched
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/validate")
    def validate_study(study_id: str) -> dict[str, Any]:
        try:
            return service.study_service.validate(study_id)
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/preflight", dependencies=admin_deps)
    def preflight_arm(
        request: Request,
        study_id: str,
        arm_ref: str,
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        dry_run: bool = Query(default=False),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            out = service.study_orchestrator.preflight_arm(
                study_id,
                arm_ref,
                node_ids=list(data.get("node_ids") or []),
                endpoint=str(data.get("endpoint") or ""),
                dry_run=bool(dry_run),
                atoms=data.get("atoms"),
            )
            return out
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/confirm", status_code=202, dependencies=admin_deps)
    def confirm_study(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        x_lease_ttl_seconds: str | None = Header(default=None, alias="X-Lease-TTL-Seconds"),
    ) -> dict[str, Any]:
        try:
            expected = _if_match(if_match)
            data = _json_body(body)
            actor = _parse_actor(x_actor)
            lease_ttl = _lease_ttl(x_lease_ttl_seconds)

            def confirm() -> dict[str, Any]:
                bundle = service.study_repo.get_study(study_id)
                study = bundle.study
                from_status = study.status.value
                pending_gate_kind = study.pending_gate_kind.value
                if study.status == StudyStatus.RUNNING:
                    if study.resource_version != expected:
                        raise OptimisticLockError("study resource_version mismatch")
                    return {"study": study.to_dict(), "resource_version": study.resource_version}
                updates: dict[str, Any] = {}
                if data.get("switch_mode_override"):
                    updates["default_switch_mode"] = data["switch_mode_override"]
                if updates:
                    study = service.study_repo.update_study(study_id, expected_version=expected, updates=updates)
                if study.status == StudyStatus.DRAFT:
                    study = service.study_repo.transition_study(
                        study_id,
                        expected_version=expected if not updates else study.resource_version,
                        new_status=StudyStatus.PREFLIGHT,
                    )
                    study = service.study_repo.transition_study(
                        study_id, expected_version=study.resource_version, new_status=StudyStatus.RUNNING
                    )
                elif study.status == StudyStatus.PREFLIGHT:
                    study = service.study_repo.transition_study(
                        study_id, expected_version=study.resource_version, new_status=StudyStatus.RUNNING
                    )
                else:
                    raise ValueError("confirm requires a DRAFT/PREFLIGHT study")
                service._publish_event(
                    {
                        "event_type": "study.status_changed",
                        "study_id": study_id,
                        "from_status": from_status,
                        "pending_gate_kind": pending_gate_kind,
                        "to_status": "RUNNING",
                        "resource_version": study.resource_version,
                        "actor": actor,
                        "lease_ttl_sec": lease_ttl,
                    }
                )
                return {"study": study.to_dict(), "resource_version": study.resource_version, "status": "RUNNING"}

            return _run_job(service, study_id, "confirm", idempotency_key, confirm, actor=actor, lease_ttl_sec=lease_ttl)
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/resume", status_code=202, dependencies=admin_deps)
    def resume_study(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
        x_lease_ttl_seconds: str | None = Header(default=None, alias="X-Lease-TTL-Seconds"),
    ) -> dict[str, Any]:
        try:
            expected = _if_match(if_match)
            data = _json_body(body)
            actor = _parse_actor(x_actor)
            lease_ttl = _lease_ttl(x_lease_ttl_seconds)

            def do_resume() -> dict[str, Any]:
                study = service.study_orchestrator.resume(
                    study_id,
                    expected_version=expected,
                    token=data.get("token") or request.headers.get("X-Gate-Token"),
                    approved_wave_arms=data.get("approved_wave_arms"),
                    target_arm_ref=data.get("target_arm_ref"),
                    switch_mode_override=data.get("switch_mode_override"),
                    actor_name=actor,
                )
                return {
                    "study": study.to_dict(),
                    "resource_version": study.resource_version,
                    "status": study.status.value,
                }

            return _run_job(service, study_id, "resume", idempotency_key, do_resume, actor=actor, lease_ttl_sec=lease_ttl)
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/retry", status_code=202, dependencies=admin_deps)
    def retry_arm(
        study_id: str,
        arm_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            expected = _if_match(if_match)
            actor = _parse_actor(x_actor)
            return _run_job(
                service,
                study_id,
                "retry:" + arm_ref,
                idempotency_key,
                lambda: service.study_orchestrator.retry_arm(study_id, arm_ref, expected_version=expected, actor_name=actor),
                actor=actor,
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/skip", dependencies=admin_deps)
    def skip_arm(
        study_id: str,
        arm_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            return service.study_orchestrator.skip_arm(
                study_id,
                arm_ref,
                expected_version=_if_match(if_match),
                reason=str(_json_body(body).get("reason") or ""),
                actor_name=_parse_actor(x_actor),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/abort", dependencies=admin_deps)
    def abort_study(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            return service.study_orchestrator.abort_study(
                study_id,
                expected_version=_if_match(if_match),
                reason=str(_json_body(body).get("reason") or ""),
                actor_name=_parse_actor(x_actor),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/waivers", dependencies=admin_deps)
    def record_waiver(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            return service.study_orchestrator.record_waiver(
                study_id,
                arm_ref=data.get("arm_ref"),
                waiver_code=str(data.get("waiver_code") or ""),
                reason=str(data.get("reason") or ""),
                actor_name=_parse_actor(x_actor),
                auto_resume=bool(data.get("auto_resume", False)),
                expected_version=_if_match(if_match),
            )
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies/{study_id}/waivers")
    def list_waivers(study_id: str) -> dict[str, Any]:
        try:
            waivers = service.study_repo.list_waivers(study_id)
            return {"waivers": [w.to_dict() if hasattr(w, "to_dict") else w for w in waivers], "count": len(waivers)}
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies/{study_id}/scorecard")
    def scorecard(
        study_id: str,
        baseline_arm_ref: str | None = Query(default=None),
        stage_filter: str | None = Query(default=None),
        pareto_axes: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            return service.study_service.scorecard(
                study_id,
                baseline_arm_ref=baseline_arm_ref,
                stage_filter=stage_filter,
                pareto_axes=_pareto_axes(pareto_axes),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/tracks/{track_ref}/select-winner", dependencies=admin_deps)
    def select_winner(
        study_id: str,
        track_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            selected = service.study_service.select_winner(
                study_id,
                track_ref,
                winner_arm_refs=list(data.get("winner_arm_refs") or []),
                expected_version=_if_match(if_match),
                final_verdict_type=data.get("final_verdict_type"),
                routing_split_policy=data.get("routing_split_policy"),
                reason=str(data.get("reason") or ""),
            )
            service._publish_event({"event_type": "study.winner_selected", "study_id": study_id, "track_ref": track_ref, "actor": _parse_actor(x_actor)})
            return selected
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/finals", status_code=202, dependencies=admin_deps)
    def finals(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            expected = _if_match(if_match)
            actor = _parse_actor(x_actor)
            return _run_job(
                service,
                study_id,
                "finals",
                idempotency_key,
                lambda: service.study_service.assemble_finals(study_id, expected_version=expected, actor_name=actor),
                actor=actor,
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/s4", status_code=202, dependencies=admin_deps)
    def start_s4(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            arm_ref = str(data.get("arm_ref") or "")
            if not arm_ref:
                raise ValueError("arm_ref is required")
            expected = _if_match(if_match)
            actor = _parse_actor(x_actor)
            return _run_job(
                service,
                study_id,
                "s4",
                idempotency_key,
                lambda: service.study_orchestrator.trigger_s4(study_id, arm_ref, expected_version=expected, actor_name=actor),
                actor=actor,
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/promote", dependencies=admin_deps)
    def promote_study(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            expected = _if_match(if_match)

            def promote() -> dict[str, Any]:
                bundle = service.study_repo.get_study(study_id)
                updates: dict[str, Any] = {}
                refs = data.get("winner_arm_refs") or []
                if refs:
                    ids = []
                    for ref in refs:
                        arm = bundle.find_arm(str(ref))
                        if arm is None:
                            raise KeyError(ref)
                        ids.append(arm.arm_id)
                    updates["winner_arm_ids"] = ids
                ref = data.get("rollback_baseline_arm_ref")
                if ref:
                    arm = bundle.find_arm(str(ref))
                    if arm is None:
                        raise KeyError(ref)
                    updates["rollback_baseline_arm_id"] = arm.arm_id
                return service.study_publication.promote(
                    study_id,
                    expected_version=expected,
                    phase=str(data.get("phase") or "all"),
                    idempotency_key=str(idempotency_key or ""),
                    supersedes_summary_sha256=data.get("supersedes_summary_sha256"),
                    actor=_parse_actor(x_actor),
                    updates=updates,
                )

            result = promote()
            if result.get("ok") is False:
                from fastapi import HTTPException

                publish_result = result.get("publish_result")
                upstream = int(publish_result.get("http_status") or 0) if isinstance(publish_result, dict) else 0
                status = upstream if 400 <= upstream < 500 and upstream not in (401, 403) else 502
                envelope = ErrorEnvelope(
                    ErrorLayer.EXECUTION,
                    "STUDY_PUBLICATION_FAILED",
                    str(result.get("error") or "study publication failed"),
                    status >= 500,
                    hint="inspect publication_status and retry with the same Idempotency-Key",
                    trace_id="study-" + uuid.uuid4().hex[:12],
                )
                raise HTTPException(status_code=status, detail=envelope.to_dict())
            return result
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/rollback", dependencies=admin_deps)
    def rollback_study(
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            return service.study_publication.rollback(
                study_id,
                expected_version=_if_match(if_match),
                reason=str(data.get("reason") or ""),
                actor=_parse_actor(x_actor),
            )
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies/{study_id}/arms/{arm_ref}/trace")
    def arm_trace(study_id: str, arm_ref: str) -> dict[str, Any]:
        try:
            bundle = service.study_repo.get_study(study_id)
            arm = bundle.find_arm(arm_ref)
            if arm is None:
                raise KeyError(arm_ref)
            runs = [r.to_dict() if hasattr(r, "to_dict") else vars(r) for r in bundle.arm_runs_for(arm.arm_id)]
            return {
                "study_id": study_id,
                "arm": arm.to_dict(),
                "runs": runs,
                "trace_route": f"/v1/studies/{study_id}/arms/{arm.arm_id}/trace",
                "forbidden_bodies_omitted": True,
            }
        except Exception as exc:
            _fail(exc)

    return router
