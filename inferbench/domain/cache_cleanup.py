"""Pure domain models and rules for inter-arm / inter-stage inference engine cache cleanup."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from inferbench.domain.models import ErrorEnvelope, StageSpec

CACHE_CLEANUP_PROFILE = "cache_cleanup"
CACHE_CLEANUP_ATOM_ID = "cache_cleanup"
MAX_CACHE_CLEANUP_COOLDOWN_SEC = 120
MIN_CACHE_CLEANUP_TIMEOUT_SEC = 1.0
MAX_CACHE_CLEANUP_TIMEOUT_SEC = 120.0
DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC = 30.0

_PROM_METRIC_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)\s*$"
)


class CacheCleanupMode(StrEnum):
    """When automatic inter-arm / inter-stage cache cleanup runs during an experiment."""

    OFF = "off"
    BETWEEN_STAGES = "between_stages"
    BETWEEN_ATOMS = "between_atoms"
    BEFORE_COLD_STAGE = "before_cold_stage"


class CacheCleanupFailurePolicy(StrEnum):
    """How orchestration reacts when cache cleanup is unsupported or fails."""

    WARN_AND_CONTINUE = "warn_and_continue"
    FAIL_FAST = "fail_fast"


class CacheCleanupStatus(StrEnum):
    """Normalized outcome for a cache cleanup target or overall cleanup action."""

    OK = "ok"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    SKIPPED = "skipped"


def _parse_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


@dataclass(frozen=True)
class CacheCleanupPolicy:
    """Immutable configuration controlling automatic or explicit cache cleanup."""

    mode: CacheCleanupMode = CacheCleanupMode.OFF
    on_failure: CacheCleanupFailurePolicy = CacheCleanupFailurePolicy.WARN_AND_CONTINUE
    verify_metrics: bool = True
    cooldown_sec: int = 0
    timeout_sec: float = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "on_failure": self.on_failure.value,
            "verify_metrics": self.verify_metrics,
            "cooldown_sec": self.cooldown_sec,
            "timeout_sec": self.timeout_sec,
        }

    def to_execution_policy_fields(self) -> dict[str, Any]:
        return {
            "cache_cleanup_mode": self.mode.value,
            "cache_cleanup_on_failure": self.on_failure.value,
            "cache_cleanup_verify_metrics": self.verify_metrics,
            "cache_cleanup_cooldown_sec": self.cooldown_sec,
            "cache_cleanup_timeout_sec": self.timeout_sec,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> CacheCleanupPolicy:
        """Hydrate from either execution_policy flat keys or short request keys."""
        src = dict(raw or {})
        raw_mode = src.get("cache_cleanup_mode", src.get("mode", CacheCleanupMode.OFF.value))
        mode_str = str(raw_mode or CacheCleanupMode.OFF.value).strip().lower()
        try:
            mode = CacheCleanupMode(mode_str)
        except ValueError:
            mode = CacheCleanupMode.OFF

        raw_fail = src.get(
            "cache_cleanup_on_failure",
            src.get("on_failure", CacheCleanupFailurePolicy.WARN_AND_CONTINUE.value),
        )
        fail_str = str(raw_fail or CacheCleanupFailurePolicy.WARN_AND_CONTINUE.value).strip().lower()
        try:
            on_failure = CacheCleanupFailurePolicy(fail_str)
        except ValueError:
            on_failure = CacheCleanupFailurePolicy.WARN_AND_CONTINUE

        verify_raw = src.get("cache_cleanup_verify_metrics", src.get("verify_metrics", True))
        verify_metrics = _parse_bool(verify_raw, default=True)

        cooldown_raw = src.get("cache_cleanup_cooldown_sec", src.get("cooldown_sec", 0))
        try:
            cooldown_sec = int(float(cooldown_raw)) if cooldown_raw not in (None, "") else 0
        except (TypeError, ValueError):
            cooldown_sec = 0
        cooldown_sec = max(0, min(MAX_CACHE_CLEANUP_COOLDOWN_SEC, cooldown_sec))

        timeout_raw = src.get(
            "cache_cleanup_timeout_sec",
            src.get("timeout_sec", DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC),
        )
        try:
            timeout_sec = (
                float(timeout_raw)
                if timeout_raw not in (None, "")
                else DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
            )
        except (TypeError, ValueError):
            timeout_sec = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
        if not math.isfinite(timeout_sec):
            timeout_sec = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
        timeout_sec = round(
            max(MIN_CACHE_CLEANUP_TIMEOUT_SEC, min(MAX_CACHE_CLEANUP_TIMEOUT_SEC, timeout_sec)),
            3,
        )

        return cls(
            mode=mode,
            on_failure=on_failure,
            verify_metrics=verify_metrics,
            cooldown_sec=cooldown_sec,
            timeout_sec=timeout_sec,
        )


@dataclass(frozen=True)
class CacheCleanupEndpointResult:
    """Cleanup result for a single inference engine HTTP endpoint."""

    target_url: str
    engine: str
    status: CacheCleanupStatus
    endpoint_path: str = ""
    http_status: int | None = None
    evictable_tokens_before: float | None = None
    evictable_tokens_after: float | None = None
    kv_usage_pct_before: float | None = None
    kv_usage_pct_after: float | None = None
    metrics_verified: bool | None = None
    series_before: tuple[dict[str, Any], ...] = ()
    series_after: tuple[dict[str, Any], ...] = ()
    duration_sec: float = 0.0
    response_preview: str = ""
    error: ErrorEnvelope | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_url": self.target_url,
            "engine": self.engine,
            "status": self.status.value,
            "endpoint_path": self.endpoint_path,
            "http_status": self.http_status,
            "evictable_tokens_before": self.evictable_tokens_before,
            "evictable_tokens_after": self.evictable_tokens_after,
            "kv_usage_pct_before": self.kv_usage_pct_before,
            "kv_usage_pct_after": self.kv_usage_pct_after,
            "metrics_verified": self.metrics_verified,
            "series_before": list(self.series_before),
            "series_after": list(self.series_after),
            "duration_sec": self.duration_sec,
            "response_preview": self.response_preview,
            "error": self.error.to_dict() if self.error is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CacheCleanupEndpointResult:
        raw_err = data.get("error")
        err = ErrorEnvelope.from_dict(raw_err) if isinstance(raw_err, Mapping) else None
        status_raw = str(data.get("status") or CacheCleanupStatus.FAILED.value).strip().lower()
        try:
            status = CacheCleanupStatus(status_raw)
        except ValueError:
            status = CacheCleanupStatus.FAILED
        return cls(
            target_url=str(data.get("target_url") or ""),
            engine=str(data.get("engine") or "unknown"),
            status=status,
            endpoint_path=str(data.get("endpoint_path") or ""),
            http_status=int(data["http_status"]) if data.get("http_status") is not None else None,
            evictable_tokens_before=(
                float(data["evictable_tokens_before"])
                if data.get("evictable_tokens_before") is not None
                else None
            ),
            evictable_tokens_after=(
                float(data["evictable_tokens_after"])
                if data.get("evictable_tokens_after") is not None
                else None
            ),
            kv_usage_pct_before=(
                float(data["kv_usage_pct_before"])
                if data.get("kv_usage_pct_before") is not None
                else None
            ),
            kv_usage_pct_after=(
                float(data["kv_usage_pct_after"])
                if data.get("kv_usage_pct_after") is not None
                else None
            ),
            metrics_verified=(
                bool(data["metrics_verified"])
                if data.get("metrics_verified") is not None
                else None
            ),
            series_before=tuple(
                dict(item) for item in (data.get("series_before") or ()) if isinstance(item, Mapping)
            ),
            series_after=tuple(
                dict(item) for item in (data.get("series_after") or ()) if isinstance(item, Mapping)
            ),
            duration_sec=float(data.get("duration_sec") or 0.0),
            response_preview=str(data.get("response_preview") or ""),
            error=err,
        )


@dataclass(frozen=True)
class CacheCleanupSummary:
    """Aggregated outcome across all endpoints for one cleanup action."""

    trigger: str
    status: CacheCleanupStatus
    overall_ok: bool
    on_failure: CacheCleanupFailurePolicy = CacheCleanupFailurePolicy.WARN_AND_CONTINUE
    verify_metrics: bool = True
    cooldown_sec: int = 0
    cooldown_applied_sec: float = 0.0
    total_duration_sec: float = 0.0
    load_mode: str = "remote"
    before_stage: str = ""
    after_stage: str = ""
    seq_no: int | None = None
    reason: str = ""
    results: tuple[CacheCleanupEndpointResult, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "status": self.status.value,
            "overall_ok": self.overall_ok,
            "on_failure": self.on_failure.value,
            "verify_metrics": self.verify_metrics,
            "cooldown_sec": self.cooldown_sec,
            "cooldown_applied_sec": self.cooldown_applied_sec,
            "total_duration_sec": self.total_duration_sec,
            "load_mode": self.load_mode,
            "before_stage": self.before_stage,
            "after_stage": self.after_stage,
            "seq_no": self.seq_no,
            "reason": self.reason,
            "endpoint_count": len(self.results),
            "ok_count": sum(1 for r in self.results if r.status == CacheCleanupStatus.OK),
            "unsupported_count": sum(1 for r in self.results if r.status == CacheCleanupStatus.UNSUPPORTED),
            "failed_count": sum(1 for r in self.results if r.status == CacheCleanupStatus.FAILED),
            "results": [r.to_dict() for r in self.results],
        }


def aggregate_cleanup_status(results: tuple[CacheCleanupEndpointResult, ...]) -> tuple[CacheCleanupStatus, bool]:
    """Compute overall status and boolean ok flag from endpoint cleanup results."""
    if not results:
        return CacheCleanupStatus.SKIPPED, True
    statuses = {item.status for item in results}
    if CacheCleanupStatus.FAILED in statuses:
        return CacheCleanupStatus.FAILED, False
    if CacheCleanupStatus.UNSUPPORTED in statuses:
        return CacheCleanupStatus.UNSUPPORTED, False
    if statuses == {CacheCleanupStatus.SKIPPED}:
        return CacheCleanupStatus.SKIPPED, True
    return CacheCleanupStatus.OK, True


def parse_kv_evictable_tokens(metrics_text: str) -> tuple[float | None, list[dict[str, Any]]]:
    """Extract total evictable KV/Radix tokens from Prometheus ``/metrics`` text."""
    series: list[dict[str, Any]] = []
    total = 0.0
    for line in str(metrics_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        match = _PROM_METRIC_RE.match(s)
        if not match:
            continue
        metric_name, labels, raw_val = match.groups()
        low = metric_name.lower()
        if "evictable" not in low or "token" not in low:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        total += val
        series.append({"metric": metric_name, "labels": labels or "", "value": val})
    if not series:
        return None, []
    return total, series


def parse_kv_cache_usage_pct(metrics_text: str) -> float | None:
    """Extract average KV cache usage percentage (0..100) from SGLang/vLLM ``/metrics``."""
    vals: list[float] = []
    for line in str(metrics_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        match = _PROM_METRIC_RE.match(s)
        if not match:
            continue
        metric_name, _labels, raw_val = match.groups()
        low = metric_name.lower()
        if low in (
            "vllm:gpu_cache_usage_perc",
            "vllm:kv_cache_usage_perc",
            "sglang:token_usage",
        ) or ("kv_cache_usage_perc" in low or "gpu_cache_usage_perc" in low):
            try:
                val = float(raw_val)
            except ValueError:
                continue
            if not math.isfinite(val):
                continue
            # Prometheus exposes 0..1 ratios for vLLM/SGLang usage metrics.
            vals.append(val * 100.0 if 0.0 <= val <= 1.0 else val)
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


def is_cold_stage(stage: StageSpec) -> bool:
    """Return True when a StageSpec represents a cold-cache measurement stage."""
    extra = stage.extra_params or {}
    phase = str(extra.get("phase") or "").strip().lower()
    if phase == "warm":
        return False
    if phase == "cold":
        return True
    if "is_cold" in extra:
        return _parse_bool(extra.get("is_cold"), default=False)
    if _parse_bool(extra.get("nocache"), default=False):
        return True
    name_low = str(stage.stage_name or "").lower()
    return "cold" in name_low and "warm" not in name_low


def _stage_atom_key(stage: StageSpec) -> str:
    extra = stage.extra_params or {}
    atom_id = str(extra.get("atom_id") or "").strip()
    return atom_id or str(stage.profile or "").strip()


def should_run_cache_cleanup(
    policy: CacheCleanupPolicy,
    *,
    prev_stage: StageSpec | None,
    curr_stage: StageSpec,
) -> tuple[bool, str]:
    """Decide whether automatic cache cleanup should run before ``curr_stage``."""
    if policy.mode == CacheCleanupMode.OFF:
        return False, ""
    if curr_stage.profile in ("env_probe", CACHE_CLEANUP_PROFILE):
        return False, ""
    if prev_stage is not None and prev_stage.profile == CACHE_CLEANUP_PROFILE:
        return False, "skipped_after_explicit_cleanup"

    if policy.mode == CacheCleanupMode.BETWEEN_STAGES:
        if prev_stage is None or prev_stage.profile == "env_probe":
            return False, ""
        return True, f"between_stages:{prev_stage.stage_name}->{curr_stage.stage_name}"

    if policy.mode == CacheCleanupMode.BETWEEN_ATOMS:
        if prev_stage is None or prev_stage.profile == "env_probe":
            return False, ""
        prev_atom = _stage_atom_key(prev_stage)
        curr_atom = _stage_atom_key(curr_stage)
        if prev_atom != curr_atom:
            return True, f"between_atoms:{prev_atom}->{curr_atom}"
        return False, ""

    if policy.mode == CacheCleanupMode.BEFORE_COLD_STAGE:
        if is_cold_stage(curr_stage):
            return True, f"before_cold_stage:{curr_stage.stage_name}"
        return False, ""

    return False, ""
