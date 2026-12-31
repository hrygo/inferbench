"""Scorecard metric-basis projection (`full_span` vs `steady_state`), bootstrap CI, and arm validity guards."""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from inferbench.adapters.analysis.comparability_guard import (
    ComparabilityWarning,
    _extract_dict,
)
from inferbench.domain.cache_cleanup import is_stage_cold_ab_ineligible
from inferbench.domain.study import MIN_REPLICATE_BOOTSTRAP, StudyBundle

STUDY_ARM_SMOKE_CONFIDENCE = "STUDY_ARM_SMOKE_CONFIDENCE"
STUDY_ARM_CLIENT_THROTTLED = "STUDY_ARM_CLIENT_THROTTLED"
STUDY_STEADY_STATE_DEGRADED = "STUDY_STEADY_STATE_DEGRADED"

_NON_PERF_PROFILES: frozenset[str] = frozenset(
    {"env_probe", "cache_cleanup", "intel", "tool_call_gate", "structured_json_constrained", "parity"}
)
_NON_PERF_NAME_TOKENS: tuple[str, ...] = (
    "env_probe", "cache_cleanup", "intel_5d", "tool_call", "structured_json", "parity",
)


def pct_linear(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return float(s[lo]) if lo == hi else float(s[lo] + (s[hi] - s[lo]) * (pos - lo))


def iqr_pair(values: Sequence[float]) -> list[float] | None:
    if not values:
        return None
    lo, hi = pct_linear(values, 0.25), pct_linear(values, 0.75)
    return [round(lo or 0.0, 6), round(hi or 0.0, 6)]


def bootstrap_mean_ci(
    values: Sequence[float], *, n_resamples: int = 500, confidence: float = 0.95, seed: int = 20261222
) -> tuple[float, float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    arr = [float(v) for v in values]
    means = [sum(arr[rng.randrange(len(arr))] for _ in arr) / len(arr) for _ in range(n_resamples)]
    alpha = (1.0 - confidence) / 2.0
    return (pct_linear(means, alpha) or 0.0, pct_linear(means, 1.0 - alpha) or 0.0)


def paired_bootstrap_delta_ci(
    baseline: Sequence[float],
    candidate: Sequence[float],
    *,
    n_resamples: int = 500,
    confidence: float = 0.95,
    seed: int = 20261222,
) -> tuple[float, float] | None:
    n = min(len(baseline), len(candidate))
    if n < 2:
        return None
    rng = random.Random(seed)
    diffs = [float(candidate[i]) - float(baseline[i]) for i in range(n)]
    samples = [sum(diffs[rng.randrange(n)] for _ in diffs) / n for _ in range(n_resamples)]
    alpha = (1.0 - confidence) / 2.0
    return (pct_linear(samples, alpha) or 0.0, pct_linear(samples, 1.0 - alpha) or 0.0)


def request_block_bootstrap_ci(
    baseline_traces: Sequence[Mapping[str, Any]],
    candidate_traces: Sequence[Mapping[str, Any]],
    *,
    metric: str = "tpot_ms",
    n_resamples: int = 2000,
    confidence: float = 0.95,
    seed: int = 20261222,
    block_size: int = 8,
) -> tuple[float, float] | None:
    """Block-resample request blocks and CI the candidate-baseline P95 difference."""

    def blocks(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
        out: dict[str, list[float]] = {}
        width = max(1, int(block_size))
        for idx, row in enumerate(rows):
            val = row.get(metric)
            if val is None or row.get("error_code"):
                continue
            try:
                number = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                out.setdefault(f"{row.get('template_id') or 'default'}:{idx // width}", []).append(number)
        return out

    b_blocks, c_blocks = blocks(baseline_traces), blocks(candidate_traces)
    keys_b, keys_c = sorted(b_blocks), sorted(c_blocks)
    if len(keys_b) < 2 or len(keys_c) < 2:
        return None
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(n_resamples):
        bv = [v for _ in keys_b for v in b_blocks[keys_b[rng.randrange(len(keys_b))]]]
        cv = [v for _ in keys_c for v in c_blocks[keys_c[rng.randrange(len(keys_c))]]]
        if len(bv) >= 2 and len(cv) >= 2:
            bp, cp = pct_linear(bv, 0.95), pct_linear(cv, 0.95)
            if bp is not None and cp is not None:
                samples.append(cp - bp)
    if not samples:
        return None
    alpha = (1.0 - confidence) / 2.0
    return (pct_linear(samples, alpha) or 0.0, pct_linear(samples, 1.0 - alpha) or 0.0)


def _is_perf_stage(stage: Mapping[str, Any]) -> bool:
    metrics = stage.get("metrics") if isinstance(stage.get("metrics"), Mapping) else stage
    prof = str(stage.get("profile") or (metrics.get("profile") if isinstance(metrics, Mapping) else "") or "").strip().lower()
    if prof in _NON_PERF_PROFILES:
        return False
    sname = str(stage.get("stage_name") or stage.get("atom_id") or "").strip().lower()
    return not any(tok in sname for tok in _NON_PERF_NAME_TOKENS)


def inspect_summary_execution_validity(
    summary: Mapping[str, Any],
    *,
    arm_id: str | None,
    waived_codes: Iterable[str] = (),
) -> tuple[list[ComparabilityWarning], bool]:
    """Detect explicit `sample_confidence=='smoke'` or `open_loop_pacing.rate_throttled==True`."""
    waived_set = set(waived_codes)
    waived = (
        "GENERIC_SCOPE_OVERRIDE" in waived_set
        or STUDY_ARM_SMOKE_CONFIDENCE in waived_set
        or STUDY_ARM_CLIENT_THROTTLED in waived_set
    )
    top = _extract_dict(summary)
    stages = top.get("stages")
    smoke_stages: list[str] = []
    throttled_stages: list[str] = []

    stage_list = (
        [st for st in stages if isinstance(st, Mapping)]
        if isinstance(stages, Iterable) and not isinstance(stages, (str, bytes, Mapping))
        else []
    )
    if stage_list:
        for idx, st in enumerate(stage_list):
            if is_stage_cold_ab_ineligible(st)[0] or not _is_perf_stage(st):
                continue
            m = st.get("metrics") if isinstance(st.get("metrics"), Mapping) else st
            st_extra = m.get("extra") if isinstance(m, Mapping) and isinstance(m.get("extra"), Mapping) else {}
            sname = str(st.get("stage_name") or st.get("atom_id") or f"stage_{idx}")
            conf = str(st_extra.get("sample_confidence") or (m.get("sample_confidence") if isinstance(m, Mapping) else "") or "").strip().lower()
            if conf == "smoke":
                smoke_stages.append(sname)
            pacing = st_extra.get("open_loop_pacing") if isinstance(st_extra, Mapping) else None
            if not isinstance(pacing, Mapping) and isinstance(m, Mapping) and isinstance(m.get("open_loop_pacing"), Mapping):
                pacing = m.get("open_loop_pacing")
            knee = st_extra.get("slo_knee_search") if isinstance(st_extra, Mapping) else None
            if (isinstance(pacing, Mapping) and bool(pacing.get("rate_throttled"))) or (
                isinstance(knee, Mapping)
                and (bool(knee.get("any_step_rate_throttled")) or str(knee.get("status") or "") == "client_throttled")
            ):
                throttled_stages.append(sname)
    else:
        conf = str(top.get("sample_confidence") or "").strip().lower()
        if conf == "smoke" and _is_perf_stage(top):
            smoke_stages.append(str(top.get("stage_name") or "_summary"))
        pacing, knee = top.get("open_loop_pacing"), top.get("slo_knee_search")
        if (isinstance(pacing, Mapping) and bool(pacing.get("rate_throttled"))) or (
            isinstance(knee, Mapping)
            and (bool(knee.get("any_step_rate_throttled")) or str(knee.get("status") or "") == "client_throttled")
        ):
            throttled_stages.append(str(top.get("stage_name") or "_summary"))

    warnings: list[ComparabilityWarning] = []
    if smoke_stages:
        warnings.append(
            ComparabilityWarning(
                STUDY_ARM_SMOKE_CONFIDENCE,
                f"performance stage(s) {', '.join(smoke_stages)} have sample_confidence='smoke' (<20 ok requests); ineligible for winning final verdict",
                arm_id, "sample_confidence", waived,
            )
        )
    if throttled_stages:
        warnings.append(
            ComparabilityWarning(
                STUDY_ARM_CLIENT_THROTTLED,
                f"open-loop stage(s) {', '.join(throttled_stages)} reported client-side rate_throttled=true; ineligible for winning final verdict",
                arm_id, "open_loop_pacing.rate_throttled", waived,
            )
        )
    return warnings, any(not w.waived for w in warnings)


def _valid_steady_dict(ss: Any) -> Mapping[str, Any] | None:
    if not isinstance(ss, Mapping):
        return None
    if str(ss.get("effective_mode") or "").strip().lower() in ("", "off", "skipped_stream_truncated"):
        return None
    tps = ss.get("agg_output_tps")
    if isinstance(tps, bool) or not isinstance(tps, (int, float)) or not math.isfinite(float(tps)):
        return None
    return ss


def project_stage_metrics_for_basis(stage_metrics: Mapping[str, Any], basis: str) -> tuple[dict[str, Any], bool]:
    """Project a single stage metrics dict onto ``steady_state`` when available."""
    out = dict(stage_metrics)
    if basis != "steady_state":
        return out, True
    extra = out.get("extra") if isinstance(out.get("extra"), Mapping) else {}
    ss = _valid_steady_dict(extra.get("steady_state_summary") or out.get("steady_state_summary"))
    if ss is None:
        return out, False
    out["agg_output_tps"] = float(ss["agg_output_tps"])
    if isinstance(win_sec := ss.get("window_sec"), (int, float)) and not isinstance(win_sec, bool) and float(win_sec) > 0:
        out["wall_sec"] = float(win_sec)
    if isinstance(win_toks := ss.get("window_output_tokens"), (int, float)) and not isinstance(win_toks, bool) and float(win_toks) >= 0:
        out["completion_tokens_total"] = float(win_toks)
    for k in ("ttft_p50_ms", "ttft_p95_ms", "tpot_p95_ms"):
        if isinstance(val := ss.get(k), (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            out[k] = float(val)
    if "s2b_tpot_p95_ms" in out and isinstance(ss.get("tpot_p95_ms"), (int, float)):
        out["s2b_tpot_p95_ms"] = float(ss["tpot_p95_ms"])
    out.pop("goodput_tok_s_per_gpu", None)
    return out, True


def project_summary_for_basis(
    summary: Mapping[str, Any], basis: str, *, arm_id: str | None = None,
) -> tuple[dict[str, Any], list[ComparabilityWarning]]:
    """Project a run/arm summary onto ``scoring_metric_basis`` (`full_span` | `steady_state`)."""
    if basis != "steady_state":
        return dict(summary), []
    out = dict(summary)
    top = _extract_dict(summary)
    direct_ss = _valid_steady_dict(top.get("steady_state_summary"))

    raw_stages = out.get("stages")
    stage_ss_list: list[Mapping[str, Any]] = []
    if isinstance(raw_stages, list) and raw_stages:
        projected_stages: list[Any] = []
        for st in raw_stages:
            if not isinstance(st, Mapping) or is_stage_cold_ab_ineligible(st)[0] or not _is_perf_stage(st):
                projected_stages.append(st)
                continue
            m = st.get("metrics") if isinstance(st.get("metrics"), Mapping) else {}
            proj_m, ok_ss = project_stage_metrics_for_basis(m, "steady_state")
            if ok_ss:
                st_extra = m.get("extra") if isinstance(m, Mapping) and isinstance(m.get("extra"), Mapping) else {}
                if (ss_obj := _valid_steady_dict(st_extra.get("steady_state_summary") or m.get("steady_state_summary"))) is not None:
                    stage_ss_list.append(ss_obj)
                projected_stages.append({**dict(st), "metrics": proj_m})
            else:
                projected_stages.append(st)
        out["stages"] = projected_stages

    if direct_ss is not None:
        return project_stage_metrics_for_basis({**out, "steady_state_summary": direct_ss}, "steady_state")[0], []

    if stage_ss_list:
        win_secs = [float(s["window_sec"]) for s in stage_ss_list if isinstance(s.get("window_sec"), (int, float)) and float(s["window_sec"]) > 0]
        win_toks = [float(s["window_output_tokens"]) for s in stage_ss_list if isinstance(s.get(k := "window_output_tokens"), (int, float))]
        tps_vals = [float(s["agg_output_tps"]) for s in stage_ss_list]
        if win_secs and sum(win_secs) > 0 and len(win_toks) == len(stage_ss_list):
            total_sec, total_tok = sum(win_secs), sum(win_toks)
            out["wall_sec"] = round(total_sec, 4)
            out["completion_tokens_total"] = round(total_tok, 2)
            out["agg_output_tps"] = round(total_tok / total_sec, 2)
        else:
            out["agg_output_tps"] = round(float(statistics.median(tps_vals)), 2)
        for k in ("ttft_p50_ms", "ttft_p95_ms", "tpot_p95_ms"):
            if vals := [float(s[k]) for s in stage_ss_list if isinstance(s.get(k), (int, float)) and not isinstance(s.get(k), bool)]:
                out[k] = round(float(statistics.median(vals)), 2)
        if "tpot_p95_ms" in out and ("s2b_tpot_p95_ms" in out or (isinstance(out.get("extra"), Mapping) and "s2b_tpot_p95_ms" in out["extra"])):
            out["s2b_tpot_p95_ms"] = out["tpot_p95_ms"]
            if isinstance(out.get("extra"), Mapping):
                out["extra"] = {**dict(out["extra"]), "s2b_tpot_p95_ms": out["tpot_p95_ms"]}
        out.pop("goodput_tok_s_per_gpu", None)
        return out, []

    return out, [
        ComparabilityWarning(
            STUDY_STEADY_STATE_DEGRADED,
            "scoring_metric_basis='steady_state' requested, but no valid steady_state_summary was available; fell back to full_span metrics",
            arm_id, "steady_state_summary",
        )
    ]


def extract_atom_breakdown(
    arm: Any, summaries: list[Mapping[str, Any]], *, scoring_basis: str = "full_span",
) -> list[dict[str, Any]]:
    """Aggregate per-stage/per-atom medians across replicate summaries under ``scoring_basis``."""
    by_stage: dict[str, list[dict[str, Any]]] = {}
    meta_by_stage: dict[str, dict[str, str]] = {}
    for summary in summaries:
        gpus = summary.get("total_allocated_gpus", summary.get("allocated_gpus", summary.get("gpu_count")))
        for st in summary.get("stages") or []:
            if not isinstance(st, Mapping) or not (name := str(st.get("stage_name") or st.get("atom_id") or "")):
                continue
            if is_stage_cold_ab_ineligible(st)[0]:
                continue
            raw_m = dict(st.get("metrics") or {}) if isinstance(st.get("metrics"), Mapping) else {}
            m, _ = project_stage_metrics_for_basis(raw_m, scoring_basis)
            if gpus and not m.get("total_allocated_gpus"):
                m["total_allocated_gpus"] = gpus
            by_stage.setdefault(name, []).append(m)
            meta = meta_by_stage.setdefault(name, {})
            aid = str(st.get("atom_id") or (st.get("extra_params") or {}).get("atom_id") or (st.get("extra") or {}).get("atom_id") or (m.get("extra") or {}).get("atom_id") or "").strip()
            if aid and not meta.get("atom_id"):
                meta["atom_id"] = aid
            for mk in ("atom_title", "stage_label"):
                if (val := str(st.get(mk) or "").strip()) and not meta.get(mk):
                    meta[mk] = val
    out: list[dict[str, Any]] = []
    for name, mlist in sorted(by_stage.items()):
        _mk = lambda k, _ml=mlist: round(float(statistics.median(v)), 3) if (v := [float(x[k]) for x in _ml if isinstance(x.get(k), (int, float)) and not isinstance(x.get(k), bool)]) else None  # noqa: E731
        gp, unit = _mk("goodput_tok_s_per_gpu"), "tok/s/GPU"
        if gp is None and (agg := _mk("agg_output_tps")) is not None:
            gpus_med = _mk("total_allocated_gpus")
            gp, unit = (round(agg / gpus_med, 3), "tok/s/GPU") if (gpus_med and gpus_med > 0) else (agg, "tok/s")
        errs = sum(float(x.get("error_count") or 0) for x in mlist)
        reqs = sum(max(1.0, float(x.get("total_requests") or 1)) for x in mlist)
        meta = meta_by_stage.get(name) or {}
        row: dict[str, Any] = {
            "arm_id": arm.arm_id, "label": arm.label, "stage_name": name,
            "atom_id": meta.get("atom_id") or name, "goodput_tok_s_per_gpu": gp,
            "throughput_unit": unit, "ttft_p95_ms": _mk("ttft_p95_ms"),
            "tpot_p95_ms": _mk("tpot_p95_ms"), "error_rate": round(errs / max(1.0, reqs), 5),
        }
        if scoring_basis != "full_span":
            row["scoring_metric_basis"] = scoring_basis
        for mk in ("atom_title", "stage_label"):
            if meta.get(mk):
                row[mk] = meta[mk]
        out.append(row)
    return out


def attach_tier_ci_and_guardrails(
    rows: list[dict[str, Any]],
    bundle: StudyBundle,
    base: Any,
    *,
    scoring_policy: Any = None,
) -> None:
    """Attach 3-tier confidence intervals and human-readable guardrail checks to scorecard rows."""
    base_row = next((r for r in rows if base is not None and r["arm_id"] == base.arm_id), None)
    seed = int(getattr(bundle.study.suite_spec, "prompt_seed", 20261222) or 20261222)
    pol = bundle.study.guardrail_policy
    use_sp = scoring_policy is not None and getattr(scoring_policy, "mode", "strict_pareto") == "weighted_utility"
    tpot_lim = (
        float(scoring_policy.goodput_slo_tpot_p95_ms)
        if use_sp and scoring_policy.goodput_slo_tpot_p95_ms is not None
        else float((pol.p1_slo_targets.get("s2b_tpot_p95_ms") or {}).get("yellow_max", 50.0))
    )
    ttft_lim = float(scoring_policy.goodput_slo_ttft_p95_ms) if use_sp and scoring_policy.goodput_slo_ttft_p95_ms is not None else (None if use_sp else 2000.0)
    err_lim, hbm_lim = int(pol.error_count_max), float(pol.hbm_peak_pct_max)
    for row in rows:
        rep_rows, ci_map = row.get("replicate_metrics") or [], {}
        comp_m = (row.get("comparison") or {}).get("metrics") or {}
        for metric in ("goodput_tok_s_per_gpu", "ttft_p95_ms", "tpot_p95_ms", "s2b_tpot_p95_ms"):
            vals = [float(x[metric]) for x in rep_rows if isinstance(x.get(metric), (int, float)) and not isinstance(x.get(metric), bool)]
            if not vals:
                continue
            if len(vals) >= MIN_REPLICATE_BOOTSTRAP:
                b = bootstrap_mean_ci(vals, n_resamples=500, seed=seed)
                lo, hi, tier = (round(b[0], 4), round(b[1], 4), "replicate_bootstrap_95") if b else (round(min(vals), 4), round(max(vals), 4), "replicate_bootstrap_95")
            elif len(vals) == 2:
                lo, hi, tier = round(min(vals), 4), round(max(vals), 4), "replicate_minmax_2"
            else:
                lo = hi = round(vals[0], 4)
                tier = "single_run_point"
            entry: dict[str, Any] = {"tier": tier, "low": lo, "high": hi, "n": len(vals)}
            bv = (base_row.get("metrics") or {}).get(metric) if base_row else None
            if isinstance(bv, (int, float)) and bv != 0 and row.get("arm_id") != (base_row.get("arm_id") if base_row else None):
                paired = (comp_m.get(metric) or {}).get("replicate_delta_ci")
                if isinstance(paired, (tuple, list)) and len(paired) == 2 and tier == "replicate_bootstrap_95":
                    entry.update({"delta_pct_low": round(float(paired[0]) / abs(float(bv)) * 100.0, 2), "delta_pct_high": round(float(paired[1]) / abs(float(bv)) * 100.0, 2), "delta_ci_basis": "paired_replicate_bootstrap"})
                elif tier == "replicate_minmax_2":
                    entry.update({"delta_pct_low": round((lo - float(bv)) / abs(float(bv)) * 100.0, 2), "delta_pct_high": round((hi - float(bv)) / abs(float(bv)) * 100.0, 2), "delta_ci_basis": "replicate_minmax_2"})
            ci_map[metric] = entry
        row["ci"], m = ci_map, row.get("metrics") or {}
        pre_checks = row.pop("_policy_guardrail_checks", None)
        if isinstance(pre_checks, list):
            checks = pre_checks
        else:
            checks = []
            if m.get("ttft_p95_ms") is not None and ttft_lim is not None:
                v = float(m["ttft_p95_ms"])
                checks.append({"code": "TTFT_P95", "label": "首字延迟 TTFT P95", "threshold": f"≤ {ttft_lim:.0f} ms", "observed": f"{v:.1f} ms", "passed": v <= ttft_lim})
            if m.get("tpot_p95_ms") is not None:
                v = float(m["tpot_p95_ms"])
                checks.append({"code": "TPOT_P95", "label": "生成延迟 TPOT P95", "threshold": f"≤ {tpot_lim:.0f} ms", "observed": f"{v:.1f} ms", "passed": v <= tpot_lim})
            if m.get("error_count") is not None:
                ec = int(m["error_count"])
                checks.append({"code": "ERROR_COUNT", "label": "错误请求数", "threshold": f"≤ {err_lim}", "observed": str(ec), "passed": ec <= err_lim})
            if m.get("hbm_peak_pct") is not None:
                hv = float(m["hbm_peak_pct"])
                checks.append({"code": "HBM_PEAK", "label": "显存峰值 HBM", "threshold": f"≤ {hbm_lim:.0f}%", "observed": f"{hv:.1f}%", "passed": hv <= hbm_lim})
        row["guardrail_checks"] = checks
        row["ci_tier"] = "replicate_bootstrap_95" if len(rep_rows) >= MIN_REPLICATE_BOOTSTRAP else ("replicate_minmax_2" if len(rep_rows) == 2 else "single_run_point")


def resolve_arm_traces(
    bundle: StudyBundle, arm: Any, traces: Mapping[str, Any] | None, *, excluded_stages: set[str] | None = None
) -> list[dict[str, Any]]:
    """Resolve request traces by arm_id, label, or any active/completed arm run id."""
    if arm is None or not isinstance(traces, Mapping):
        return []
    keys = [arm.arm_id, arm.label, *(r.run_id for r in bundle.arm_runs_for(arm.arm_id) if r.status == "COMPLETED")]
    for key in keys:
        if (value := traces.get(key)) is None:
            continue
        if isinstance(value, Mapping):
            for nested in ("requests", "traces", "rows"):
                if isinstance(value.get(nested), (list, tuple)):
                    value = value[nested]
                    break
            else:
                value = [value]
        rows = [v.to_dict() if hasattr(v, "to_dict") else dict(v) for v in value if not isinstance(v, (str, bytes))]
        if excluded_stages:
            rows = [r for r in rows if str(r.get("stage_name") or "") not in excluded_stages]
        if rows:
            return rows
    return []


def compute_legacy_goodput(src: Mapping[str, Any], norm: Any, metrics: Mapping[str, Any]) -> float | None:
    """Compute legacy (strict_pareto) goodput_tok_s_per_gpu with hardcoded TTFT<=2000ms / TPOT<=50ms fallback."""
    def positive(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        num = float(value)
        return num if math.isfinite(num) and num > 0 else None

    def nonnegative(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        num = float(value)
        return num if math.isfinite(num) and num >= 0 else None

    wall, gpus = positive(metrics.get("wall_sec")), positive(metrics.get("total_allocated_gpus"))
    tokens = nonnegative(metrics.get("completion_tokens_total"))
    if tokens is None and norm.agg_output_tps is not None and wall is not None:
        tokens = nonnegative(float(norm.agg_output_tps) * wall)
    gp_info = src.get("goodput") if isinstance(src.get("goodput"), Mapping) else {}
    if not gp_info and isinstance((norm.extra or {}).get("goodput"), Mapping):
        gp_info = (norm.extra or {})["goodput"]
    compliant_tokens = nonnegative(src.get("slo_compliant_tokens")) or nonnegative(gp_info.get("slo_compliant_tokens"))
    slo_count = gp_info.get("slo_compliant_count", src.get("slo_compliant_count"))
    direct_goodput = nonnegative(src.get("goodput_tok_s_per_gpu"))
    if norm.error_count == 0 and wall is not None and gpus is not None:
        if compliant_tokens is not None:
            return round(compliant_tokens / (wall * gpus), 4)
        if isinstance(slo_count, int) and not isinstance(slo_count, bool) and slo_count >= 0:
            total_requests = int(norm.total_requests or metrics.get("total_requests") or 0)
            if slo_count == 0:
                return 0.0
            if tokens is not None and slo_count == total_requests:
                return round(tokens / (wall * gpus), 4)
            return None
        ttft, tpot = norm.ttft_p95_ms, norm.tpot_p95_ms
        ttft_ok = ttft is not None and not isinstance(ttft, bool) and math.isfinite(float(ttft)) and float(ttft) <= 2000.0
        tpot_ok = tpot is not None and not isinstance(tpot, bool) and math.isfinite(float(tpot)) and float(tpot) <= 50.0
        if ttft_ok and tpot_ok:
            return direct_goodput if direct_goodput is not None else (round(tokens / (wall * gpus), 4) if tokens is not None else None)
    return None


__all__ = [
    "STUDY_ARM_CLIENT_THROTTLED", "STUDY_ARM_SMOKE_CONFIDENCE", "STUDY_STEADY_STATE_DEGRADED",
    "attach_tier_ci_and_guardrails", "bootstrap_mean_ci", "compute_legacy_goodput", "extract_atom_breakdown",
    "inspect_summary_execution_validity", "iqr_pair", "paired_bootstrap_delta_ci",
    "pct_linear", "project_stage_metrics_for_basis", "project_summary_for_basis",
    "request_block_bootstrap_ci", "resolve_arm_traces",
]
