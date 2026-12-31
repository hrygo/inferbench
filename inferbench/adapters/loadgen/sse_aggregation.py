"""Trace aggregation and multi-template breakdown extracted from ``sse_metrics``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from inferbench.adapters.loadgen.parity_metrics import (
    compute_embedding_rerank_summary,
    compute_lora_adapter_metrics,
    compute_parity_metrics,
)
from inferbench.adapters.loadgen.token_audit import build_token_length_audit
from inferbench.adapters.loadgen.transport_common import PlannedRequest
from inferbench.adapters.loadgen.validators import run_registered_validator
from inferbench.domain.calculators import percentile
from inferbench.domain.models import (
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)
from inferbench.domain.policies import TTFT_HARD_TIMEOUT_MS
from inferbench.domain.steady_state import (
    build_skipped_steady_state_summary,
    classify_sample_confidence,
    compute_steady_state_summary,
)

if TYPE_CHECKING:
    from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator


def compute_template_breakdown(traces: Sequence[RequestTraceRecord]) -> dict[str, Any]:
    """Compute per-template latency breakdown and dual-stream prefill/decode overlap ratio."""
    tmpl_buckets: dict[str, list[RequestTraceRecord]] = {}
    for t in traces:
        tmpl_buckets.setdefault(t.template_id or "default", []).append(t)
    if len(tmpl_buckets) < 2:
        return {}
    breakdown: dict[str, dict[str, Any]] = {}
    for tid, rows in sorted(tmpl_buckets.items()):
        ok_r = [r for r in rows if not r.error_code and 200 <= r.http_status < 300]
        r_ttft = [r.ttft_ms for r in ok_r if r.ttft_ms is not None]
        r_tpot = [r.tpot_ms for r in ok_r if r.tpot_ms is not None]
        r_itl = [r.itl_ms for r in ok_r if r.itl_ms is not None]
        breakdown[tid] = {
            "count": len(rows),
            "ok_count": len(ok_r),
            "ttft_p50_ms": round(percentile(r_ttft, 50.0), 2) if r_ttft else None,
            "ttft_p95_ms": round(percentile(r_ttft, 95.0), 2) if r_ttft else None,
            "tpot_p95_ms": round(percentile(r_tpot, 95.0), 2) if r_tpot else None,
            "itl_p95_ms": round(percentile(r_itl, 95.0), 2) if r_itl else None,
            "itl_p99_ms": round(percentile(r_itl, 99.0), 2) if r_itl else None,
        }
    out: dict[str, Any] = {"template_breakdown": breakdown}
    if "bg_decode" in tmpl_buckets and "burst_prefill" in tmpl_buckets:
        burst_intervals = [
            (int(r.ts_start_ns), int(r.ts_end_ns))
            for r in tmpl_buckets["burst_prefill"]
            if not r.error_code and 200 <= r.http_status < 300
        ]
        bg_ok = [r for r in tmpl_buckets["bg_decode"] if not r.error_code and 200 <= r.http_status < 300]
        if bg_ok and burst_intervals:
            overlapped = sum(
                1
                for r in bg_ok
                if any(
                    int(r.ts_start_ns) <= b_end and int(r.ts_end_ns) >= b_start
                    for b_start, b_end in burst_intervals
                )
            )
            out["interference_overlap_ratio"] = round(overlapped / len(bg_ok), 4)
        else:
            out["interference_overlap_ratio"] = 0.0
    return out


def aggregate_bench_result(
    *,
    spec: StageSpec,
    traces: list[RequestTraceRecord],
    wall_sec: float,
    meta: dict[str, Any],
    planned: list[PlannedRequest] | None = None,
    captured_responses: dict[str, str] | None = None,
    stream_stats: LiveAccumulator | None = None,
) -> NormalizedBenchResult:
    """Aggregate per-request traces or streaming ``LiveAccumulator`` stats into a normalized result."""
    from inferbench.adapters.loadgen.sse_metrics import measured_trace_span_sec, trace_cache_is_cold

    extra_out = dict(meta)
    # ``planned`` is retained for call compatibility; cache labels never come from it.
    trace_window_sec = stream_stats.measured_span_sec() if stream_stats is not None else None
    if trace_window_sec is None:
        trace_window_sec = measured_trace_span_sec(traces)
    effective_wall_sec = max(0.001, trace_window_sec if trace_window_sec is not None else float(wall_sec))
    ok_traces: list[RequestTraceRecord] = []
    if stream_stats is not None:
        total_req, ok_cnt, err_cnt = stream_stats.count, stream_stats.ok_count, stream_stats.error_count
        ttfts = stream_stats.ttfts.values
        tpots = stream_stats.tpots.values
        itls = stream_stats.itls.values
        e2es = stream_stats.e2es.values
        total_out_tokens = stream_stats.total_out_tokens
        ttft_cold_p95 = stream_stats.cold_ttfts.pct(95.0)
        ttft_warm_p95 = stream_stats.warm_ttfts.pct(95.0)
        cold_evidence_count = stream_stats.cold_ttfts.count
        warm_evidence_count = stream_stats.warm_ttfts.count
        unknown_evidence_count = max(
            0, stream_stats.ttfts.count - cold_evidence_count - warm_evidence_count
        )
        ttft_gt_120s = stream_stats.ttft_gt_120s
        finish_len = stream_stats.finish_length
        empty_cnt = stream_stats.empty_content
        tag_leak = stream_stats.tag_leak
        usage_cnt = stream_stats.usage_token_count
        chunk_fb_cnt = stream_stats.chunk_fallback_count
        prompt_usage_cnt = stream_stats.prompt_usage_count
        prompt_est_cnt = stream_stats.prompt_estimated_count
        audit_prompt_vals: Sequence[int | float] = stream_stats.prompt_tokens_res.values
        audit_usage_prompt_vals: Sequence[int | float] = stream_stats.usage_prompt_tokens_res.values
        audit_comp_vals: Sequence[int | float] = stream_stats.comp_tokens_res.values
        tpot_bases = set(stream_stats.tpot_bases)
        itl_bases = set(stream_stats.itl_bases)
    else:
        ok_traces = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
        total_req, ok_cnt, err_cnt = len(traces), len(ok_traces), len(traces) - len(ok_traces)
        ttfts = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None]
        tpots = [t.tpot_ms for t in ok_traces if t.tpot_ms is not None]
        itls = [t.itl_ms for t in ok_traces if t.itl_ms is not None]
        e2es = [t.e2e_ms for t in ok_traces if t.e2e_ms is not None]
        total_out_tokens = sum(t.completion_tokens for t in ok_traces)
        usage_cnt = sum(1 for t in ok_traces if t.token_count_source == "usage")
        chunk_fb_cnt = sum(1 for t in ok_traces if t.token_count_source == "chunk_fallback")
        prompt_usage_cnt = sum(1 for t in ok_traces if t.prompt_token_source == "usage")
        prompt_est_cnt = sum(1 for t in ok_traces if t.prompt_token_source == "estimated")
        audit_prompt_vals = [t.prompt_tokens for t in ok_traces]
        audit_usage_prompt_vals = [t.prompt_tokens for t in ok_traces if t.prompt_token_source == "usage"]
        audit_comp_vals = [t.completion_tokens for t in ok_traces]
        tpot_bases = {t.tpot_basis for t in ok_traces if t.tpot_basis}
        itl_bases = {t.itl_basis for t in ok_traces if t.itl_basis}
        c_vals: list[float] = []
        w_vals: list[float] = []
        unknown_evidence_count = 0
        for trace in ok_traces:
            if trace.ttft_ms is None:
                continue
            cache_is_cold = trace_cache_is_cold(trace)
            if cache_is_cold is True:
                c_vals.append(trace.ttft_ms)
            elif cache_is_cold is False:
                w_vals.append(trace.ttft_ms)
            else:
                unknown_evidence_count += 1
        cold_evidence_count = len(c_vals)
        warm_evidence_count = len(w_vals)
        ttft_cold_p95 = round(percentile(c_vals, 95.0), 2) if c_vals else None
        ttft_warm_p95 = round(percentile(w_vals, 95.0), 2) if w_vals else None
        ttft_gt_120s = sum(1 for x in ttfts if x > TTFT_HARD_TIMEOUT_MS)
        finish_len = sum(1 for t in ok_traces if t.finish_reason == "length")
        empty_cnt = sum(1 for t in ok_traces if t.content_empty)
        tag_leak = sum(1 for t in ok_traces if t.tag_leak_flag)

    extra_out["sample_confidence"] = classify_sample_confidence(ok_cnt)
    extra_out["cold_warm_evidence"] = {
        "basis": "response_usage_cache_hit_tokens",
        "cold_count": cold_evidence_count,
        "warm_count": warm_evidence_count,
        "unknown_count": unknown_evidence_count,
    }
    if usage_cnt > 0 or chunk_fb_cnt > 0:
        extra_out["token_count_source"] = (
            "usage" if chunk_fb_cnt == 0 else ("chunk_fallback" if usage_cnt == 0 else "mixed")
        )
        extra_out["token_count_source_breakdown"] = {"usage": usage_cnt, "chunk_fallback": chunk_fb_cnt}
    token_audit = build_token_length_audit(
        target_prompt_tokens=spec.prompt_tokens,
        prompt_tokens=audit_prompt_vals,  # type: ignore[arg-type]
        usage_prompt_tokens=audit_usage_prompt_vals,  # type: ignore[arg-type]
        completion_tokens=audit_comp_vals,  # type: ignore[arg-type]
        prompt_usage_count=prompt_usage_cnt,
        prompt_estimated_count=prompt_est_cnt,
        profile=spec.profile,
        planned=planned,
        ok_traces=() if stream_stats is not None else ok_traces,
    )
    if token_audit is not None:
        extra_out["token_length_audit"] = token_audit
        if "prompt_token_drift_warning" in token_audit:
            extra_out["prompt_token_drift_warning"] = token_audit["prompt_token_drift_warning"]
    if tpot_bases or itl_bases:
        def _summarize_basis(bases: set[str]) -> str:
            if not bases:
                return "unavailable"
            if len(bases) == 1:
                return next(iter(bases))
            return "mixed"

        extra_out["timing_basis"] = {
            "ttft": "first_visible_token_chunk",
            "tpot": _summarize_basis(tpot_bases),
            "itl": _summarize_basis(itl_bases),
        }

    if ttft_cold_p95 is not None and ttft_warm_p95 is not None and ttft_warm_p95 > 0:
        extra_out["cold_vs_warm_speedup"] = round(ttft_cold_p95 / ttft_warm_p95, 3)

    eff_target_c = 1 if bool(spec.extra_params.get("single_stream")) else max(1, int(spec.concurrency or 1))
    raw_ss_mode = spec.extra_params.get("steady_state_window_mode")
    raw_ss_trim = spec.extra_params.get("steady_state_trim_pct", 0.0)
    is_open_loop = float(spec.extra_params.get("request_rate", 0.0) or 0.0) > 0
    if stream_stats is None:
        ss_summary = compute_steady_state_summary(
            traces,
            target_concurrency=eff_target_c,
            mode=raw_ss_mode,
            trim_pct=float(raw_ss_trim or 0.0),
            is_open_loop=is_open_loop,
        )
    else:
        from inferbench.adapters.loadgen.steady_state_stream import compute_steady_state_from_jsonl_gz

        gz_path = str(extra_out.get("streamed_traces_file") or "").strip()
        ss_summary = (
            compute_steady_state_from_jsonl_gz(
                gz_path,
                target_concurrency=eff_target_c,
                mode=raw_ss_mode,
                trim_pct=raw_ss_trim,
                is_open_loop=is_open_loop,
            )
            if gz_path
            else None
        )
        if ss_summary is None and getattr(stream_stats, "steady_buckets", None) is not None:
            ss_summary = stream_stats.steady_buckets.summarize(
                target_concurrency=eff_target_c,
                mode=raw_ss_mode,
                trim_pct=raw_ss_trim,
                is_open_loop=is_open_loop,
            )
        if ss_summary is None:
            ss_summary = build_skipped_steady_state_summary(
                mode=raw_ss_mode,
                trim_pct=raw_ss_trim,
                target_concurrency=eff_target_c,
                total_ok_count=ok_cnt,
                reason="stream_stats_truncated_or_soak",
            )
    if ss_summary is not None:
        extra_out["steady_state_summary"] = ss_summary

    pos_tpots = [x for x in tpots if x > 0]
    single_stream_tps = round(sum(1000.0 / x for x in pos_tpots) / len(pos_tpots), 2) if pos_tpots else None
    ttft_p50_ms = round(percentile(ttfts, 50.0), 2) if ttfts else None
    tpot_p50_ms = round(percentile(tpots, 50.0), 2) if tpots else None
    if int(spec.concurrency or 0) == 1 and ok_cnt > 0:
        e2e_output_tps = round(total_out_tokens / effective_wall_sec, 2) if total_out_tokens else 0.0
        if stream_stats is not None:
            active_e2e_sec = float(getattr(stream_stats, "total_e2e_ms", 0.0) or 0.0) / 1000.0
            if active_e2e_sec <= 0 and e2es and ok_cnt <= len(e2es):
                active_e2e_sec = sum(x for x in e2es if x > 0) / 1000.0
            pf_res = getattr(stream_stats, "prefill_tps", None)
            pf_vals = pf_res.values if pf_res is not None else []
        else:
            active_e2e_sec = sum(x for x in e2es if x > 0) / 1000.0
            pf_vals = [
                t.prompt_tokens / (t.ttft_ms / 1000.0)
                for t in ok_traces
                if t.ttft_ms is not None and t.ttft_ms > 0 and t.prompt_tokens > 0
            ]
        prefill_tps_p50 = round(percentile(pf_vals, 50.0), 2) if pf_vals else None
        active_output_tps = (
            round(total_out_tokens / max(0.001, active_e2e_sec), 2)
            if (total_out_tokens and active_e2e_sec > 0)
            else None
        )
        extra_out["single_stream_summary"] = {
            "concurrency": 1,
            "decode_tps": single_stream_tps,
            "e2e_output_tps": e2e_output_tps,
            "active_output_tps": active_output_tps,
            "prefill_tps_p50": prefill_tps_p50,
            "ttft_p50_ms": ttft_p50_ms,
            "tpot_p50_ms": tpot_p50_ms,
        }

    if "slo_ttft_ms" in spec.extra_params or "slo_tpot_ms" in spec.extra_params:
        raw_ttft = spec.extra_params.get("slo_ttft_ms")
        raw_tpot = spec.extra_params.get("slo_tpot_ms")
        slo_ttft = float(raw_ttft) if raw_ttft is not None and str(raw_ttft).strip() != "" else 2000.0
        slo_tpot = float(raw_tpot) if raw_tpot is not None and str(raw_tpot).strip() != "" else 50.0
        if stream_stats is not None:
            compliant = int(getattr(stream_stats, "slo_compliant_count", 0) or 0)
            has_sched = bool(getattr(stream_stats, "slo_has_scheduled_ttft", False))
        else:
            has_sched = any(t.scheduled_ttft_ms is not None for t in ok_traces)
            compliant = sum(
                1
                for t in ok_traces
                if (eff_ttft := (t.scheduled_ttft_ms if t.scheduled_ttft_ms is not None else t.ttft_ms)) is not None
                and eff_ttft <= slo_ttft
                and (t.tpot_ms is None or t.tpot_ms <= slo_tpot)
            )
        extra_out["goodput"] = {
            "total_requests": total_req,
            "slo_compliant_count": compliant,
            "slo_attainment_rate": round(compliant / total_req, 4) if total_req else 0.0,
            "goodput_rps": round(compliant / max(0.001, effective_wall_sec), 3),
            "slo_ttft_ms": slo_ttft,
            "slo_tpot_ms": slo_tpot,
            "ttft_slo_basis": "scheduled_ttft_ms" if has_sched else "server_ttft_ms",
        }

    if stream_stats is None:
        extra_out.update(compute_template_breakdown(traces))

    usage_cache_hit_rate: float | None = None
    if stream_stats is None:
        cold_map_cache = {r.req_id: r.is_cold for r in planned} if planned else {}
        user_by_req = {r.req_id: r.user_id for r in planned if r.user_id} if planned else {}

        def _trace_session_id(t: RequestTraceRecord) -> str:
            return str(getattr(t, "user_id", "") or user_by_req.get(t.req_id, "") or "")

        cold_failed_sessions: set[str] = set()
        for t in traces:
            is_cold_req = cold_map_cache.get(t.req_id, t.turn_idx == 0)
            sess_id = _trace_session_id(t)
            is_ok = (not t.error_code) and (200 <= t.http_status < 300)
            if is_cold_req and sess_id and not is_ok:
                cold_failed_sessions.add(sess_id)
        if planned:
            ok_req_ids = {t.req_id for t in ok_traces}
            for r in planned:
                if r.is_cold and r.user_id and r.req_id not in ok_req_ids:
                    cold_failed_sessions.add(r.user_id)

        def _is_valid_warm_turn(t: RequestTraceRecord) -> bool:
            if cold_map_cache.get(t.req_id, t.turn_idx == 0):
                return False
            sess_id = _trace_session_id(t)
            return not (sess_id and sess_id in cold_failed_sessions)

        excluded_warm_turns = sum(
            1
            for t in ok_traces
            if not cold_map_cache.get(t.req_id, t.turn_idx == 0)
            and (_trace_session_id(t) in cold_failed_sessions)
        )
        if excluded_warm_turns > 0:
            extra_out["warm_turns_excluded_cold_failed"] = excluded_warm_turns

        if spec.profile == "router_session_affinity" or any(t.turn_idx > 0 for t in ok_traces):
            warm_turn_ttfts = [
                t.ttft_ms
                for t in ok_traces
                if t.ttft_ms is not None and _is_valid_warm_turn(t)
            ]
            if warm_turn_ttfts:
                extra_out["warm_turn_ttft_p95_ms"] = round(percentile(warm_turn_ttfts, 95.0), 2)
        ok_with_cache = [
            t
            for t in ok_traces
            if t.cache_hit_tokens is not None and t.prompt_tokens > 0
        ]
        if ok_with_cache:
            total_prompt = sum(t.prompt_tokens for t in ok_with_cache)
            total_cached = sum(min(t.prompt_tokens, max(0, int(t.cache_hit_tokens or 0))) for t in ok_with_cache)
            if total_prompt > 0:
                usage_cache_hit_rate = round(max(0.0, min(1.0, total_cached / total_prompt)), 4)
            warm_cache_rows = [t for t in ok_with_cache if _is_valid_warm_turn(t)]
            warm_hit_rate: float | None = None
            warm_hit_consistency: float | None = None
            hit_threshold = max(0.05, min(0.95, float(spec.extra_params.get("warm_hit_threshold", 0.5) or 0.5)))
            if warm_cache_rows:
                w_prompt = sum(t.prompt_tokens for t in warm_cache_rows)
                w_cached = sum(min(t.prompt_tokens, max(0, int(t.cache_hit_tokens or 0))) for t in warm_cache_rows)
                if w_prompt > 0:
                    warm_hit_rate = round(max(0.0, min(1.0, w_cached / w_prompt)), 4)
                consistent_hits = sum(
                    1
                    for t in warm_cache_rows
                    if (min(t.prompt_tokens, max(0, int(t.cache_hit_tokens or 0))) / t.prompt_tokens) >= hit_threshold
                )
                warm_hit_consistency = round(consistent_hits / len(warm_cache_rows), 4)
            kv_usage_payload: dict[str, Any] = {
                "reported_requests": len(ok_with_cache),
                "prompt_tokens_total": total_prompt,
                "cached_tokens_total": total_cached,
                "usage_cache_hit_rate": usage_cache_hit_rate,
                "warm_reported_requests": len(warm_cache_rows),
                "warm_cache_hit_rate": warm_hit_rate,
                "warm_hit_consistency": warm_hit_consistency,
                "warm_hit_threshold": hit_threshold,
            }
            if excluded_warm_turns > 0:
                kv_usage_payload["excluded_cold_failed_warm_turns"] = excluded_warm_turns
            extra_out["kv_cache_usage"] = kv_usage_payload
            if warm_hit_rate is not None:
                extra_out["warm_cache_hit_rate"] = warm_hit_rate
            if warm_hit_consistency is not None:
                extra_out["warm_hit_consistency"] = warm_hit_consistency
    else:
        extra_out["kv_cache_usage_skipped_reason"] = "stream_stats_truncated_or_soak"
        if spec.profile == "router_session_affinity" or extra_out.get("traces_truncated_from_ram"):
            skip_warn = (
                "Per-turn KV cache hit and warm-turn TTFT breakdown skipped because traces exceeded "
                "MAX_IN_MEMORY_TRACES or ran in streaming soak accumulator mode."
            )
            extra_out["kv_cache_usage_warning"] = skip_warn
            warnings_list = list(extra_out.get("warnings") or [])
            if skip_warn not in warnings_list:
                warnings_list.append(skip_warn)
            extra_out["warnings"] = warnings_list

    if spec.profile == "reasoning_cot_asymmetric" or spec.extra_params.get("expect_reasoning"):
        extra_out["reasoning_tokens_source"] = str(
            extra_out.get("reasoning_tokens_source")
            or ("usage" if usage_cnt > 0 else ("chunk_fallback" if chunk_fb_cnt > 0 else "none"))
        )
        extra_out["truncation_rate"] = round(finish_len / ok_cnt, 4) if ok_cnt else 0.0

    if spec.profile == "heavy_tail_replay":
        tail_ok = sum(
            1
            for t in traces
            if t.template_id == "heavy_tail_tail_gt40k" and not t.error_code and 200 <= t.http_status < 300
        )
        extra_out["tail_sample_count"] = tail_ok
        if tail_ok < 5:
            extra_out["low_tail_sample_warning"] = (
                f"Low heavy-tail sample count ({tail_ok} < 5); tail P99 confidence is limited."
            )

    if spec.profile == "parity":
        extra_out["parity_metrics"] = compute_parity_metrics(traces, captured_responses)
    if spec.profile == "multi_lora_adapter_switch":
        extra_out.update(compute_lora_adapter_metrics(traces, planned))
    if spec.profile == "embedding_rerank":
        extra_out["embedding_rerank_summary"] = compute_embedding_rerank_summary(traces, effective_wall_sec)

    validator_id = str(spec.extra_params.get("response_validator") or "").strip()
    validated = run_registered_validator(spec.profile, captured_responses, validator_id=validator_id)
    if validated is not None:
        extra_out[validated[0]] = validated[1]

    return NormalizedBenchResult(
        engine=LoadGenEngine.HTTPX,
        profile=spec.profile,
        load_mode=spec.load_mode,
        model=spec.model,
        concurrency=spec.concurrency,
        total_requests=total_req,
        ok_count=ok_cnt,
        error_count=err_cnt,
        wall_sec=round(effective_wall_sec, 3),
        ttft_p50_ms=ttft_p50_ms,
        ttft_p95_ms=round(percentile(ttfts, 95.0), 2) if ttfts else None,
        ttft_p99_ms=round(percentile(ttfts, 99.0), 2) if ttfts else None,
        ttft_max_ms=round(max(ttfts), 2) if ttfts else None,
        ttft_cold_p95_ms=ttft_cold_p95,
        ttft_warm_p95_ms=ttft_warm_p95,
        tpot_p50_ms=tpot_p50_ms,
        tpot_p95_ms=round(percentile(tpots, 95.0), 2) if tpots else None,
        tpot_p99_ms=round(percentile(tpots, 99.0), 2) if tpots else None,
        itl_p95_ms=round(percentile(itls, 95.0), 2) if itls else None,
        e2e_p95_ms=round(percentile(e2es, 95.0), 2) if e2es else None,
        agg_output_tps=round(total_out_tokens / effective_wall_sec, 2) if total_out_tokens else 0.0,
        single_stream_tps=single_stream_tps,
        cache_hit_rate=usage_cache_hit_rate,
        ttft_gt_120s_count=ttft_gt_120s,
        finish_length_count=finish_len,
        empty_content_count=empty_cnt,
        tag_leak_count=tag_leak,
        extra=extra_out,
    )


__all__ = ["aggregate_bench_result", "compute_template_breakdown"]
