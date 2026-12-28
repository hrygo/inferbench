"""REST routes for multi-arm Study lifecycle under /v1/studies."""

from __future__ import annotations

import hashlib
import hmac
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
from inferbench.ports.errors import LeaseConflictError, NodeDrainingError, OptimisticLockError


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
    elif isinstance(exc, NodeDrainingError):
        status, code = 409, "NODE_DRAINING"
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


def _request_fingerprint(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _run_job(
    service: Any, study_id: str, action: str, idempotency_key: str | None, fn: Any, *,
    actor: str = "human", lease_ttl_sec: int | None = None, precheck: Any = None, request_fingerprint: str = "",
) -> dict[str, Any]:
    job_id = new_study_id("STJ")
    now = _now()
    rec: dict[str, Any] = {
        "job_id": job_id, "study_id": study_id, "action": action, "experiment_id": "",
        "idempotency_key": str(idempotency_key or ""), "actor": actor, "lease_ttl_sec": lease_ttl_sec,
        "status": "queued", "result": None, "error": None, "created_at": now, "updated_at": now,
    }
    def persist(record: dict[str, Any]) -> None:
        record["updated_at"] = _now()
        service.repo.upsert_job(job_id, record, updated_at=record["updated_at"])
        cache = getattr(service, "_jobs", None)
        if isinstance(cache, dict):
            cache[job_id] = dict(record)
    def execute() -> None:
        rec.update(status="running")
        persist(rec)
        try:
            result = fn()
            rec.update(status="completed", result=result)
        except Exception as exc:
            from inferbench.domain.policies import redact_text
            rec.update(status="failed", error=redact_text(f"{type(exc).__name__}: {exc}"))
        persist(rec)
    with getattr(service, "_lock", _JOB_LOCK):
        prior = _find_existing_job(service, study_id, action, idempotency_key)
        if prior is not None:
            stored_fp = str(prior.get("request_fingerprint") or "")
            if request_fingerprint and stored_fp and stored_fp != request_fingerprint:
                raise ValueError("Idempotency-Key was reused with a different request body or If-Match")
            prior["idempotent"] = True
            return _job_response(prior)
        if precheck is not None:
            precheck()
        if request_fingerprint:
            rec["request_fingerprint"] = request_fingerprint
        persist(rec)
        submitted = dict(rec)
    threading.Thread(target=execute, name=f"inferbench-{job_id}", daemon=True).start()
    return _job_response(submitted)


def _require_study_control(service: Any, study_id: str, request: Request, *, action: str) -> None:
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "is_admin", False):
        return
    bundle = service.study_repo.get_study(study_id)
    owner = str(bundle.study.owner_name or "").strip()
    caller = str(getattr(principal, "name", "") or "").strip()
    if owner and caller and hmac.compare_digest(owner.encode("utf-8"), caller.encode("utf-8")):
        return
    raise PermissionError(
        f"Only the study owner ({owner or 'unknown'}) or an administrator may {action} this study"
    )


