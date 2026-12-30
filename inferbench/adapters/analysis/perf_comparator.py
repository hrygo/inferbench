"""Cross-node performance comparator, S1 6-gate verdict & prefix-cache ablation checker."""

from __future__ import annotations

from typing import Any

from inferbench.adapters.analysis.cold_ab_guard import (
    collect_excluded_cold_stages,
    filter_eligible_stages_for_summary,
)
from inferbench.domain.calculators import compute_prefix_cache_speedup, percentile
from inferbench.domain.models import LoadGenEngine, LoadMode, NormalizedBenchResult, RequestTraceRecord
from inferbench.domain.policies import evaluate_s1_topology_ab, evaluate_safety_gates


class PerfComparator:
    """Compares normalized benchmark results and evaluates S1/safety gates."""

    def evaluate_run_summary(
        self,
        run_id: str,
        summary: dict[str, Any],
        *,
        criteria: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        excluded_cold = collect_excluded_cold_stages(summary)
        eval_input = summary
        if excluded_cold:
            sanitized, _ = filter_eligible_stages_for_summary(summary)
            if sanitized is None:
                src_raw = summary.get("summary") if isinstance(summary.get("summary"), dict) else summary
                raw_eng = str(src_raw.get("engine") or "httpx").strip().lower()
                return {
                    "run_id": run_id,
                    "verdict": "INCOMPARABLE",
                    "recommendation": "COLD_STATE_UNVERIFIED_EXCLUDED",
                    "semantic_scope": src_raw.get("semantic_scope") or ("full" if raw_eng == "httpx" else "generic"),
                    "telemetry_level": src_raw.get("telemetry_level") or ("per_request" if raw_eng == "httpx" else "aggregate"),
                    "ttft_p95_ms": None,
                    "tpot_p95_ms": None,
                    "agg_output_tps": None,
                    "hbm_peak_pct": None,
                    "retracted_delta": None,
                    "checks": [],
                    "cold_ab_eligible": False,
                    "cold_ab_excluded_stages": excluded_cold,
                }
            eval_input = sanitized
        norm = self._dict_to_normalized(eval_input)
        src = eval_input.get("summary") if isinstance(eval_input.get("summary"), dict) else eval_input
        eff_criteria = criteria if criteria is not None else src.get("acceptance_criteria")
        ev = evaluate_safety_gates(norm, criteria=eff_criteria)
        atomic_insights = src.get("atomic_insights") if isinstance(src.get("atomic_insights"), dict) else {}
        unsupported_metrics = (
            src.get("unsupported_metrics")
            if isinstance(src.get("unsupported_metrics"), dict)
            else (norm.extra.get("unsupported_metrics") if isinstance(norm.extra.get("unsupported_metrics"), dict) else {})
        )
        is_httpx = norm.engine == LoadGenEngine.HTTPX
        default_scope = "full" if is_httpx else "generic"
        default_telemetry = "per_request" if is_httpx else "aggregate"
        res: dict[str, Any] = {
            "run_id": run_id,
            "verdict": ev.verdict.value,
            "recommendation": ev.recommendation,
            "semantic_scope": src.get("semantic_scope") or norm.extra.get("semantic_scope") or default_scope,
            "telemetry_level": src.get("telemetry_level") or norm.extra.get("telemetry_level") or default_telemetry,
            "ttft_p95_ms": norm.ttft_p95_ms,
            "tpot_p95_ms": norm.tpot_p95_ms,
            "agg_output_tps": norm.agg_output_tps,
            "hbm_peak_pct": norm.hbm_peak_pct,
            "retracted_delta": norm.retracted_delta,
            "checks": [c.to_dict() for c in ev.checks],
        }
        if ev.criteria:
            res["acceptance_criteria"] = dict(ev.criteria)
        if atomic_insights:
            res["atomic_insights"] = dict(atomic_insights)
        if unsupported_metrics:
            res["unsupported_metrics"] = dict(unsupported_metrics)
        if excluded_cold:
            res["cold_ab_eligible"] = False
            res["cold_ab_excluded_stages"] = excluded_cold
        return res

    def compare_s1_ab(
        self,
        baseline_summary: dict[str, Any],
        candidate_summary: dict[str, Any],
        *,
        criteria: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base_clean, base_ex = filter_eligible_stages_for_summary(baseline_summary)
        cand_clean, cand_ex = filter_eligible_stages_for_summary(candidate_summary)
        if base_clean is None or cand_clean is None:
            return {
                "verdict": "INCOMPARABLE",
                "recommendation": "COLD_STATE_UNVERIFIED_EXCLUDED",
                "cold_ab_eligible": False,
                "warning_code": "COLD_STATE_UNVERIFIED_EXCLUDED",
                "checks": [],
                "cold_ab_excluded": {
                    "baseline": base_ex,
                    "candidate": cand_ex,
                },
            }
        if criteria is not None:
            base_n = self._dict_to_normalized(base_clean)
            cand_n = self._dict_to_normalized(cand_clean)
            out = evaluate_s1_topology_ab(base_n, cand_n, criteria=criteria).to_dict()
        else:
            from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator

            out = MultiArmComparator().compare_s1_ab(base_clean, cand_clean)
        if base_ex or cand_ex:
            out["cold_ab_excluded"] = {
                "baseline": base_ex,
                "candidate": cand_ex,
            }
        return out

    def check_prefix_cache_ablation(
        self,
        *,
        nocache_ttft_p95_ms: float | None,
        cached_ttft_p95_ms: float | None,
        cold_ab_eligible: bool = True,
        excluded_reason: str = "",
    ) -> dict[str, Any]:
        if not cold_ab_eligible:
            return {
                "nocache_ttft_p95_ms": None,
                "cached_ttft_p95_ms": cached_ttft_p95_ms,
                "cold_vs_warm_speedup": None,
                "speedup_ratio": None,
                "cache_effective": False,
                "cold_ab_eligible": False,
                "excluded_reason": str(excluded_reason or "COLD_STATE_UNVERIFIED"),
            }
        speedup = compute_prefix_cache_speedup(
            nocache_ttft_p95_ms=nocache_ttft_p95_ms,
            cached_ttft_p95_ms=cached_ttft_p95_ms,
        )
        return {
            "nocache_ttft_p95_ms": nocache_ttft_p95_ms,
            "cached_ttft_p95_ms": cached_ttft_p95_ms,
            "cold_vs_warm_speedup": speedup,
            "speedup_ratio": speedup,
            "cache_effective": bool(speedup is not None and speedup >= 1.2),
            "cold_ab_eligible": True,
        }

    def compute_goodput_metrics(
        self,
        traces: list[RequestTraceRecord | dict[str, Any]],
        *,
        wall_sec: float,
        slo_ttft_ms: float = 2000.0,
        slo_tpot_ms: float = 50.0,
        total_allocated_gpus: int | None = None,
    ) -> dict[str, Any]:
        """Compute SLO attainment rate and Goodput RPS over request traces."""

        total = len(traces)
        if total == 0:
            return {
                "total_requests": 0,
                "slo_compliant_count": 0,
                "slo_attainment_rate": 0.0,
                "goodput_rps": 0.0,
                "goodput_tok_s_per_gpu": None,
                "slo_ttft_ms": slo_ttft_ms,
                "slo_tpot_ms": slo_tpot_ms,
            }
        compliant = 0
        compliant_tokens = 0
        for item in traces:
            d = item.to_dict() if hasattr(item, "to_dict") else dict(item)
            if d.get("error_code") or int(d.get("http_status", 200)) >= 400:
                continue
            ttft = d.get("ttft_ms")
            tpot = d.get("tpot_ms")
            raw_tokens = d.get("completion_tokens")
            completion_tokens: int | None = None
            if isinstance(raw_tokens, bool):
                completion_tokens = None
            elif isinstance(raw_tokens, int) and raw_tokens > 0:
                completion_tokens = raw_tokens
            elif isinstance(raw_tokens, float) and raw_tokens.is_integer() and raw_tokens > 0:
                completion_tokens = int(raw_tokens)
            ttft_ok = ttft is not None and float(ttft) <= slo_ttft_ms
            tpot_ok = completion_tokens is not None and (
                completion_tokens == 1 or (tpot is not None and float(tpot) <= slo_tpot_ms)
            )
            if ttft_ok and tpot_ok and completion_tokens is not None:
                compliant += 1
                compliant_tokens += completion_tokens
        eff_wall = max(0.001, float(wall_sec))
        gpus = int(total_allocated_gpus) if total_allocated_gpus and int(total_allocated_gpus) > 0 else None
        return {
            "total_requests": total,
            "slo_compliant_count": compliant,
            "slo_attainment_rate": round(compliant / total, 4),
            "goodput_rps": round(compliant / eff_wall, 3),
            "slo_compliant_tokens": compliant_tokens,
            "goodput_tok_s_per_gpu": round(compliant_tokens / (eff_wall * gpus), 3) if gpus else None,
            "slo_ttft_ms": slo_ttft_ms,
            "slo_tpot_ms": slo_tpot_ms,
        }

    def aggregate_traces_by_template(
        self,
        traces: list[RequestTraceRecord | dict[str, Any]],
        *,
        cold_ab_eligible: bool = True,
        excluded_reason: str = "",
    ) -> dict[str, dict[str, Any]]:
        """Group request traces by template_id (e.g. bg_decode vs burst_prefill, prefix_cold vs prefix_warm)."""

        buckets: dict[str, list[dict[str, Any]]] = {}
        for item in traces:
            d = item.to_dict() if hasattr(item, "to_dict") else dict(item)
            tid = str(d.get("template_id") or "default")
            buckets.setdefault(tid, []).append(d)

        result: dict[str, dict[str, Any]] = {}
        cache_evidence: dict[str, dict[str, list[float]]] = {}
        cold_trace_ineligible = not cold_ab_eligible
        cold_trace_reason = str(excluded_reason or "")
        for tid, rows in sorted(buckets.items()):
            if tid == "prefix_cold":
                for row in rows:
                    if row.get("cold_ab_eligible") is False:
                        cold_trace_ineligible = True
                        cold_trace_reason = cold_trace_reason or str(
                            row.get("cold_excluded_reason") or "COLD_STATE_UNVERIFIED"
                        )
            ok_rows = [r for r in rows if not r.get("error_code") and 200 <= int(r.get("http_status", 200)) < 300]
            ttfts = [float(r["ttft_ms"]) for r in ok_rows if r.get("ttft_ms") is not None]
            tpots = [float(r["tpot_ms"]) for r in ok_rows if r.get("tpot_ms") is not None]
            itls = [float(r["itl_ms"]) for r in ok_rows if r.get("itl_ms") is not None]
            cold_ttfts: list[float] = []
            warm_ttfts: list[float] = []
            for row in ok_rows:
                cached = row.get("cache_hit_tokens")
                if isinstance(cached, bool) or not isinstance(cached, (int, float)) or cached < 0:
                    continue
                if row.get("ttft_ms") is None:
                    continue
                (cold_ttfts if cached == 0 else warm_ttfts).append(float(row["ttft_ms"]))
            cache_evidence[tid] = {"cold": cold_ttfts, "warm": warm_ttfts}
            result[tid] = {
                "count": len(rows),
                "ok_count": len(ok_rows),
                "ttft_p50_ms": round(percentile(ttfts, 50.0), 2) if ttfts else None,
                "ttft_p95_ms": round(percentile(ttfts, 95.0), 2) if ttfts else None,
                "tpot_p95_ms": round(percentile(tpots, 95.0), 2) if tpots else None,
                "itl_p95_ms": round(percentile(itls, 95.0), 2) if itls else None,
            }
        if "prefix_cold" in result and cold_trace_ineligible:
            result["prefix_cold"]["cold_ab_eligible"] = False
            result["prefix_cold"]["excluded_reason"] = cold_trace_reason or "COLD_STATE_UNVERIFIED"
            if "prefix_warm" in result:
                result["prefix_warm"]["cold_vs_warm_excluded_reason"] = (
                    cold_trace_reason or "COLD_STATE_UNVERIFIED"
                )
        elif "prefix_cold" in result and "prefix_warm" in result:
            cold_ttfts = cache_evidence["prefix_cold"]["cold"]
            warm_ttfts = cache_evidence["prefix_warm"]["warm"]
            if cold_ttfts and warm_ttfts:
                speedup = compute_prefix_cache_speedup(
                    nocache_ttft_p95_ms=round(percentile(cold_ttfts, 95.0), 2),
                    cached_ttft_p95_ms=round(percentile(warm_ttfts, 95.0), 2),
                )
                if speedup is not None:
                    result["prefix_warm"]["cold_vs_warm_speedup"] = speedup
        return result

    @staticmethod
    def _dict_to_normalized(d: dict[str, Any]) -> NormalizedBenchResult:
        src = d.get("summary") if isinstance(d.get("summary"), dict) else d
        if (
            src.get("ok_count") is None
            and src.get("ttft_p95_ms") is None
            and isinstance(src.get("stages"), list)
            and src["stages"]
        ):
            stage_metrics = [
                s.get("metrics")
                for s in src["stages"]
                if isinstance(s, dict) and isinstance(s.get("metrics"), dict) and s.get("metrics")
            ]
            if stage_metrics:
                first = stage_metrics[0]
                ttft_p50s = [float(m["ttft_p50_ms"]) for m in stage_metrics if m.get("ttft_p50_ms") is not None]
                ttft_p95s = [float(m["ttft_p95_ms"]) for m in stage_metrics if m.get("ttft_p95_ms") is not None]
                tpot_p95s = [float(m["tpot_p95_ms"]) for m in stage_metrics if m.get("tpot_p95_ms") is not None]
                tps_vals = [
                    float(m.get("agg_output_tps", m.get("output_tps")))
                    for m in stage_metrics
                    if m.get("agg_output_tps", m.get("output_tps")) is not None
                ]
                hbm_vals = [float(m["hbm_peak_pct"]) for m in stage_metrics if m.get("hbm_peak_pct") is not None]
                ram_vals = [float(m["ram_peak_pct"]) for m in stage_metrics if m.get("ram_peak_pct") is not None]
                hbm_stage = max(
                    (m for m in stage_metrics if m.get("hbm_peak_pct") is not None),
                    key=lambda m: float(m["hbm_peak_pct"]),
                    default={},
                )
                ram_stage = max(
                    (m for m in stage_metrics if m.get("ram_peak_pct") is not None),
                    key=lambda m: float(m["ram_peak_pct"]),
                    default={},
                )
                stage_levels: set[str] = set()
                stage_scopes: set[str] = set()
                merged_unsup: dict[str, dict[str, str]] = {}
                for m in stage_metrics:
                    ex = m.get("extra") if isinstance(m.get("extra"), dict) else {}
                    lvl = str(ex.get("telemetry_level") or "").strip().lower()
                    if not lvl:
                        eng = str(m.get("engine") or first.get("engine", "httpx")).strip().lower()
                        lvl = "per_request" if eng == "httpx" else "aggregate"
                    stage_levels.add(lvl)
                    sc = str(ex.get("semantic_scope") or "").strip().lower()
                    if sc:
                        stage_scopes.add(sc)
                    unsup = ex.get("unsupported_metrics")
                    if isinstance(unsup, dict):
                        for k, v in unsup.items():
                            if isinstance(v, dict):
                                merged_unsup.setdefault(str(k), {str(ik): str(iv) for ik, iv in v.items()})
                derived_level = (
                    next(iter(stage_levels)) if len(stage_levels) == 1 else ("mixed" if stage_levels else None)
                )
                derived_scope = "generic" if "generic" in stage_scopes else (next(iter(stage_scopes)) if stage_scopes else None)
                all_retracted = all(m.get("retracted_delta") is not None for m in stage_metrics)
                all_ttft120 = all(m.get("ttft_gt_120s_count") is not None for m in stage_metrics)
                all_empty = all(m.get("empty_content_count") is not None for m in stage_metrics)
                all_tag = all(m.get("tag_leak_count") is not None for m in stage_metrics)
                all_ufffd = all(m.get("ufffd_count", (m.get("extra") or {}).get("ufffd_count") if isinstance(m.get("extra"), dict) else None) is not None for m in stage_metrics)
                extra_agg: dict[str, Any] = {}
                if all_ufffd:
                    extra_agg["ufffd_count"] = sum(int(m.get("ufffd_count", (m.get("extra") or {}).get("ufffd_count", 0))) for m in stage_metrics)
                for extra_key in ("s2b_tpot_p95_ms", "s2b_hot_cache_hit_rate", "s3_short_ttft_p95_regression_pct", "tc_retry_count"):
                    vals = [((m.get("extra") or {}).get(extra_key) if isinstance(m.get("extra"), dict) else None) for m in stage_metrics]
                    vals = [v for v in vals if v is not None]
                    if vals and len(vals) == len(stage_metrics):
                        extra_agg[extra_key] = max(float(v) for v in vals) if "hit_rate" not in extra_key else min(float(v) for v in vals)
                src = {
                    "engine": first.get("engine", "httpx"),
                    "profile": first.get("profile", "ab"),
                    "load_mode": first.get("load_mode", "remote"),
                    "model": first.get("model", "DeepSeek-V4-Flash"),
                    "concurrency": max(int(m.get("concurrency", 1)) for m in stage_metrics),
                    "total_requests": sum(int(m.get("total_requests", m.get("ok_count", 0))) for m in stage_metrics),
                    "ok_count": sum(int(m.get("ok_count", 0)) for m in stage_metrics),
                    "error_count": sum(int(m.get("error_count", 0)) for m in stage_metrics),
                    "wall_sec": sum(float(m.get("wall_sec", 0.0)) for m in stage_metrics),
                    "ttft_p50_ms": max(ttft_p50s) if ttft_p50s else None,
                    "ttft_p95_ms": max(ttft_p95s) if ttft_p95s else None,
                    "tpot_p95_ms": max(tpot_p95s) if tpot_p95s else None,
                    "agg_output_tps": round(sum(tps_vals) / len(tps_vals), 3) if tps_vals else None,
                    "hbm_peak_pct": max(hbm_vals) if hbm_vals else None,
                    "hbm_baseline_pct": hbm_stage.get("hbm_baseline_pct"),
                    "hbm_static_reserved_pct": hbm_stage.get("hbm_static_reserved_pct"),
                    "hbm_live_pct": hbm_stage.get("hbm_live_pct"),
                    "ram_peak_pct": max(ram_vals) if ram_vals else None,
                    "ram_baseline_pct": ram_stage.get("ram_baseline_pct"),
                    "ram_static_reserved_pct": ram_stage.get("ram_static_reserved_pct"),
                    "ram_live_pct": ram_stage.get("ram_live_pct"),
                    "retracted_delta": sum(int(m["retracted_delta"]) for m in stage_metrics) if all_retracted else None,
                    "ttft_gt_120s_count": sum(int(m["ttft_gt_120s_count"]) for m in stage_metrics) if all_ttft120 else None,
                    "empty_content_count": sum(int(m["empty_content_count"]) for m in stage_metrics) if all_empty else None,
                    "tag_leak_count": sum(int(m["tag_leak_count"]) for m in stage_metrics) if all_tag else None,
                    "semantic_scope": src.get("semantic_scope") or derived_scope,
                    "telemetry_level": src.get("telemetry_level") or derived_level,
                    "extra": {**({"unsupported_metrics": merged_unsup} if merged_unsup else {}), **extra_agg},
                }
        extra_meta = dict(src.get("extra") or {}) if isinstance(src.get("extra"), dict) else {}
        if src.get("semantic_scope") and "semantic_scope" not in extra_meta:
            extra_meta["semantic_scope"] = src["semantic_scope"]
        if src.get("telemetry_level") and "telemetry_level" not in extra_meta:
            extra_meta["telemetry_level"] = src["telemetry_level"]
        if isinstance(src.get("unsupported_metrics"), dict) and "unsupported_metrics" not in extra_meta:
            extra_meta["unsupported_metrics"] = dict(src["unsupported_metrics"])
        tlevel = str(extra_meta.get("telemetry_level") or "").strip().lower()
        is_non_per_request = tlevel in ("aggregate", "mixed")
        raw_retracted = src["retracted_delta"] if "retracted_delta" in src else (None if is_non_per_request else 0)
        raw_ttft120 = src["ttft_gt_120s_count"] if "ttft_gt_120s_count" in src else (None if is_non_per_request else 0)
        raw_empty = src["empty_content_count"] if "empty_content_count" in src else None
        raw_tag = src["tag_leak_count"] if "tag_leak_count" in src else None
        for extra_key in ("ufffd_count", "dp_accept_spread", "lcb45_delta_vs_quality_anchor", "s2b_tpot_p95_ms", "s2b_hot_cache_hit_rate", "s3_short_ttft_p95_regression_pct"):
            if src.get(extra_key) is not None and extra_key not in extra_meta:
                extra_meta[extra_key] = src[extra_key]
        return NormalizedBenchResult(
            engine=LoadGenEngine(str(src.get("engine", "httpx"))),
            profile=str(src.get("profile", "ab")),
            load_mode=LoadMode(str(src.get("load_mode", "remote"))),
            model=str(src.get("model", "DeepSeek-V4-Flash")),
            concurrency=int(src.get("concurrency", 1)),
            total_requests=int(src.get("total_requests", src.get("ok_count", 0))),
            ok_count=int(src.get("ok_count", 0)),
            error_count=int(src.get("error_count", 0)),
            wall_sec=float(src.get("wall_sec", 0.0)),
            ttft_p50_ms=src.get("ttft_p50_ms"),
            ttft_p95_ms=src.get("ttft_p95_ms"),
            tpot_p95_ms=src.get("tpot_p95_ms"),
            agg_output_tps=src.get("agg_output_tps", src.get("output_tps")),
            hbm_peak_pct=src.get("hbm_peak_pct"),
            hbm_baseline_pct=src.get("hbm_baseline_pct"),
            hbm_static_reserved_pct=src.get("hbm_static_reserved_pct"),
            hbm_live_pct=src.get("hbm_live_pct"),
            ram_peak_pct=src.get("ram_peak_pct"),
            ram_baseline_pct=src.get("ram_baseline_pct"),
            ram_static_reserved_pct=ram_stage.get("ram_static_reserved_pct") if "ram_stage" in locals() and "ram_static_reserved_pct" not in src else src.get("ram_static_reserved_pct"),
            ram_live_pct=src.get("ram_live_pct"),
            retracted_delta=int(raw_retracted) if raw_retracted is not None else None,
            ttft_gt_120s_count=int(raw_ttft120) if raw_ttft120 is not None else None,
            empty_content_count=int(raw_empty) if raw_empty is not None else None,
            tag_leak_count=int(raw_tag) if raw_tag is not None else None,
            extra=extra_meta,
        )
