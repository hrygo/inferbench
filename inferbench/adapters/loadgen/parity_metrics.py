"""Numeric logprob parity, LoRA adapter switch, and embedding/rerank metrics helpers."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord

LOGPROBS_PREFIX = "__logprobs__:"
_TOP_K = 5
# Treat a candidate missing from one side's top-k as a bounded tail event,
# not as an absolute 1e-9 probability that dominates log(p/q).
_MISSING_TOP_K_FLOOR_RATIO = 1e-3


def _top_k_logprobs(entries: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    raw: dict[str, float] = {}
    for item in entries[:_TOP_K]:
        if not isinstance(item, Mapping):
            continue
        tok = str(item.get("token") or "")
        if not tok:
            continue
        try:
            lp = float(item.get("logprob"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(lp):
            continue
        raw[tok] = max(raw.get(tok, -math.inf), lp)
    return raw


def _paired_top_k_distributions(
    a_entries: Sequence[Mapping[str, Any]],
    b_entries: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, float], dict[str, float], float] | None:
    """Build both sides on one token union with a shared logprob scale.

    Observed candidates use their actual relative probabilities (anchored to the
    larger max-logprob of the pair). A token present on only one side receives
    a relative floor of 1e-3 of that max probability; both distributions are
    then normalized over the same union. Missing candidates are not replaced
    by an absolute 1e-9 eps before log(p/q).
    """
    a_raw = _top_k_logprobs(a_entries)
    b_raw = _top_k_logprobs(b_entries)
    if not a_raw or not b_raw:
        return None
    a_tokens, b_tokens = set(a_raw), set(b_raw)
    union = a_tokens | b_tokens
    global_max = max(max(a_raw.values()), max(b_raw.values()))

    def _normalized(raw: Mapping[str, float]) -> dict[str, float]:
        weights: dict[str, float] = {}
        for tok in union:
            if tok in raw:
                weights[tok] = math.exp(max(-700.0, raw[tok] - global_max))
            else:
                weights[tok] = _MISSING_TOP_K_FLOOR_RATIO
        total = sum(weights.values())
        return {tok: weight / total for tok, weight in weights.items()}

    overlap_rate = len(a_tokens & b_tokens) / len(union)
    return _normalized(a_raw), _normalized(b_raw), overlap_rate


def _symmetric_kl(p: Mapping[str, float], q: Mapping[str, float], eps: float = 1e-12) -> float:
    keys = set(p) | set(q)
    if not keys:
        return 0.0
    kl_pq = 0.0
    kl_qp = 0.0
    for k in keys:
        pk = max(eps, float(p.get(k, 0.0)))
        qk = max(eps, float(q.get(k, 0.0)))
        kl_pq += pk * math.log(pk / qk)
        kl_qp += qk * math.log(qk / pk)
    return max(0.0, 0.5 * (kl_pq + kl_qp))


def _load_logprob_steps(captured: Mapping[str, str] | None, req_id: str) -> list[dict[str, Any]]:
    if not captured:
        return []
    raw = captured.get(f"{LOGPROBS_PREFIX}{req_id}")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [row for row in parsed if isinstance(row, dict)] if isinstance(parsed, list) else []


def compute_parity_metrics(
    traces: Sequence[RequestTraceRecord],
    captured: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Compute temp=0 deterministic match rate, top-5 logprob KL P95, and temp=1 burst hang count."""
    det_traces = [t for t in traces if t.template_id == "parity_temp0_logprob"]
    burst_traces = [t for t in traces if t.template_id == "parity_burst_temp1"]

    burst_hang_count = sum(
        1
        for t in burst_traces
        if t.error_code
        or not (200 <= t.http_status < 300)
        or not t.finish_reason
        or t.completion_tokens <= 0
    )

    by_prompt: dict[str, list[RequestTraceRecord]] = {}
    logprobs_observed = 0
    step_cache: dict[str, list[dict[str, Any]]] = {}
    for t in det_traces:
        steps = _load_logprob_steps(captured, t.req_id)
        if steps:
            logprobs_observed += 1
            step_cache[t.req_id] = steps
        by_prompt.setdefault(t.prompt_sha256 or t.req_id, []).append(t)

    pair_matches = 0
    pair_total = 0
    kl_values: list[float] = []
    overlap_values: list[float] = []
    step_mismatch_pairs = 0
    unpaired_steps = 0
    for rows in by_prompt.values():
        if len(rows) < 2:
            continue
        ref = rows[0]
        ref_text = (captured or {}).get(ref.req_id, "")
        ref_steps = step_cache.get(ref.req_id, [])
        for other in rows[1:]:
            pair_total += 1
            ok_both = (
                not ref.error_code
                and not other.error_code
                and 200 <= ref.http_status < 300
                and 200 <= other.http_status < 300
            )
            other_text = (captured or {}).get(other.req_id, "")
            if ok_both and ref_text == other_text:
                pair_matches += 1
            other_steps = step_cache.get(other.req_id, [])
            common_steps = min(len(ref_steps), len(other_steps))
            if len(ref_steps) != len(other_steps):
                step_mismatch_pairs += 1
                unpaired_steps += abs(len(ref_steps) - len(other_steps))
            for step_idx in range(common_steps):
                a_step = ref_steps[step_idx]
                b_step = other_steps[step_idx]
                a_top = a_step.get("top_logprobs")
                b_top = b_step.get("top_logprobs")
                if isinstance(a_top, list) and isinstance(b_top, list) and a_top and b_top:
                    paired = _paired_top_k_distributions(a_top, b_top)
                    if paired is not None:
                        pa, pb, overlap_rate = paired
                        kl_values.append(_symmetric_kl(pa, pb))
                        overlap_values.append(overlap_rate)

    match_rate = round(pair_matches / pair_total, 4) if pair_total > 0 else None
    if det_traces:
        ok_det = sum(1 for t in det_traces if not t.error_code and 200 <= t.http_status < 300 and not t.content_empty)
        success_rate = round(ok_det / len(det_traces), 4)
        logprobs_coverage = round(logprobs_observed / len(det_traces), 4)
    else:
        success_rate = None
        logprobs_coverage = None

    kl_p95 = round(percentile(kl_values, 95.0), 6) if kl_values else None
    overlap_rate = round(sum(overlap_values) / len(overlap_values), 4) if overlap_values else None
    return {
        "deterministic_samples": len(det_traces),
        "deterministic_pairs": pair_total,
        "deterministic_match_rate": match_rate,
        "deterministic_success_rate": success_rate,
        "top5_logprob_kl_p95": kl_p95,
        "top5_logprob_comparisons": len(kl_values),
        "top5_overlap_rate": overlap_rate,
        "logprobs_observed_requests": logprobs_observed,
        "logprobs_coverage": logprobs_coverage,
        "logprob_step_mismatch_pairs": step_mismatch_pairs,
        "logprob_unpaired_steps": unpaired_steps,
        "burst_samples": len(burst_traces),
        "burst_hang_count": burst_hang_count,
    }


