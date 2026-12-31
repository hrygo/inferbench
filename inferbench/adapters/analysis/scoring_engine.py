"""Rank-reversal-free Scorecard v2 engine: dynamic Goodput, SLO guardrails, utility scoring & Holm-Bonferroni."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from typing import Any

from inferbench.domain.memory_policy import attribute_memory_pct, describe_memory_attribution
from inferbench.domain.scoring_policy import (
    SCORING_PRESETS,
    EvidenceGrade,
    ScorecardDecision,
    ScoringDimensionSpec,
    ScoringPolicy,
    decision_to_canonical_verdict,
)
from inferbench.domain.study import MIN_REPLICATE_BOOTSTRAP, ParetoAxisSpec, RoutingSplitPolicy


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _metric_lookup(metrics: Mapping[str, Any], key: str) -> float | None:
    v = _finite(metrics.get(key))
    if v is not None:
        return v
    if key == "s2b_tpot_p95_ms":
        return _finite(metrics.get("tpot_p95_ms"))
    if key == "tpot_p95_ms":
        return _finite(metrics.get("s2b_tpot_p95_ms"))
    if key == "itl_p99_ms":
        return _finite(metrics.get("tpot_p99_ms"))
    if key == "goodput_tok_s_per_gpu":
        return _finite(metrics.get("agg_output_tps")) if _finite(metrics.get("total_allocated_gpus")) is None else None
    return None


def derive_scoring_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Attach derived utility metrics (`hbm_headroom_pct`, `efficiency_tok_s_per_gpu`, `quality_score_pct`)."""
    out = dict(metrics)
    hbm_used = _finite(out.get("hbm_live_pct"))
    if hbm_used is None:
        hbm_used = _finite(out.get("hbm_peak_pct"))
    if hbm_used is not None and out.get("hbm_headroom_pct") is None:
        out["hbm_headroom_pct"] = round(max(0.0, 100.0 - hbm_used), 4)
    if out.get("efficiency_tok_s_per_gpu") is None:
        gp = _finite(out.get("goodput_tok_s_per_gpu"))
        tps = _finite(out.get("agg_output_tps"))
        gpus = _finite(out.get("total_allocated_gpus"))
        if gp is not None:
            out["efficiency_tok_s_per_gpu"] = gp
        elif tps is not None and gpus is not None and gpus > 0:
            out["efficiency_tok_s_per_gpu"] = round(tps / gpus, 4)
    if out.get("quality_score_pct") is None:
        for key in ("quality_score", "lcb45_score", "pass_rate", "accuracy"):
            qv = _finite(out.get(key))
            if qv is not None:
                out["quality_score_pct"] = round(qv * 100.0 if 0.0 <= qv <= 1.0 else qv, 4)
                break
    if out.get("itl_p99_ms") is None and _finite(out.get("tpot_p99_ms")) is not None:
        out["itl_p99_ms"] = _finite(out.get("tpot_p99_ms"))
    return out


def compute_dynamic_goodput(
    summary: Mapping[str, Any],
    norm: Any,
    metrics: Mapping[str, Any],
    policy: ScoringPolicy,
    traces: Sequence[Mapping[str, Any]] | None = None,
) -> float | None:
    """Compute Goodput (tok/s/GPU) strictly bound to the active policy SLO contract."""
    wall = _finite(metrics.get("wall_sec"))
    gpus = _finite(metrics.get("total_allocated_gpus"))
    if wall is None or wall <= 0 or gpus is None or gpus <= 0:
        return None
    err_cnt = int(getattr(norm, "error_count", 0) or 0)
    total_reqs = int(getattr(norm, "total_requests", 0) or metrics.get("total_requests") or 0)
    err_rate = err_cnt / total_reqs if total_reqs > 0 else (1.0 if err_cnt > 0 else 0.0)
    if err_rate > policy.max_error_rate:
        return 0.0

    ttft_lim = policy.goodput_slo_ttft_p95_ms
    tpot_lim = policy.goodput_slo_tpot_p95_ms
    if traces:
        compliant_tokens = 0.0
        saw_any = False
        for row in traces:
            if not isinstance(row, Mapping):
                continue
            saw_any = True
            if row.get("error_code") or row.get("error"):
                continue
            t_ttft = _finite(row.get("scheduled_ttft_ms"))
            if t_ttft is None:
                t_ttft = _finite(row.get("ttft_ms"))
            t_tpot = _finite(row.get("tpot_ms"))
            if ttft_lim is not None and (t_ttft is None or t_ttft > ttft_lim):
                continue
            if tpot_lim is not None and (t_tpot is None or t_tpot > tpot_lim):
                continue
            tok = _finite(row.get("completion_tokens"))
            if tok is None:
                tok = _finite(row.get("output_tokens"))
            compliant_tokens += max(0.0, tok or 0.0)
        if saw_any:
            return round(compliant_tokens / (wall * gpus), 4)

    tokens = _finite(metrics.get("completion_tokens_total"))
    if tokens is None and _finite(getattr(norm, "agg_output_tps", None)) is not None:
        tokens = max(0.0, float(norm.agg_output_tps) * wall)
    ttft = _finite(getattr(norm, "ttft_p95_ms", None))
    tpot = _finite(metrics.get("s2b_tpot_p95_ms"))
    if tpot is None:
        tpot = _finite(getattr(norm, "tpot_p95_ms", None))
    ttft_ok = True if ttft_lim is None else (ttft is not None and ttft <= ttft_lim)
    tpot_ok = True if tpot_lim is None else (tpot is not None and tpot <= tpot_lim)
    if ttft_ok and tpot_ok:
        src = summary if isinstance(summary, Mapping) else {}
        direct_gp = _finite(src.get("goodput_tok_s_per_gpu"))
        if direct_gp is not None and direct_gp >= 0:
            return round(direct_gp, 4)
        if tokens is not None and tokens >= 0:
            return round(tokens / (wall * gpus), 4)
        return None
    return 0.0


