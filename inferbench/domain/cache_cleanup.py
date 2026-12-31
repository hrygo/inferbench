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
_NON_GAUGE_SUFFIXES = ("_total", "_created", "_sum", "_count", "_bucket")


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


class ColdVerificationStatus(StrEnum):
    """Four-state verdict proving whether target prefix/KV cache reached cold state."""

    VERIFIED = "verified"
    FAILED = "failed"
    UNVERIFIABLE = "unverifiable"
    NOT_REQUESTED = "not_requested"


class ColdVerificationPolicy(StrEnum):
    """How cold-stage execution reacts to unverified or failed cold-state proof."""

    OFF = "off"
    LENIENT = "lenient"
    STRICT = "strict"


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


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _opt_float(data: Mapping[str, Any], key: str) -> float | None:
    val = data.get(key)
    return float(val) if val is not None else None


def extract_usage_prompt_tokens(usage: Mapping[str, Any] | None) -> int | None:
    """Extract server-reported prompt token count from an OpenAI-compatible usage mapping."""
    if not isinstance(usage, Mapping):
        return None
    for key in ("prompt_tokens", "input_tokens"):
        val = _as_int(usage.get(key))
        if val is not None and val >= 0:
            return val
    return None


def extract_usage_cached_tokens(usage: Mapping[str, Any] | None) -> int | None:
    """Extract server-reported cached prompt token count from an OpenAI-compatible usage mapping."""
    if not isinstance(usage, Mapping):
        return None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, Mapping):
            val = _as_int(details.get("cached_tokens"))
            if val is not None and val >= 0:
                return val
    for key in ("prompt_cache_hit_tokens", "cached_tokens", "cache_hit_tokens", "cache_read_input_tokens"):
        val = _as_int(usage.get(key))
        if val is not None and val >= 0:
            return val
    return None