def validate_parity_responses(captured: Mapping[str, str]) -> dict[str, Any]:
    """Validate captured parity payloads (used by RESPONSE_VALIDATOR_REGISTRY)."""
    response_keys = [k for k in captured if not k.startswith(LOGPROBS_PREFIX)]
    logprob_keys = [k for k in captured if k.startswith(LOGPROBS_PREFIX)]
    non_empty = sum(1 for k in response_keys if str(captured.get(k) or "").strip())
    return {
        "total": len(response_keys),
        "non_empty_count": non_empty,
        "logprobs_observed_requests": len(logprob_keys),
    }


def compute_lora_adapter_metrics(
    traces: Sequence[RequestTraceRecord],
    planned: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Compute per-adapter latency breakdown and adapter-switch TTFT jitter."""
    by_id = {req.req_id: req for req in (planned or ())}
    buckets: dict[str, list[RequestTraceRecord]] = {}
    switched_ttfts: list[float] = []
    same_ttfts: list[float] = []
    for t in traces:
        req = by_id.get(t.req_id)
        extra = getattr(req, "extra", None) if req is not None else None
        adapter_id = str(extra.get("adapter_id") or "") if isinstance(extra, Mapping) else ""
        key = adapter_id or t.template_id or "default"
        buckets.setdefault(key, []).append(t)
        if not t.error_code and 200 <= t.http_status < 300 and t.ttft_ms is not None and isinstance(extra, Mapping):
            if extra.get("is_adapter_switch"):
                switched_ttfts.append(t.ttft_ms)
            else:
                same_ttfts.append(t.ttft_ms)

    breakdown: dict[str, dict[str, Any]] = {}
    adapter_ttft_p95s: list[float] = []
    for adapter, rows in sorted(buckets.items()):
        ok_r = [r for r in rows if not r.error_code and 200 <= r.http_status < 300]
        r_ttft = [r.ttft_ms for r in ok_r if r.ttft_ms is not None]
        r_tpot = [r.tpot_ms for r in ok_r if r.tpot_ms is not None]
        p95_ttft = round(percentile(r_ttft, 95.0), 2) if r_ttft else None
        if p95_ttft is not None:
            adapter_ttft_p95s.append(p95_ttft)
        breakdown[adapter] = {
            "count": len(rows),
            "ok_count": len(ok_r),
            "ttft_p95_ms": p95_ttft,
            "tpot_p95_ms": round(percentile(r_tpot, 95.0), 2) if r_tpot else None,
        }

    if switched_ttfts and same_ttfts:
        jitter_ms = round(abs(percentile(switched_ttfts, 95.0) - percentile(same_ttfts, 95.0)), 2)
    elif len(adapter_ttft_p95s) >= 2:
        jitter_ms = round(max(adapter_ttft_p95s) - min(adapter_ttft_p95s), 2)
    else:
        jitter_ms = 0.0
    return {
        "lora_adapter_breakdown": breakdown,
        "lora_switch_jitter_ms": jitter_ms,
    }


def compute_embedding_rerank_summary(
    traces: Sequence[RequestTraceRecord],
    wall_sec: float,
) -> dict[str, Any]:
    """Summarize /v1/embeddings and /v1/rerank latency and throughput by endpoint type."""
    eff_wall = max(0.001, float(wall_sec))
    buckets: dict[str, list[RequestTraceRecord]] = {}
    for t in traces:
        kind = "rerank" if "rerank" in (t.template_id or "").lower() else "embedding"
        buckets.setdefault(kind, []).append(t)
    summary: dict[str, dict[str, Any]] = {}
    for kind, rows in sorted(buckets.items()):
        ok_r = [r for r in rows if not r.error_code and 200 <= r.http_status < 300]
        e2es = [r.e2e_ms for r in ok_r if r.e2e_ms is not None]
        summary[kind] = {
            "count": len(rows),
            "ok_count": len(ok_r),
            "e2e_p95_ms": round(percentile(e2es, 95.0), 2) if e2es else None,
            "rps": round(len(ok_r) / eff_wall, 3),
        }
    return summary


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