def evaluate_policy_guardrails(
    norm: Any,
    metrics: Mapping[str, Any],
    policy: ScoringPolicy,
    *,
    baseline_metrics: Mapping[str, Any] | None = None,
    expected_retractions: bool = False,
) -> dict[str, Any]:
    """Evaluate Platform Invariants (hard floor) + Scenario SLO Contract (one-sided, un-dimmed)."""
    inv = policy.platform_invariants
    checks: list[dict[str, Any]] = []
    hard_violations: list[str] = []
    soft_penalties: list[dict[str, Any]] = []
    p1_level = "GREEN"

    def record(code: str, label: str, passed: bool, observed: str, threshold: str, *, hard: bool, level: str = "RED") -> None:
        nonlocal p1_level
        checks.append({"code": code, "label": label, "passed": passed, "observed": observed, "threshold": threshold, "tier": "invariant" if hard else "slo"})
        if not passed:
            if hard:
                if code not in hard_violations:
                    hard_violations.append(code)
                p1_level = "RED"
            elif level == "YELLOW" and p1_level == "GREEN":
                p1_level = "YELLOW"

    # --- Platform Invariants ---
    err_cnt = int(getattr(norm, "error_count", 0) or 0)
    total_reqs = int(getattr(norm, "total_requests", 0) or metrics.get("total_requests") or 0)
    err_rate = err_cnt / total_reqs if total_reqs > 0 else (1.0 if err_cnt > 0 else 0.0)
    record("ERROR_RATE", "错误率", err_rate <= policy.max_error_rate, f"{err_rate * 100:.3f}%", f"≤ {policy.max_error_rate * 100:.3f}%", hard=True)

    ret_delta = getattr(norm, "retracted_delta", None)
    if ret_delta is not None and not expected_retractions:
        record("RETRACTED_DELTA", "非预期驱逐回退", int(ret_delta) <= 0, str(int(ret_delta)), "== 0", hard=True)

    ttft_120s = getattr(norm, "ttft_gt_120s_count", None)
    if ttft_120s is not None:
        record("TTFT_TIMEOUT", "TTFT 超时 (>120s)", int(ttft_120s) <= 0, str(int(ttft_120s)), "== 0", hard=True)

    hbm_raw = getattr(norm, "hbm_peak_pct", None)
    if hbm_raw is not None:
        attr = attribute_memory_pct(hbm_raw, baseline_pct=getattr(norm, "hbm_baseline_pct", None), static_reserved_pct=getattr(norm, "hbm_static_reserved_pct", None))
        hbm_eff = attr.pressure_pct if attr.pressure_pct is not None else float(hbm_raw)
        record("HBM_PEAK", "显存压力 HBM", hbm_eff <= inv.hbm_live_abort_pct_max, f"{hbm_eff:.1f}%", f"≤ {inv.hbm_live_abort_pct_max:.0f}%", hard=True)
        _ = describe_memory_attribution("HBM", attr)

    ram_raw = getattr(norm, "ram_peak_pct", None)
    if ram_raw is not None:
        attr_r = attribute_memory_pct(ram_raw, baseline_pct=getattr(norm, "ram_baseline_pct", None), static_reserved_pct=getattr(norm, "ram_static_reserved_pct", None))
        ram_eff = attr_r.pressure_pct if attr_r.pressure_pct is not None else float(ram_raw)
        record("RAM_PEAK", "内存压力 RAM", ram_eff <= inv.ram_live_abort_pct_max, f"{ram_eff:.1f}%", f"≤ {inv.ram_live_abort_pct_max:.0f}%", hard=True)

    qg = inv.p0_quality_gates or {}
    for q_key, label in (("empty_content_count_max", "空回复计数"), ("tag_leak_count_max", "标签泄漏计数"), ("ufffd_count_max", "乱码字符计数")):
        if q_key in qg:
            field_name = q_key[:-4]
            val = _finite(metrics.get(field_name))
            if val is not None:
                record(field_name.upper(), label, val <= float(qg[q_key]), str(int(val)), f"≤ {int(qg[q_key])}", hard=True)
    if "lcb45_delta_vs_quality_anchor_min" in qg:
        d_val = _finite(metrics.get("lcb45_delta_vs_quality_anchor"))
        if d_val is not None:
            lim = float(qg["lcb45_delta_vs_quality_anchor_min"])
            record("QUALITY_ANCHOR_DELTA", "质量锚点退化", d_val >= lim, f"{d_val * 100:+.2f}pp", f"≥ {lim * 100:+.2f}pp", hard=True)

    # --- Scenario SLO Contract (one-sided non-inferiority, un-dimmed) ---
    for dim in policy.dimensions:
        band = dim.slo_band
        if band is None:
            continue
        val = _metric_lookup(metrics, dim.metric)
        if val is None:
            continue
        base_val = _metric_lookup(baseline_metrics, dim.metric) if baseline_metrics else None
        status = "GREEN"
        thresh_txt = ""
        obs_txt = f"{val:.3f}" if dim.unit == "ratio" else f"{val:.1f} {dim.unit}".strip()
        if dim.metric == "quality_score_pct" and band.non_inferiority_margin_pct > 0 and base_val is not None:
            diff_pp = val - base_val
            obs_txt = f"{val:.2f}% ({diff_pp:+.2f}pp)"
            thresh_txt = f"Δ ≥ -{band.non_inferiority_margin_pct:.2f}pp"
            if diff_pp < -band.non_inferiority_margin_pct:
                status = "RED"
            elif diff_pp < 0.0:
                status = "YELLOW"
        elif band.direction == "minimize":
            thresh_txt = f"≤ {band.green:.0f} {dim.unit}".strip() if band.green >= 10 else f"≤ {band.green:.2f} {dim.unit}".strip()
            if val > band.yellow:
                status = "RED"
            elif val > band.green:
                status = "YELLOW"
        else:
            thresh_txt = f"≥ {band.green:.2f} {dim.unit}".strip() if dim.unit == "ratio" else f"≥ {band.green:.1f} {dim.unit}".strip()
            if val < band.yellow:
                status = "RED"
            elif val < band.green:
                status = "YELLOW"

        if status == "RED":
            if band.enforcement == "hard_gate":
                record(dim.metric.upper(), dim.label, False, obs_txt, thresh_txt, hard=True)
            elif band.enforcement == "soft_penalty":
                checks.append({"code": dim.metric.upper(), "label": dim.label, "passed": False, "observed": obs_txt, "threshold": thresh_txt, "tier": "soft_penalty", "penalty": band.soft_penalty_points})
                soft_penalties.append({"metric": dim.metric, "label": dim.label, "points": band.soft_penalty_points, "observed": obs_txt, "threshold": thresh_txt})
                if p1_level == "GREEN":
                    p1_level = "YELLOW"
            else:
                checks.append({"code": dim.metric.upper(), "label": dim.label, "passed": True, "observed": obs_txt, "threshold": f"诊断参考 ({thresh_txt})", "tier": "diagnostic"})
        elif status == "YELLOW":
            checks.append({"code": dim.metric.upper(), "label": dim.label, "passed": True, "observed": obs_txt, "threshold": thresh_txt, "tier": "slo_yellow"})
            if band.enforcement != "diagnostic" and p1_level == "GREEN":
                p1_level = "YELLOW"
        else:
            checks.append({"code": dim.metric.upper(), "label": dim.label, "passed": True, "observed": obs_txt, "threshold": thresh_txt, "tier": "slo"})

    return {
        "guardrail_checks": checks,
        "hard_violations": hard_violations,
        "soft_penalties": soft_penalties,
        "p1_level": p1_level,
    }


