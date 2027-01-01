"""Pluggable atomic insight extractors for AutonomousRunUseCase run summaries (OCP)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from inferbench.domain.cache_cleanup import is_stage_cold_ab_ineligible

InsightExtractorFn = Callable[[Sequence[Mapping[str, Any]]], dict[str, Any]]


def _iter_stage_metrics(
    stage_summaries: Sequence[Mapping[str, Any]],
) -> list[tuple[str, Mapping[str, Any], Mapping[str, Any]]]:
    rows: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]] = []
    for stage in stage_summaries:
        if not isinstance(stage, Mapping):
            continue
        sname = str(stage.get("stage_name") or "")
        metrics = stage.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        extra = metrics.get("extra")
        extra_map = extra if isinstance(extra, Mapping) else {}
        rows.append((sname, metrics, extra_map))
    return rows


_PROBE_PROFILES = frozenset({"env_probe", "cache_cleanup"})


def extract_single_stream_tps(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = _iter_stage_metrics(stage_summaries)
    non_probe_rows = [
        (sname, m, ex)
        for sname, m, ex in rows
        if str(m.get("profile") or "") not in _PROBE_PROFILES
        and str(ex.get("probe_type") or "") not in _PROBE_PROFILES
    ]
    c1_rows = [
        (sname, m, ex)
        for sname, m, ex in non_probe_rows
        if int(m.get("concurrency") or 0) == 1
    ]
    c1_with_tps = [row for row in c1_rows if row[1].get("single_stream_tps") is not None]
    target_rows = c1_with_tps if c1_with_tps else non_probe_rows
    vals = [
        float(m["single_stream_tps"])
        for _sname, m, _ex in target_rows
        if m.get("single_stream_tps") is not None
    ]
    out: dict[str, Any] = {}
    if vals:
        out["single_stream_tps_max"] = round(max(vals), 2)
    prefill_vals = []
    for _sname, _m, ex in c1_rows:
        ss = ex.get("single_stream_summary")
        if isinstance(ss, Mapping) and ss.get("prefill_tps_p50") is not None:
            pv = float(ss["prefill_tps_p50"])
            if pv > 0:
                prefill_vals.append(pv)
    if prefill_vals:
        out["single_stream_prefill_tps_max"] = round(max(prefill_vals), 2)
    return out


def extract_cold_warm_speedup(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    cold_by_pair: dict[str, float] = {}
    warm_by_pair: dict[str, float] = {}
    direct_speedups: list[float] = []
    excluded_stages: list[str] = []
    excluded_reasons: list[str] = []
    excluded_details: list[str] = []

    for stage in stage_summaries:
        if not isinstance(stage, Mapping):
            continue
        sname = str(stage.get("stage_name") or "")
        m = stage.get("metrics")
        if not isinstance(m, Mapping):
            continue
        ex = m.get("extra") if isinstance(m.get("extra"), Mapping) else {}
        ineligible, cv = is_stage_cold_ab_ineligible(stage)
        if ineligible:
            excluded_stages.append(sname or "cold_stage")
            excluded_reasons.append(str(cv.get("reason") or cv.get("status") or "COLD_STATE_UNVERIFIED"))
            if cv.get("detail"):
                excluded_details.append(str(cv["detail"]))
            continue

        evidence = ex.get("cold_warm_evidence") if isinstance(ex.get("cold_warm_evidence"), Mapping) else {}
        parts = sname.split("_", 1)
        norm_name = parts[1] if len(parts) == 2 and parts[0].isdigit() else sname
        if "prefix_cold" in sname:
            pair_key = norm_name.replace("prefix_cold", "prefix_pair", 1)
            if int(evidence.get("cold_count") or 0) > 0 and m.get("ttft_cold_p95_ms") is not None:
                cold_by_pair[pair_key] = float(m["ttft_cold_p95_ms"])
        elif "prefix_warm" in sname:
            pair_key = norm_name.replace("prefix_warm", "prefix_pair", 1)
            if int(evidence.get("warm_count") or 0) > 0 and m.get("ttft_warm_p95_ms") is not None:
                warm_by_pair[pair_key] = float(m["ttft_warm_p95_ms"])
        if ex.get("cold_vs_warm_speedup") is not None:
            direct_speedups.append(float(ex["cold_vs_warm_speedup"]))

    pair_speedups = [
        round(cold_by_pair[k] / warm_by_pair[k], 3)
        for k in cold_by_pair
        if k in warm_by_pair and warm_by_pair[k] > 0
    ]
    if pair_speedups:
        out["cold_vs_warm_speedup"] = max(pair_speedups)
    elif direct_speedups:
        out["cold_vs_warm_speedup"] = round(max(direct_speedups), 3)

    if excluded_stages:
        out["cold_vs_warm_excluded_stages"] = excluded_stages
        if "cold_vs_warm_speedup" not in out and excluded_reasons:
            out["cold_vs_warm_excluded_reason"] = excluded_reasons[0]
            if excluded_details:
                out["cold_vs_warm_excluded_detail"] = excluded_details[0]
    return out


def extract_goodput_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    goodput_stages: list[dict[str, Any]] = []
    for sname, _m, ex in _iter_stage_metrics(stage_summaries):
        gp = ex.get("goodput")
        if isinstance(gp, Mapping):
            goodput_stages.append({"stage_name": sname, **dict(gp)})
    if not goodput_stages:
        return {}
    return {
        "goodput_stages": goodput_stages,
        "best_goodput_rps": max(float(g.get("goodput_rps", 0.0)) for g in goodput_stages),
    }


def extract_pd_interference_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        tb = ex.get("template_breakdown")
        if isinstance(tb, Mapping):
            bg = tb.get("bg_decode")
            if isinstance(bg, Mapping):
                if bg.get("itl_p95_ms") is not None:
                    out["bg_decode_itl_p95_ms"] = bg["itl_p95_ms"]
                if bg.get("itl_p99_ms") is not None:
                    out["bg_decode_itl_p99_ms"] = bg["itl_p99_ms"]
            burst = tb.get("burst_prefill")
            if isinstance(burst, Mapping) and burst.get("ttft_p95_ms") is not None:
                out["burst_prefill_ttft_p95_ms"] = burst["ttft_p95_ms"]
        if ex.get("interference_overlap_ratio") is not None:
            out["interference_overlap_ratio"] = float(ex["interference_overlap_ratio"])
    return out


def extract_validation_and_reasoning_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        tc = ex.get("tool_call_validation")
        if isinstance(tc, Mapping):
            out["tool_call_valid_rate"] = tc.get("tool_call_valid_rate")
            if tc.get("native_tool_call_valid_rate") is not None:
                out["native_tool_call_valid_rate"] = tc.get("native_tool_call_valid_rate")
        sc = ex.get("schema_validation")
        if isinstance(sc, Mapping):
            out["schema_valid_rate"] = sc.get("schema_valid_rate")
        if ex.get("reasoning_tokens_ratio") is not None:
            out["reasoning_tokens_ratio"] = float(ex["reasoning_tokens_ratio"])
        if ex.get("reasoning_tokens_source") is not None:
            out["reasoning_tokens_source"] = str(ex["reasoning_tokens_source"])
        if ex.get("truncation_rate") is not None:
            out["truncation_rate"] = float(ex["truncation_rate"])
        if ex.get("spec_accept_length") is not None:
            out["spec_accept_length"] = float(ex["spec_accept_length"])
        if ex.get("spec_accept_rate") is not None:
            out["spec_accept_rate"] = float(ex["spec_accept_rate"])
    return out


def extract_soak_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        if isinstance(ex.get("soak_drift"), Mapping):
            out["soak_drift"] = dict(ex["soak_drift"])
        if isinstance(ex.get("soak_windows"), list) and ex["soak_windows"]:
            out["soak_windows"] = list(ex["soak_windows"])
    return out


def extract_parity_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        pm = ex.get("parity_metrics")
        if isinstance(pm, Mapping):
            for key in ("deterministic_match_rate", "top5_logprob_kl_p95", "burst_hang_count"):
                if pm.get(key) is not None:
                    out[key] = pm[key]
    return out


def extract_embedding_rerank_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        er = ex.get("embedding_rerank_summary")
        if isinstance(er, Mapping) and er:
            out["embedding_rerank_summary"] = dict(er)
    return out


def extract_pd_disaggregation_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sname, m, ex in _iter_stage_metrics(stage_summaries):
        if "pd_kv_transfer" in sname and m.get("ttft_p95_ms") is not None:
            out["pd_kv_transfer_ttft_p95_ms"] = float(m["ttft_p95_ms"])
        elif "pd_decode_pool" in sname and m.get("tpot_p95_ms") is not None:
            out["pd_decode_pool_tpot_p95_ms"] = float(m["tpot_p95_ms"])
        if ex.get("engine_kv_transfer_time_avg_ms") is not None:
            out["engine_kv_transfer_time_avg_ms"] = float(ex["engine_kv_transfer_time_avg_ms"])
    return out


def extract_slo_knee_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        sk = ex.get("slo_knee_search")
        if isinstance(sk, Mapping):
            if sk.get("max_goodput_rps") is not None:
                out["slo_knee_max_goodput_rps"] = float(sk["max_goodput_rps"])
            if sk.get("knee_request_rate_rps") is not None:
                out["slo_knee_request_rate_rps"] = float(sk["knee_request_rate_rps"])
            if sk.get("iterations") is not None:
                out["slo_knee_iterations"] = int(sk["iterations"])
    return out


def extract_multi_lora_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for _sname, _m, ex in _iter_stage_metrics(stage_summaries):
        if ex.get("lora_switch_jitter_ms") is not None:
            out["lora_switch_jitter_ms"] = float(ex["lora_switch_jitter_ms"])
        lb = ex.get("lora_adapter_breakdown")
        if isinstance(lb, Mapping) and lb:
            out["lora_adapter_count"] = len(lb)
    return out


def _router_session_pair_tag(stage_name: str, marker: str) -> str:
    parts = stage_name.split("_", 1)
    norm = parts[1] if len(parts) == 2 and parts[0].isdigit() else stage_name
    idx = norm.find(marker)
    if idx < 0:
        return ""
    return norm[idx + len(marker) :]


def extract_router_session_affinity_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    sticky_rows: list[tuple[str, str, float | None, float | None, float | None]] = []
    unpinned_rows: list[tuple[str, str, float | None, float | None]] = []

    for sname, m, ex in _iter_stage_metrics(stage_summaries):
        if "router_session_sticky" in sname:
            # Prefer turn>=1 TTFT across all warm turns (avoid survivorship bias from hit-only ttft_warm_p95_ms)
            raw_ttft = ex.get("warm_turn_ttft_p95_ms") if ex.get("warm_turn_ttft_p95_ms") is not None else m.get("ttft_p95_ms")
            val_ttft = float(raw_ttft) if raw_ttft is not None else None
            raw_hit = ex.get("warm_cache_hit_rate") if ex.get("warm_cache_hit_rate") is not None else m.get("cache_hit_rate")
            val_hit = float(raw_hit) if raw_hit is not None else None
            raw_cons = ex.get("warm_hit_consistency")
            val_cons = float(raw_cons) if raw_cons is not None else None
            sticky_rows.append(
                (sname, _router_session_pair_tag(sname, "router_session_sticky"), val_ttft, val_hit, val_cons)
            )
        elif "router_session_unpinned" in sname:
            raw_ttft = ex.get("warm_turn_ttft_p95_ms") if ex.get("warm_turn_ttft_p95_ms") is not None else m.get("ttft_p95_ms")
            val_ttft = float(raw_ttft) if raw_ttft is not None else None
            raw_hit = ex.get("warm_cache_hit_rate") if ex.get("warm_cache_hit_rate") is not None else m.get("cache_hit_rate")
            val_hit = float(raw_hit) if raw_hit is not None else None
            unpinned_rows.append(
                (sname, _router_session_pair_tag(sname, "router_session_unpinned"), val_ttft, val_hit)
            )

    if len(sticky_rows) > 1 or len(unpinned_rows) > 1:
        out["router_session_duplicate_stages_warning"] = (
            f"Multiple router_session_affinity stages detected "
            f"(sticky={len(sticky_rows)}, unpinned={len(unpinned_rows)}); "
            "paired deterministically by suffix and stage order."
        )

    for _sname, _tag, _ttft, s_hit, s_cons in sticky_rows:
        if s_hit is not None and "router_session_warm_cache_hit_rate" not in out:
            out["router_session_warm_cache_hit_rate"] = round(s_hit, 4)
        if s_cons is not None and "router_session_warm_hit_consistency" not in out:
            out["router_session_warm_hit_consistency"] = round(s_cons, 4)

    used_unpinned: set[int] = set()
    used_sticky: set[int] = set()
    paired: list[tuple[tuple[str, str, float | None, float | None, float | None], tuple[str, str, float | None, float | None]]] = []

    for s_idx, s_row in enumerate(sticky_rows):
        for u_idx, u_row in enumerate(unpinned_rows):
            if u_idx not in used_unpinned and s_row[1] == u_row[1]:
                paired.append((s_row, u_row))
                used_sticky.add(s_idx)
                used_unpinned.add(u_idx)
                break

    rem_sticky = [row for idx, row in enumerate(sticky_rows) if idx not in used_sticky]
    rem_unpinned = [row for idx, row in enumerate(unpinned_rows) if idx not in used_unpinned]
    for s_row, u_row in zip(rem_sticky, rem_unpinned, strict=False):
        paired.append((s_row, u_row))

    stage_pairs_summary: list[dict[str, Any]] = []
    for s_row, u_row in paired:
        s_name, _s_tag, s_ttft, s_hit, s_cons = s_row
        u_name, _u_tag, u_ttft, u_hit = u_row
        speedup = round(u_ttft / s_ttft, 3) if (s_ttft is not None and u_ttft is not None and s_ttft > 0) else None
        hit_gain = round(s_hit - u_hit, 4) if (s_hit is not None and u_hit is not None) else None
        if speedup is not None and "router_affinity_ttft_speedup" not in out:
            out["router_affinity_ttft_speedup"] = speedup
            if s_hit is not None:
                out["router_session_warm_cache_hit_rate"] = round(s_hit, 4)
            if s_cons is not None:
                out["router_session_warm_hit_consistency"] = round(s_cons, 4)
        if hit_gain is not None and "router_affinity_cache_hit_gain" not in out:
            out["router_affinity_cache_hit_gain"] = hit_gain
        stage_pairs_summary.append(
            {
                "sticky_stage": s_name,
                "unpinned_stage": u_name,
                "ttft_speedup": speedup,
                "cache_hit_gain": hit_gain,
            }
        )
    if len(stage_pairs_summary) > 1:
        out["router_session_stage_pairs"] = stage_pairs_summary
    return out


INSIGHT_EXTRACTOR_REGISTRY: dict[str, InsightExtractorFn] = {
    "single_stream_tps": extract_single_stream_tps,
    "cold_warm_speedup": extract_cold_warm_speedup,
    "goodput": extract_goodput_insights,
    "pd_interference": extract_pd_interference_insights,
    "validation_and_reasoning": extract_validation_and_reasoning_insights,
    "soak": extract_soak_insights,
    "parity": extract_parity_insights,
    "embedding_rerank": extract_embedding_rerank_insights,
    "pd_disaggregation": extract_pd_disaggregation_insights,
    "slo_knee": extract_slo_knee_insights,
    "multi_lora": extract_multi_lora_insights,
    "router_session_affinity": extract_router_session_affinity_insights,
}


def register_insight_extractor(name: str, extractor: InsightExtractorFn) -> None:
    """Register a custom atomic insight extractor without modifying orchestrator.py."""
    INSIGHT_EXTRACTOR_REGISTRY[str(name).strip()] = extractor


def extract_atomic_insights(stage_summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Run all registered insight extractors and merge their outputs."""
    merged: dict[str, Any] = {}
    for extractor in INSIGHT_EXTRACTOR_REGISTRY.values():
        chunk = extractor(stage_summaries)
        if chunk:
            merged.update(chunk)
    return merged
