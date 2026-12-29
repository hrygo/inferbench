"""Cold-state A/B eligibility filtering and comparability warning helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from inferbench.adapters.analysis.comparability_guard import ComparabilityWarning
from inferbench.domain.cache_cleanup import is_stage_cold_ab_ineligible, is_summary_stage_cold

__all__ = [
    "COLD_DERIVED_METRIC_KEYS",
    "COLD_UNVERIFIED_WARNING_CODE",
    "build_cold_exclusion_warnings",
    "collect_excluded_cold_stages",
    "filter_eligible_stages_for_summary",
    "is_probe_stage_dict",
    "sanitize_arm_summaries_for_cold_ab",
    "stage_matches_filter",
]

COLD_UNVERIFIED_WARNING_CODE = "COLD_STATE_UNVERIFIED_EXCLUDED"
COLD_DERIVED_METRIC_KEYS = (
    "ttft_cold_p50_ms",
    "ttft_cold_p95_ms",
    "cold_vs_warm_speedup",
)
_PROBE_TYPES = frozenset({"env_probe", "cache_cleanup"})


def is_probe_stage_dict(stage: Mapping[str, Any]) -> bool:
    """Return True when a serialized stage dict is an ``env_probe`` or ``cache_cleanup`` probe."""
    if str(stage.get("profile") or "").strip().lower() in _PROBE_TYPES:
        return True
    metrics = stage.get("metrics") if isinstance(stage.get("metrics"), Mapping) else {}
    if str(metrics.get("profile") or "").strip().lower() in _PROBE_TYPES:
        return True
    extra = metrics.get("extra") if isinstance(metrics.get("extra"), Mapping) else {}
    return str(extra.get("probe_type") or "").strip().lower() in _PROBE_TYPES


def stage_matches_filter(st: Mapping[str, Any], stage_filter: str) -> bool:
    """Return True when a serialized stage dict matches ``stage_filter``."""
    target = str(stage_filter or "").strip()
    if not target:
        return False
    m = st.get("metrics") if isinstance(st.get("metrics"), Mapping) else {}
    sname = str(st.get("stage_name") or "")
    bare = sname.split("_", 1)[1] if ("_" in sname and sname.split("_", 1)[0].isdigit()) else sname
    aid = str(
        st.get("atom_id")
        or (st.get("extra_params") or {}).get("atom_id")
        or (st.get("extra") or {}).get("atom_id")
        or (m.get("extra") or {}).get("atom_id")
        or ""
    )
    return target in (sname, bare, aid) or bare.startswith(target + "_")


def collect_excluded_cold_stages(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Collect deduplicated ineligible cold-stage records from a run summary."""
    src = summary.get("summary") if isinstance(summary.get("summary"), Mapping) else summary
    if not isinstance(src, Mapping):
        return []
    by_name: dict[str, dict[str, Any]] = {}
    raw_top = src.get("cold_ab_excluded_stages")
    if isinstance(raw_top, Sequence) and not isinstance(raw_top, (str, bytes)):
        for item in raw_top:
            if isinstance(item, Mapping):
                name = str(item.get("stage_name") or "cold_stage")
                by_name.setdefault(
                    name,
                    {
                        "stage_name": name,
                        "status": str(item.get("status") or "unverifiable"),
                        "reason": str(item.get("reason") or "COLD_STATE_UNVERIFIED"),
                        "detail": str(item.get("detail") or ""),
                    },
                )
    stages = src.get("stages")
    if isinstance(stages, Sequence) and not isinstance(stages, (str, bytes)):
        for st in stages:
            if not isinstance(st, Mapping):
                continue
            ineligible, cv = is_stage_cold_ab_ineligible(st)
            if ineligible:
                name = str(st.get("stage_name") or "cold_stage")
                by_name.setdefault(
                    name,
                    {
                        "stage_name": name,
                        "status": str(cv.get("status") or "unverifiable"),
                        "reason": str(cv.get("reason") or "COLD_STATE_UNVERIFIED"),
                        "detail": str(cv.get("detail") or ""),
                    },
                )
    top_ineligible, top_cv = is_stage_cold_ab_ineligible(src)
    if top_ineligible and not by_name:
        name = str(src.get("stage_name") or src.get("stage") or "cold_stage")
        by_name[name] = {
            "stage_name": name,
            "status": str(top_cv.get("status") or "unverifiable"),
            "reason": str(top_cv.get("reason") or "COLD_STATE_UNVERIFIED"),
            "detail": str(top_cv.get("detail") or ""),
        }
    return list(by_name.values())


