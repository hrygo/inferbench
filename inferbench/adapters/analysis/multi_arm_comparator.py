"""K-arm scorecard orchestration: guardrails, steady-state metric basis, statistics, and final verdicts."""

from __future__ import annotations

import math
import statistics
from typing import Any, Mapping, Sequence

from inferbench.adapters.analysis.cold_ab_guard import (
    COLD_DERIVED_METRIC_KEYS,
    collect_excluded_cold_stages,
    filter_eligible_stages_for_summary,
    sanitize_arm_summaries_for_cold_ab,
)
from inferbench.adapters.analysis.comparability_guard import (
    ComparabilityGuard,
    ComparabilityStatus,
    ComparabilityWarning,
    _as_summaries,
    _extract_dict,
)
from inferbench.adapters.analysis.pareto_frontier import build_pareto_views
from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.analysis.scorecard_basis import (
    attach_tier_ci_and_guardrails,
    bootstrap_mean_ci,
    compute_legacy_goodput,
    extract_atom_breakdown,
    inspect_summary_execution_validity,
    iqr_pair,
    paired_bootstrap_delta_ci,
    pct_linear,
    project_summary_for_basis,
    request_block_bootstrap_ci,
    resolve_arm_traces,
)
from inferbench.adapters.analysis.scoring_engine import (
    apply_policy_slo_to_axes,
    compute_dynamic_goodput,
    derive_scoring_metrics,
    evaluate_policy_guardrails,
    finalize_scorecard_decision,
    resolve_effective_scoring_policy,
)
from inferbench.domain.cache_cleanup import is_stage_cold_ab_ineligible
from inferbench.domain.policies import evaluate_s1_topology_ab, evaluate_safety_gates, retractions_expected_enabled
from inferbench.domain.scoring_policy import ScoringPolicy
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
_pct = pct_linear
_iqr = iqr_pair


def _dedup_warnings(warnings: Sequence[ComparabilityWarning]) -> list[ComparabilityWarning]:
    seen: set[tuple[str, str | None, str, str]] = set()
    out: list[ComparabilityWarning] = []
    for w in warnings:
        key = (w.code, w.arm_id, w.field, w.message)
        if key not in seen:
            seen.add(key)
            out.append(w)
    return out


def _empty_arm_row(arm: Any, study: Any, warnings: Sequence[ComparabilityWarning]) -> dict[str, Any]:
    return {
        "arm_id": arm.arm_id, "label": arm.label, "role": arm.role.value,
        "verdict": ArmVerdict.INCOMPARABLE.value, "metrics": {}, "p0_violations": [],
        "replicas": 0, "required_replicates": study.suite_spec.replicates,
        "winner_eligible": False, "auto_promotable": False,
        "scoring_metric_basis": getattr(study.suite_spec, "scoring_metric_basis", "full_span"),
        "ci_status": INSUFFICIENT, "stat_status": "INSUFFICIENT_REPLICATES",
        "warnings": [w.to_dict() for w in warnings],
    }


