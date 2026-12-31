"""Semantic warning helpers for composed atomic experiment stages."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

_NON_OPEN_LOOP_PROFILES = frozenset({"env_probe", "cache_cleanup", "slo_knee_point_finder"})
DURATION_INCOMPATIBLE_PROFILES = frozenset(
    {
        "env_probe",
        "cache_cleanup",
        "slo_knee_point_finder",
        "coding_long_horizon",
        "coding_branching_tree",
        "conversation_replay",
        "router_session_affinity",
        "prefill_decode_interference",
    }
)


def _positive_float(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return num if num > 0 else 0.0


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _effective_causal_cap(stage: Mapping[str, Any], extra: Mapping[str, Any]) -> int | None:
    profile = str(stage.get("profile") or "").strip()
    num_requests = max(1, _positive_int(stage.get("num_requests")) or 1)
    if profile == "coding_branching_tree":
        bf = _positive_int(extra.get("branch_factor")) or 4
        return max(1, min(num_requests, bf))
    if profile == "coding_long_horizon":
        raw_sessions = _positive_int(extra.get("sessions"))
        if raw_sessions > 0:
            return max(1, min(num_requests, raw_sessions))
        turns = _positive_int(extra.get("turns_per_user") or extra.get("turns")) or 4
        return max(1, min(num_requests, math.ceil(num_requests / turns)))
    if profile == "conversation_replay":
        if extra.get("trace_records") or str(extra.get("trace_path") or "").strip():
            return None
        sessions = _positive_int(extra.get("sessions")) or 8
        return max(1, min(num_requests, sessions))
    if profile == "router_session_affinity":
        raw_ord = extra.get("ordered_by_session", True)
        ordered = (
            raw_ord
            if isinstance(raw_ord, bool)
            else str(raw_ord).strip().lower() not in ("0", "false", "no", "off")
        )
        if not ordered:
            return None
        raw_sessions = _positive_int(extra.get("sessions"))
        if raw_sessions > 0:
            return max(1, min(num_requests, raw_sessions))
        turns = _positive_int(extra.get("turns_per_session")) or 4
        return max(1, min(num_requests, math.ceil(num_requests / turns)))
    return None


def collect_stage_semantic_warnings(stages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Emit non-fatal warnings when concurrency caps conflict with open-loop RPS or causal sessions."""
    warnings: list[str] = []
    for stage in stages:
        stage_name = str(stage.get("stage_name") or stage.get("profile") or "stage")
        profile = str(stage.get("profile") or "").strip()
        extra = stage.get("extra_params") if isinstance(stage.get("extra_params"), Mapping) else {}
        conc = _positive_int(stage.get("concurrency")) or 1
        req_rate = _positive_float(extra.get("request_rate"))
        engine_name = str(stage.get("engine") or "httpx").strip().lower()
        raw_unb = extra.get("open_loop_unbounded")
        ol_unbounded = raw_unb is True or str(raw_unb or "").strip().lower() in ("1", "true", "yes", "on")
        raw_cap_c = extra.get("open_loop_cap_by_concurrency")
        ol_cap_by_c = raw_cap_c is True or str(raw_cap_c or "").strip().lower() in ("1", "true", "yes", "on")
        raw_ss = extra.get("single_stream")
        is_single_stream = raw_ss is True or str(raw_ss or "").strip().lower() in ("1", "true", "yes", "on")
        ol_max_inf = _positive_int(extra.get("open_loop_max_in_flight"))
        extern_capped = engine_name == "evalscope" or (
            engine_name in ("vllm_bench", "sglang_bench") and not ol_unbounded
        )
        httpx_capped = engine_name in ("", "auto", "httpx") and ol_cap_by_c and not ol_unbounded
        explicit_capped = 0 < ol_max_inf < req_rate
        if profile not in _NON_OPEN_LOOP_PROFILES and req_rate > 0:
            if explicit_capped:
                warnings.append(
                    f"Stage {stage_name!r}: open-loop request_rate={req_rate:g} rps with "
                    f"open_loop_max_in_flight={ol_max_inf} may cap client dispatch and distort tail latency; "
                    "raise open_loop_max_in_flight if pure open-loop arrival is intended."
                )
            elif is_single_stream and not (ol_max_inf >= req_rate):
                warnings.append(
                    f"Stage {stage_name!r}: open-loop request_rate={req_rate:g} rps with "
                    "single_stream=true caps in-flight dispatch at 1 and may distort tail latency."
                )
            elif (extern_capped or httpx_capped) and (conc <= 1 or conc < req_rate):
                warnings.append(
                    f"Stage {stage_name!r}: open-loop request_rate={req_rate:g} rps with concurrency={conc} "
                    "may cap client dispatch and distort tail latency; raise concurrency if pure open-loop arrival is intended."
                )
            elif (
                not ol_unbounded
                and not (ol_max_inf >= req_rate)
                and (conc <= 1 or conc < req_rate)
            ):
                warnings.append(
                    f"Stage {stage_name!r}: open-loop request_rate={req_rate:g} rps with concurrency={conc} "
                    "uses httpx elastic FD-safe dispatch (independent of concurrency); set open_loop_max_in_flight or open_loop_unbounded=true to make the cap explicit."
                )
        cap = _effective_causal_cap(stage, extra)
        if cap is not None and conc > cap:
            warnings.append(
                f"Stage {stage_name!r}: causal session profile {profile!r} limits effective in-flight "
                f"concurrency to <= {cap} (configured concurrency={conc})."
            )
    return warnings