def build_studies_router(service: Any, *, auth_dependencies: list[Any], admin_dependencies: list[Any] | None = None) -> Any:
    from fastapi import APIRouter, Body, Header, Query

    _ = admin_dependencies
    router = APIRouter(dependencies=auth_dependencies)

    @router.post("/v1/studies", status_code=201)
    def create_study(
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
        validate: bool = Query(default=False),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            principal = getattr(request.state, "principal", None)
            owner = str(getattr(principal, "name", "") or "")
            data = dict(_json_body(body))
            raw_spec = data.get("spec") if isinstance(data.get("spec"), dict) else data
            raw_status = str((raw_spec or {}).get("status") or "").strip().upper()
            if raw_status and raw_status != StudyStatus.DRAFT.value:
                raise ValueError("new studies created via API must start in DRAFT status")
            should_validate = bool(validate or data.pop("validate", False))
            created = service.study_service.create(data, owner_name=owner, validate=should_validate)
            service._publish_event({"event_type": "study.created", "study_id": created.get("study_id", ""), "actor": _parse_actor(x_actor)})
            return created
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/aggregate", status_code=201)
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

    @router.patch("/v1/studies/{study_id}")
    def patch_study(
        request: Request,
        study_id: str,
        body: dict[str, Any] = Body(...),  # noqa: B008
        if_match: str = Header(..., alias="If-Match"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="update")
            updates = _json_body(body)
            principal = getattr(request.state, "principal", None)
            if "owner_name" in updates and principal is not None and not getattr(principal, "is_admin", False):
                raise PermissionError("Only an administrator may reassign study ownership")
            patched = service.study_service.patch(study_id, updates, expected_version=_if_match(if_match))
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

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/preflight")
    def preflight_arm(
        request: Request,
        study_id: str,
        arm_ref: str,
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        dry_run: bool = Query(default=False),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="preflight")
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

    @router.post("/v1/studies/{study_id}/confirm", status_code=202)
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
            _require_study_control(service, study_id, request, action="confirm")
            expected = _if_match(if_match)
            data = _json_body(body)
            actor = _parse_actor(x_actor)
            lease_ttl = _lease_ttl(x_lease_ttl_seconds)

            def confirm() -> dict[str, Any]:
                bundle = service.study_repo.get_study(study_id)
                study = bundle.study
                watcher = getattr(service, "study_gate_watcher", None)
                if watcher is not None:
                    watcher.set_auto_resume(study_id, bool(data.get("auto_resume_if_idle", False)))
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

            def preconfirm() -> None:
                bundle = service.study_repo.get_study(study_id)
                cur = bundle.study
                if cur.status == StudyStatus.RUNNING:
                    if cur.resource_version != expected:
                        raise OptimisticLockError("study resource_version mismatch")
                    return
                if cur.status not in (StudyStatus.DRAFT, StudyStatus.PREFLIGHT):
                    raise ValueError("confirm requires a DRAFT/PREFLIGHT study")
                if cur.resource_version != expected:
                    raise OptimisticLockError("study resource_version mismatch")

            return _run_job(service, study_id, "confirm", idempotency_key, confirm, actor=actor, lease_ttl_sec=lease_ttl, precheck=preconfirm,
                            request_fingerprint=_request_fingerprint({"if_match": expected, "body": data, "actor": actor}))
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/resume", status_code=202)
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
            _require_study_control(service, study_id, request, action="resume")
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
                watcher = getattr(service, "study_gate_watcher", None)
                if watcher is not None:
                    watcher.set_auto_resume(study_id, False)
                    watcher.resume_polling(study_id)
                return {
                    "study": study.to_dict(),
                    "resource_version": study.resource_version,
                    "status": study.status.value,
                }

            def preresume() -> None:
                from inferbench.domain.study import PendingGateKind

                bundle = service.study_repo.get_study(study_id)
                cur = bundle.study
                if cur.status != StudyStatus.WAITING_GATE:
                    raise ValueError("study is not WAITING_GATE")
                if cur.resource_version != expected:
                    raise OptimisticLockError("study resource_version mismatch")
                token = data.get("token") or request.headers.get("X-Gate-Token")
                if cur.pending_gate_kind == PendingGateKind.ARM_SWITCH:
                    arm = bundle.find_arm(data.get("target_arm_ref") or cur.pending_target_id or "")
                    if arm is None:
                        raise KeyError(data.get("target_arm_ref") or cur.pending_target_id or "")
                    if not token or not cur.gate_token_hash:
                        raise PermissionError("gate_token required for arm switch gate")
                    fp = str((arm.preflight_report or {}).get("_gate_expected_fingerprint_hash", ""))
                    if not service.study_orchestrator.verify_gate_token(
                        token, study_id=study_id, arm_id=arm.arm_id, stored_hash=cur.gate_token_hash, expected_fingerprint_hash=fp,
                    ):
                        raise PermissionError("invalid or expired gate_token")
                elif cur.pending_gate_kind == PendingGateKind.WAIVER_REQUIRED:
                    target = {a.arm_id for a in bundle.arms if a.wave_id == cur.pending_target_id}
                    if not any(w.arm_id is None or w.arm_id in target for w in bundle.waivers):
                        raise PermissionError("a waiver scoped to the pending target is required before resuming this gate")
                elif cur.pending_gate_kind == PendingGateKind.WAVE_APPROVAL:
                    if not any(a.wave_id == cur.pending_target_id for a in bundle.arms) and not data.get("approved_wave_arms"):
                        raise ValueError("approved_wave_arms is required for an empty proposed wave")

            return _run_job(service, study_id, "resume", idempotency_key, do_resume, actor=actor, lease_ttl_sec=lease_ttl, precheck=preresume,
                            request_fingerprint=_request_fingerprint({"if_match": expected, "body": data, "actor": actor, "token": data.get("token") or request.headers.get("X-Gate-Token")}))
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/retry", status_code=202)
    def retry_arm(
        request: Request,
        study_id: str,
        arm_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="retry")
            expected = _if_match(if_match)
            actor = _parse_actor(x_actor)
            return _run_job(
                service,
                study_id,
                "retry:" + arm_ref,
                idempotency_key,
                lambda: service.study_orchestrator.retry_arm(study_id, arm_ref, expected_version=expected, actor_name=actor),
                actor=actor,
                request_fingerprint=_request_fingerprint({"if_match": expected, "arm_ref": arm_ref, "actor": actor}),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/arms/{arm_ref}/skip")
    def skip_arm(
        request: Request,
        study_id: str,
        arm_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="skip")
            return service.study_orchestrator.skip_arm(
                study_id,
                arm_ref,
                expected_version=_if_match(if_match),
                reason=str(_json_body(body).get("reason") or ""),
                actor_name=_parse_actor(x_actor),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/abort")
    def abort_study(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="abort")
            return service.study_orchestrator.abort_study(
                study_id,
                expected_version=_if_match(if_match),
                reason=str(_json_body(body).get("reason") or ""),
                actor_name=_parse_actor(x_actor),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/waivers")
    def record_waiver(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="record waivers on")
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

    @router.post("/v1/studies/{study_id}/tracks/{track_ref}/select-winner")
    def select_winner(
        request: Request,
        study_id: str,
        track_ref: str,
        if_match: str = Header(..., alias="If-Match"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="select winners for")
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

    @router.post("/v1/studies/{study_id}/finals", status_code=202)
    def finals(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="assemble finals for")
            expected = _if_match(if_match)
            actor = _parse_actor(x_actor)
            return _run_job(
                service,
                study_id,
                "finals",
                idempotency_key,
                lambda: service.study_service.assemble_finals(study_id, expected_version=expected, actor_name=actor),
                actor=actor,
                request_fingerprint=_request_fingerprint({"if_match": expected, "actor": actor}),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/s4", status_code=202)
    def start_s4(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] = Body(...),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="start S4 verification for")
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
                request_fingerprint=_request_fingerprint({"if_match": expected, "arm_ref": arm_ref, "actor": actor}),
            )
        except Exception as exc:
            _fail(exc)

    @router.post("/v1/studies/{study_id}/promote")
    def promote_study(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="promote")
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

    @router.post("/v1/studies/{study_id}/rollback")
    def rollback_study(
        request: Request,
        study_id: str,
        if_match: str = Header(..., alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
        x_actor: str | None = Header(default=None, alias="X-Actor"),
    ) -> dict[str, Any]:
        try:
            _require_study_control(service, study_id, request, action="rollback")
            data = _json_body(body)
            return service.study_publication.rollback(
                study_id,
                expected_version=_if_match(if_match),
                reason=str(data.get("reason") or ""),
                actor=_parse_actor(x_actor),
                idempotency_key=str(idempotency_key or ""),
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
