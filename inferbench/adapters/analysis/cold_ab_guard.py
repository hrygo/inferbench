"""Cold-state A/B eligibility filtering and comparability warning helpers."""

from __future__ import annotations

import math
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

    def _num(val: Any, *, allow_zero: bool = True) -> float | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        f = float(val)
        if not math.isfinite(f):
            return None
        return f if (f >= 0.0 if allow_zero else f > 0.0) else None

    cleaned = dict(src)
    cleaned["stages"] = eligible_stages
    cleaned["stage_count"] = len(eligible_stages)
    for k in (
        *COLD_DERIVED_METRIC_KEYS,
        "goodput_tok_s_per_gpu",
        "goodput",
        "slo_compliant_tokens",
        "slo_compliant_count",
        "completion_tokens_total",
        "empty_content_count",
        "tag_leak_count",
        "ufffd_count",
    ):
        cleaned.pop(k, None)
    if isinstance(cleaned.get("extra"), Mapping):
        ex_copy = dict(cleaned["extra"])
        for k in (*COLD_DERIVED_METRIC_KEYS, "goodput", "ufffd_count", "slo_compliant_tokens", "slo_compliant_count"):
            ex_copy.pop(k, None)
        cleaned["extra"] = ex_copy
    if isinstance(cleaned.get("atomic_insights"), Mapping):
        ai_copy = dict(cleaned["atomic_insights"])
        ai_copy.pop("cold_vs_warm_speedup", None)
        ai_copy.setdefault("cold_vs_warm_excluded_reason", excluded[0]["reason"])
        if isinstance(ai_copy.get("goodput_stages"), list):
            rem_gp = [
                g
                for g in ai_copy["goodput_stages"]
                if isinstance(g, Mapping) and str(g.get("stage_name") or "") not in excluded_names
            ]
            if rem_gp:
                ai_copy["goodput_stages"] = rem_gp
                ai_copy["best_goodput_rps"] = max(float(g.get("goodput_rps", 0.0)) for g in rem_gp)
            else:
                ai_copy.pop("goodput_stages", None)
                ai_copy.pop("best_goodput_rps", None)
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
    any_stage_hbm = any(
        isinstance(s, Mapping) and isinstance(s.get("metrics"), Mapping) and s["metrics"].get("hbm_peak_pct") is not None
        for s in raw_stages
    )
    any_stage_ram = any(
        isinstance(s, Mapping) and isinstance(s.get("metrics"), Mapping) and s["metrics"].get("ram_peak_pct") is not None
        for s in raw_stages
    )
    hbm_vals = [float(m["hbm_peak_pct"]) for m in all_metrics if m.get("hbm_peak_pct") is not None]
    ram_vals = [float(m["ram_peak_pct"]) for m in all_metrics if m.get("ram_peak_pct") is not None]
    all_retracted = all(m.get("retracted_delta") is not None for m in meas_metrics)
    all_ttft120 = all(m.get("ttft_gt_120s_count") is not None for m in meas_metrics)
    total_reqs = sum(int(m.get("total_requests", m.get("ok_count", 0))) for m in meas_metrics)
    total_errs = sum(int(m.get("error_count", 0)) for m in meas_metrics)
    total_wall = round(sum(float(m.get("wall_sec", 0.0)) for m in meas_metrics), 3)
    cleaned.update(
        {
            "concurrency": max(int(m.get("concurrency", 1)) for m in meas_metrics),
            "total_requests": total_reqs,
            "ok_count": sum(int(m.get("ok_count", 0)) for m in meas_metrics),
            "error_count": total_errs,
            "wall_sec": total_wall,
            "ttft_p50_ms": max(ttft_p50s) if ttft_p50s else None,
            "ttft_p95_ms": max(ttft_p95s) if ttft_p95s else None,
            "tpot_p95_ms": max(tpot_p95s) if tpot_p95s else None,
            "agg_output_tps": round(sum(tps_vals) / len(tps_vals), 3) if tps_vals else None,
            "hbm_peak_pct": max(hbm_vals) if hbm_vals else (None if any_stage_hbm else cleaned.get("hbm_peak_pct")),
            "ram_peak_pct": max(ram_vals) if ram_vals else (None if any_stage_ram else cleaned.get("ram_peak_pct")),
            "retracted_delta": sum(int(m["retracted_delta"]) for m in meas_metrics) if all_retracted else None,
            "ttft_gt_120s_count": sum(int(m["ttft_gt_120s_count"]) for m in meas_metrics) if all_ttft120 else None,
        }
    )

    for q_key in ("empty_content_count", "tag_leak_count"):
        q_vals = [int(m[q_key]) for m in meas_metrics if m.get(q_key) is not None and not isinstance(m.get(q_key), bool)]
        if q_vals and (len(q_vals) == len(meas_metrics) or any(v > 0 for v in q_vals)):
            cleaned[q_key] = sum(q_vals)
    ufffd_vals: list[int] = []
    for m in meas_metrics:
        raw_u = m.get("ufffd_count")
        if raw_u is None and isinstance(m.get("extra"), Mapping):
            raw_u = m["extra"].get("ufffd_count")
        if raw_u is not None and not isinstance(raw_u, bool):
            ufffd_vals.append(int(raw_u))
    if ufffd_vals and (len(ufffd_vals) == len(meas_metrics) or any(v > 0 for v in ufffd_vals)):
        ufffd_sum = sum(ufffd_vals)
        cleaned["ufffd_count"] = ufffd_sum
        ex_u = dict(cleaned["extra"]) if isinstance(cleaned.get("extra"), Mapping) else {}
        ex_u["ufffd_count"] = ufffd_sum
        cleaned["extra"] = ex_u

    gpus = _num(cleaned.get("total_allocated_gpus", cleaned.get("allocated_gpus", cleaned.get("gpu_count"))), allow_zero=False)
    stage_tokens: list[float | None] = []
    stage_ctoks: list[float | None] = []
    stage_scs: list[int | None] = []
    has_explicit_ct = False
    has_explicit_slo = False
    for m in meas_metrics:
        ex_m = m.get("extra") if isinstance(m.get("extra"), Mapping) else {}
        s_wall = _num(m.get("wall_sec"), allow_zero=False)
        s_reqs = int(m.get("total_requests", m.get("ok_count", 0)) or 0)
        s_errs = int(m.get("error_count", 0) or 0)
        exp_ct = _num(m.get("completion_tokens_total"))
        if exp_ct is None:
            exp_ct = _num(ex_m.get("completion_tokens_total"))
        if exp_ct is not None:
            has_explicit_ct = True
            s_tok: float | None = exp_ct
        else:
            s_tps = _num(m.get("agg_output_tps", m.get("output_tps")))
            s_tok = (s_tps * s_wall) if (s_tps is not None and s_wall is not None) else None
        stage_tokens.append(s_tok)

        gp_m = (
            m.get("goodput")
            if isinstance(m.get("goodput"), Mapping)
            else (ex_m.get("goodput") if isinstance(ex_m.get("goodput"), Mapping) else {})
        )
        s_ctok = _num(m.get("slo_compliant_tokens"))
        if s_ctok is None:
            s_ctok = _num(gp_m.get("slo_compliant_tokens"))
        raw_sc = gp_m.get("slo_compliant_count", m.get("slo_compliant_count"))
        s_sc = int(raw_sc) if (isinstance(raw_sc, int) and not isinstance(raw_sc, bool) and raw_sc >= 0) else None
        s_gp_gpu = _num(m.get("goodput_tok_s_per_gpu"))
        if s_gp_gpu is None:
            s_gp_gpu = _num(gp_m.get("goodput_tok_s_per_gpu"))
        if s_ctok is not None or s_sc is not None or s_gp_gpu is not None or bool(gp_m):
            has_explicit_slo = True
        eff_sc = s_sc
        if s_ctok is None:
            if s_sc is not None:
                if s_sc == 0:
                    s_ctok = 0.0
                elif s_tok is not None and s_reqs > 0 and s_sc == s_reqs:
                    s_ctok = s_tok
            elif s_gp_gpu is not None and s_wall is not None and gpus is not None:
                s_ctok = s_gp_gpu * s_wall * gpus
            elif not gp_m:
                s_ttft = _num(m.get("ttft_p95_ms"))
                s_tpot = _num(m.get("tpot_p95_ms"))
                if s_errs == 0 and s_ttft is not None and s_ttft <= 2000.0 and s_tpot is not None and s_tpot <= 50.0:
                    s_ctok = s_tok
                    eff_sc = s_reqs
        stage_ctoks.append(s_ctok)
        stage_scs.append(eff_sc)

    comp_total: float | None = None
    if all(t is not None for t in stage_tokens):
        comp_total = round(sum(t for t in stage_tokens if t is not None), 3)
        if has_explicit_ct or "completion_tokens_total" in src or len(meas_metrics) > 1:
            cleaned["completion_tokens_total"] = (
                int(comp_total) if (has_explicit_ct and float(comp_total).is_integer()) else comp_total
            )
    if has_explicit_slo:
        gp_summary: dict[str, Any] = {}
        if all(sc is not None for sc in stage_scs):
            agg_sc = sum(sc for sc in stage_scs if sc is not None)
            cleaned["slo_compliant_count"] = agg_sc
            gp_summary = {
                "total_requests": total_reqs,
                "slo_compliant_count": agg_sc,
                "slo_attainment_rate": round(agg_sc / total_reqs, 4) if total_reqs > 0 else 0.0,
                "goodput_rps": round(agg_sc / max(0.001, total_wall), 3),
            }
        if all(ct is not None for ct in stage_ctoks):
            agg_ctok = round(sum(ct for ct in stage_ctoks if ct is not None), 3)
            agg_ctok_out: int | float = int(agg_ctok) if float(agg_ctok).is_integer() else agg_ctok
            cleaned["slo_compliant_tokens"] = agg_ctok_out
            if gp_summary:
                gp_summary["slo_compliant_tokens"] = agg_ctok_out
            if total_errs == 0 and total_wall > 0 and gpus is not None:
                gp_val = round(float(agg_ctok) / (total_wall * gpus), 4)
                cleaned["goodput_tok_s_per_gpu"] = gp_val
                if gp_summary:
                    gp_summary["goodput_tok_s_per_gpu"] = gp_val
        if gp_summary:
            cleaned["goodput"] = gp_summary
            if isinstance(cleaned.get("extra"), Mapping):
                ex_gp = dict(cleaned["extra"])
                ex_gp["goodput"] = dict(gp_summary)
                cleaned["extra"] = ex_gp
    elif "goodput_tok_s_per_gpu" in src and total_errs == 0 and total_wall > 0 and gpus is not None and comp_total is not None:
        agg_ttft = _num(cleaned.get("ttft_p95_ms"))
        agg_tpot = _num(cleaned.get("tpot_p95_ms"))
        if agg_ttft is not None and agg_ttft <= 2000.0 and agg_tpot is not None and agg_tpot <= 50.0:
            cleaned["goodput_tok_s_per_gpu"] = round(float(comp_total) / (total_wall * gpus), 4)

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
