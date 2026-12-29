"""K-arm scorecard orchestration: guardrails, statistics, and final verdicts."""

from __future__ import annotations

import math
import random
import statistics
from typing import Any, Mapping, Sequence

from inferbench.adapters.analysis.comparability_guard import (
    ComparabilityGuard,
    ComparabilityStatus,
    ComparabilityWarning,
    _as_summaries,
    _extract_dict,
)
from inferbench.adapters.analysis.pareto_frontier import build_pareto_views
from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.domain.policies import evaluate_s1_topology_ab, evaluate_safety_gates
from inferbench.domain.study import (
    MIN_REPLICATE_BOOTSTRAP,
    ArmRole,
    ArmVerdict,
    ParetoAxisSpec,
    RoutingSplitPolicy,
    StudyBundle,
    StudyFinalVerdict,
    StudyScorecard,
)

STAT_TIED = "STATISTICALLY_TIED"
INSUFFICIENT = "insufficient_replicates"
DEFAULT_AXES = [
    ParetoAxisSpec("goodput_tok_s_per_gpu", "maximize", unit="tok/s/gpu"),
    ParetoAxisSpec("s2b_tpot_p95_ms", "minimize", 45.0, "ms"),
]


def _pct(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return float(s[lo])
    return float(s[lo] + (s[hi] - s[lo]) * (pos - lo))


def bootstrap_mean_ci(
    values: Sequence[float], *, n_resamples: int = 500, confidence: float = 0.95, seed: int = 20261222
) -> tuple[float, float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    means = []
    arr = [float(v) for v in values]
    for _ in range(n_resamples):
        means.append(sum(arr[rng.randrange(len(arr))] for _ in arr) / len(arr))
    alpha = (1.0 - confidence) / 2.0
    return (_pct(means, alpha) or 0.0, _pct(means, 1.0 - alpha) or 0.0)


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
    samples = []
    for _ in range(n_resamples):
        samples.append(sum(diffs[rng.randrange(n)] for _ in diffs) / n)
    alpha = (1.0 - confidence) / 2.0
    return (_pct(samples, alpha) or 0.0, _pct(samples, 1.0 - alpha) or 0.0)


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

    def blocks(rows: Sequence[Mapping[str, Any]], prefix: str) -> dict[str, list[float]]:
        out: dict[str, list[float]] = {}
        width = max(1, int(block_size))
        for idx, row in enumerate(rows):
            val = row.get(metric)
            if val is None or row.get("error_code"):
                continue
            template = str(row.get("template_id") or "default")
            key = f"{template}:{idx // width}"
            try:
                number = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                continue
            out.setdefault(key, []).append(number)
        return out

    b_blocks, c_blocks = blocks(baseline_traces, "b"), blocks(candidate_traces, "c")
    if not b_blocks or not c_blocks:
        return None
    rng = random.Random(seed)
    keys_b, keys_c = sorted(b_blocks), sorted(c_blocks)
    if len(keys_b) < 2 or len(keys_c) < 2:
        return None
    samples: list[float] = []
    for _ in range(n_resamples):
        bv = [v for _ in keys_b for v in b_blocks[keys_b[rng.randrange(len(keys_b))]]]
        cv = [v for _ in keys_c for v in c_blocks[keys_c[rng.randrange(len(keys_c))]]]
        if len(bv) >= 2 and len(cv) >= 2:
            bp, cp = _pct(bv, 0.95), _pct(cv, 0.95)
            if bp is not None and cp is not None:
                samples.append(cp - bp)
    if not samples:
        return None
    alpha = (1.0 - confidence) / 2.0
    return (_pct(samples, alpha) or 0.0, _pct(samples, 1.0 - alpha) or 0.0)


def _median(values: Sequence[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def _iqr(values: Sequence[float]) -> list[float] | None:
    if not values:
        return None
    lo, hi = _pct(values, 0.25), _pct(values, 0.75)
    return [round(lo or 0.0, 6), round(hi or 0.0, 6)]


class MultiArmComparator:
    def __init__(self, guard: ComparabilityGuard | None = None) -> None:
        self.guard = guard or ComparabilityGuard()
        self.perf = PerfComparator()

    def compare_s1_ab(self, baseline_summary: dict[str, Any], candidate_summary: dict[str, Any]) -> dict[str, Any]:
        """S1 A/B is a K=2 specialization of the same guardrail/verdict core."""
        base_n = self.perf._dict_to_normalized(baseline_summary)
        cand_n = self.perf._dict_to_normalized(candidate_summary)
        return evaluate_s1_topology_ab(base_n, cand_n).to_dict()

    def evaluate_study(
        self,
        bundle: StudyBundle,
        *,
        baseline_arm_id: str | None = None,
        stage_filter: str | None = None,
        pareto_axes: list[ParetoAxisSpec] | None = None,
        run_summaries: Mapping[str, Any] | None = None,
        runs: Mapping[str, Any] | None = None,
        request_traces: Mapping[str, Any] | None = None,
        traces: Mapping[str, Any] | None = None,
    ) -> StudyScorecard:
        study = bundle.study
        summaries_map = dict(run_summaries if run_summaries is not None else (runs or {}))
        trace_map = request_traces if request_traces is not None else (traces or {})
        base = self._resolve_baseline(bundle, baseline_arm_id)
        axes = list(pareto_axes if pareto_axes is not None else study.pareto_axes) or list(DEFAULT_AXES)
        all_warnings: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        per_atom_breakdown: list[dict[str, Any]] = []
        base_summaries = self._arm_summaries(bundle, base, summaries_map) if base is not None else []
        for arm in bundle.arms:
            arm_summaries = self._arm_summaries(bundle, arm, summaries_map)
            row, warnings = self._evaluate_arm(
                bundle, arm, base, arm_summaries, trace_map, stage_filter, base_summaries
            )
            rows.append(row)
            all_warnings.extend(w.to_dict() for w in warnings)
            per_atom_breakdown.extend(self._extract_atom_breakdown(arm, arm_summaries))
        if base is not None:
            for row in rows:
                if row["arm_id"] == base.arm_id:
                    row["comparison"] = {"delta_pct": {}, "stat_status": "BASELINE"}
        self._attach_ci(rows, bundle, base, trace_map)
        self._attach_tier_ci_and_guardrails(rows, bundle, base)
        verdict_raw, rationale, split_policy = self._decide_final(rows, base, axes)
        pareto_views = build_pareto_views(rows, axes, baseline_arm_id=base.arm_id if base else None)
        ci_statuses = {
            str(row.get("ci_status")) for row in rows if row.get("arm_id") != (base.arm_id if base else None)
        }
        ci_status = "insufficient_replicates" if INSUFFICIENT in ci_statuses or not ci_statuses else "available"
        detail = {
            "stat_tied": [r["arm_id"] for r in rows if r.get("stat_status") == STAT_TIED],
            "warnings": all_warnings, "rationale": rationale,
            "noise_floor_pct": float(study.guardrail_policy.noise_floor_pct),
        }
        if split_policy is not None:
            detail["routing_split_policy"] = split_policy.__dict__.copy()
        return StudyScorecard(
            study.study_id,
            base.arm_id if base else None,
            rows,
            [w for w in all_warnings],
            pareto_views,
            verdict_raw,
            ci_status,
            detail,
            per_atom_breakdown,
        )

    # alias used by offline aggregate callers
    evaluate = evaluate_study

    @staticmethod
    def _resolve_baseline(bundle: StudyBundle, baseline_arm_id: str | None):
        if baseline_arm_id:
            arm = bundle.find_arm(baseline_arm_id)
            if arm is None:
                raise KeyError(baseline_arm_id)
            return arm
        for role in (ArmRole.CONTROL, ArmRole.QUALITY_ANCHOR):
            for arm in bundle.arms:
                if arm.role == role:
                    return arm
        return bundle.arms[0] if bundle.arms else None

    def resolve_arm_summaries(
        self,
        bundle: StudyBundle,
        arm: Any,
        run_summaries: Mapping[str, Any] | None = None,
    ) -> list[Mapping[str, Any]]:
        return self._arm_summaries(bundle, arm, run_summaries or {})

    @staticmethod
    def _arm_summaries(bundle: StudyBundle, arm: Any, summaries_map: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        completed_runs = [
            r.run_id
            for r in bundle.arm_runs_for(arm.arm_id)
            if r.status == "COMPLETED" and r.run_kind in ("primary", "retry", "backfill")
        ]
        # Aggregate ALL completed replicate runs present in summaries_map (never drop inactive earlier replicates).
        collected: list[Mapping[str, Any]] = []
        for rid in completed_runs:
            seq = _as_summaries(summaries_map.get(rid))
            if seq:
                collected.extend(seq)
        if collected:
            return collected
        for key in (arm.arm_id, arm.label):
            seq = _as_summaries(summaries_map.get(key))
            if seq:
                return seq
        detail = arm.verdict_detail or {}
        for key in ("runs", "summaries", "replicates", "run_summaries"):
            if isinstance(detail.get(key), list):
                return _as_summaries(detail[key])
        rep_runs = detail.get("replicate_runs")
        if isinstance(rep_runs, Mapping) and rep_runs:
            ordered = completed_runs if completed_runs else list(rep_runs.keys())
            rep_summaries = [
                entry["summary"] if isinstance(entry.get("summary"), Mapping) else entry
                for rid in ordered
                for entry in (rep_runs.get(rid),)
                if isinstance(entry, Mapping)
            ]
            if rep_summaries:
                return rep_summaries
        if isinstance(detail.get("summary"), Mapping):
            return [detail["summary"]]
        if isinstance(detail.get("metrics"), Mapping):
            return [detail["metrics"]]
        return []

    @staticmethod
    def _extract_atom_breakdown(arm: Any, summaries: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        by_stage: dict[str, list[dict[str, Any]]] = {}
        meta_by_stage: dict[str, dict[str, str]] = {}
        for summary in summaries:
            gpus = summary.get("total_allocated_gpus", summary.get("allocated_gpus", summary.get("gpu_count")))
            for st in summary.get("stages") or []:
                if not isinstance(st, Mapping) or not (name := str(st.get("stage_name") or st.get("atom_id") or "")):
                    continue
                m = dict(st.get("metrics") or {}) if isinstance(st.get("metrics"), Mapping) else {}
                if gpus and not m.get("total_allocated_gpus"):
                    m["total_allocated_gpus"] = gpus
                by_stage.setdefault(name, []).append(m)
                meta = meta_by_stage.setdefault(name, {})
                aid = str(st.get("atom_id") or (st.get("extra_params") or {}).get("atom_id") or (st.get("extra") or {}).get("atom_id") or (m.get("extra") or {}).get("atom_id") or "").strip()
                if aid and not meta.get("atom_id"):
                    meta["atom_id"] = aid
                for mk in ("atom_title", "stage_label"):
                    val = str(st.get(mk) or "").strip()
                    if val and not meta.get(mk):
                        meta[mk] = val
        out: list[dict[str, Any]] = []
        for name, mlist in sorted(by_stage.items()):
            _mk = lambda k, _ml=mlist: round(float(statistics.median(v)), 3) if (v := [float(x[k]) for x in _ml if isinstance(x.get(k), (int, float)) and not isinstance(x.get(k), bool)]) else None  # noqa: E731
            gp, unit = _mk("goodput_tok_s_per_gpu"), "tok/s/GPU"
            if gp is None and (agg := _mk("agg_output_tps")) is not None:
                gpus_med = _mk("total_allocated_gpus")
                gp, unit = (round(agg / gpus_med, 3), "tok/s/GPU") if (gpus_med and gpus_med > 0) else (agg, "tok/s")
            errs, reqs = sum(float(x.get("error_count") or 0) for x in mlist), sum(max(1.0, float(x.get("total_requests") or 1)) for x in mlist)
            meta = meta_by_stage.get(name) or {}
            row: dict[str, Any] = {"arm_id": arm.arm_id, "label": arm.label, "stage_name": name, "atom_id": meta.get("atom_id") or name, "goodput_tok_s_per_gpu": gp, "throughput_unit": unit, "ttft_p95_ms": _mk("ttft_p95_ms"), "tpot_p95_ms": _mk("tpot_p95_ms"), "error_rate": round(errs / max(1.0, reqs), 5)}
            for mk in ("atom_title", "stage_label"):
                if meta.get(mk):
                    row[mk] = meta[mk]
            out.append(row)
        return out

    @staticmethod
    def _filter_summary_stage(summary: Mapping[str, Any], stage_filter: str) -> Mapping[str, Any] | None:
        if str(summary.get("stage") or summary.get("stage_name") or summary.get("phase") or "") == stage_filter:
            return summary
        for st in summary.get("stages") or []:
            if not isinstance(st, Mapping):
                continue
            m = dict(st.get("metrics") or {}) if isinstance(st.get("metrics"), Mapping) else {}
            sname = str(st.get("stage_name") or "")
            bare = sname.split("_", 1)[1] if ("_" in sname and sname.split("_", 1)[0].isdigit()) else sname
            aid = str(st.get("atom_id") or (st.get("extra") or {}).get("atom_id") or (m.get("extra") or {}).get("atom_id") or "")
            if stage_filter in (sname, bare, aid) or bare.startswith(stage_filter + "_") or sname == f"{stage_filter}":
                keep = ("suite_checksum", "total_allocated_gpus", "hardware_class_fingerprint", "node_identity", "extra", "hbm_peak_pct", "hbm_baseline_pct", "ram_peak_pct", "ram_baseline_pct")
                return {**{k: summary[k] for k in keep if k in summary}, **m, "stage_name": sname or stage_filter}
        return None

    @staticmethod
    def _attach_tier_ci_and_guardrails(rows: list[dict[str, Any]], bundle: StudyBundle, base: Any) -> None:
        base_row = next((r for r in rows if base is not None and r["arm_id"] == base.arm_id), None)
        seed, pol = int(getattr(bundle.study.suite_spec, "prompt_seed", 20261222) or 20261222), bundle.study.guardrail_policy
        tpot_lim, err_lim, hbm_lim = float((pol.p1_slo_targets.get("s2b_tpot_p95_ms") or {}).get("yellow_max", 50.0)), int(pol.error_count_max), float(pol.hbm_peak_pct_max)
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
                    lo = hi = round(vals[0], 4); tier = "single_run_point"  # noqa: E702
                entry: dict[str, Any] = {"tier": tier, "low": lo, "high": hi, "n": len(vals)}
                bv = (base_row.get("metrics") or {}).get(metric) if base_row else None
                if isinstance(bv, (int, float)) and bv != 0 and row.get("arm_id") != (base_row.get("arm_id") if base_row else None):
                    paired = (comp_m.get(metric) or {}).get("replicate_delta_ci")
                    if isinstance(paired, (tuple, list)) and len(paired) == 2 and tier == "replicate_bootstrap_95":
                        entry.update({"delta_pct_low": round(float(paired[0]) / abs(float(bv)) * 100.0, 2), "delta_pct_high": round(float(paired[1]) / abs(float(bv)) * 100.0, 2), "delta_ci_basis": "paired_replicate_bootstrap"})
                    elif tier == "replicate_minmax_2":
                        entry.update({"delta_pct_low": round((lo - float(bv)) / abs(float(bv)) * 100.0, 2), "delta_pct_high": round((hi - float(bv)) / abs(float(bv)) * 100.0, 2), "delta_ci_basis": "replicate_minmax_2"})
                ci_map[metric] = entry
            row["ci"], m, checks = ci_map, row.get("metrics") or {}, []
            if m.get("ttft_p95_ms") is not None:
                v = float(m["ttft_p95_ms"]); checks.append({"code": "TTFT_P95", "label": "首字延迟 TTFT P95", "threshold": "≤ 2000 ms", "observed": f"{v:.1f} ms", "passed": v <= 2000.0})  # noqa: E702
            if m.get("tpot_p95_ms") is not None:
                v = float(m["tpot_p95_ms"]); checks.append({"code": "TPOT_P95", "label": "生成延迟 TPOT P95", "threshold": f"≤ {tpot_lim:.0f} ms", "observed": f"{v:.1f} ms", "passed": v <= tpot_lim})  # noqa: E702
            if m.get("error_count") is not None:
                ec = int(m["error_count"]); checks.append({"code": "ERROR_COUNT", "label": "错误请求数", "threshold": f"≤ {err_lim}", "observed": str(ec), "passed": ec <= err_lim})  # noqa: E702
            if m.get("hbm_peak_pct") is not None:
                hv = float(m["hbm_peak_pct"]); checks.append({"code": "HBM_PEAK", "label": "显存峰值 HBM", "threshold": f"≤ {hbm_lim:.0f}%", "observed": f"{hv:.1f}%", "passed": hv <= hbm_lim})  # noqa: E702
            row["guardrail_checks"] = checks
            row["ci_tier"] = "replicate_bootstrap_95" if len(rep_rows) >= MIN_REPLICATE_BOOTSTRAP else ("replicate_minmax_2" if len(rep_rows) == 2 else "single_run_point")

    def _metrics_from_summary(self, summary: Mapping[str, Any], arm: Any, study: Any) -> tuple[dict[str, Any], Any]:
        norm = self.perf._dict_to_normalized(dict(summary))
        src = _extract_dict(summary)
        metrics: dict[str, Any] = {
            "error_count": norm.error_count,
            "retracted_delta": norm.retracted_delta,
            "ttft_gt_120s_count": norm.ttft_gt_120s_count,
            "hbm_peak_pct": norm.hbm_peak_pct,
            "hbm_baseline_pct": norm.hbm_baseline_pct,
            "hbm_static_reserved_pct": norm.hbm_static_reserved_pct,
            "hbm_live_pct": norm.hbm_live_pct,
            "ram_peak_pct": norm.ram_peak_pct,
            "ram_baseline_pct": norm.ram_baseline_pct,
            "ram_static_reserved_pct": norm.ram_static_reserved_pct,
            "ram_live_pct": norm.ram_live_pct,
            "empty_content_count": norm.empty_content_count,
            "tag_leak_count": norm.tag_leak_count,
            "ttft_p50_ms": norm.ttft_p50_ms,
            "ttft_p95_ms": norm.ttft_p95_ms,
            "tpot_p95_ms": norm.tpot_p95_ms,
            "agg_output_tps": norm.agg_output_tps,
            "cache_hit_rate": norm.cache_hit_rate,
            "wall_sec": norm.wall_sec,
            "concurrency": norm.concurrency,
            "total_requests": norm.total_requests,
            "ok_count": norm.ok_count,
            "completion_tokens_total": src.get("completion_tokens_total"),
            "total_allocated_gpus": src.get("total_allocated_gpus", src.get("allocated_gpus", src.get("gpu_count"))),
        }
        for k, v in src.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in metrics:
                metrics[k] = v
        for k, v in (norm.extra or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                metrics.setdefault(k, v)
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

        wall = positive(metrics.get("wall_sec"))
        gpus = positive(metrics.get("total_allocated_gpus"))
        tokens = nonnegative(metrics.get("completion_tokens_total"))
        if tokens is None and norm.agg_output_tps is not None and wall is not None:
            tokens = nonnegative(float(norm.agg_output_tps) * wall)
        gp_info = src.get("goodput") if isinstance(src.get("goodput"), Mapping) else {}
        if not gp_info and isinstance((norm.extra or {}).get("goodput"), Mapping):
            gp_info = (norm.extra or {})["goodput"]
        compliant_tokens = nonnegative(src.get("slo_compliant_tokens"))
        if compliant_tokens is None:
            compliant_tokens = nonnegative(gp_info.get("slo_compliant_tokens"))
        slo_count = gp_info.get("slo_compliant_count", src.get("slo_compliant_count"))
        direct_goodput = nonnegative(src.get("goodput_tok_s_per_gpu"))
        metrics["goodput_tok_s_per_gpu"] = None
        if norm.error_count == 0 and wall is not None and gpus is not None:
            if compliant_tokens is not None:
                metrics["goodput_tok_s_per_gpu"] = round(compliant_tokens / (wall * gpus), 4)
            elif isinstance(slo_count, int) and not isinstance(slo_count, bool) and slo_count >= 0:
                total_requests = int(norm.total_requests or metrics.get("total_requests") or 0)
                if slo_count == 0:
                    metrics["goodput_tok_s_per_gpu"] = 0.0
                elif tokens is not None and slo_count == total_requests:
                    metrics["goodput_tok_s_per_gpu"] = round(tokens / (wall * gpus), 4)
            else:
                ttft = norm.ttft_p95_ms
                tpot = norm.tpot_p95_ms
                ttft_ok = ttft is not None and not isinstance(ttft, bool) and math.isfinite(float(ttft)) and float(ttft) <= 2000.0
                tpot_ok = tpot is not None and not isinstance(tpot, bool) and math.isfinite(float(tpot)) and float(tpot) <= 50.0
                if ttft_ok and tpot_ok:
                    if direct_goodput is not None:
                        metrics["goodput_tok_s_per_gpu"] = direct_goodput
                    elif tokens is not None:
                        metrics["goodput_tok_s_per_gpu"] = round(tokens / (wall * gpus), 4)
        metrics["s2b_tpot_p95_ms"] = src.get("s2b_tpot_p95_ms", (norm.extra or {}).get("s2b_tpot_p95_ms"))
        return metrics, norm

    def _evaluate_arm(
        self,
        bundle: StudyBundle,
        arm: Any,
        base: Any,
        summaries: list[Mapping[str, Any]],
        traces: Mapping[str, Any],
        stage_filter: str | None,
        base_summaries: list[Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], list[ComparabilityWarning]]:
        study = bundle.study
        warnings: list[ComparabilityWarning] = []
        if not summaries:
            row = {
                "arm_id": arm.arm_id,
                "label": arm.label,
                "role": arm.role.value,
                "verdict": ArmVerdict.INCOMPARABLE.value,
                "metrics": {},
                "p0_violations": [],
                "replicas": 0,
                "required_replicates": study.suite_spec.replicates,
                "ci_status": INSUFFICIENT,
                "stat_status": "INSUFFICIENT_REPLICATES",
                "warnings": [],
            }
            return row, warnings
        replicate_metrics: list[dict[str, Any]] = []
        p0_violations: list[str] = []
        all_green = True
        any_red = False
        if stage_filter:
            summaries = [x for s in summaries if (x := self._filter_summary_stage(s, str(stage_filter))) is not None]
            if not summaries:
                return {"arm_id": arm.arm_id, "label": arm.label, "role": arm.role.value, "verdict": ArmVerdict.INCOMPARABLE.value, "metrics": {}, "p0_violations": [], "replicas": 0, "required_replicates": study.suite_spec.replicates, "ci_status": INSUFFICIENT, "stat_status": "INSUFFICIENT_REPLICATES", "warnings": []}, warnings
        for summary in summaries:
            metrics, norm = self._metrics_from_summary(summary, arm, study)
            ev = evaluate_safety_gates(norm, policy=study.guardrail_policy)
            p0 = ev.p0_safety
            if p0 is not None and p0.verdict.value == "FAIL":
                p0_violations.extend(c.name for c in p0.checks if not c.passed and c.name not in p0_violations)
            p1 = ev.p1_slo
            level = (
                "RED"
                if p1 is not None and p1.verdict.value == "FAIL"
                else ("YELLOW" if p1 is not None and p1.verdict.value == "WARN" else "GREEN")
            )
            if p1 is not None and p1.recommendation == "P1_PENDING":
                level = "PENDING"
            if level == "YELLOW" or level == "PENDING":
                all_green = False
            if level == "RED":
                all_green = False
                any_red = True
            metrics["_p1_level"] = level
            replicate_metrics.append(metrics)
        # Comparability is evaluated against the earliest available baseline replicate or passed data.
        if base is not None and base.arm_id != arm.arm_id:
            base_rows = base_summaries or []
            for idx, summary in enumerate(summaries):
                other = base_rows[idx % len(base_rows)] if base_rows else None
                if other is None:
                    w = ComparabilityWarning(
                        "COMPARABILITY_RUN_MISSING", "baseline run summary missing", arm.arm_id, "run_id"
                    )
                    warnings.append(w)
                    continue
                waivers = [w for w in bundle.waivers if w.arm_id in (None, arm.arm_id)]
                subset = (
                    study.suite_spec.subset_checksum(arm.lightweight_atoms)
                    if arm.role == ArmRole.QUALITY_ANCHOR and arm.lightweight_atoms
                    else None
                )
                track_kind = next((t.track_kind for t in bundle.tracks if any(w.track_id == t.track_id and w.wave_id == arm.wave_id for w in bundle.waves)), "")
                res = self.guard.compare(
                    other,
                    summary,
                    arm_id=arm.arm_id,
                    waivers=waivers,
                    require_same_node=study.hardware_alignment.value == "same_host_serial" or track_kind == "finals",
                    subset_checksum=subset,
                    baseline_suite_checksum=study.suite_spec.suite_checksum,
                    subset_atoms=arm.lightweight_atoms if subset is not None else None,
                )
                warnings.extend(res.warnings)
                if res.status == ComparabilityStatus.MISMATCH and not self._mismatch_waived(res):
                    pass
        blocking = [
            w
            for w in warnings
            if w.code
            in (
                "COMPARABILITY_SUITE_MISMATCH",
                "COMPARABILITY_ENV_MISMATCH",
                "GENERIC_SCOPE_OVERRIDE",
                "COMPARABILITY_RUN_MISSING",
            )
            and not w.waived
        ]
        metrics_agg = self._aggregate_metrics(replicate_metrics)
        metrics_agg["_p1_level"] = (
            "RED"
            if any_red
            else ("YELLOW" if any(m.get("_p1_level") == "YELLOW" for m in replicate_metrics) else "GREEN")
        )
        metrics_agg["_p1_level"] = (
            "PENDING"
            if any(m.get("_p1_level") == "PENDING" for m in replicate_metrics) and metrics_agg["_p1_level"] == "GREEN"
            else metrics_agg["_p1_level"]
        )
        incomplete = len(summaries) < max(1, study.suite_spec.replicates)
        p1_pending = any(m.get("_p1_level") == "PENDING" for m in replicate_metrics)
        if blocking:
            verdict = ArmVerdict.INCOMPARABLE.value
        elif p0_violations:
            verdict = ArmVerdict.DISQUALIFIED.value
        elif incomplete or p1_pending:
            verdict = ArmVerdict.PENDING.value
        elif any_red:
            verdict = ArmVerdict.DISQUALIFIED.value
        elif all_green:
            verdict = ArmVerdict.PASS_GREEN.value
        else:
            verdict = ArmVerdict.PASS_YELLOW.value
        unknown = any(w.code == "COMPARABILITY_UNKNOWN_LEGACY" for w in warnings)
        row = {
            "arm_id": arm.arm_id,
            "label": arm.label,
            "role": arm.role.value,
            "verdict": verdict,
            "metrics": metrics_agg,
            "p0_violations": p0_violations,
            "replicas": len(summaries),
            "required_replicates": study.suite_spec.replicates,
            "concurrency": int(metrics_agg.get("concurrency") or 1),
            "auto_promotable": verdict == ArmVerdict.PASS_GREEN.value and not unknown and not blocking,
            "ci_status": "available" if len(summaries) >= MIN_REPLICATE_BOOTSTRAP else INSUFFICIENT,
            "stat_status": "NOT_COMPUTED",
            "warnings": [w.to_dict() for w in warnings],
            "replicate_metrics": replicate_metrics,
            "comparability": "UNKNOWN_LEGACY" if unknown else ("MISMATCH" if blocking else "MATCH"),
        }
        return row, warnings

    @staticmethod
    def _mismatch_waived(res: Any) -> bool:
        return not any(
            w.code in ("COMPARABILITY_SUITE_MISMATCH", "COMPARABILITY_ENV_MISMATCH", "GENERIC_SCOPE_OVERRIDE")
            and not w.waived
            for w in res.warnings
        )

    @staticmethod
    def _aggregate_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
        keys: set[str] = set()
        for r in rows:
            keys.update(r)
        out: dict[str, Any] = {}
        for k in sorted(keys):
            if k == "_p1_level":
                continue
            vals = [float(r[k]) for r in rows if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
            if vals:
                out[k] = round(float(statistics.median(vals)), 6)
                if k in ("goodput_tok_s_per_gpu", "tpot_p95_ms", "s2b_tpot_p95_ms", "ttft_p95_ms"):
                    out[k + "_iqr"] = _iqr(vals)
            else:
                non_none = [r.get(k) for r in rows if r.get(k) is not None]
                if non_none:
                    out[k] = non_none[0]
        return out

    def _attach_ci(self, rows: list[dict[str, Any]], bundle: StudyBundle, base: Any, traces: Mapping[str, Any]) -> None:
        if base is None:
            return
        base_row = next((r for r in rows if r["arm_id"] == base.arm_id), None)
        if base_row is None:
            return
        base_traces = self._arm_traces(bundle, base, traces)
        noise = bundle.study.guardrail_policy.noise_floor_pct
        for row in rows:
            if row["arm_id"] == base.arm_id:
                row["comparison"] = {"delta_pct": {}, "stat_status": "BASELINE"}
                continue
            arm = next((a for a in bundle.arms if a.arm_id == row["arm_id"]), None)
            cand_traces = self._arm_traces(bundle, arm, traces) if arm is not None else []
            comp: dict[str, Any] = {"delta_pct": {}, "metrics": {}}
            tied = False
            any_ci = False
            any_separated = False
            for metric in ("goodput_tok_s_per_gpu", "s2b_tpot_p95_ms", "tpot_p95_ms", "ttft_p95_ms"):
                bv, cv = base_row["metrics"].get(metric), row["metrics"].get(metric)
                if not isinstance(bv, (int, float)) or not isinstance(cv, (int, float)):
                    continue
                delta = round((float(cv) - float(bv)) / abs(float(bv)) * 100.0, 4) if float(bv) != 0 else None
                comp["delta_pct"][metric] = delta
                base_vals = [float(r.get(metric)) for r in base_row.get("replicate_metrics", []) if isinstance(r.get(metric), (int, float))]
                cand_vals = [float(r.get(metric)) for r in row.get("replicate_metrics", []) if isinstance(r.get(metric), (int, float))]
                overlaps = ci_b = ci_c = replicate_delta_ci = ci_basis = request_ci = None
                replicate_min = min(len(base_vals), len(cand_vals))
                prefer_request = replicate_min < MIN_REPLICATE_BOOTSTRAP and metric in ("tpot_p95_ms", "s2b_tpot_p95_ms") and bool(base_traces) and bool(cand_traces)
                if not prefer_request and replicate_min >= MIN_REPLICATE_BOOTSTRAP:
                    ci_b, ci_c = bootstrap_mean_ci(base_vals), bootstrap_mean_ci(cand_vals)
                    replicate_delta_ci = paired_bootstrap_delta_ci(base_vals, cand_vals)
                    if replicate_delta_ci is not None:
                        overlaps, ci_basis, any_ci = replicate_delta_ci[0] <= 0.0 <= replicate_delta_ci[1], "paired_replicate_bootstrap", True
                if prefer_request:
                    request_ci = request_block_bootstrap_ci(base_traces, cand_traces, metric="tpot_ms")
                    if request_ci is not None:
                        overlaps, ci_basis, any_ci = request_ci[0] <= 0.0 <= request_ci[1], "request_block_bootstrap", True
                is_primary, metric_status = metric != "ttft_p95_ms", "INSUFFICIENT_REPLICATES"
                if overlaps is True or (delta is not None and abs(delta) < noise):
                    metric_status = STAT_TIED
                    if is_primary:
                        tied = True
                elif overlaps is False:
                    metric_status = "SEPARATED"
                    if is_primary:
                        any_separated = True
                comp["metrics"][metric] = {"delta_pct": delta, "baseline_ci": ci_b, "candidate_ci": ci_c, "replicate_delta_ci": replicate_delta_ci, "ci_overlap": overlaps, "request_delta_ci": request_ci, "ci_basis": ci_basis, "stat_status": metric_status}
            if not any_ci:
                row["ci_status"] = INSUFFICIENT
                comp["ci_status"] = INSUFFICIENT
            else:
                row["ci_status"] = "available"
                comp["ci_status"] = "available"
            # A tie on one secondary metric must not mask a separated primary metric.
            comp["stat_status"] = "SEPARATED" if any_separated else (STAT_TIED if tied else "NOT_SEPARATED")
            row["stat_status"] = comp["stat_status"]
            row["comparison"] = comp

    @staticmethod
    def _arm_traces(bundle: StudyBundle, arm: Any, traces: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        """Resolve request traces by arm_id, label, or any active/completed arm run id."""
        if arm is None or not isinstance(traces, Mapping):
            return []
        keys = [arm.arm_id, arm.label]
        keys.extend(r.run_id for r in bundle.arm_runs_for(arm.arm_id) if r.status == "COMPLETED")
        for key in keys:
            value = traces.get(key)
            if value is None:
                continue
            if isinstance(value, Mapping):
                for nested in ("requests", "traces", "rows"):
                    if isinstance(value.get(nested), (list, tuple)):
                        value = value[nested]
                        break
                else:
                    value = [value]
            rows = [v.to_dict() if hasattr(v, "to_dict") else dict(v) for v in value if not isinstance(v, (str, bytes))]
            if rows:
                return rows
        return []

    def _decide_final(
        self, rows: list[dict[str, Any]], base: Any, axes: list[ParetoAxisSpec]
    ) -> tuple[str, str, RoutingSplitPolicy | None]:
        eligible = [r for r in rows if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW")]
        if not rows:
            return StudyFinalVerdict.PENDING.value, "no arms", None
        if not eligible:
            return StudyFinalVerdict.INCONCLUSIVE.value, "no eligible arms", None
        if len(eligible) == 1:
            return StudyFinalVerdict.SINGLE_WINNER.value, "only eligible arm", None
        # If any pair is STATISTICALLY_TIED on a primary axis, no single-winner declaration is safe.
        any_tied = any(r.get("stat_status") == STAT_TIED for r in eligible if not base or r["arm_id"] != base.arm_id)

        # Dominance across all configured Pareto axes (higher is better for maximize).
        def dom(a: dict[str, Any], b: dict[str, Any]) -> bool:
            strict = False
            for ax in axes:
                av, bv = a["metrics"].get(ax.metric), b["metrics"].get(ax.metric)
                if ax.metric == "s2b_tpot_p95_ms":
                    av = av if av is not None else a["metrics"].get("tpot_p95_ms")
                    bv = bv if bv is not None else b["metrics"].get("tpot_p95_ms")
                if av is None or bv is None:
                    return False
                av, bv = float(av), float(bv)
                if (av < bv) if ax.direction == "maximize" else (av > bv):
                    return False
                if av != bv:
                    strict = True
            return strict

        winners = [a for a in eligible if all(a is b or dom(a, b) for b in eligible)]
        challengers = [r for r in eligible if not base or r["arm_id"] != base.arm_id]
        statistically_clear = bool(challengers) and all(r.get("stat_status") == "SEPARATED" for r in challengers)
        if len(winners) == 1 and not any_tied and statistically_clear:
            return StudyFinalVerdict.SINGLE_WINNER.value, f"dominant arm {winners[0]['label']}", None
        # Dual-pool: lowest-latency arm and highest-SLO-goodput arm may be distinct, for any K >= 2.
        if len(eligible) >= 2 and not any_tied:
            def val(r: dict[str, Any], key: str) -> float | None:
                v = r["metrics"].get(key)
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    return None
                num = float(v)
                return num if math.isfinite(num) and num >= 0 else None

            def tpot(r: dict[str, Any]) -> float | None:
                primary = val(r, "s2b_tpot_p95_ms")
                return primary if primary is not None else val(r, "tpot_p95_ms")

            latency = [(r, tpot(r)) for r in eligible]
            throughput = [(r, val(r, "goodput_tok_s_per_gpu")) for r in eligible]
            latency = [(r, v) for r, v in latency if v is not None]
            throughput = [(r, v) for r, v in throughput if v is not None]
            if latency and throughput:
                low, low_tpot = min(latency, key=lambda pair: (pair[1], pair[0]["arm_id"]))
                high, high_gp = max(throughput, key=lambda pair: (pair[1], pair[0]["arm_id"]))
                high_tpot = tpot(high)
                low_gp = val(low, "goodput_tok_s_per_gpu")
                if (
                    low["arm_id"] != high["arm_id"] and high_tpot is not None and low_gp is not None
                    and low_tpot < high_tpot and low_gp < high_gp
                ):
                    c_star = max(1, int(high["metrics"].get("concurrency") or 1) - 1)
                    policy = RoutingSplitPolicy(c_star, low["arm_id"], high["arm_id"], 2, high["arm_id"])
                    return (
                        StudyFinalVerdict.DUAL_POOL_COMPLEMENTARY.value,
                        "complementary latency/throughput trade-off",
                        policy,
                    )
        return StudyFinalVerdict.INCONCLUSIVE.value, "no significant dominant or complementary pair", None