def _slo_phi_min(val: float, green: float, yellow: float) -> float:
    g = max(green, 1e-9)
    span = max(yellow - green, g * 0.25, 1e-9)
    if val <= g:
        return 60.0 + 40.0 * (1.0 - max(0.0, val) / g)
    if val <= yellow:
        return 30.0 + 30.0 * (yellow - val) / max(yellow - green, 1e-9)
    return 30.0 * math.exp(-(val - yellow) / span)


def _dimension_raw_score(dim: ScoringDimensionSpec, x: float, b: float) -> float:
    """Strictly rank-reversal-free dimension score anchored at u(b) = 60.0."""
    if math.isclose(x, b, rel_tol=1e-12, abs_tol=1e-12):
        return 60.0
    if dim.direction == "maximize":
        if dim.bounded:
            if dim.slo_band is not None:
                span = max(abs(dim.slo_band.green - dim.slo_band.yellow) * 2.0, 0.05 if dim.unit == "ratio" else 5.0)
            else:
                span = 0.15 if dim.unit == "ratio" else 10.0
            score = 60.0 + 40.0 * math.tanh((x - b) / span)
        elif b <= 0.0 or x <= 0.0:
            score = 0.0 if x <= 0.0 else 100.0
        else:
            score = 60.0 + 40.0 * math.tanh(math.log(x / b) / max(dim.scale_k, 0.05))
    else:
        if dim.slo_band is not None:
            score = 60.0 + (_slo_phi_min(x, dim.slo_band.green, dim.slo_band.yellow) - _slo_phi_min(b, dim.slo_band.green, dim.slo_band.yellow))
        elif b <= 0.0 or x <= 0.0:
            score = 100.0 if x <= 0.0 else 0.0
        else:
            score = 60.0 + 40.0 * math.tanh(math.log(b / x) / max(dim.scale_k, 0.05))
    return round(max(0.0, min(100.0, score)), 4)