def apply_stage_duration_override(
    *,
    extra: dict[str, Any],
    merged_ov: Mapping[str, Any],
    stage_ov_key: str,
    profile: str,
    capture_responses: bool,
    strict: bool,
    warnings_out: list[str] | None,
    record_issue_fn: Any,
    coerce_fn: Any,
) -> None:
    """Validate and normalize ``duration_sec`` on a stage without breaking incompatible profiles."""
    is_dur_incompat = profile in DURATION_INCOMPATIBLE_PROFILES or capture_responses
    raw_val = merged_ov.get("duration_sec") if "duration_sec" in merged_ov and merged_ov["duration_sec"] is not None else extra.get("duration_sec")
    has_explicit = "duration_sec" in merged_ov and merged_ov["duration_sec"] is not None
    if raw_val is None or (not has_explicit and "duration_sec" not in extra):
        return
    try:
        dur_val = coerce_fn(raw_val, ov_key=stage_ov_key)
    except ValueError as exc:
        record_issue_fn(str(exc), strict=strict, warnings_out=warnings_out)
        if not has_explicit:
            extra.pop("duration_sec", None)
        return
    if dur_val == 0:
        extra.pop("duration_sec", None)
    elif is_dur_incompat:
        record_issue_fn(
            f"duration_sec={dur_val:g} is unsupported for {stage_ov_key!r} (profile={profile!r})",
            strict=strict,
            warnings_out=warnings_out,
        )
        extra.pop("duration_sec", None)
    else:
        extra["duration_sec"] = int(dur_val) if dur_val.is_integer() else dur_val


def collect_external_prerequisite_errors(
    *,
    atom_id: str,
    capture_responses: bool,
    effective_templates: Sequence[Any],
    ov_map: Mapping[str, Mapping[str, Any]],
    atom_ov: Mapping[str, Any],
    atom_extra_ov: Mapping[str, Any],
    custom_stage_extras: Sequence[Mapping[str, Any]],
    custom_stage_models: Sequence[str | None],
    has_custom_stages: bool,
    model: str,
    policy: Mapping[str, Any],
    tokenizer_error_fn: Any,
    external_engines: Sequence[str],
) -> dict[str, str]:
    """Return prerequisite blockers preventing external runners from executing this atom."""
    from inferbench.domain.steady_state import resolve_steady_state_mode

    errors: dict[str, str] = {}
    for eng in external_engines:
        for tmpl_idx, tmpl in enumerate(effective_templates):
            stage_ov_peek = ov_map.get(f"{atom_id}.{tmpl.stage_suffix}") or {}
            extra_peek = dict(tmpl.extra_params)
            extra_peek.update(atom_extra_ov)
            extra_peek.update(custom_stage_extras[tmpl_idx])
            if isinstance(stage_ov_peek.get("extra_params"), Mapping):
                extra_peek.update(stage_ov_peek["extra_params"])
            ss_mode_peek = extra_peek.get("steady_state_window_mode", policy.get("steady_state_window_mode"))
            ss_trim_peek = extra_peek.get("steady_state_trim_pct", policy.get("steady_state_trim_pct", 0.0))
            eff_ss_mode, _ = resolve_steady_state_mode(ss_mode_peek, ss_trim_peek)
            if eff_ss_mode != "off":
                errors[eng] = f"steady_state_window_mode={eff_ss_mode!r} requires per-request timestamps from httpx"
                break
            raw_dur = (
                stage_ov_peek.get("duration_sec")
                if "duration_sec" in stage_ov_peek
                else (
                    atom_ov.get("duration_sec")
                    if not has_custom_stages and "duration_sec" in atom_ov
                    else extra_peek.get("duration_sec")
                )
            )
            try:
                dur_val = float(raw_dur or 0.0) if not isinstance(raw_dur, bool) else 0.0
            except (TypeError, ValueError, OverflowError):
                dur_val = 0.0
            if dur_val > 0 and tmpl.profile not in DURATION_INCOMPATIBLE_PROFILES and not capture_responses:
                errors[eng] = f"duration_sec={dur_val:g} is unsupported by external runner {eng!r}; use httpx"
                break
            if eng in ("sglang_bench", "vllm_bench"):
                detail = tokenizer_error_fn(
                    eng,
                    extra_peek,
                    model=str(stage_ov_peek.get("model", custom_stage_models[tmpl_idx] or atom_ov.get("model", model))),
                )
                if detail:
                    errors[eng] = detail
                    break
    return errors


__all__ = [
    "DURATION_INCOMPATIBLE_PROFILES",
    "apply_stage_duration_override",
    "collect_external_prerequisite_errors",
    "collect_stage_semantic_warnings",
]
