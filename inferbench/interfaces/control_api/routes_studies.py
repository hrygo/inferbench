"""REST routes for multi-arm Study lifecycle under /v1/studies."""

from __future__ import annotations

import os
import uuid
from typing import Any

try:
    from fastapi import Request  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[misc,assignment]

from inferbench.application.study_scheduler import compute_paused_reason
from inferbench.domain.models import ErrorEnvelope, ErrorLayer
from inferbench.domain.scoring_policy import list_scoring_presets
from inferbench.domain.study import StudyStatus, StudyTopologyMode
from inferbench.interfaces.control_api.routes_studies_helpers import (
    _fail,
    _if_match,
    _json_body,
    _lease_ttl,
    _pareto_axes,
    _parse_actor,
    _request_fingerprint,
    _require_study_control,
    _run_job,
)
from inferbench.ports.errors import InvalidPreflightEndpointError, OptimisticLockError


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
            aggregated = service.study_service.aggregate(
                body,
                owner_name=str(getattr(principal, "name", "") or ""),
                require_existing_runs=True,
            )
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
            out = dict(service.study_service.get(study_id))
            bundle = service.study_repo.get_study(study_id)
            out["paused_reason"] = compute_paused_reason(bundle)
            out["adoption_portal_configured"] = bool(
                os.environ.get("INFERBENCH_STUDY_ADOPTION_PORTAL_URL", "").strip()
            )
            return out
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
            client_ep = str(data.get("endpoint") or "").strip().rstrip("/")
            resolved_ep = ""
            resolved_nodes: list[str] = list(data.get("node_ids") or [])
            bundle = service.study_repo.get_study(study_id)
            arm = bundle.find_arm(arm_ref)
            if arm is None:
                raise KeyError(arm_ref)
            target = service._resolve_study_gate_target(bundle, arm) if hasattr(service, "_resolve_study_gate_target") else None
            if target:
                if not resolved_nodes and target[0]:
                    resolved_nodes = [str(target[0])]
                resolved_ep = str(target[1] or "").strip().rstrip("/")
            if client_ep and (not resolved_ep or client_ep != resolved_ep):
                raise InvalidPreflightEndpointError(
                    "client-supplied preflight endpoint is rejected; bind target service_id on the Study arm instead"
                )
            out = service.study_orchestrator.preflight_arm(
                study_id,
                arm_ref,
                node_ids=resolved_nodes,
                endpoint=resolved_ep,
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
                watcher = getattr(service, "study_gate_watcher", None)
                if watcher is not None:
                    watcher.set_auto_resume(study_id, bool(data.get("auto_resume_if_idle", False)))
                scheduler = getattr(service, "study_scheduler", None)
                if scheduler is not None:
                    return scheduler.confirm_and_start(
                        study_id,
                        expected_version=expected,
                        switch_mode_override=data.get("switch_mode_override"),
                        auto_resume_if_idle=bool(data.get("auto_resume_if_idle", False)),
                        actor=actor,
                        lease_ttl_sec=lease_ttl,
                    )
                bundle = service.study_repo.get_study(study_id)
                study = bundle.study
                return {"study": study.to_dict(), "resource_version": study.resource_version, "status": study.status.value}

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
                kwargs = {
                    "expected_version": expected,
                    "token": data.get("token") or request.headers.get("X-Gate-Token"),
                    "approved_wave_arms": data.get("approved_wave_arms"),
                    "target_arm_ref": data.get("target_arm_ref"),
                    "switch_mode_override": data.get("switch_mode_override"),
                    "confirm_mode": data.get("confirm_mode"),
                    "expected_fingerprint_ack": data.get("expected_fingerprint_ack"),
                    "actor_name": actor,
                }
                scheduler = getattr(service, "study_scheduler", None)
                study = scheduler.resume_and_advance(study_id, **kwargs) if scheduler is not None else service.study_orchestrator.resume(study_id, **kwargs)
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
                confirm_mode = str(data.get("confirm_mode") or "").strip().lower()
                if cur.pending_gate_kind == PendingGateKind.ARM_SWITCH:
                    arm = bundle.find_arm(data.get("target_arm_ref") or cur.pending_target_id or "")
                    if arm is None:
                        raise KeyError(data.get("target_arm_ref") or cur.pending_target_id or "")
                    if confirm_mode != "live_reprobe":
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

            confirm_mode = str(data.get("confirm_mode") or "").strip().lower()
            if confirm_mode == "live_reprobe":
                from inferbench.domain.study import PendingGateKind

                cur_bundle = service.study_repo.get_study(study_id)
                cur_study = cur_bundle.study
                if cur_study.status != StudyStatus.WAITING_GATE:
                    raise ValueError("study is not WAITING_GATE")
                if cur_study.resource_version != expected:
                    raise OptimisticLockError("study resource_version mismatch")
                if cur_study.pending_gate_kind == PendingGateKind.ARM_SWITCH:
                    service.study_orchestrator.validate_live_reprobe(
                        study_id,
                        target_arm_ref=data.get("target_arm_ref"),
                        expected_fingerprint_ack=data.get("expected_fingerprint_ack"),
                    )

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
                lambda: (
                    service.study_scheduler.retry_and_advance(study_id, arm_ref, expected_version=expected, actor_name=actor)
                    if getattr(service, "study_scheduler", None) is not None
                    else service.study_orchestrator.retry_arm(study_id, arm_ref, expected_version=expected, actor_name=actor)
                ),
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
            if getattr(service, "study_scheduler", None) is not None:
                return service.study_scheduler.skip_and_advance(
                    study_id,
                    arm_ref,
                    expected_version=_if_match(if_match),
                    reason=str(_json_body(body).get("reason") or ""),
                    actor_name=_parse_actor(x_actor),
                )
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
            out = service.study_orchestrator.record_waiver(
                study_id,
                arm_ref=data.get("arm_ref"),
                waiver_code=str(data.get("waiver_code") or ""),
                reason=str(data.get("reason") or ""),
                actor_name=_parse_actor(x_actor),
                auto_resume=bool(data.get("auto_resume", False)),
                expected_version=_if_match(if_match),
            )
            if bool(data.get("auto_resume", False)) and out.get("auto_resumed") and getattr(service, "study_scheduler", None) is not None:
                service.study_scheduler.advance_study(study_id, trigger="waiver_auto_resume")
                out["study"] = service.study_repo.get_study(study_id).study.to_dict()
            return out
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/studies/{study_id}/waivers")
    def list_waivers(study_id: str) -> dict[str, Any]:
        try:
            waivers = service.study_repo.list_waivers(study_id)
            return {"waivers": [w.to_dict() if hasattr(w, "to_dict") else w for w in waivers], "count": len(waivers)}
        except Exception as exc:
            _fail(exc)

    @router.get("/v1/scoring-presets")
    def get_scoring_presets(
        atoms: str | None = Query(default=None),
    ) -> dict[str, Any]:
        atom_list = [a.strip() for a in str(atoms or "").split(",") if a.strip()]
        return list_scoring_presets(atom_list or None)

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

    @router.post("/v1/studies/{study_id}/scorecard/simulate")
    def simulate_scorecard(
        study_id: str,
        body: dict[str, Any] | None = Body(default=None),  # noqa: B008
    ) -> dict[str, Any]:
        try:
            data = _json_body(body)
            raw_axes = data.get("pareto_axes")
            parsed_axes = _pareto_axes(raw_axes if isinstance(raw_axes, str) else None)
            if isinstance(raw_axes, list):
                from inferbench.domain.study import ParetoAxisSpec

                parsed_axes = [
                    ParetoAxisSpec.from_dict(x) if isinstance(x, dict) else ParetoAxisSpec(metric=str(x))
                    for x in raw_axes
                ]
            return service.study_service.scorecard_simulate(
                study_id,
                scoring_policy=data.get("scoring_policy") or data.get("policy"),
                baseline_arm_ref=data.get("baseline_arm_ref"),
                stage_filter=data.get("stage_filter"),
                pareto_axes=parsed_axes,
                scoring_metric_basis=data.get("scoring_metric_basis"),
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
            def do_finals() -> dict[str, Any]:
                out = service.study_service.assemble_finals(study_id, expected_version=expected, actor_name=actor)
                if getattr(service, "study_scheduler", None) is not None:
                    service.study_scheduler.advance_study(study_id, trigger="finals_assembled")
                return out

            return _run_job(
                service,
                study_id,
                "finals",
                idempotency_key,
                do_finals,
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