def _slo_status_label(dim: ScoringDimensionSpec, x: float | None, b: float | None) -> str:
    band = dim.slo_band
    if band is None or x is None:
        return "NA"
    if dim.metric == "quality_score_pct" and band.non_inferiority_margin_pct > 0 and b is not None:
        diff = x - b
        return "RED" if diff < -band.non_inferiority_margin_pct else ("YELLOW" if diff < 0 else "GREEN")
    if band.direction == "minimize":
        return "RED" if x > band.yellow else ("YELLOW" if x > band.green else "GREEN")
    return "RED" if x < band.yellow else ("YELLOW" if x < band.green else "GREEN")


def _stage_weighted_score(
    dim: ScoringDimensionSpec,
    arm_stage_rows: Sequence[Mapping[str, Any]],
    base_stage_rows: Sequence[Mapping[str, Any]],
    stage_weights: Mapping[str, float],
) -> float | None:
    if not stage_weights or not arm_stage_rows or not base_stage_rows:
        return None
    base_by_stage = {str(r.get("stage_name") or r.get("atom_id") or ""): r for r in base_stage_rows}
    acc = 0.0
    w_sum = 0.0
    for st in arm_stage_rows:
        key = str(st.get("stage_name") or st.get("atom_id") or "")
        alt = str(st.get("atom_id") or "")
        sw = _finite(stage_weights.get(key))
        if sw is None:
            sw = _finite(stage_weights.get(alt))
        if sw is None or sw <= 0:
            continue
        br = base_by_stage.get(key)
        if br is None:
            br = next((b for b in base_stage_rows if str(b.get("atom_id") or "") == alt and alt), None)
        if br is None:
            continue
        xv = _metric_lookup(st, dim.metric)
        bv = _metric_lookup(br, dim.metric)
        if xv is None or bv is None:
            continue
        acc += sw * _dimension_raw_score(dim, xv, bv)
        w_sum += sw
    return round(acc / w_sum, 4) if w_sum > 0 else None


