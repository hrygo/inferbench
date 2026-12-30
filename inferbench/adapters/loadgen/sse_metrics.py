"""SSE frame parsing, usage extraction, live accumulator, and trace aggregation helpers."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from inferbench.adapters.loadgen.resilience import BoundedReservoir, RollingSoakTracker
from inferbench.adapters.loadgen.sse_aggregation import aggregate_bench_result as aggregate_bench_result
from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    ProgressCallback,
    prompt_sha256,
)
from inferbench.domain.calculators import percentile
from inferbench.domain.models import (
    RequestTraceRecord,
)
from inferbench.domain.policies import TTFT_HARD_TIMEOUT_MS


@dataclass(frozen=True)
class SseFrame:
    content: str
    reasoning: str
    finish_reason: str
    usage: dict[str, Any] | None
    is_done: bool
    tool_calls: tuple[dict[str, Any], ...] = ()
    logprobs: Any = None


def parse_sse_frame(raw_line: str) -> SseFrame | None:
    """Parse one SSE ``data:`` line into content, reasoning, tool_calls, logprobs, and usage."""
    line = raw_line.strip()
    if not line.startswith("data:"):
        return None
    data_str = line[5:].strip()
    if data_str == "[DONE]":
        return SseFrame("", "", "", None, True)
    try:
        obj = json.loads(data_str)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    choices = obj.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    c_txt = str(delta.get("content") or "")
    r_txt = str(delta.get("reasoning_content") or delta.get("reasoning") or "")
    raw_tc = delta.get("tool_calls")
    tc_tuple = (
        tuple(item for item in raw_tc if isinstance(item, dict))
        if isinstance(raw_tc, list)
        else ()
    )
    fr = str(choice.get("finish_reason") or "")
    usage = obj.get("usage")
    if not isinstance(usage, dict) or not usage:
        usage = None
    return SseFrame(
        content=c_txt,
        reasoning=r_txt,
        finish_reason=fr,
        usage=usage,
        is_done=False,
        tool_calls=tc_tuple,
        logprobs=choice.get("logprobs"),
    )


def accumulate_tool_call_deltas(
    acc: dict[int, dict[str, Any]],
    deltas: Sequence[Mapping[str, Any]],
) -> None:
    """Merge streaming OpenAI ``delta.tool_calls`` fragments keyed by ``index``."""
    for item in deltas:
        idx = int(item.get("index", 0) or 0)
        slot = acc.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        if item.get("id"):
            slot["id"] = str(item["id"])
        if item.get("type"):
            slot["type"] = str(item["type"])
        fn = item.get("function")
        if isinstance(fn, Mapping):
            if fn.get("name"):
                slot["function"]["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["function"]["arguments"] += str(fn["arguments"])


def ordered_tool_calls(acc: Mapping[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return accumulated tool calls ordered by stream index."""
    return [acc[k] for k in sorted(acc)]


def parse_sse_json(raw_line: str) -> tuple[str, str, str, dict[str, Any] | None, bool] | None:
    """Return (content_delta, reasoning_delta, finish_reason, usage, is_done) or None."""
    frame = parse_sse_frame(raw_line)
    if frame is None:
        return None
    return (frame.content, frame.reasoning, frame.finish_reason, frame.usage, frame.is_done)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def usage_completion_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    val = _as_int(usage.get("completion_tokens"))
    if val is not None:
        return val
    return _as_int(usage.get("output_tokens"))


