"""Token length audit helper comparing planned vs actual usage token counts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from inferbench.domain.calculators import percentile


def _resolve_prompt_token_source(usage_count: int, estimated_count: int) -> str:
    if usage_count > 0 and estimated_count == 0:
        return "usage"
    if estimated_count > 0 and usage_count == 0:
        return "estimated"
    if usage_count > 0 and estimated_count > 0:
        return "mixed"
    return ""


def build_token_length_audit(
    *,
    target_prompt_tokens: int,
    prompt_tokens: Sequence[int],
    usage_prompt_tokens: Sequence[int],
    completion_tokens: Sequence[int],
    prompt_usage_count: int,
    prompt_estimated_count: int,
    drift_warn_pct: float = 15.0,
) -> dict[str, Any] | None:
    """Summarize actual prompt/completion token distributions and prompt length drift."""
    p_vals = [float(x) for x in prompt_tokens if x is not None and x >= 0]
    u_vals = [float(x) for x in usage_prompt_tokens if x is not None and x > 0]
    c_vals = [float(x) for x in completion_tokens if x is not None and x >= 0]
    if not p_vals and not c_vals:
        return None

    target = max(0, int(target_prompt_tokens or 0))
    source = _resolve_prompt_token_source(int(prompt_usage_count), int(prompt_estimated_count))
    audit: dict[str, Any] = {
        "target_prompt_tokens": target,
        "prompt_token_source": source,
        "prompt_token_source_breakdown": {
            "usage": int(prompt_usage_count),
            "estimated": int(prompt_estimated_count),
        },
    }
    if p_vals:
        audit["actual_prompt_tokens_mean"] = round(sum(p_vals) / len(p_vals), 2)
        p50 = percentile(p_vals, 50.0)
        p95 = percentile(p_vals, 95.0)
        audit["actual_prompt_tokens_p50"] = round(p50, 2) if p50 is not None else None
        audit["actual_prompt_tokens_p95"] = round(p95, 2) if p95 is not None else None
    if target > 0 and u_vals:
        usage_mean = sum(u_vals) / len(u_vals)
        drift_pct = round(((usage_mean - target) / target) * 100.0, 2)
        audit["prompt_token_drift_pct"] = drift_pct
        if abs(drift_pct) > drift_warn_pct:
            audit["prompt_token_drift_warning"] = (
                f"Actual usage prompt_tokens mean ({usage_mean:.1f}) drifted {drift_pct:+.1f}% "
                f"from target_prompt_tokens ({target}); exceeds ±{drift_warn_pct:.0f}% threshold."
            )
    if c_vals:
        c50 = percentile(c_vals, 50.0)
        c95 = percentile(c_vals, 95.0)
        audit["actual_completion_tokens_p50"] = round(c50, 2) if c50 is not None else None
        audit["actual_completion_tokens_mean"] = round(sum(c_vals) / len(c_vals), 2)
        audit["actual_completion_tokens_p95"] = round(c95, 2) if c95 is not None else None
    return audit


__all__ = ["build_token_length_audit"]