def score_arm_utility(
    arm_metrics: Mapping[str, Any],
    base_metrics: Mapping[str, Any],
    policy: ScoringPolicy,
    *,
    arm_stage_rows: Sequence[Mapping[str, Any]] = (),
    base_stage_rows: Sequence[Mapping[str, Any]] = (),
    soft_penalties: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Compute baseline-60-anchored utility score and per-dimension audit breakdown."""
    am = derive_scoring_metrics(arm_metrics)
    bm = derive_scoring_metrics(base_metrics)
    active_dims = [d for d in policy.dimensions if d.weight > 0]
    raw_entries: list[dict[str, Any]] = []
    obs_weight_sum = 0.0
    for dim in active_dims:
        xv = _metric_lookup(am, dim.metric)
        bv = _metric_lookup(bm, dim.metric)
        st_score = _stage_weighted_score(dim, arm_stage_rows, base_stage_rows, policy.stage_weights)
        if st_score is not None:
            raw_score: float | None = st_score
        elif xv is not None and bv is not None:
            raw_score = _dimension_raw_score(dim, xv, bv)
        else:
            raw_score = None
        if raw_score is not None:
            obs_weight_sum += dim.weight
        raw_entries.append({
            "metric": dim.metric,
            "label": dim.label,
            "unit": dim.unit,
            "observed": xv,
            "baseline": bv,
            "configured_weight": dim.weight,
            "raw_score": raw_score,
            "slo_status": _slo_status_label(dim, xv, bv),
            "enforcement": dim.slo_band.enforcement if dim.slo_band else "utility",
        })

    pen_by_metric = {str(p.get("metric") or ""): float(p.get("points") or 0.0) for p in soft_penalties}
    soft_total = round(sum(pen_by_metric.values()), 2)
    breakdown: list[dict[str, Any]] = []
    weighted_sum = 0.0
    for item in raw_entries:
        if item["raw_score"] is not None and obs_weight_sum > 0:
            eff_w = item["configured_weight"] / obs_weight_sum
            contrib = eff_w * item["raw_score"]
            weighted_sum += contrib
            w_pct = round(eff_w * 100.0, 2)
            c_val = round(contrib, 2)
        else:
            w_pct = 0.0
            c_val = 0.0
        breakdown.append({
            "metric": item["metric"],
            "label": item["label"],
            "unit": item["unit"],
            "observed": item["observed"],
            "baseline": item["baseline"],
            "raw_score": round(item["raw_score"], 2) if item["raw_score"] is not None else None,
            "weight_pct": w_pct,
            "contribution": c_val,
            "slo_status": item["slo_status"],
            "enforcement": item["enforcement"],
            "penalty": pen_by_metric.get(item["metric"], 0.0),
        })

    total = max(0.0, min(100.0, weighted_sum - soft_total)) if obs_weight_sum > 0 else 60.0
    return {
        "utility_score": round(total, 2),
        "soft_penalty_total": soft_total,
        "observed_dimension_count": sum(1 for x in breakdown if x["raw_score"] is not None),
        "total_dimension_count": len(active_dims),
        "score_breakdown": breakdown,
    }


def _paired_utility_bootstrap(diffs: Sequence[float], *, n_resamples: int = 500, seed: int = 20261222) -> tuple[tuple[float, float], float]:
    n = len(diffs)
    rng = random.Random(seed)
    samples = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_resamples))
    lo = samples[int(0.025 * (n_resamples - 1))]
    hi = samples[int(0.975 * (n_resamples - 1))]
    p_pos = sum(1 for s in samples if s <= 0.0) / n_resamples
    p_neg = sum(1 for s in samples if s >= 0.0) / n_resamples
    p_raw = min(1.0, max(1.0 / (n_resamples + 1), 2.0 * min(p_pos, p_neg)))
    return (round(lo, 2), round(hi, 2)), round(p_raw, 4)


def _derive_evidence_grade(rows: Sequence[Mapping[str, Any]], base_row: Mapping[str, Any] | None) -> EvidenceGrade:
    if not rows:
        return EvidenceGrade.UNTRUSTED
    eligible = [r for r in rows if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW") and bool(r.get("winner_eligible", True))]
    if not eligible:
        if any(r.get("verdict") == "INCOMPARABLE" or not bool(r.get("winner_eligible", True)) for r in rows):
            return EvidenceGrade.UNTRUSTED
        return EvidenceGrade.EXPLORATORY
    min_rep = min(int(r.get("replicas") or 0) for r in eligible)
    has_unknown = any(r.get("comparability") == "UNKNOWN_LEGACY" for r in eligible)
    if base_row and not bool(base_row.get("winner_eligible", True)):
        return EvidenceGrade.UNTRUSTED
    if min_rep >= MIN_REPLICATE_BOOTSTRAP and not has_unknown:
        return EvidenceGrade.HIGH
    has_req_ci = any(
        isinstance(((r.get("comparison") or {}).get("metrics") or {}).get(m, {}).get("request_delta_ci"), (list, tuple))
        for r in eligible for m in ("s2b_tpot_p95_ms", "tpot_p95_ms")
    )
    if min_rep == 2 or has_req_ci:
        return EvidenceGrade.MEDIUM
    return EvidenceGrade.EXPLORATORY


def _dominates_axes(a: Mapping[str, Any], b: Mapping[str, Any], axes: Sequence[ParetoAxisSpec]) -> bool:
    strict = False
    for ax in axes:
        av = _metric_lookup(a.get("metrics") or {}, ax.metric)
        bv = _metric_lookup(b.get("metrics") or {}, ax.metric)
        if av is None or bv is None:
            return False
        if (av < bv) if ax.direction == "maximize" else (av > bv):
            return False
        strict = strict or not math.isclose(av, bv, rel_tol=1e-9, abs_tol=1e-9)
    return strict


def apply_holm_bonferroni_and_decide(
    rows: list[dict[str, Any]],
    base_row: dict[str, Any] | None,
    policy: ScoringPolicy,
    pareto_axes: Sequence[ParetoAxisSpec],
    *,
    seed: int = 20261222,
) -> dict[str, Any]:
    """Attach Holm-Bonferroni corrected utility statistics and decide 6-way Scorecard v2 verdict."""
    evidence_grade = _derive_evidence_grade(rows, base_row)
    base_id = base_row["arm_id"] if base_row is not None else None
    base_score = float(base_row.get("utility_score", 60.0)) if base_row is not None else 60.0
    base_reps = list(base_row.get("replicate_metrics") or []) if base_row is not None else []

    challenger_stats: list[tuple[dict[str, Any], float]] = []
    for row in rows:
        is_base = base_id is not None and row["arm_id"] == base_id
        delta = round(float(row.get("utility_score", 60.0)) - base_score, 2)
        row["utility_delta"] = 0.0 if is_base else delta
        row["evidence_grade"] = evidence_grade.value if not row.get("p0_violations") and bool(row.get("winner_eligible", True)) else EvidenceGrade.UNTRUSTED.value
        if is_base:
            row["p_raw"] = None
            row["p_holm"] = None
            row["holm_significant"] = False
            row["utility_delta_ci"] = None
            continue
        cand_reps = list(row.get("replicate_metrics") or [])
        n_pair = min(len(base_reps), len(cand_reps))
        eligible = row.get("verdict") in ("PASS_GREEN", "PASS_YELLOW") and bool(row.get("winner_eligible", True))
        if n_pair >= MIN_REPLICATE_BOOTSTRAP and eligible:
            diffs = [
                score_arm_utility(cand_reps[i], base_reps[i], policy)["utility_score"]
                - score_arm_utility(base_reps[i], base_reps[i], policy)["utility_score"]
                for i in range(n_pair)
            ]
            ci, p_raw = _paired_utility_bootstrap(diffs, seed=seed)
            row["utility_delta_ci"] = list(ci)
            row["p_raw"] = p_raw
            challenger_stats.append((row, p_raw))
        elif n_pair == 2 and eligible:
            diffs = [
                score_arm_utility(cand_reps[i], base_reps[i], policy)["utility_score"] - 60.0
                for i in range(2)
            ]
            row["utility_delta_ci"] = [round(min(diffs), 2), round(max(diffs), 2)]
            row["p_raw"] = None
            row["p_holm"] = None
            row["holm_significant"] = min(diffs) > 0 or max(diffs) < 0
        else:
            row["utility_delta_ci"] = None
            row["p_raw"] = None
            row["p_holm"] = None
            row["holm_significant"] = False

    if policy.multiplicity_correction == "holm_bonferroni" and challenger_stats:
        ordered = sorted(challenger_stats, key=lambda pair: pair[1])
        m = len(ordered)
        prev = 0.0
        for idx, (row, p_raw) in enumerate(ordered):
            adj = min(1.0, max(prev, p_raw * (m - idx)))
            prev = adj
            row["p_holm"] = round(adj, 4)
            ci = row.get("utility_delta_ci") or [0.0, 0.0]
            crosses_zero = ci[0] <= 0.0 <= ci[1]
            row["holm_significant"] = (adj < 0.05) and (not crosses_zero) and (abs(row["utility_delta"]) >= policy.score_lead_threshold)
    else:
        for row, p_raw in challenger_stats:
            row["p_holm"] = p_raw
            ci = row.get("utility_delta_ci") or [0.0, 0.0]
            row["holm_significant"] = (p_raw < 0.05) and not (ci[0] <= 0.0 <= ci[1]) and (abs(row["utility_delta"]) >= policy.score_lead_threshold)

    passing = [r for r in rows if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW")]
    eligible = [r for r in passing if bool(r.get("winner_eligible", True))]
    challengers = [r for r in eligible if r["arm_id"] != base_id]
    ranked = sorted(eligible, key=lambda r: (-float(r.get("utility_score", 0.0)), str(r["arm_id"])))
    for rank_idx, r in enumerate(ranked, start=1):
        r["utility_rank"] = rank_idx

    decision = ScorecardDecision.PENDING
    rationale = "暂无可评估方案臂。"
    winner_arm_id: str | None = None
    recommended_action = "inspect"
    split_policy: RoutingSplitPolicy | None = None
    gains: list[str] = []
    tradeoffs: list[str] = []

    if not rows:
        pass
    elif not eligible or (base_row is not None and not bool(base_row.get("winner_eligible", True)) and not challengers):
        decision = ScorecardDecision.NO_VIABLE_CANDIDATE
        rationale = "无合格且可信的候选方案（均触发硬护栏、不可比或执行不可信），建议保持当前基线。"
        recommended_action = "keep_baseline"
    elif not challengers:
        decision = ScorecardDecision.NO_VIABLE_CANDIDATE
        rationale = "全部候选挑战臂均未通过护栏或被判定不可比，建议保持基线。"
        recommended_action = "keep_baseline"
    else:
        top = ranked[0]
        top_is_cand = top["arm_id"] != base_id
        top_delta = float(top.get("utility_delta") or 0.0)
        if evidence_grade == EvidenceGrade.EXPLORATORY:
            if top_is_cand and top_delta >= policy.score_lead_threshold:
                decision = ScorecardDecision.EXPLORATORY_LEAD
                winner_arm_id = top["arm_id"]
                rationale = f"单轮摸底显示 {top['label']} 领先基线 {top_delta:+.1f} 分，但样本量不足（n=1），请补跑至 3 轮验证 95% CI。"
                recommended_action = "rerun_3_replicates"
            else:
                decision = ScorecardDecision.EQUIVALENT
                rationale = f"单轮摸底各合格臂综合分差值均小于领先阈值（{policy.score_lead_threshold:.1f} 分）。"
                recommended_action = "rerun_3_replicates"
        else:
            def _sig_lead(r: Mapping[str, Any]) -> bool:
                return bool(r.get("holm_significant")) and float(r.get("utility_delta") or 0.0) >= policy.score_lead_threshold

            if top_is_cand and _sig_lead(top):
                winner_arm_id = top["arm_id"]
                dominated_by_other = any(_dominates_axes(other, top, pareto_axes) for other in eligible if other["arm_id"] != top["arm_id"])
                beats_all_strict = all(other["arm_id"] == top["arm_id"] or _dominates_axes(top, other, pareto_axes) for other in eligible)
                if beats_all_strict and not dominated_by_other:
                    decision = ScorecardDecision.CLEAR_WINNER
                    rationale = f"{top['label']} 综合分 {top['utility_score']:.1f}（Δ{top_delta:+.1f}）且在主帕累托轴全面占优。"
                else:
                    decision = ScorecardDecision.TRADEOFF_WINNER
                    rationale = f"{top['label']} 存在指标权衡，但按当前「{policy.name}」策略综合分 {top['utility_score']:.1f}（Δ{top_delta:+.1f}）显著胜出。"
                recommended_action = "adopt_or_export"
                for br in top.get("score_breakdown") or []:
                    if br.get("raw_score") is None:
                        continue
                    if float(br["raw_score"]) >= 62.0:
                        gains.append(f"{br['label']} +{float(br['contribution']):.1f}pt")
                    elif float(br["raw_score"]) < 58.0:
                        tradeoffs.append(f"{br['label']} 偏弱 ({float(br['raw_score']):.0f} 分)")
            else:
                # Check complementary dual-pool trade-off before EQUIVALENT
                lat_cands = [(r, v) for r in eligible if (v := _metric_lookup(r.get("metrics") or {}, "s2b_tpot_p95_ms")) is not None]
                gp_cands = [(r, v) for r in eligible if (v := _metric_lookup(r.get("metrics") or {}, "goodput_tok_s_per_gpu")) is not None]
                found_dual = False
                if len(eligible) >= 2 and lat_cands and gp_cands:
                    low, low_tpot = min(lat_cands, key=lambda p: (p[1], p[0]["arm_id"]))
                    high, high_gp = max(gp_cands, key=lambda p: (p[1], p[0]["arm_id"]))
                    high_tpot = _metric_lookup(high.get("metrics") or {}, "s2b_tpot_p95_ms")
                    low_gp = _metric_lookup(low.get("metrics") or {}, "goodput_tok_s_per_gpu")
                    if low["arm_id"] != high["arm_id"] and high_tpot is not None and low_gp is not None and low_tpot < high_tpot and low_gp < high_gp:
                        if abs(float(low.get("utility_score", 60.0)) - float(high.get("utility_score", 60.0))) < policy.score_lead_threshold:
                            c_star = max(1, int((high.get("metrics") or {}).get("concurrency") or 1) - 1)
                            split_policy = RoutingSplitPolicy(c_star, low["arm_id"], high["arm_id"], 2, high["arm_id"])
                            decision = ScorecardDecision.DUAL_POOL_COMPLEMENTARY
                            rationale = f"低延迟臂 {low['label']} 与高吞吐臂 {high['label']} 互补且综合分接近，建议双池分流（C*={c_star}）。"
                            recommended_action = "dual_pool_route"
                            found_dual = True
                if not found_dual:
                    if top_is_cand and top_delta >= policy.score_lead_threshold and all(r["arm_id"] == top["arm_id"] or r["utility_score"] < top["utility_score"] for r in eligible) and evidence_grade == EvidenceGrade.MEDIUM and top.get("holm_significant"):
                        decision = ScorecardDecision.TRADEOFF_WINNER
                        winner_arm_id = top["arm_id"]
                        rationale = f"中等置信（双轮极差无重叠）下 {top['label']} 领先基线 Δ{top_delta:+.1f} 分。"
                        recommended_action = "review_and_adopt"
                    elif all(float(r.get("utility_delta") or 0.0) <= 0.0 for r in challengers):
                        decision = ScorecardDecision.NO_VIABLE_CANDIDATE
                        rationale = "所有合格挑战臂综合分均未超越基线，建议保留基线配置。"
                        recommended_action = "keep_baseline"
                    else:
                        decision = ScorecardDecision.EQUIVALENT
                        rationale = "各合格方案综合分与主指标无统计显著差异，建议优先选用运维最简或显存更省方案。"
                        recommended_action = "keep_simplest"

    return {
        "decision": decision.value,
        "canonical_verdict": decision_to_canonical_verdict(decision),
        "evidence_grade": evidence_grade.value,
        "winner_arm_id": winner_arm_id,
        "rationale": rationale,
        "recommended_action": recommended_action,
        "gains": gains,
        "tradeoffs": tradeoffs,
        "routing_split_policy": split_policy,
        "multiplicity_correction": policy.multiplicity_correction,
        "preset_id": policy.preset_id,
        "policy_name": policy.name,
        "policy_sha256": policy.policy_sha256,
        "rank_order": [r["arm_id"] for r in ranked],
    }


def resolve_effective_scoring_policy(study: Any, override: ScoringPolicy | Mapping[str, Any] | None = None) -> ScoringPolicy:
    """Resolve effective Scorecard v2 policy with legacy `strict_pareto` fallback."""
    raw_pol = override if override is not None else getattr(study, "scoring_policy", None)
    if isinstance(raw_pol, ScoringPolicy):
        return raw_pol
    return ScoringPolicy.from_dict(raw_pol) if raw_pol else SCORING_PRESETS["strict_pareto"]


def apply_policy_slo_to_axes(axes: Sequence[ParetoAxisSpec], policy: ScoringPolicy) -> list[ParetoAxisSpec]:
    """Attach active policy SLO thresholds onto Pareto axis specs."""
    if policy.mode != "weighted_utility":
        return list(axes)
    return [
        ParetoAxisSpec(
            ax.metric,
            ax.direction,
            policy.goodput_slo_tpot_p95_ms
            if ax.metric in ("s2b_tpot_p95_ms", "tpot_p95_ms")
            else (policy.goodput_slo_ttft_p95_ms if ax.metric == "ttft_p95_ms" else ax.slo_threshold),
            ax.unit,
        )
        for ax in axes
    ]


def finalize_scorecard_decision(
    rows: list[dict[str, Any]],
    base_row: dict[str, Any] | None,
    per_atom_breakdown: Sequence[Mapping[str, Any]],
    policy: ScoringPolicy,
    axes: Sequence[ParetoAxisSpec],
    *,
    seed: int = 20261222,
    is_simulation: bool = False,
    legacy_decision: tuple[str, str, RoutingSplitPolicy | None] | None = None,
) -> tuple[str, str, RoutingSplitPolicy | None, dict[str, Any]]:
    """Run weighted utility scoring or package legacy `strict_pareto` summary uniformly."""
    if policy.mode == "weighted_utility":
        base_id = base_row["arm_id"] if base_row is not None else None
        base_stages = [b for b in per_atom_breakdown if base_id is not None and b.get("arm_id") == base_id]
        b_metrics = (base_row.get("metrics") or {}) if base_row else {}
        for row in rows:
            arm_stages = [b for b in per_atom_breakdown if b.get("arm_id") == row["arm_id"]]
            scored = score_arm_utility(
                row.get("metrics") or {},
                b_metrics,
                policy,
                arm_stage_rows=arm_stages,
                base_stage_rows=base_stages,
                soft_penalties=row.pop("_soft_penalties", []),
            )
            row.update(scored)
        summary_v2 = apply_holm_bonferroni_and_decide(rows, base_row, policy, axes, seed=seed)
        verdict_raw = summary_v2["canonical_verdict"]
        rationale = summary_v2["rationale"]
        split_policy = summary_v2.pop("routing_split_policy", None)
        summary_v2["locked"] = not is_simulation
        return verdict_raw, rationale, split_policy, summary_v2
    verdict_raw, rationale, split_policy = legacy_decision or ("PENDING", "", None)
    eligible = [r for r in rows if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW") and bool(r.get("winner_eligible", True))]
    min_rep = min((int(r.get("replicas") or 0) for r in eligible), default=0)
    has_unk = any(r.get("comparability") == "UNKNOWN_LEGACY" for r in eligible)
    ev_grade = (
        EvidenceGrade.HIGH.value if (eligible and min_rep >= MIN_REPLICATE_BOOTSTRAP and not has_unk)
        else (EvidenceGrade.MEDIUM.value if (eligible and min_rep == 2) else (EvidenceGrade.EXPLORATORY.value if eligible else EvidenceGrade.UNTRUSTED.value))
    )
    summary_v2 = {
        "decision": verdict_raw, "canonical_verdict": verdict_raw, "evidence_grade": ev_grade,
        "rationale": rationale, "multiplicity_correction": "none", "preset_id": policy.preset_id,
        "policy_name": policy.name, "policy_sha256": policy.policy_sha256, "locked": not is_simulation,
    }
    return verdict_raw, rationale, split_policy, summary_v2


__all__ = [
    "apply_holm_bonferroni_and_decide",
    "apply_policy_slo_to_axes",
    "compute_dynamic_goodput",
    "derive_scoring_metrics",
    "evaluate_policy_guardrails",
    "finalize_scorecard_decision",
    "resolve_effective_scoring_policy",
    "score_arm_utility",
]
