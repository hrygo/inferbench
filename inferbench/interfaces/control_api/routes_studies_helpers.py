"""Shared HTTP parsing, error mapping, async job and RBAC helpers for /v1/studies."""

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
from inferbench.domain.study import ParetoAxisSpec, new_study_id
from inferbench.ports.errors import (
    EndpointUnreachableError,
    ImportedStudyReadonlyError,
    InvalidPreflightEndpointError,
    LeaseConflictError,
    NodeDrainingError,
    OptimisticLockError,
    ParamDriftError,
)

_JOB_LOCK = threading.RLock()


def _parse_actor(raw: str | None) -> str:
    return (raw or "human").strip().lower() or "human"


def _if_match(raw: str) -> int:
    return int(str(raw).strip().strip('"'))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _lease_ttl(raw: str | None) -> int | None:
    if raw is None:
        return None
    ttl = int(raw)
    if not 5 <= ttl <= 3600:
        raise ValueError("X-Lease-TTL-Seconds must be between 5 and 3600")
    return ttl


def _fail(exc: Exception) -> Any:
    from fastapi import HTTPException

    extra_fields: dict[str, Any] = {}
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, KeyError):
        status, code = 404, "NOT_FOUND"
    elif isinstance(exc, ImportedStudyReadonlyError):
        status, code = 409, "IMPORTED_STUDY_READONLY"
    elif isinstance(exc, ParamDriftError):
        status, code = 409, "PREFLIGHT_PARAM_DRIFT"
        extra_fields = {
            "param_diff": exc.param_diff,
            "observed_fingerprint": exc.observed_fingerprint,
            "expected_fingerprint": exc.expected_fingerprint,
        }
    elif isinstance(exc, EndpointUnreachableError):
        status, code = 503, "NODE_UNAVAILABLE"
    elif isinstance(exc, InvalidPreflightEndpointError):
        status, code = 422, "INVALID_ENDPOINT"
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
    if code in ("VALIDATION", "UNSAFE_SPAWN_RULE"):
        hint = "请检查对照方案配置、服务绑定与参数差异后重试"
    elif code == "PREFLIGHT_PARAM_DRIFT":
        hint = "请核对目标服务参数或记录 COMPARABILITY_ENV_MISMATCH 豁免后重试"
    elif code == "IMPORTED_STUDY_READONLY":
        hint = "导入的离线镜像实验仅支持只读分析"
    else:
        hint = "refresh resource_version and inspect current Study state"
    envelope = ErrorEnvelope(
        layer,
        code,
        message,
        status in (409, 503),
        hint=hint,
        trace_id="study-" + uuid.uuid4().hex[:12],
    )
    detail = envelope.to_dict()
    if extra_fields:
        detail.update(extra_fields)
    raise HTTPException(status_code=status, detail=detail) from exc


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
    # Check imported read-only origin BEFORE admin bypass so even admins get 409.
    bundle = service.study_repo.get_study(study_id)
    if str(getattr(bundle.study, "origin", "local") or "local") == "imported":
        raise ImportedStudyReadonlyError(
            f"Imported study {study_id} is read-only for offline analysis and cannot be modified"
        )
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "is_admin", False):
        return
    owner = str(bundle.study.owner_name or "").strip()
    caller = str(getattr(principal, "name", "") or "").strip()
    if owner and caller and hmac.compare_digest(owner.encode("utf-8"), caller.encode("utf-8")):
        return
    raise PermissionError(
        f"Only the study owner ({owner or 'unknown'}) or an administrator may {action} this study"
    )