class MultiArmComparator:
    def __init__(self, guard: ComparabilityGuard | None = None) -> None:
        self.guard = guard or ComparabilityGuard()
        self.perf = PerfComparator()

    def compare_s1_ab(self, baseline_summary: dict[str, Any], candidate_summary: dict[str, Any]) -> dict[str, Any]:
        """S1 A/B is a K=2 specialization of the same guardrail/verdict core."""
        base_clean, base_ex = filter_eligible_stages_for_summary(baseline_summary)
        cand_clean, cand_ex = filter_eligible_stages_for_summary(candidate_summary)
        if base_clean is None or cand_clean is None:
            return {
                "verdict": "INCOMPARABLE", "recommendation": "COLD_STATE_UNVERIFIED_EXCLUDED",
                "cold_ab_eligible": False, "warning_code": "COLD_STATE_UNVERIFIED_EXCLUDED",
                "checks": [], "cold_ab_excluded": {"baseline": base_ex, "candidate": cand_ex},
            }
        base_n = self.perf._dict_to_normalized(base_clean)
        cand_n = self.perf._dict_to_normalized(cand_clean)
        out = evaluate_s1_topology_ab(base_n, cand_n).to_dict()
        if base_ex or cand_ex:
            out["cold_ab_excluded"] = {"baseline": base_ex, "candidate": cand_ex}
        return out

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
        scoring_policy: ScoringPolicy | Mapping[str, Any] | None = None,
        is_simulation: bool = False,
        scoring_metric_basis_override: str | None = None,
    ) -> StudyScorecard:
        study = bundle.study
        eff_policy = resolve_effective_scoring_policy(study, scoring_policy)
        use_v2 = eff_policy.mode == "weighted_utility"
        scoring_basis = str(scoring_metric_basis_override or getattr(study.suite_spec, "scoring_metric_basis", "full_span") or "full_span")
        summaries_map = dict(run_summaries if run_summaries is not None else (runs or {}))
        trace_map = request_traces if request_traces is not None else (traces or {})
        base = self._resolve_baseline(bundle, baseline_arm_id)
        axes = apply_policy_slo_to_axes(list(pareto_axes if pareto_axes is not None else study.pareto_axes) or list(DEFAULT_AXES), eff_policy)
        all_warnings: list[dict[str, Any]] = []
        per_atom_breakdown: list[dict[str, Any]] = []
        raw_base = self._arm_summaries(bundle, base, summaries_map) if base is not None else []
        base_summaries = (
            sanitize_arm_summaries_for_cold_ab(base.arm_id, raw_base, stage_filter=stage_filter)[0]
            if base is not None else []
        )
        excluded_stages_by_arm: dict[str, set[str]] = {}
        rows_by_id: dict[str, dict[str, Any]] = {}
        base_metrics_ref: dict[str, Any] | None = None
        eval_order = ([base] + [a for a in bundle.arms if a.arm_id != base.arm_id]) if (use_v2 and base is not None) else list(bundle.arms)
        for arm in eval_order:
            arm_summaries = self._arm_summaries(bundle, arm, summaries_map)
            excluded_stages_by_arm[arm.arm_id] = {
                rec["stage_name"]
                for s in arm_summaries for rec in collect_excluded_cold_stages(s) if rec.get("stage_name")
            }
            arm_traces = self._arm_traces(bundle, arm, trace_map, excluded_stages=excluded_stages_by_arm[arm.arm_id]) if use_v2 else None
            row, warnings = self._evaluate_arm(
                bundle, arm, base, arm_summaries, trace_map, stage_filter, base_summaries, scoring_basis,
                scoring_policy=eff_policy if use_v2 else None,
                baseline_metrics=base_metrics_ref if (use_v2 and base is not None and arm.arm_id != base.arm_id) else None,
                arm_traces=arm_traces,
            )
            if use_v2 and base is not None and arm.arm_id == base.arm_id:
                base_metrics_ref = dict(row.get("metrics") or {})
            rows_by_id[arm.arm_id] = row
            all_warnings.extend(w.to_dict() for w in warnings)
            per_atom_breakdown.extend(self._extract_atom_breakdown(arm, arm_summaries, scoring_basis=scoring_basis))
        rows = [rows_by_id[a.arm_id] for a in bundle.arms if a.arm_id in rows_by_id]
        base_row = next((r for r in rows if base is not None and r["arm_id"] == base.arm_id), None)
        if base is not None and base_row is not None:
            base_row["comparison"] = {"delta_pct": {}, "stat_status": "BASELINE"}
        self._attach_ci(rows, bundle, base, trace_map, excluded_stages_by_arm=excluded_stages_by_arm, scoring_policy=eff_policy if use_v2 else None)
        self._attach_tier_ci_and_guardrails(rows, bundle, base, scoring_policy=eff_policy if use_v2 else None)
        verdict_raw, rationale, split_policy, summary_v2 = finalize_scorecard_decision(
            rows, base_row, per_atom_breakdown, eff_policy, axes,
            seed=int(getattr(study.suite_spec, "prompt_seed", 20261222) or 20261222),
            is_simulation=is_simulation,
            legacy_decision=None if use_v2 else self._decide_final(rows, base, axes),
        )
        pareto_views = build_pareto_views(rows, axes, baseline_arm_id=base.arm_id if base else None)
        ci_statuses = {
            str(row.get("ci_status")) for row in rows if row.get("arm_id") != (base.arm_id if base else None)
        }
        ci_status = "insufficient_replicates" if INSUFFICIENT in ci_statuses or not ci_statuses else "available"
        pol_dict = eff_policy.to_dict()
        detail: dict[str, Any] = {
            "scoring_metric_basis": scoring_basis,
            "stat_tied": [r["arm_id"] for r in rows if r.get("stat_status") == STAT_TIED],
            "warnings": all_warnings, "rationale": rationale,
            "noise_floor_pct": float(eff_policy.noise_floor_pct if use_v2 else study.guardrail_policy.noise_floor_pct),
            "decision": summary_v2["decision"],
            "evidence_grade": summary_v2["evidence_grade"],
            "scoring_policy": pol_dict,
            "scoring_policy_sha256": eff_policy.policy_sha256,
        }
        ineligible_ids = [
            r["arm_id"] for r in rows
            if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW") and not bool(r.get("winner_eligible", True))
        ]
        if ineligible_ids:
            detail["ineligible_winner_arm_ids"] = ineligible_ids
        if split_policy is not None:
            detail["routing_split_policy"] = split_policy.__dict__.copy()
        return StudyScorecard(
            study.study_id, base.arm_id if base else None, rows, list(all_warnings),
            pareto_views, verdict_raw, ci_status, detail, per_atom_breakdown,
            scoring_policy=pol_dict,
            scoring_summary=summary_v2,
            is_simulation=bool(is_simulation),
        )

    evaluate = evaluate_study

    @staticmethod
    def _resolve_baseline(bundle: StudyBundle, baseline_arm_id: str | None):
        if baseline_arm_id:
            if (arm := bundle.find_arm(baseline_arm_id)) is None:
                raise KeyError(baseline_arm_id)
            return arm
        for role in (ArmRole.CONTROL, ArmRole.QUALITY_ANCHOR):
            for arm in bundle.arms:
                if arm.role == role:
                    return arm
        return bundle.arms[0] if bundle.arms else None

    def resolve_arm_summaries(
        self, bundle: StudyBundle, arm: Any, run_summaries: Mapping[str, Any] | None = None
    ) -> list[Mapping[str, Any]]:
        return self._arm_summaries(bundle, arm, run_summaries or {})

    @staticmethod
    def _arm_summaries(bundle: StudyBundle, arm: Any, summaries_map: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        completed_runs = [
            r.run_id for r in bundle.arm_runs_for(arm.arm_id)
            if r.status == "COMPLETED" and r.run_kind in ("primary", "retry", "backfill")
        ]
        collected: list[Mapping[str, Any]] = []
        for rid in completed_runs:
            if seq := _as_summaries(summaries_map.get(rid)):
                collected.extend(seq)
        if collected:
            return collected
        for key in (arm.arm_id, arm.label):
            if seq := _as_summaries(summaries_map.get(key)):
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
                for rid in ordered for entry in (rep_runs.get(rid),) if isinstance(entry, Mapping)
            ]
            if rep_summaries:
                return rep_summaries
        if isinstance(detail.get("summary"), Mapping):
            return [detail["summary"]]
        if isinstance(detail.get("metrics"), Mapping):
            return [detail["metrics"]]
        return []

    @staticmethod
    def _extract_atom_breakdown(
        arm: Any, summaries: list[Mapping[str, Any]], *, scoring_basis: str = "full_span",
    ) -> list[dict[str, Any]]:
        return extract_atom_breakdown(arm, summaries, scoring_basis=scoring_basis)

    @staticmethod
    def _attach_tier_ci_and_guardrails(
        rows: list[dict[str, Any]], bundle: StudyBundle, base: Any, *, scoring_policy: ScoringPolicy | None = None,
    ) -> None:
        attach_tier_ci_and_guardrails(rows, bundle, base, scoring_policy=scoring_policy)

    @staticmethod
    def _filter_summary_stage(summary: Mapping[str, Any], stage_filter: str) -> Mapping[str, Any] | None:
        if str(summary.get("stage") or summary.get("stage_name") or summary.get("phase") or "") == stage_filter:
            return None if is_stage_cold_ab_ineligible(summary)[0] else summary
        for st in summary.get("stages") or []:
            if not isinstance(st, Mapping):
                continue
            m = dict(st.get("metrics") or {}) if isinstance(st.get("metrics"), Mapping) else {}
            sname = str(st.get("stage_name") or "")
            bare = sname.split("_", 1)[1] if ("_" in sname and sname.split("_", 1)[0].isdigit()) else sname
            aid = str(st.get("atom_id") or (st.get("extra") or {}).get("atom_id") or (m.get("extra") or {}).get("atom_id") or "")
            if stage_filter in (sname, bare, aid) or bare.startswith(stage_filter + "_") or sname == f"{stage_filter}":
                if is_stage_cold_ab_ineligible(st)[0]:
                    continue
                keep = ("suite_checksum", "total_allocated_gpus", "hardware_class_fingerprint", "node_identity", "extra", "hbm_peak_pct", "hbm_baseline_pct", "ram_peak_pct", "ram_baseline_pct")
                return {**{k: summary[k] for k in keep if k in summary}, **m, "stage_name": sname or stage_filter}
        return None

    def _metrics_from_summary(
        self, summary: Mapping[str, Any], arm: Any, study: Any, *,
        scoring_policy: ScoringPolicy | None = None, arm_traces: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], Any]:
        norm = self.perf._dict_to_normalized(dict(summary))
        src = _extract_dict(summary)
        metrics: dict[str, Any] = {
            "error_count": norm.error_count, "retracted_delta": norm.retracted_delta,
            "ttft_gt_120s_count": norm.ttft_gt_120s_count, "hbm_peak_pct": norm.hbm_peak_pct,
            "hbm_baseline_pct": norm.hbm_baseline_pct, "hbm_static_reserved_pct": norm.hbm_static_reserved_pct,
            "hbm_live_pct": norm.hbm_live_pct, "ram_peak_pct": norm.ram_peak_pct,
            "ram_baseline_pct": norm.ram_baseline_pct, "ram_static_reserved_pct": norm.ram_static_reserved_pct,
            "ram_live_pct": norm.ram_live_pct, "empty_content_count": norm.empty_content_count,
            "tag_leak_count": norm.tag_leak_count, "ttft_p50_ms": norm.ttft_p50_ms,
            "ttft_p95_ms": norm.ttft_p95_ms, "tpot_p95_ms": norm.tpot_p95_ms,
            "agg_output_tps": norm.agg_output_tps, "cache_hit_rate": norm.cache_hit_rate,
            "wall_sec": norm.wall_sec, "concurrency": norm.concurrency,
            "total_requests": norm.total_requests, "ok_count": norm.ok_count,
            "completion_tokens_total": src.get("completion_tokens_total"),
            "total_allocated_gpus": src.get("total_allocated_gpus", src.get("allocated_gpus", src.get("gpu_count"))),
        }
        for k, v in src.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in metrics:
                metrics[k] = v
        for k, v in (norm.extra or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                metrics.setdefault(k, v)
        if collect_excluded_cold_stages(summary):
            for k in COLD_DERIVED_METRIC_KEYS:
                metrics.pop(k, None)

        if scoring_policy is not None and scoring_policy.mode == "weighted_utility":
            metrics["goodput_tok_s_per_gpu"] = compute_dynamic_goodput(src, norm, metrics, scoring_policy, traces=arm_traces)
            metrics["s2b_tpot_p95_ms"] = src.get("s2b_tpot_p95_ms", (norm.extra or {}).get("s2b_tpot_p95_ms"))
            return derive_scoring_metrics(metrics), norm
        metrics["goodput_tok_s_per_gpu"] = compute_legacy_goodput(src, norm, metrics)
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
        scoring_basis: str = "full_span",
        *,
        scoring_policy: ScoringPolicy | None = None,
        baseline_metrics: Mapping[str, Any] | None = None,
        arm_traces: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], list[ComparabilityWarning]]:
        _ = traces
        study = bundle.study
        warnings: list[ComparabilityWarning] = []
        if not summaries:
            return _empty_arm_row(arm, study, warnings), warnings
        summaries, cold_warnings = sanitize_arm_summaries_for_cold_ab(arm.arm_id, summaries, stage_filter=stage_filter)
        warnings.extend(cold_warnings)
        if not summaries:
            return _empty_arm_row(arm, study, warnings), warnings
        if stage_filter:
            summaries = [x for s in summaries if (x := self._filter_summary_stage(s, str(stage_filter))) is not None]
            if not summaries:
                return _empty_arm_row(arm, study, warnings), warnings

        waivers = [w for w in bundle.waivers if w.arm_id in (None, arm.arm_id)]
        waived_codes = ComparabilityGuard._codes(waivers)
        winner_ineligible = False
        projected_summaries: list[Mapping[str, Any]] = []
        for s in summaries:
            exec_warns, inelig = inspect_summary_execution_validity(s, arm_id=arm.arm_id, waived_codes=waived_codes)
            warnings.extend(exec_warns)
            winner_ineligible = winner_ineligible or inelig
            proj_s, basis_warns = project_summary_for_basis(s, scoring_basis, arm_id=arm.arm_id)
            warnings.extend(basis_warns)
            projected_summaries.append(proj_s)

        replicate_metrics: list[dict[str, Any]] = []
        p0_violations: list[str] = []
        soft_penalties_last: list[dict[str, Any]] = []
        guardrail_checks_last: list[dict[str, Any]] | None = None
        all_green, any_red = True, False
        for summary in projected_summaries:
            metrics, norm = self._metrics_from_summary(summary, arm, study, scoring_policy=scoring_policy, arm_traces=arm_traces)
            if scoring_policy is not None and scoring_policy.mode == "weighted_utility":
                exp_ret = retractions_expected_enabled(study.guardrail_policy.expected_retractions, getattr(norm, "profile", ""))
                ev_v2 = evaluate_policy_guardrails(norm, metrics, scoring_policy, baseline_metrics=baseline_metrics, expected_retractions=exp_ret)
                for code in ev_v2["hard_violations"]:
                    if code not in p0_violations:
                        p0_violations.append(code)
                level = ev_v2["p1_level"]
                soft_penalties_last = ev_v2["soft_penalties"]
                guardrail_checks_last = ev_v2["guardrail_checks"]
            else:
                ev = evaluate_safety_gates(norm, policy=study.guardrail_policy)
                if (p0 := ev.p0_safety) is not None and p0.verdict.value == "FAIL":
                    p0_violations.extend(c.name for c in p0.checks if not c.passed and c.name not in p0_violations)
                p1 = ev.p1_slo
                level = "RED" if p1 is not None and p1.verdict.value == "FAIL" else ("YELLOW" if p1 is not None and p1.verdict.value == "WARN" else "GREEN")
                if p1 is not None and p1.recommendation == "P1_PENDING":
                    level = "PENDING"
            if level in ("YELLOW", "PENDING"):
                all_green = False
            if level == "RED":
                all_green, any_red = False, True
            metrics["_p1_level"] = level
            replicate_metrics.append(metrics)
        if base is not None and base.arm_id != arm.arm_id:
            base_rows = base_summaries or []
            for idx, summary in enumerate(summaries):
                other = base_rows[idx % len(base_rows)] if base_rows else None
                if other is None:
                    warnings.append(ComparabilityWarning("COMPARABILITY_RUN_MISSING", "baseline run summary missing", arm.arm_id, "run_id"))
                    continue
                subset = study.suite_spec.subset_checksum(arm.lightweight_atoms) if arm.role == ArmRole.QUALITY_ANCHOR and arm.lightweight_atoms else None
                track_kind = next((t.track_kind for t in bundle.tracks if any(w.track_id == t.track_id and w.wave_id == arm.wave_id for w in bundle.waves)), "")
                res = self.guard.compare(
                    other, summary, arm_id=arm.arm_id, waivers=waivers,
                    require_same_node=study.hardware_alignment.value == "same_host_serial" or track_kind == "finals",
                    subset_checksum=subset, baseline_suite_checksum=study.suite_spec.suite_checksum,
                    subset_atoms=arm.lightweight_atoms if subset is not None else None,
                )
                warnings.extend(res.warnings)
                if res.status == ComparabilityStatus.MISMATCH and not self._mismatch_waived(res):
                    pass
        warnings = _dedup_warnings(warnings)
        blocking = [
            w for w in warnings
            if w.code in ("COMPARABILITY_SUITE_MISMATCH", "COMPARABILITY_ENV_MISMATCH", "GENERIC_SCOPE_OVERRIDE", "COMPARABILITY_RUN_MISSING")
            and not w.waived
        ]
        metrics_agg = self._aggregate_metrics(replicate_metrics)
        metrics_agg["_p1_level"] = "RED" if any_red else ("YELLOW" if any(m.get("_p1_level") == "YELLOW" for m in replicate_metrics) else "GREEN")
        if any(m.get("_p1_level") == "PENDING" for m in replicate_metrics) and metrics_agg["_p1_level"] == "GREEN":
            metrics_agg["_p1_level"] = "PENDING"
        incomplete = len(projected_summaries) < max(1, study.suite_spec.replicates)
        p1_pending = any(m.get("_p1_level") == "PENDING" for m in replicate_metrics)
        if blocking:
            verdict = ArmVerdict.INCOMPARABLE.value
        elif p0_violations or (not (incomplete or p1_pending) and any_red):
            verdict = ArmVerdict.DISQUALIFIED.value
        elif incomplete or p1_pending:
            verdict = ArmVerdict.PENDING.value
        elif all_green:
            verdict = ArmVerdict.PASS_GREEN.value
        else:
            verdict = ArmVerdict.PASS_YELLOW.value
        unknown = any(w.code == "COMPARABILITY_UNKNOWN_LEGACY" for w in warnings)
        winner_eligible = verdict in (ArmVerdict.PASS_GREEN.value, ArmVerdict.PASS_YELLOW.value) and not winner_ineligible
        row = {
            "arm_id": arm.arm_id, "label": arm.label, "role": arm.role.value, "verdict": verdict,
            "metrics": metrics_agg, "p0_violations": p0_violations, "replicas": len(projected_summaries),
            "required_replicates": study.suite_spec.replicates, "concurrency": int(metrics_agg.get("concurrency") or 1),
            "winner_eligible": winner_eligible,
            "auto_promotable": verdict == ArmVerdict.PASS_GREEN.value and not unknown and not blocking and not winner_ineligible,
            "scoring_metric_basis": scoring_basis,
            "ci_status": "available" if len(projected_summaries) >= MIN_REPLICATE_BOOTSTRAP else INSUFFICIENT,
            "stat_status": "NOT_COMPUTED", "warnings": [w.to_dict() for w in warnings],
            "replicate_metrics": replicate_metrics,
            "comparability": "UNKNOWN_LEGACY" if unknown else ("MISMATCH" if blocking else "MATCH"),
        }
        if guardrail_checks_last is not None:
            row["_policy_guardrail_checks"] = guardrail_checks_last
            row["_soft_penalties"] = soft_penalties_last
        return row, warnings

    @staticmethod
    def _mismatch_waived(res: Any) -> bool:
        return not any(
            w.code in ("COMPARABILITY_SUITE_MISMATCH", "COMPARABILITY_ENV_MISMATCH", "GENERIC_SCOPE_OVERRIDE") and not w.waived
            for w in res.warnings
        )

    @staticmethod
    def _aggregate_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
        keys: set[str] = set().union(*rows) if rows else set()
        out: dict[str, Any] = {}
        for k in sorted(keys):
            if k == "_p1_level":
                continue
            vals = [float(r[k]) for r in rows if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
            if vals:
                out[k] = round(float(statistics.median(vals)), 6)
                if k in ("goodput_tok_s_per_gpu", "tpot_p95_ms", "s2b_tpot_p95_ms", "ttft_p95_ms"):
                    out[k + "_iqr"] = _iqr(vals)
            elif non_none := [r.get(k) for r in rows if r.get(k) is not None]:
                out[k] = non_none[0]
        return out

    def _attach_ci(
        self,
        rows: list[dict[str, Any]],
        bundle: StudyBundle,
        base: Any,
        traces: Mapping[str, Any],
        *,
        excluded_stages_by_arm: Mapping[str, set[str]] | None = None,
        scoring_policy: ScoringPolicy | None = None,
    ) -> None:
        if base is None or (base_row := next((r for r in rows if r["arm_id"] == base.arm_id), None)) is None:
            return
        excl_map = excluded_stages_by_arm or {}
        base_traces = self._arm_traces(bundle, base, traces, excluded_stages=excl_map.get(base.arm_id))
        noise = scoring_policy.noise_floor_pct if scoring_policy is not None else bundle.study.guardrail_policy.noise_floor_pct
        ttft_primary = bool(scoring_policy is not None and any(d.metric == "ttft_p95_ms" and d.weight > 0 for d in scoring_policy.dimensions))
        for row in rows:
            if row["arm_id"] == base.arm_id:
                row["comparison"] = {"delta_pct": {}, "stat_status": "BASELINE"}
                continue
            arm = next((a for a in bundle.arms if a.arm_id == row["arm_id"]), None)
            cand_traces = self._arm_traces(bundle, arm, traces, excluded_stages=excl_map.get(arm.arm_id)) if arm is not None else []
            comp: dict[str, Any] = {"delta_pct": {}, "metrics": {}}
            tied = any_ci = any_separated = False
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
                    if (replicate_delta_ci := paired_bootstrap_delta_ci(base_vals, cand_vals)) is not None:
                        overlaps, ci_basis, any_ci = replicate_delta_ci[0] <= 0.0 <= replicate_delta_ci[1], "paired_replicate_bootstrap", True
                if prefer_request and (request_ci := request_block_bootstrap_ci(base_traces, cand_traces, metric="tpot_ms")) is not None:
                    overlaps, ci_basis, any_ci = request_ci[0] <= 0.0 <= request_ci[1], "request_block_bootstrap", True
                is_primary, metric_status = (metric != "ttft_p95_ms" or ttft_primary), "INSUFFICIENT_REPLICATES"
                if overlaps is True or (delta is not None and abs(delta) < noise):
                    metric_status = STAT_TIED
                    tied = tied or is_primary
                elif overlaps is False:
                    metric_status = "SEPARATED"
                    any_separated = any_separated or is_primary
                comp["metrics"][metric] = {"delta_pct": delta, "baseline_ci": ci_b, "candidate_ci": ci_c, "replicate_delta_ci": replicate_delta_ci, "ci_overlap": overlaps, "request_delta_ci": request_ci, "ci_basis": ci_basis, "stat_status": metric_status}
            row["ci_status"] = comp["ci_status"] = "available" if any_ci else INSUFFICIENT
            comp["stat_status"] = row["stat_status"] = "SEPARATED" if any_separated else (STAT_TIED if tied else "NOT_SEPARATED")
            row["comparison"] = comp

    @staticmethod
    def _arm_traces(
        bundle: StudyBundle, arm: Any, traces: Mapping[str, Any] | None, *, excluded_stages: set[str] | None = None
    ) -> list[dict[str, Any]]:
        return resolve_arm_traces(bundle, arm, traces, excluded_stages=excluded_stages)

    def _decide_final(
        self, rows: list[dict[str, Any]], base: Any, axes: list[ParetoAxisSpec]
    ) -> tuple[str, str, RoutingSplitPolicy | None]:
        if not rows:
            return StudyFinalVerdict.PENDING.value, "no arms", None
        passing = [r for r in rows if r.get("verdict") in ("PASS_GREEN", "PASS_YELLOW")]
        intercepted = [r for r in passing if not bool(r.get("winner_eligible", True))]
        eligible = [r for r in passing if bool(r.get("winner_eligible", True))]
        if base is not None and any(r["arm_id"] == base.arm_id for r in intercepted):
            return StudyFinalVerdict.INCONCLUSIVE.value, f"baseline arm {base.label} excluded from verdict due to smoke sample_confidence or client rate_throttled", None
        if not eligible:
            if intercepted:
                labels = ", ".join(str(r.get("label") or r["arm_id"]) for r in intercepted)
                return StudyFinalVerdict.INCONCLUSIVE.value, f"passing arm(s) [{labels}] excluded from verdict due to smoke sample_confidence or client rate_throttled", None
            return StudyFinalVerdict.INCONCLUSIVE.value, "no eligible arms", None
        if len(eligible) == 1:
            if intercepted:
                labels = ", ".join(str(r.get("label") or r["arm_id"]) for r in intercepted)
                return StudyFinalVerdict.INCONCLUSIVE.value, f"challenger/arm [{labels}] excluded from verdict due to smoke sample_confidence or client rate_throttled", None
            return StudyFinalVerdict.SINGLE_WINNER.value, "only eligible arm", None
        any_tied = any(r.get("stat_status") == STAT_TIED for r in eligible if not base or r["arm_id"] != base.arm_id)

        def dom(a: dict[str, Any], b: dict[str, Any]) -> bool:
            strict = False
            for ax in axes:
                av, bv = a["metrics"].get(ax.metric), b["metrics"].get(ax.metric)
                if ax.metric == "s2b_tpot_p95_ms":
                    av = av if av is not None else a["metrics"].get("tpot_p95_ms")
                    bv = bv if bv is not None else b["metrics"].get("tpot_p95_ms")
                if av is None or bv is None:
                    return False
                av_f, bv_f = float(av), float(bv)
                if (av_f < bv_f) if ax.direction == "maximize" else (av_f > bv_f):
                    return False
                strict = strict or (av_f != bv_f)
            return strict

        winners = [a for a in eligible if all(a is b or dom(a, b) for b in eligible)]
        challengers = [r for r in eligible if not base or r["arm_id"] != base.arm_id]
        if len(winners) == 1 and not any_tied and challengers and all(r.get("stat_status") == "SEPARATED" for r in challengers):
            return StudyFinalVerdict.SINGLE_WINNER.value, f"dominant arm {winners[0]['label']}", None
        if len(eligible) >= 2 and not any_tied:
            def val(r: dict[str, Any], key: str) -> float | None:
                v = r["metrics"].get(key)
                return float(v) if (not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) >= 0) else None

            def tpot(r: dict[str, Any]) -> float | None:
                return primary if (primary := val(r, "s2b_tpot_p95_ms")) is not None else val(r, "tpot_p95_ms")

            latency = [(r, v) for r in eligible if (v := tpot(r)) is not None]
            throughput = [(r, v) for r in eligible if (v := val(r, "goodput_tok_s_per_gpu")) is not None]
            if latency and throughput:
                low, low_tpot = min(latency, key=lambda pair: (pair[1], pair[0]["arm_id"]))
                high, high_gp = max(throughput, key=lambda pair: (pair[1], pair[0]["arm_id"]))
                high_tpot, low_gp = tpot(high), val(low, "goodput_tok_s_per_gpu")
                if low["arm_id"] != high["arm_id"] and high_tpot is not None and low_gp is not None and low_tpot < high_tpot and low_gp < high_gp:
                    c_star = max(1, int(high["metrics"].get("concurrency") or 1) - 1)
                    return (
                        StudyFinalVerdict.DUAL_POOL_COMPLEMENTARY.value,
                        "complementary latency/throughput trade-off",
                        RoutingSplitPolicy(c_star, low["arm_id"], high["arm_id"], 2, high["arm_id"]),
                    )
        return StudyFinalVerdict.INCONCLUSIVE.value, "no significant dominant or complementary pair", None
