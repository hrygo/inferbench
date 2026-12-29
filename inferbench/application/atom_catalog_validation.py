"""Semantic warning helpers for composed atomic experiment stages."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

_NON_OPEN_LOOP_PROFILES = frozenset({"env_probe", "cache_cleanup", "slo_knee_point_finder"})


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
        raw_unb = extra.get("open_loop_unbounded")
        ol_unbounded = raw_unb is True or str(raw_unb or "").strip().lower() in ("1", "true", "yes", "on")
        ol_max_inf = _positive_int(extra.get("open_loop_max_in_flight"))
        if (
            profile not in _NON_OPEN_LOOP_PROFILES
            and req_rate > 0
            and not ol_unbounded
            and not (ol_max_inf >= req_rate)
            and (conc <= 1 or conc < req_rate)
        ):
            warnings.append(
                f"Stage {stage_name!r}: open-loop request_rate={req_rate:g} rps with concurrency={conc} "
                "may cap client dispatch and distort tail latency; raise concurrency if pure open-loop arrival is intended."
            )
        cap = _effective_causal_cap(stage, extra)
        if cap is not None and conc > cap:
            warnings.append(
                f"Stage {stage_name!r}: causal session profile {profile!r} limits effective in-flight "
                f"concurrency to <= {cap} (configured concurrency={conc})."
            )
    return warnings


__all__ = ["collect_stage_semantic_warnings"]