@dataclass(frozen=True)
class CacheCleanupPolicy:
    """Immutable configuration controlling automatic or explicit cache cleanup."""

    mode: CacheCleanupMode = CacheCleanupMode.OFF
    on_failure: CacheCleanupFailurePolicy = CacheCleanupFailurePolicy.WARN_AND_CONTINUE
    verify_metrics: bool = True
    cold_verification: ColdVerificationPolicy = ColdVerificationPolicy.OFF
    cooldown_sec: int = 0
    timeout_sec: float = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "on_failure": self.on_failure.value,
            "verify_metrics": self.verify_metrics,
            "cold_verification": self.cold_verification.value,
            "cooldown_sec": self.cooldown_sec,
            "timeout_sec": self.timeout_sec,
        }

    def to_execution_policy_fields(self) -> dict[str, Any]:
        return {
            "cache_cleanup_mode": self.mode.value,
            "cache_cleanup_on_failure": self.on_failure.value,
            "cache_cleanup_verify_metrics": self.verify_metrics,
            "cache_cleanup_cold_verification": self.cold_verification.value,
            "cache_cleanup_cooldown_sec": self.cooldown_sec,
            "cache_cleanup_timeout_sec": self.timeout_sec,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> CacheCleanupPolicy:
        """Hydrate from either execution_policy flat keys or short request keys."""
        src = dict(raw or {})
        raw_mode = src.get("cache_cleanup_mode", src.get("mode"))
        if raw_mode in (None, "") and "cache_cleanup_enabled" in src:
            enabled = _parse_bool(src.get("cache_cleanup_enabled"), default=False)
            raw_mode = CacheCleanupMode.BETWEEN_ATOMS.value if enabled else CacheCleanupMode.OFF.value
        try:
            mode = CacheCleanupMode(str(raw_mode or CacheCleanupMode.OFF.value).strip().lower())
        except ValueError:
            mode = CacheCleanupMode.OFF

        raw_fail = src.get("cache_cleanup_on_failure", src.get("on_failure", CacheCleanupFailurePolicy.WARN_AND_CONTINUE.value))
        try:
            on_failure = CacheCleanupFailurePolicy(str(raw_fail or CacheCleanupFailurePolicy.WARN_AND_CONTINUE.value).strip().lower())
        except ValueError:
            on_failure = CacheCleanupFailurePolicy.WARN_AND_CONTINUE

        verify_metrics = _parse_bool(src.get("cache_cleanup_verify_metrics", src.get("verify_metrics", True)), default=True)
        raw_cold = src.get("cache_cleanup_cold_verification", src.get("cold_verification", ColdVerificationPolicy.OFF.value))
        try:
            cold_verification = ColdVerificationPolicy(str(raw_cold or ColdVerificationPolicy.OFF.value).strip().lower())
        except ValueError:
            cold_verification = ColdVerificationPolicy.OFF

        cooldown_raw = src.get("cache_cleanup_cooldown_sec", src.get("cooldown_sec", 0))
        try:
            cooldown_sec = int(float(cooldown_raw)) if cooldown_raw not in (None, "") else 0
        except (TypeError, ValueError):
            cooldown_sec = 0
        cooldown_sec = max(0, min(MAX_CACHE_CLEANUP_COOLDOWN_SEC, cooldown_sec))

        timeout_raw = src.get("cache_cleanup_timeout_sec", src.get("timeout_sec", DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC))
        try:
            timeout_sec = float(timeout_raw) if timeout_raw not in (None, "") else DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
        except (TypeError, ValueError):
            timeout_sec = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
        if not math.isfinite(timeout_sec):
            timeout_sec = DEFAULT_CACHE_CLEANUP_TIMEOUT_SEC
        timeout_sec = round(max(MIN_CACHE_CLEANUP_TIMEOUT_SEC, min(MAX_CACHE_CLEANUP_TIMEOUT_SEC, timeout_sec)), 3)

        return cls(
            mode=mode,
            on_failure=on_failure,
            verify_metrics=verify_metrics,
            cold_verification=cold_verification,
            cooldown_sec=cooldown_sec,
            timeout_sec=timeout_sec,
        )


def _derive_default_verification_reason(
    *,
    engine: str,
    flush_status: CacheCleanupStatus,
    cold_status: ColdVerificationStatus,
    evictable_after: float | None,
    hicache_after: float | None,
) -> str:
    eng_low = str(engine or "").strip().lower()
    if cold_status == ColdVerificationStatus.VERIFIED:
        return "SGLANG_EVICTABLE_ZERO" if "sgl" in eng_low else "COLD_STATE_VERIFIED"
    if cold_status == ColdVerificationStatus.NOT_REQUESTED:
        return "VERIFICATION_NOT_REQUESTED"
    if cold_status == ColdVerificationStatus.FAILED:
        if evictable_after is not None and evictable_after > 0:
            return "SGLANG_EVICTABLE_REMAINING"
        if hicache_after is not None and hicache_after > 0:
            return "SGLANG_HICACHE_REMAINING"
        return "COLD_VERIFICATION_FAILED"
    if flush_status == CacheCleanupStatus.UNSUPPORTED:
        return "ENGINE_FLUSH_UNSUPPORTED"
    if flush_status == CacheCleanupStatus.FAILED:
        return "FLUSH_HTTP_FAILED"
    if "vllm" in eng_low:
        return "VLLM_METRICS_NON_AUTHORITATIVE"
    if "sgl" in eng_low:
        return "METRICS_EVICTABLE_MISSING"
    return "COLD_STATE_UNVERIFIABLE"


@dataclass(frozen=True)
class CacheCleanupEndpointResult:
    """Cleanup result for a single inference engine HTTP endpoint (flush HTTP vs cold proof)."""

    target_url: str
    engine: str
    status: CacheCleanupStatus
    endpoint_path: str = ""
    http_status: int | None = None
    evictable_tokens_before: float | None = None
    evictable_tokens_after: float | None = None
    hicache_host_tokens_before: float | None = None
    hicache_host_tokens_after: float | None = None
    kv_usage_pct_before: float | None = None
    kv_usage_pct_after: float | None = None
    metrics_verified: bool | None = None
    flush_status: CacheCleanupStatus | None = None
    cold_verification_status: ColdVerificationStatus | None = None
    verification_basis: str = ""
    verification_reason: str = ""
    verification_detail: str = ""
    series_before: tuple[dict[str, Any], ...] = ()
    series_after: tuple[dict[str, Any], ...] = ()
    duration_sec: float = 0.0
    response_preview: str = ""
    error: ErrorEnvelope | None = None

    def __post_init__(self) -> None:
        eff_flush = self.flush_status
        if eff_flush is None:
            is_2xx = self.http_status is not None and 200 <= int(self.http_status) < 300
            eff_flush = CacheCleanupStatus.OK if is_2xx else self.status
        object.__setattr__(self, "flush_status", eff_flush)

        eff_cold = self.cold_verification_status
        if eff_cold is not None:
            derived_mv = (
                True
                if eff_cold == ColdVerificationStatus.VERIFIED
                else (None if eff_cold == ColdVerificationStatus.NOT_REQUESTED else False)
            )
            object.__setattr__(self, "metrics_verified", derived_mv)
        else:
            if self.metrics_verified is True:
                eff_cold = ColdVerificationStatus.VERIFIED
            elif self.metrics_verified is None:
                eff_cold = ColdVerificationStatus.NOT_REQUESTED
            elif (
                (self.evictable_tokens_after is not None and self.evictable_tokens_after > 0)
                or (self.hicache_host_tokens_after is not None and self.hicache_host_tokens_after > 0)
                or (self.status == CacheCleanupStatus.FAILED and self.http_status is not None and 200 <= int(self.http_status) < 300)
            ):
                eff_cold = ColdVerificationStatus.FAILED
            else:
                eff_cold = ColdVerificationStatus.UNVERIFIABLE
            object.__setattr__(self, "cold_verification_status", eff_cold)

        if not self.verification_basis:
            basis = "prometheus_evictable_zero" if eff_cold == ColdVerificationStatus.VERIFIED else "none"
            object.__setattr__(self, "verification_basis", basis)
        if not self.verification_reason:
            object.__setattr__(
                self,
                "verification_reason",
                _derive_default_verification_reason(
                    engine=self.engine,
                    flush_status=eff_flush,
                    cold_status=eff_cold,
                    evictable_after=self.evictable_tokens_after,
                    hicache_after=self.hicache_host_tokens_after,
                ),
            )
        if not self.verification_detail:
            if self.error is not None and self.error.message:
                detail = self.error.message
            elif eff_cold == ColdVerificationStatus.VERIFIED:
                detail = f"{self.engine} flush HTTP {self.http_status or 200} verified cold ({self.verification_reason})."
            elif eff_cold == ColdVerificationStatus.NOT_REQUESTED:
                detail = "Cold-state verification was not requested."
            else:
                detail = f"{self.engine} cold-state verification={eff_cold.value} ({self.verification_reason})."
            object.__setattr__(self, "verification_detail", detail)

    def to_dict(self) -> dict[str, Any]:
        assert self.flush_status is not None and self.cold_verification_status is not None
        return {
            "target_url": self.target_url,
            "engine": self.engine,
            "status": self.status.value,
            "flush_status": self.flush_status.value,
            "cold_verification_status": self.cold_verification_status.value,
            "verification_basis": self.verification_basis,
            "verification_reason": self.verification_reason,
            "verification_detail": self.verification_detail,
            "endpoint_path": self.endpoint_path,
            "http_status": self.http_status,
            "evictable_tokens_before": self.evictable_tokens_before,
            "evictable_tokens_after": self.evictable_tokens_after,
            "hicache_host_tokens_before": self.hicache_host_tokens_before,
            "hicache_host_tokens_after": self.hicache_host_tokens_after,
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
        try:
            status = CacheCleanupStatus(str(data.get("status") or CacheCleanupStatus.FAILED.value).strip().lower())
        except ValueError:
            status = CacheCleanupStatus.FAILED

        flush_status: CacheCleanupStatus | None = None
        if data.get("flush_status") is not None:
            try:
                flush_status = CacheCleanupStatus(str(data["flush_status"]).strip().lower())
            except ValueError:
                flush_status = None

        cold_status: ColdVerificationStatus | None = None
        if data.get("cold_verification_status") is not None:
            try:
                cold_status = ColdVerificationStatus(str(data["cold_verification_status"]).strip().lower())
            except ValueError:
                cold_status = None

        return cls(
            target_url=str(data.get("target_url") or ""),
            engine=str(data.get("engine") or "unknown"),
            status=status,
            flush_status=flush_status,
            cold_verification_status=cold_status,
            verification_basis=str(data.get("verification_basis") or ""),
            verification_reason=str(data.get("verification_reason") or ""),
            verification_detail=str(data.get("verification_detail") or ""),
            endpoint_path=str(data.get("endpoint_path") or ""),
            http_status=int(data["http_status"]) if data.get("http_status") is not None else None,
            evictable_tokens_before=_opt_float(data, "evictable_tokens_before"),
            evictable_tokens_after=_opt_float(data, "evictable_tokens_after"),
            hicache_host_tokens_before=_opt_float(data, "hicache_host_tokens_before"),
            hicache_host_tokens_after=_opt_float(data, "hicache_host_tokens_after"),
            kv_usage_pct_before=_opt_float(data, "kv_usage_pct_before"),
            kv_usage_pct_after=_opt_float(data, "kv_usage_pct_after"),
            metrics_verified=bool(data["metrics_verified"]) if data.get("metrics_verified") is not None else None,
            series_before=tuple(dict(x) for x in (data.get("series_before") or ()) if isinstance(x, Mapping)),
            series_after=tuple(dict(x) for x in (data.get("series_after") or ()) if isinstance(x, Mapping)),
            duration_sec=float(data.get("duration_sec") or 0.0),
            response_preview=str(data.get("response_preview") or ""),
            error=err,
        )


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


def aggregate_flush_status(results: tuple[CacheCleanupEndpointResult, ...]) -> CacheCleanupStatus:
    """Compute aggregated HTTP flush call outcome across endpoints (independent of cold proof)."""
    if not results:
        return CacheCleanupStatus.SKIPPED
    statuses = {item.flush_status or item.status for item in results}
    if CacheCleanupStatus.FAILED in statuses:
        return CacheCleanupStatus.FAILED
    if CacheCleanupStatus.UNSUPPORTED in statuses:
        return CacheCleanupStatus.UNSUPPORTED
    if statuses == {CacheCleanupStatus.SKIPPED}:
        return CacheCleanupStatus.SKIPPED
    return CacheCleanupStatus.OK


def aggregate_cold_verification(
    results: tuple[CacheCleanupEndpointResult, ...],
    *,
    verify_metrics: bool = True,
) -> tuple[ColdVerificationStatus, str, str, str]:
    """Aggregate endpoint cold-verification verdicts into ``(status, basis, reason, detail)``."""
    if not results:
        if not verify_metrics:
            return ColdVerificationStatus.NOT_REQUESTED, "none", "VERIFICATION_NOT_REQUESTED", "Cold-state verification was not requested."
        return ColdVerificationStatus.UNVERIFIABLE, "none", "NO_ENDPOINTS", "No target endpoints were evaluated for cold-state verification."
    for item in results:
        if item.cold_verification_status == ColdVerificationStatus.FAILED:
            return ColdVerificationStatus.FAILED, item.verification_basis or "none", item.verification_reason or "COLD_VERIFICATION_FAILED", item.verification_detail
    for item in results:
        if item.cold_verification_status == ColdVerificationStatus.UNVERIFIABLE:
            return ColdVerificationStatus.UNVERIFIABLE, "none", item.verification_reason or "COLD_STATE_UNVERIFIABLE", item.verification_detail
    if all(item.cold_verification_status == ColdVerificationStatus.VERIFIED for item in results):
        bases = {item.verification_basis for item in results if item.verification_basis}
        basis = next(iter(bases)) if len(bases) == 1 else ("mixed" if bases else "prometheus_evictable_zero")
        first = results[0]
        detail = first.verification_detail if len(results) == 1 else f"All {len(results)} endpoint(s) verified cold ({first.verification_reason})."
        return ColdVerificationStatus.VERIFIED, basis, first.verification_reason or "COLD_STATE_VERIFIED", detail
    if all(item.cold_verification_status == ColdVerificationStatus.NOT_REQUESTED for item in results):
        return ColdVerificationStatus.NOT_REQUESTED, "none", "VERIFICATION_NOT_REQUESTED", results[0].verification_detail or "Cold-state verification was not requested."
    return ColdVerificationStatus.UNVERIFIABLE, "none", "PARTIAL_COLD_VERIFICATION", "Only a subset of endpoints reported cold-state verification."


@dataclass(frozen=True)
class CacheCleanupSummary:
    """Aggregated outcome across all endpoints for one cleanup action."""

    trigger: str
    status: CacheCleanupStatus
    overall_ok: bool
    on_failure: CacheCleanupFailurePolicy = CacheCleanupFailurePolicy.WARN_AND_CONTINUE
    verify_metrics: bool = True
    cold_verification_policy: ColdVerificationPolicy = ColdVerificationPolicy.OFF
    flush_status: CacheCleanupStatus | None = None
    cold_verification_status: ColdVerificationStatus | None = None
    metrics_verified: bool | None = None
    verification_basis: str = ""
    verification_reason: str = ""
    verification_detail: str = ""
    cooldown_sec: int = 0
    cooldown_applied_sec: float = 0.0
    total_duration_sec: float = 0.0
    load_mode: str = "remote"
    before_stage: str = ""
    after_stage: str = ""
    seq_no: int | None = None
    reason: str = ""
    results: tuple[CacheCleanupEndpointResult, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "flush_status", self.flush_status or aggregate_flush_status(self.results))
        agg_cold, agg_basis, agg_reason, agg_detail = aggregate_cold_verification(self.results, verify_metrics=self.verify_metrics)
        eff_cold = self.cold_verification_status or agg_cold
        object.__setattr__(self, "cold_verification_status", eff_cold)
        derived_mv = True if eff_cold == ColdVerificationStatus.VERIFIED else (None if eff_cold == ColdVerificationStatus.NOT_REQUESTED else False)
        object.__setattr__(self, "metrics_verified", derived_mv)
        if not self.verification_basis:
            object.__setattr__(self, "verification_basis", agg_basis)
        if not self.verification_reason:
            object.__setattr__(self, "verification_reason", agg_reason)
        if not self.verification_detail:
            object.__setattr__(self, "verification_detail", agg_detail)

    def to_dict(self) -> dict[str, Any]:
        assert self.flush_status is not None and self.cold_verification_status is not None
        return {
            "trigger": self.trigger,
            "status": self.status.value,
            "flush_status": self.flush_status.value,
            "overall_ok": self.overall_ok,
            "on_failure": self.on_failure.value,
            "verify_metrics": self.verify_metrics,
            "cold_verification_policy": self.cold_verification_policy.value,
            "cold_verification_status": self.cold_verification_status.value,
            "metrics_verified": self.metrics_verified,
            "verification_basis": self.verification_basis,
            "verification_reason": self.verification_reason,
            "verification_detail": self.verification_detail,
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
            "flush_ok_count": sum(1 for r in self.results if (r.flush_status or r.status) == CacheCleanupStatus.OK),
            "unsupported_count": sum(1 for r in self.results if r.status == CacheCleanupStatus.UNSUPPORTED),
            "failed_count": sum(1 for r in self.results if r.status == CacheCleanupStatus.FAILED),
            "verified_count": sum(1 for r in self.results if r.cold_verification_status == ColdVerificationStatus.VERIFIED),
            "unverifiable_count": sum(1 for r in self.results if r.cold_verification_status == ColdVerificationStatus.UNVERIFIABLE),
            "verification_failed_count": sum(1 for r in self.results if r.cold_verification_status == ColdVerificationStatus.FAILED),
            "results": [r.to_dict() for r in self.results],
        }


def parse_kv_evictable_tokens(metrics_text: str) -> tuple[float | None, list[dict[str, Any]]]:
    """Extract total evictable KV/Radix tokens from Prometheus ``/metrics`` text."""
    series: list[dict[str, Any]] = []
    total = 0.0
    for line in str(metrics_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or not (match := _PROM_METRIC_RE.match(s)):
            continue
        metric_name, labels, raw_val = match.groups()
        low = metric_name.lower()
        if low.endswith(_NON_GAUGE_SUFFIXES) or "hicache" in low or "evictable" not in low or "token" not in low:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if math.isfinite(val):
            total += val
            series.append({"metric": metric_name, "labels": labels or "", "value": val})
    return (total, series) if series else (None, [])


def parse_hicache_host_used_tokens(metrics_text: str) -> tuple[float | None, list[dict[str, Any]]]:
    """Extract SGLang Host HiCache used/evictable token gauges from Prometheus ``/metrics`` text."""
    series: list[dict[str, Any]] = []
    total = 0.0
    for line in str(metrics_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or not (match := _PROM_METRIC_RE.match(s)):
            continue
        metric_name, labels, raw_val = match.groups()
        low = metric_name.lower()
        if low.endswith(_NON_GAUGE_SUFFIXES) or "hicache" not in low or "token" not in low:
            continue
        if not any(tok in low for tok in ("used", "evictable", "cached", "occupied")):
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if math.isfinite(val):
            total += val
            series.append({"metric": metric_name, "labels": labels or "", "value": val})
    return (total, series) if series else (None, [])


def parse_kv_cache_usage_pct(metrics_text: str) -> float | None:
    """Extract average KV cache usage percentage (0..100) from SGLang/vLLM ``/metrics``."""
    vals: list[float] = []
    for line in str(metrics_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or not (match := _PROM_METRIC_RE.match(s)):
            continue
        metric_name, _labels, raw_val = match.groups()
        low = metric_name.lower()
        if low in ("vllm:gpu_cache_usage_perc", "vllm:kv_cache_usage_perc", "sglang:token_usage") or (
            "kv_cache_usage_perc" in low or "gpu_cache_usage_perc" in low
        ):
            try:
                val = float(raw_val)
            except ValueError:
                continue
            if math.isfinite(val):
                vals.append(val * 100.0 if 0.0 <= val <= 1.0 else val)
    return round(sum(vals) / len(vals), 2) if vals else None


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


def is_summary_stage_cold(stage_or_summary: Mapping[str, Any]) -> bool:
    """Return True when a serialized stage or run-stage summary represents a cold-cache stage."""
    if not isinstance(stage_or_summary, Mapping):
        return False
    for key in ("extra_params", "extra"):
        extra = stage_or_summary.get(key)
        if isinstance(extra, Mapping):
            phase = str(extra.get("phase") or "").strip().lower()
            if phase == "warm":
                return False
            if phase == "cold":
                return True
            if "is_cold" in extra:
                return _parse_bool(extra.get("is_cold"), default=False)
            if _parse_bool(extra.get("nocache"), default=False):
                return True
    if extract_stage_cold_verification(stage_or_summary) is not None:
        return True
    name_low = str(stage_or_summary.get("stage_name") or stage_or_summary.get("stage") or "").lower()
    return "cold" in name_low and "warm" not in name_low


def extract_stage_cold_verification(stage_or_metrics: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract ``cold_verification`` metadata from a serialized stage or metrics mapping."""
    if not isinstance(stage_or_metrics, Mapping):
        return None
    metrics = stage_or_metrics.get("metrics") if isinstance(stage_or_metrics.get("metrics"), Mapping) else stage_or_metrics
    extra = metrics.get("extra") if isinstance(metrics.get("extra"), Mapping) else {}
    if isinstance(extra.get("cold_verification"), Mapping):
        return dict(extra["cold_verification"])
    if isinstance(stage_or_metrics.get("cold_verification"), Mapping):
        return dict(stage_or_metrics["cold_verification"])
    return None


def is_stage_cold_ab_ineligible(stage_or_metrics: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Return ``(True, info)`` when a cold stage sample is marked ineligible for cold A/B aggregation."""
    cv = extract_stage_cold_verification(stage_or_metrics)
    if cv is not None and cv.get("cold_ab_eligible") is False:
        return True, cv
    return False, cv or {}


def _stage_atom_key(stage: StageSpec) -> str:
    atom_id = str((stage.extra_params or {}).get("atom_id") or "").strip()
    return atom_id or str(stage.profile or "").strip()


def should_run_cache_cleanup(
    policy: CacheCleanupPolicy,
    *,
    prev_stage: StageSpec | None,
    curr_stage: StageSpec,
) -> tuple[bool, str]:
    """Decide whether automatic cache cleanup should run before ``curr_stage``."""
    if policy.mode == CacheCleanupMode.OFF or curr_stage.profile in ("env_probe", CACHE_CLEANUP_PROFILE):
        return False, ""
    if prev_stage is not None and prev_stage.profile == CACHE_CLEANUP_PROFILE:
        return False, "skipped_after_explicit_cleanup"

    if policy.mode == CacheCleanupMode.BETWEEN_STAGES:
        if prev_stage is None or prev_stage.profile == "env_probe":
            if is_cold_stage(curr_stage) or policy.cold_verification != ColdVerificationPolicy.OFF:
                return True, f"between_stages:initial_cold->{curr_stage.stage_name}"
            return False, ""
        return True, f"between_stages:{prev_stage.stage_name}->{curr_stage.stage_name}"

    if policy.mode == CacheCleanupMode.BETWEEN_ATOMS:
        if prev_stage is None or prev_stage.profile == "env_probe":
            if is_cold_stage(curr_stage) or policy.cold_verification != ColdVerificationPolicy.OFF:
                return True, f"between_atoms:initial_cold->{curr_stage.stage_name}"
            return False, ""
        prev_atom, curr_atom = _stage_atom_key(prev_stage), _stage_atom_key(curr_stage)
        return (True, f"between_atoms:{prev_atom}->{curr_atom}") if prev_atom != curr_atom else (False, "")

    if policy.mode == CacheCleanupMode.BEFORE_COLD_STAGE:
        return (True, f"before_cold_stage:{curr_stage.stage_name}") if is_cold_stage(curr_stage) else (False, "")

    return False, ""