def filter_eligible_stages_for_summary(
    summary: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Strip ``cold_ab_eligible=False`` cold stages and recompute top-level steady-state metrics.

    Returns ``(None, excluded)`` when every measurement stage in ``summary`` was
    an excluded unverified cold stage so no eligible sample remains.
    """
    src = summary.get("summary") if isinstance(summary.get("summary"), Mapping) else summary
    excluded = collect_excluded_cold_stages(src)
    if not excluded:
        return dict(src), []

    raw_stages = src.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        if is_summary_stage_cold(src) or is_stage_cold_ab_ineligible(src)[0]:
            return None, excluded
        cleaned = dict(src)
        for k in COLD_DERIVED_METRIC_KEYS:
            cleaned.pop(k, None)
        return cleaned, excluded

    excluded_names = {item["stage_name"] for item in excluded}
    eligible_stages = [
        st
        for st in raw_stages
        if isinstance(st, Mapping)
        and not is_stage_cold_ab_ineligible(st)[0]
        and str(st.get("stage_name") or "") not in excluded_names
    ]
    meas_stages = [
        st
        for st in eligible_stages
        if not is_probe_stage_dict(st)
        and isinstance(st.get("metrics"), Mapping)
        and st.get("metrics")
    ]
    if not meas_stages:
        return None, excluded

    cleaned = dict(src)
    cleaned["stages"] = eligible_stages
    cleaned["stage_count"] = len(eligible_stages)
    for k in (*COLD_DERIVED_METRIC_KEYS, "goodput_tok_s_per_gpu", "goodput", "slo_compliant_tokens", "slo_compliant_count", "completion_tokens_total"):
        cleaned.pop(k, None)
    if isinstance(cleaned.get("extra"), Mapping):
        ex_copy = dict(cleaned["extra"])
        for k in (*COLD_DERIVED_METRIC_KEYS, "goodput"):
            ex_copy.pop(k, None)
        cleaned["extra"] = ex_copy
    if isinstance(cleaned.get("atomic_insights"), Mapping):
        ai_copy = dict(cleaned["atomic_insights"])
        ai_copy.pop("cold_vs_warm_speedup", None)
        ai_copy.setdefault("cold_vs_warm_excluded_reason", excluded[0]["reason"])
        cleaned["atomic_insights"] = ai_copy

    all_metrics = [
        st["metrics"]
        for st in eligible_stages
        if isinstance(st.get("metrics"), Mapping) and st.get("metrics")
    ]
    meas_metrics = [st["metrics"] for st in meas_stages]
    ttft_p50s = [float(m["ttft_p50_ms"]) for m in meas_metrics if m.get("ttft_p50_ms") is not None]
    ttft_p95s = [float(m["ttft_p95_ms"]) for m in meas_metrics if m.get("ttft_p95_ms") is not None]
    tpot_p95s = [float(m["tpot_p95_ms"]) for m in meas_metrics if m.get("tpot_p95_ms") is not None]
    tps_vals = [
        float(m.get("agg_output_tps", m.get("output_tps")))
        for m in meas_metrics
        if m.get("agg_output_tps", m.get("output_tps")) is not None
    ]
    hbm_vals = [float(m["hbm_peak_pct"]) for m in all_metrics if m.get("hbm_peak_pct") is not None]
    ram_vals = [float(m["ram_peak_pct"]) for m in all_metrics if m.get("ram_peak_pct") is not None]
    all_retracted = all(m.get("retracted_delta") is not None for m in meas_metrics)
    all_ttft120 = all(m.get("ttft_gt_120s_count") for m in meas_metrics) if False else all(
        m.get("ttft_gt_120s_count") is not None for m in meas_metrics
    )
    cleaned.update(
        {
            "concurrency": max(int(m.get("concurrency", 1)) for m in meas_metrics),
            "total_requests": sum(int(m.get("total_requests", m.get("ok_count", 0))) for m in meas_metrics),
            "ok_count": sum(int(m.get("ok_count", 0)) for m in meas_metrics),
            "error_count": sum(int(m.get("error_count", 0)) for m in meas_metrics),
            "wall_sec": round(sum(float(m.get("wall_sec", 0.0)) for m in meas_metrics), 3),
            "ttft_p50_ms": max(ttft_p50s) if ttft_p50s else None,
            "ttft_p95_ms": max(ttft_p95s) if ttft_p95s else None,
            "tpot_p95_ms": max(tpot_p95s) if tpot_p95s else None,
            "agg_output_tps": round(sum(tps_vals) / len(tps_vals), 3) if tps_vals else None,
            "hbm_peak_pct": max(hbm_vals) if hbm_vals else cleaned.get("hbm_peak_pct"),
            "ram_peak_pct": max(ram_vals) if ram_vals else cleaned.get("ram_peak_pct"),
            "retracted_delta": sum(int(m["retracted_delta"]) for m in meas_metrics) if all_retracted else None,
            "ttft_gt_120s_count": sum(int(m["ttft_gt_120s_count"]) for m in meas_metrics) if all_ttft120 else None,
        }
    )
    return cleaned, excluded


def build_cold_exclusion_warnings(
    arm_id: str,
    excluded_records: Sequence[Mapping[str, Any]],
) -> list[ComparabilityWarning]:
    """Construct deduplicated ``COLD_STATE_UNVERIFIED_EXCLUDED`` warnings for an arm."""
    seen: set[tuple[str, str]] = set()
    warnings: list[ComparabilityWarning] = []
    for rec in excluded_records:
        sname = str(rec.get("stage_name") or "cold_stage")
        reason = str(rec.get("reason") or "COLD_STATE_UNVERIFIED")
        status = str(rec.get("status") or "unverifiable")
        key = (sname, reason)
        if key in seen:
            continue
        seen.add(key)
        warnings.append(
            ComparabilityWarning(
                code=COLD_UNVERIFIED_WARNING_CODE,
                message=(
                    f"Cold stage {sname!r} excluded from cold A/B comparison: "
                    f"cold_verification_status={status} ({reason})."
                ),
                arm_id=arm_id,
                field="cold_verification",
                waived=False,
            )
        )
    return warnings


def sanitize_arm_summaries_for_cold_ab(
    arm_id: str,
    summaries: Sequence[Mapping[str, Any]],
    *,
    stage_filter: str | None = None,
) -> tuple[list[Mapping[str, Any]], list[ComparabilityWarning]]:
    """Filter ineligible cold samples for an arm and emit ``COLD_STATE_UNVERIFIED_EXCLUDED`` warnings."""
    excluded_all: list[dict[str, Any]] = []
    eligible_out: list[Mapping[str, Any]] = []
    target_filter = str(stage_filter or "").strip()

    for summary in summaries:
        excluded_here = collect_excluded_cold_stages(summary)
        if target_filter:
            stages = summary.get("stages") if isinstance(summary.get("stages"), list) else []
            matched_excluded = [
                rec
                for st in stages
                if isinstance(st, Mapping) and stage_matches_filter(st, target_filter)
                for rec in excluded_here
                if rec["stage_name"] == str(st.get("stage_name") or "")
            ]
            if matched_excluded:
                excluded_all.extend(matched_excluded)
                continue
            if not stages and is_stage_cold_ab_ineligible(summary)[0]:
                excluded_all.extend(excluded_here)
                continue
            eligible_out.append(summary)
            continue

        excluded_all.extend(excluded_here)
        sanitized, _ = filter_eligible_stages_for_summary(summary)
        if sanitized is not None:
            eligible_out.append(sanitized)

    return eligible_out, build_cold_exclusion_warnings(arm_id, excluded_all)
