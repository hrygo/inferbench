"""Pure-domain strongly typed ExecutionPolicy with fail-fast validation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from inferbench.domain.steady_state import validate_steady_state_config

KNOWN_EXECUTION_POLICY_KEYS: frozenset[str] = frozenset(
    {
        "failure_policy",
        "max_stage_retries",
        "warmup_requests",
        "transient_retry_max",
        "circuit_breaker_threshold",
        "worker_processes",
        "soak_duration_sec",
        "hbm_abort_pct",
        "retracted_delta_abort_max",
        "request_rate",
        "slo_ttft_ms",
        "slo_tpot_ms",
        "ignore_acceptance_criteria",
        "stage_cooldown_sec",
        "request_timeout_sec",
        "read_timeout_sec",
        "ignore_eos",
        "temperature",
        "seed",
        "disable_thinking",
        "chat_template_kwargs",
        "warmup_use_cache_salt",
        "flush_cache_between_stages",
        "allow_fallback_httpx",
        "cache_cleanup_mode",
        "cache_cleanup_on_failure",
        "cache_cleanup_verify_metrics",
        "cache_cleanup_cold_verification",
        "cache_cleanup_cooldown_sec",
        "cache_cleanup_timeout_sec",
        "steady_state_window_mode",
        "steady_state_trim_pct",
        "open_loop_max_in_flight",
        "open_loop_cap_by_concurrency",
        "open_loop_unbounded",
        "open_loop_overload_policy",
        "enable_soak_checkpoint",
        "input_range_ratio",
        "output_range_ratio",
        "prompt_length_calibration",
        "chars_per_token_override",
        "context_growth_mode",
    }
)

_FAILURE_POLICIES = ("fail_fast", "continue_on_failure")
_CACHE_CLEANUP_MODES = ("off", "between_stages", "between_atoms", "before_cold_stage")
_CACHE_CLEANUP_FAILURES = ("warn_and_continue", "fail_fast")
_CACHE_CLEANUP_COLD_VERIFICATIONS = ("off", "lenient", "strict")
_PROMPT_CALIBRATION_MODES = ("off", "auto")
_CONTEXT_GROWTH_MODES = ("fixed_budget", "snowball")
_OPEN_LOOP_OVERLOAD_POLICIES = ("queue", "shed_counted")

_INT_BOUNDS: tuple[tuple[str, int, int], ...] = (
    ("max_stage_retries", 0, 5),
    ("warmup_requests", 0, 16),
    ("transient_retry_max", 0, 5),
    ("circuit_breaker_threshold", 3, 100),
    ("worker_processes", 1, 8),
    ("soak_duration_sec", 60, 86400),
    ("retracted_delta_abort_max", 0, 100_000),
    ("cache_cleanup_cooldown_sec", 0, 120),
    ("open_loop_max_in_flight", 1, 65_535),
)

_FLOAT_BOUNDS: tuple[tuple[str, float, float], ...] = (
    ("stage_cooldown_sec", 0.0, 300.0),
    ("request_timeout_sec", 1.0, 3600.0),
    ("read_timeout_sec", 1.0, 3600.0),
    ("temperature", 0.0, 2.0),
    ("cache_cleanup_timeout_sec", 1.0, 120.0),
    ("steady_state_trim_pct", 0.0, 0.35),
)

_STRICT_RANGE_BOUNDS: tuple[tuple[str, float, float], ...] = (
    ("input_range_ratio", 0.0, 0.95),
    ("output_range_ratio", 0.0, 0.95),
    ("chars_per_token_override", 0.5, 12.0),
)

_BOOL_KEYS: tuple[str, ...] = (
    "ignore_acceptance_criteria",
    "ignore_eos",
    "disable_thinking",
    "warmup_use_cache_salt",
    "flush_cache_between_stages",
    "allow_fallback_httpx",
    "cache_cleanup_verify_metrics",
    "open_loop_cap_by_concurrency",
    "open_loop_unbounded",
    "enable_soak_checkpoint",
)


def _is_present(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


@dataclass(frozen=True)
class ExecutionPolicy:
    """Validated Run- and Stage-level execution policy for atomic experiments."""

    failure_policy: str = "fail_fast"
    max_stage_retries: int | None = None
    warmup_requests: int | None = None
    transient_retry_max: int | None = None
    circuit_breaker_threshold: int | None = None
    worker_processes: int | None = None
    soak_duration_sec: int | None = None
    hbm_abort_pct: float | None = None
    retracted_delta_abort_max: int | None = None
    request_rate: float | None = None
    slo_ttft_ms: float | None = None
    slo_tpot_ms: float | None = None
    ignore_acceptance_criteria: bool | None = None
    stage_cooldown_sec: float | None = None
    request_timeout_sec: float | None = None
    read_timeout_sec: float | None = None
    ignore_eos: bool | None = None
    temperature: float | None = None
    seed: int | None = None
    disable_thinking: bool | None = None
    chat_template_kwargs: dict[str, Any] | None = None
    warmup_use_cache_salt: bool | None = None
    flush_cache_between_stages: bool | None = None
    allow_fallback_httpx: bool | None = None
    cache_cleanup_mode: str | None = None
    cache_cleanup_on_failure: str | None = None
    cache_cleanup_verify_metrics: bool | None = None
    cache_cleanup_cold_verification: str | None = None
    cache_cleanup_cooldown_sec: int | None = None
    cache_cleanup_timeout_sec: float | None = None
    steady_state_window_mode: str | None = None
    steady_state_trim_pct: float | None = None
    open_loop_max_in_flight: int | None = None
    open_loop_cap_by_concurrency: bool | None = None
    open_loop_unbounded: bool | None = None
    open_loop_overload_policy: str | None = None
    enable_soak_checkpoint: bool | None = None
    input_range_ratio: float | None = None
    output_range_ratio: float | None = None
    prompt_length_calibration: str | None = None
    chars_per_token_override: float | None = None
    context_growth_mode: str | None = None

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        recipe_id: str | None = None,
        strict: bool = True,
        warnings_out: list[str] | None = None,
    ) -> ExecutionPolicy:
        """Validate and construct an ``ExecutionPolicy`` from a raw dictionary."""
        src = dict(raw or {})
        if "retracted_abort_delta" in src:
            alias_val = src.pop("retracted_abort_delta")
            if not _is_present(src.get("retracted_delta_abort_max")):
                src["retracted_delta_abort_max"] = alias_val
        if "cache_cleanup_enabled" in src:
            enabled_val = src.pop("cache_cleanup_enabled")
            if not _is_present(src.get("cache_cleanup_mode")):
                enabled = (
                    enabled_val
                    if isinstance(enabled_val, bool)
                    else str(enabled_val).strip().lower() in ("1", "true", "yes", "on")
                )
                src["cache_cleanup_mode"] = "between_atoms" if enabled else "off"

        unknown_keys = sorted(k for k in src if k not in KNOWN_EXECUTION_POLICY_KEYS)
        if unknown_keys:
            msg = (
                f"Unknown execution_policy keys: {', '.join(unknown_keys)}; "
                f"supported={sorted(KNOWN_EXECUTION_POLICY_KEYS)}"
            )
            if strict:
                raise ValueError(msg)
            if warnings_out is not None:
                warnings_out.append(msg)

        default_failure = "continue_on_failure" if recipe_id == "soak_24h_unattended" else "fail_fast"
        raw_fp = src.get("failure_policy")
        failure_policy = str(raw_fp if _is_present(raw_fp) else default_failure).strip().lower()
        if failure_policy not in _FAILURE_POLICIES:
            msg = (
                f"Invalid execution_policy.failure_policy {raw_fp!r}; "
                f"supported={list(_FAILURE_POLICIES)}"
            )
            if strict:
                raise ValueError(msg)
            if warnings_out is not None:
                warnings_out.append(msg)
            failure_policy = default_failure

        kwargs: dict[str, Any] = {"failure_policy": failure_policy}
        for key, lo, hi in _INT_BOUNDS:
            if _is_present(src.get(key)):
                kwargs[key] = max(lo, min(hi, int(src[key])))

        for key, lo, hi in _FLOAT_BOUNDS:
            if _is_present(src.get(key)):
                raw_val = src[key]
                if isinstance(raw_val, bool):
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: bool is not allowed"
                    if strict:
                        raise ValueError(msg)
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                try:
                    fval = float(raw_val)
                except (TypeError, ValueError, OverflowError) as exc:
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: must be a finite number"
                    if strict:
                        raise ValueError(msg) from exc
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                if not math.isfinite(fval):
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: must be finite"
                    if strict:
                        raise ValueError(msg)
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                kwargs[key] = max(lo, min(hi, fval))

        raw_hbm_abort = src.get("hbm_abort_pct")
        if _is_present(raw_hbm_abort):
            hbm_abort_val = float(raw_hbm_abort)
            if hbm_abort_val > 0:
                kwargs["hbm_abort_pct"] = max(70.0, min(99.9, hbm_abort_val))

        if _is_present(src.get("request_rate")):
            rr = float(src["request_rate"])
            if rr > 0:
                kwargs["request_rate"] = round(rr, 3)

        if _is_present(src.get("slo_ttft_ms")):
            kwargs["slo_ttft_ms"] = max(50.0, float(src["slo_ttft_ms"]))

        if _is_present(src.get("slo_tpot_ms")):
            kwargs["slo_tpot_ms"] = max(5.0, float(src["slo_tpot_ms"]))

        if _is_present(src.get("seed")):
            kwargs["seed"] = int(src["seed"])

        if "chat_template_kwargs" in src and src["chat_template_kwargs"] is not None:
            ctk = src["chat_template_kwargs"]
            if isinstance(ctk, Mapping):
                kwargs["chat_template_kwargs"] = dict(ctk)
            elif strict:
                raise ValueError(
                    "execution_policy.chat_template_kwargs must be a mapping, "
                    f"got {type(ctk).__name__}"
                )
            elif warnings_out is not None:
                warnings_out.append(
                    f"Ignored non-mapping execution_policy.chat_template_kwargs ({type(ctk).__name__})"
                )

        for bool_key in _BOOL_KEYS:
            if bool_key in src and src[bool_key] is not None:
                kwargs[bool_key] = bool(src[bool_key])

        if _is_present(src.get("cache_cleanup_mode")):
            cc_mode = str(src["cache_cleanup_mode"]).strip().lower()
            if cc_mode not in _CACHE_CLEANUP_MODES:
                msg = (
                    f"Invalid execution_policy.cache_cleanup_mode {src['cache_cleanup_mode']!r}; "
                    f"supported={list(_CACHE_CLEANUP_MODES)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["cache_cleanup_mode"] = cc_mode

        if _is_present(src.get("cache_cleanup_on_failure")):
            cc_fail = str(src["cache_cleanup_on_failure"]).strip().lower()
            if cc_fail not in _CACHE_CLEANUP_FAILURES:
                msg = (
                    f"Invalid execution_policy.cache_cleanup_on_failure {src['cache_cleanup_on_failure']!r}; "
                    f"supported={list(_CACHE_CLEANUP_FAILURES)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["cache_cleanup_on_failure"] = cc_fail

        if _is_present(src.get("cache_cleanup_cold_verification")):
            cc_cold = str(src["cache_cleanup_cold_verification"]).strip().lower()
            if cc_cold not in _CACHE_CLEANUP_COLD_VERIFICATIONS:
                msg = (
                    f"Invalid execution_policy.cache_cleanup_cold_verification "
                    f"{src['cache_cleanup_cold_verification']!r}; "
                    f"supported={list(_CACHE_CLEANUP_COLD_VERIFICATIONS)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["cache_cleanup_cold_verification"] = cc_cold

        for key, lo, hi in _STRICT_RANGE_BOUNDS:
            if _is_present(src.get(key)):
                raw_val = src[key]
                if isinstance(raw_val, bool):
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: bool is not allowed"
                    if strict:
                        raise ValueError(msg)
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                try:
                    fval = float(raw_val)
                except (TypeError, ValueError, OverflowError) as exc:
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: must be a finite number"
                    if strict:
                        raise ValueError(msg) from exc
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                if not math.isfinite(fval) or not (lo <= fval <= hi):
                    msg = f"Invalid execution_policy.{key} {raw_val!r}: must be in [{lo}, {hi}]"
                    if strict:
                        raise ValueError(msg)
                    if warnings_out is not None:
                        warnings_out.append(msg)
                    continue
                kwargs[key] = round(fval, 4)

        if _is_present(src.get("prompt_length_calibration")):
            cal_mode = str(src["prompt_length_calibration"]).strip().lower()
            if cal_mode not in _PROMPT_CALIBRATION_MODES:
                msg = (
                    f"Invalid execution_policy.prompt_length_calibration {src['prompt_length_calibration']!r}; "
                    f"supported={list(_PROMPT_CALIBRATION_MODES)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["prompt_length_calibration"] = cal_mode

        if _is_present(src.get("context_growth_mode")):
            growth_mode = str(src["context_growth_mode"]).strip().lower()
            if growth_mode not in _CONTEXT_GROWTH_MODES:
                msg = (
                    f"Invalid execution_policy.context_growth_mode {src['context_growth_mode']!r}; "
                    f"supported={list(_CONTEXT_GROWTH_MODES)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["context_growth_mode"] = growth_mode

        if _is_present(src.get("open_loop_overload_policy")):
            ol_overload = str(src["open_loop_overload_policy"]).strip().lower()
            if ol_overload not in _OPEN_LOOP_OVERLOAD_POLICIES:
                msg = (
                    f"Invalid execution_policy.open_loop_overload_policy {src['open_loop_overload_policy']!r}; "
                    f"supported={list(_OPEN_LOOP_OVERLOAD_POLICIES)}"
                )
                if strict:
                    raise ValueError(msg)
                if warnings_out is not None:
                    warnings_out.append(msg)
            else:
                kwargs["open_loop_overload_policy"] = ol_overload

        if _is_present(src.get("steady_state_window_mode")) or _is_present(src.get("steady_state_trim_pct")):
            try:
                v_mode, v_trim = validate_steady_state_config(
                    kwargs.get("steady_state_window_mode", src.get("steady_state_window_mode")),
                    kwargs.get("steady_state_trim_pct", src.get("steady_state_trim_pct")),
                )
            except ValueError as exc:
                if strict:
                    raise
                if warnings_out is not None:
                    warnings_out.append(str(exc))
                kwargs.pop("steady_state_window_mode", None)
                kwargs.pop("steady_state_trim_pct", None)
            else:
                if v_mode is not None:
                    kwargs["steady_state_window_mode"] = v_mode
                if v_trim is not None:
                    kwargs["steady_state_trim_pct"] = v_trim

        if recipe_id == "soak_24h_unattended":
            kwargs.setdefault("soak_duration_sec", 86400)
            kwargs.setdefault("transient_retry_max", 2)
            kwargs.setdefault("circuit_breaker_threshold", 15)
            kwargs.setdefault("warmup_requests", 2)

        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        """Serialize only explicitly set policy knobs (always including ``failure_policy``)."""
        out: dict[str, Any] = {"failure_policy": self.failure_policy}
        for key in sorted(KNOWN_EXECUTION_POLICY_KEYS):
            if key == "failure_policy":
                continue
            val = getattr(self, key)
            if val is None:
                continue
            out[key] = dict(val) if isinstance(val, dict) else val
        return out


__all__ = ["ExecutionPolicy", "KNOWN_EXECUTION_POLICY_KEYS"]