def usage_reasoning_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("completion_tokens_details", "output_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = _as_int(details.get("reasoning_tokens"))
            if val is not None:
                return val
    return _as_int(usage.get("reasoning_tokens"))


def usage_generation_duration_sec(usage: dict[str, Any] | None) -> float | None:
    if not isinstance(usage, dict):
        return None
    raw = usage.get("generation_duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return None


def usage_prompt_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens", "input_tokens"):
        val = _as_int(usage.get(key))
        if val is not None and val >= 0:
            return val
    return None


def usage_cache_hit_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = _as_int(details.get("cached_tokens"))
            if val is not None and val >= 0:
                return val
    for key in ("prompt_cache_hit_tokens", "cached_tokens", "cache_hit_tokens", "cache_read_input_tokens"):
        val = _as_int(usage.get(key))
        if val is not None and val >= 0:
            return val
    return None


def trace_cache_is_cold(trace: RequestTraceRecord) -> bool | None:
    """Classify one trace from response cache-hit evidence, never from planned order."""
    cached = trace.cache_hit_tokens
    if cached is None or cached < 0:
        return None
    return cached == 0


def measured_trace_span_sec(traces: list[RequestTraceRecord]) -> float | None:
    """Return first measured start to last measured end from trace timestamps."""
    if not traces:
        return None
    first_ns = min(int(trace.ts_start_ns) for trace in traces)
    last_ns = max(int(trace.ts_end_ns) for trace in traces)
    span_sec = (last_ns - first_ns) / 1_000_000_000.0
    return span_sec if span_sec > 0 else None


class LiveAccumulator:
    """Thread-safe bounded streaming accumulator for 24h runs."""

    def __init__(
        self,
        *,
        total_est: int,
        duration_sec: float,
        window_sec: float,
        progress_cb: ProgressCallback | None,
        prior_elapsed_sec: float = 0.0,
        enable_soak: bool = True,
        enable_steady_state: bool = False,
        slo_ttft_ms: float | None = None,
        slo_tpot_ms: float | None = None,
    ) -> None:
        from inferbench.adapters.loadgen.steady_state_stream import TimeBucketSteadyStateAggregator

        self.t0 = time.monotonic()
        self.prior_elapsed_sec = max(0.0, float(prior_elapsed_sec))
        self.total_est = max(0, int(total_est))
        self.duration_sec = max(0.0, float(duration_sec))
        self.progress_cb = progress_cb
        self.slo_ttft_ms = float(slo_ttft_ms) if slo_ttft_ms is not None else None
        self.slo_tpot_ms = float(slo_tpot_ms) if slo_tpot_ms is not None else None
        self.slo_compliant_count = 0
        self.slo_has_scheduled_ttft = False
        self.lock = threading.Lock()
        self.count = 0
        self.ok_count = 0
        self.error_count = 0
        self.in_flight = 0
        self.total_out_tokens = 0
        self.total_e2e_ms: float = 0.0
        self.usage_token_count = 0
        self.chunk_fallback_count = 0
        self.prompt_usage_count = 0
        self.prompt_estimated_count = 0
        self.tpot_bases: set[str] = set()
        self.itl_bases: set[str] = set()
        self.finish_length = 0
        self.empty_content = 0
        self.tag_leak = 0
        self.ttft_gt_120s = 0
        self.ttfts = BoundedReservoir(capacity=10_000)
        self.tpots = BoundedReservoir(capacity=10_000)
        self.itls = BoundedReservoir(capacity=10_000)
        self.e2es = BoundedReservoir(capacity=10_000)
        self.prefill_tps = BoundedReservoir(capacity=10_000)
        self.prompt_tokens_res = BoundedReservoir(capacity=10_000)
        self.usage_prompt_tokens_res = BoundedReservoir(capacity=10_000)
        self.comp_tokens_res = BoundedReservoir(capacity=10_000)
        self.cold_ttfts = BoundedReservoir(capacity=5_000)
        self.warm_ttfts = BoundedReservoir(capacity=5_000)
        self.first_trace_start_ns: int | None = None
        self.last_trace_end_ns: int | None = None
        self.steady_buckets = TimeBucketSteadyStateAggregator() if enable_steady_state else None
        self.soak = (
            RollingSoakTracker(
                window_sec=window_sec,
                planned_duration_sec=self.duration_sec,
                prior_elapsed_sec=self.prior_elapsed_sec,
            )
            if (self.duration_sec > 0 and enable_soak)
            else None
        )
        self.win_sec = 15.0
        self._win_events: deque[tuple[float, bool, int, float | None, float | None, float | None]] = deque()
        self.last_emit = 0.0

    def record(self, tr: RequestTraceRecord) -> None:
        if self.steady_buckets is not None:
            self.steady_buckets.record(tr)
        snap: dict[str, Any] | None = None
        now_rec = time.monotonic()
        with self.lock:
            self.count += 1
            start_ns = int(tr.ts_start_ns)
            end_ns = int(tr.ts_end_ns)
            if self.first_trace_start_ns is None or start_ns < self.first_trace_start_ns:
                self.first_trace_start_ns = start_ns
            if self.last_trace_end_ns is None or end_ns > self.last_trace_end_ns:
                self.last_trace_end_ns = end_ns
            ok = not tr.error_code and 200 <= tr.http_status < 300
            if ok:
                self.ok_count += 1
                self.total_out_tokens += tr.completion_tokens
                if tr.token_count_source == "usage":
                    self.usage_token_count += 1
                elif tr.token_count_source == "chunk_fallback":
                    self.chunk_fallback_count += 1
                if tr.prompt_token_source == "usage":
                    self.prompt_usage_count += 1
                    self.usage_prompt_tokens_res.add(float(tr.prompt_tokens))
                elif tr.prompt_token_source == "estimated":
                    self.prompt_estimated_count += 1
                self.prompt_tokens_res.add(float(tr.prompt_tokens))
                self.comp_tokens_res.add(float(tr.completion_tokens))
                if tr.tpot_basis:
                    self.tpot_bases.add(tr.tpot_basis)
                if tr.itl_basis:
                    self.itl_bases.add(tr.itl_basis)
                self.ttfts.add(tr.ttft_ms)
                self.tpots.add(tr.tpot_ms)
                self.itls.add(tr.itl_ms)
                self.e2es.add(tr.e2e_ms)
                if tr.e2e_ms is not None and tr.e2e_ms > 0:
                    self.total_e2e_ms += float(tr.e2e_ms)
                if tr.ttft_ms is not None and tr.ttft_ms > 0 and tr.prompt_tokens > 0:
                    self.prefill_tps.add(tr.prompt_tokens / (tr.ttft_ms / 1000.0))
                cache_is_cold = trace_cache_is_cold(tr)
                if cache_is_cold is True:
                    self.cold_ttfts.add(tr.ttft_ms)
                elif cache_is_cold is False:
                    self.warm_ttfts.add(tr.ttft_ms)
                if tr.ttft_ms is not None and tr.ttft_ms > TTFT_HARD_TIMEOUT_MS:
                    self.ttft_gt_120s += 1
                if tr.finish_reason == "length":
                    self.finish_length += 1
                if tr.content_empty:
                    self.empty_content += 1
                if tr.tag_leak_flag:
                    self.tag_leak += 1
                if self.slo_ttft_ms is not None or self.slo_tpot_ms is not None:
                    eff_ttft = tr.scheduled_ttft_ms if tr.scheduled_ttft_ms is not None else tr.ttft_ms
                    if tr.scheduled_ttft_ms is not None:
                        self.slo_has_scheduled_ttft = True
                    lim_ttft = self.slo_ttft_ms if self.slo_ttft_ms is not None else 2000.0
                    lim_tpot = self.slo_tpot_ms if self.slo_tpot_ms is not None else 50.0
                    if eff_ttft is not None and eff_ttft <= lim_ttft and (tr.tpot_ms is None or tr.tpot_ms <= lim_tpot):
                        self.slo_compliant_count += 1
            else:
                self.error_count += 1
            self._win_events.append(
                (
                    now_rec,
                    ok,
                    tr.completion_tokens if ok else 0,
                    tr.ttft_ms if ok else None,
                    tr.tpot_ms if ok else None,
                    tr.itl_ms if ok else None,
                )
            )
            cutoff = now_rec - self.win_sec
            while self._win_events and self._win_events[0][0] < cutoff:
                self._win_events.popleft()
            if self.soak is not None:
                self.soak.record(tr)
            now = now_rec
            if self.progress_cb is not None and (
                now - self.last_emit >= 1.0 or (self.duration_sec <= 0 and self.count == self.total_est)
            ):
                self.last_emit = now
                elapsed = max(0.001, now - self.t0)
                if self.duration_sec > 0:
                    eta = max(0.0, self.duration_sec - elapsed)
                else:
                    rate = self.count / elapsed
                    eta = max(0.0, (self.total_est - self.count) / rate) if rate > 0 else 0.0
                win_span = max(0.5, min(self.win_sec, elapsed))
                win_n = len(self._win_events)
                win_toks = sum(item[2] for item in self._win_events)
                win_errs = sum(1 for item in self._win_events if not item[1])
                win_ttfts = [item[3] for item in self._win_events if item[3] is not None]
                win_tpots = [item[4] for item in self._win_events if item[4] is not None]
                snap = {
                    "completed": self.count,
                    "total": self.total_est if self.duration_sec <= 0 else None,
                    "duration_sec": self.duration_sec if self.duration_sec > 0 else None,
                    "ok_count": self.ok_count,
                    "error_count": self.error_count,
                    "in_flight": self.in_flight,
                    "elapsed_sec": round(elapsed, 1),
                    "eta_sec": round(eta, 1),
                    "current_rps": round(self.count / elapsed, 3),
                    "current_tps": round(self.total_out_tokens / elapsed, 2),
                    "win_rps": round(win_n / win_span, 3),
                    "win_tps": round(win_toks / win_span, 2),
                    "win_error_rate": round(win_errs / win_n, 4) if win_n else 0.0,
                    "win_ttft_p95_ms": percentile(win_ttfts, 95.0) if win_ttfts else None,
                    "win_tpot_p95_ms": percentile(win_tpots, 95.0) if win_tpots else None,
                    "ttft_p50_ms": self.ttfts.pct(50.0),
                    "ttft_p95_ms": self.ttfts.pct(95.0),
                    "tpot_p95_ms": self.tpots.pct(95.0),
                    "itl_p95_ms": self.itls.pct(95.0),
                    "phase": "running",
                    "soak_windows": self.soak.recent_windows(12) if self.soak else [],
                }
        if snap is not None and self.progress_cb is not None:
            try:
                self.progress_cb(snap)
            except Exception:
                pass

    def measured_span_sec(self) -> float | None:
        with self.lock:
            first_ns = self.first_trace_start_ns
            last_ns = self.last_trace_end_ns
        if first_ns is None or last_ns is None:
            return None
        span_sec = (last_ns - first_ns) / 1_000_000_000.0
        return span_sec if span_sec > 0 else None


def aborted_trace(req: PlannedRequest) -> RequestTraceRecord:
    now_ns = time.time_ns()
    return RequestTraceRecord(
        req_id=req.req_id,
        ts_start_ns=now_ns,
        ts_end_ns=now_ns,
        template_id=req.template_id,
        prompt_sha256=prompt_sha256(req.payload),
        prompt_tokens=req.prompt_tokens_est,
        completion_tokens=0,
        http_status=0,
        error_code="ABORTED",
        worker_url=req.worker_url,
        user_id=req.user_id,
        turn_idx=req.turn_idx,
    )


def finalize_trace(
    *,
    req: PlannedRequest,
    prompt_sha: str,
    ts_start: int,
    t_start: float,
    first_token_t: float | None,
    token_times: list[float],
    content_chunks: list[str],
    finish_reason: str,
    http_status: int,
    err_code: str,
    usage: dict[str, Any] | None = None,
    tool_calls: Sequence[Mapping[str, Any]] | None = None,
    first_token_ts_ns: int | None = None,
    scheduled_start_ns: int | None = None,
    dispatch_start_ns: int | None = None,
    scheduled_mono: float | None = None,
    first_dispatch_mono: float | None = None,
    t_end_override: float | None = None,
    ts_end_override: int | None = None,
) -> RequestTraceRecord:
    t_end = float(t_end_override) if t_end_override is not None else time.monotonic()
    ts_end = int(ts_end_override) if ts_end_override is not None else time.time_ns()
    e2e_ms = round(max(0.0, (t_end - t_start) * 1000.0), 2)
    ttft_ms = round(max(0.0, (first_token_t - t_start) * 1000.0), 2) if first_token_t is not None else None
    ok = not err_code and 200 <= http_status < 300
    eff_dispatch_ns = int(dispatch_start_ns) if dispatch_start_ns is not None else int(ts_start)
    eff_dispatch_mono = float(first_dispatch_mono) if first_dispatch_mono is not None else t_start
    if first_token_ts_ns is not None:
        rec_ft_ns: int | None = int(first_token_ts_ns)
    elif first_token_t is not None:
        rec_ft_ns = int(ts_start) + max(0, int(round((first_token_t - t_start) * 1_000_000_000.0)))
    else:
        rec_ft_ns = None
    server_ttft_ms = ttft_ms if (ok and ttft_ms is not None) else None
    client_queue_delay_ms: float | None = None
    if scheduled_mono is not None:
        client_queue_delay_ms = round(max(0.0, (eff_dispatch_mono - float(scheduled_mono)) * 1000.0), 2)
    elif scheduled_start_ns is not None:
        client_queue_delay_ms = round(max(0.0, (eff_dispatch_ns - int(scheduled_start_ns)) / 1_000_000.0), 2)
    if ok and first_token_t is not None and scheduled_mono is not None:
        scheduled_ttft_ms: float | None = round(max(0.0, (first_token_t - float(scheduled_mono)) * 1000.0), 2)
    elif ok and server_ttft_ms is not None and scheduled_start_ns is not None:
        scheduled_ttft_ms = round(server_ttft_ms + (client_queue_delay_ms or 0.0), 2)
    else:
        scheduled_ttft_ms = None
    usage_tokens = usage_completion_tokens(usage)
    reasoning_tokens = usage_reasoning_tokens(usage)
    if usage_tokens is not None:
        comp_tokens = usage_tokens
        token_count_source = "usage"
    else:
        comp_tokens = len(token_times)
        token_count_source = "chunk_fallback" if ok else ""
    gen_duration_sec = usage_generation_duration_sec(usage)
    tpot_ms: float | None = None
    tpot_basis = ""
    itl_ms: float | None = None
    itl_basis = ""
    if comp_tokens >= 2:
        if usage_tokens is not None:
            if gen_duration_sec is not None:
                tpot_ms = round(gen_duration_sec * 1000.0 / (comp_tokens - 1), 2)
                tpot_basis = "usage_duration"
            elif first_token_t is not None and len(token_times) == comp_tokens:
                tpot_ms = round(((token_times[-1] - first_token_t) * 1000.0) / (comp_tokens - 1), 2)
                tpot_basis = "exact_per_token"
            elif first_token_t is not None and len(token_times) >= 2:
                tpot_ms = round(((token_times[-1] - first_token_t) * 1000.0) / (comp_tokens - 1), 2)
                tpot_basis = "chunk_approx"
            if first_token_t is not None and len(token_times) == comp_tokens:
                deltas = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, comp_tokens)]
                itl_ms = round(percentile(deltas, 95.0) or 0.0, 2)
                itl_basis = "exact_per_token"
            elif token_times:
                itl_basis = "unavailable_multi_token_chunks"
        elif first_token_t is not None and len(token_times) == comp_tokens:
            tpot_ms = round(((token_times[-1] - first_token_t) * 1000.0) / (comp_tokens - 1), 2)
            tpot_basis = "chunk_approx"
            deltas = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, comp_tokens)]
            itl_ms = round(percentile(deltas, 95.0) or 0.0, 2)
            itl_basis = "chunk_approx"
    full_text = "".join(content_chunks)
    has_tool_calls = bool(tool_calls)
    tag_leak = ("</think>" in full_text and "<think>" not in full_text) or ("<|tool_call" in full_text)
    cache_hit_tokens = usage_cache_hit_tokens(usage)
    usage_prompt_tokens_val = usage_prompt_tokens(usage)
    if usage_prompt_tokens_val is not None and usage_prompt_tokens_val > 0:
        recorded_prompt_tokens = usage_prompt_tokens_val
        prompt_token_source = "usage"
    else:
        recorded_prompt_tokens = req.prompt_tokens_est
        prompt_token_source = "estimated" if ok else ""
    cache_hit_rate = (
        round(min(1.0, cache_hit_tokens / usage_prompt_tokens_val), 4)
        if cache_hit_tokens is not None and usage_prompt_tokens_val
        else None
    )
    return RequestTraceRecord(
        req_id=req.req_id,
        ts_start_ns=ts_start,
        ts_end_ns=ts_end,
        template_id=req.template_id,
        prompt_sha256=prompt_sha,
        prompt_tokens=recorded_prompt_tokens,
        completion_tokens=comp_tokens,
        ttft_ms=ttft_ms,
        tpot_ms=tpot_ms,
        itl_ms=itl_ms,
        e2e_ms=e2e_ms,
        finish_reason=finish_reason,
        http_status=http_status,
        error_code=err_code,
        worker_url=req.worker_url,
        user_id=req.user_id,
        turn_idx=req.turn_idx,
        content_empty=(not err_code and not full_text.strip() and not has_tool_calls),
        tag_leak_flag=tag_leak,
        token_count_source=token_count_source,
        tpot_basis=tpot_basis,
        itl_basis=itl_basis,
        reasoning_tokens=reasoning_tokens,
        cache_hit_tokens=cache_hit_tokens,
        cache_hit_rate=cache_hit_rate,
        prompt_token_source=prompt_token_source,
        scheduled_start_ns=int(scheduled_start_ns) if scheduled_start_ns is not None else None,
        dispatch_start_ns=eff_dispatch_ns,
        first_token_ts_ns=rec_ft_ns,
        client_queue_delay_ms=client_queue_delay_ms,
        server_ttft_ms=server_ttft_ms,
        scheduled_ttft_ms=scheduled_ttft_ms,
    )
