"""Stdlib urllib ThreadPool SSE fallback executor sharing context/metrics helpers with httpx2."""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError
from inferbench.adapters.loadgen.resilience import (
    SoakCheckpointStore,
    StreamingTraceWriter,
    is_retryable_failure,
    retry_backoff_sec,
)
from inferbench.adapters.loadgen.runtime_routing import PreparedRouting, prepare_runtime_executor
from inferbench.adapters.loadgen.sse_metrics import (
    LiveAccumulator,
    aborted_trace,
    finalize_trace,
    parse_sse_json,
    usage_completion_tokens,
    usage_reasoning_tokens,
)
from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    ProgressCallback,
    build_causal_queues,
    clone_for_cycle,
    finalize_execution_meta,
    has_causal_groups,
    init_execution_context,
    is_stream_options_rejection,
    normalize_chat_url,
    prompt_sha256,
    request_body_with_flags,
)
from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.domain.routing_policy import ShardRoutingContext


def execute_urllib(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    stop_ev: threading.Event,
    captured_responses: dict[str, str] | None = None,
    progress_cb: ProgressCallback | None = None,
    trace_writer: StreamingTraceWriter | None = None,
    checkpoint_store: SoakCheckpointStore | None = None,
    prepared_routing: PreparedRouting | None = None,
    shard_context: ShardRoutingContext | None = None,
    retry_backoff_fn: Any = None,
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Execute planned requests via stdlib ``urllib.request`` thread pool."""
    backoff_fn = retry_backoff_fn or retry_backoff_sec
    prepared = prepared_routing or prepare_runtime_executor(spec, planned, shard_context=shard_context)
    executor = prepared.executor
    extra = spec.extra_params
    ctx = init_execution_context(
        planned,
        spec=spec,
        checkpoint_store=checkpoint_store,
        default_timeout_sec=120.0,
    )
    local_stop = threading.Event()
    totals_lock = threading.Lock()
    totals = {
        "comp": 0,
        "reasoning": 0,
        "so_disabled": False,
        "so_fallback_count": 0,
    }

    def _send_one(req: PlannedRequest, *, record_trace: bool = True) -> RequestTraceRecord:
        if stop_ev.is_set():
            return aborted_trace(req)
        if ctx.pacer is not None:
            delay = ctx.pacer.reserve_delay()
            if delay > 0:
                time.sleep(delay)
        pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0)
        if pause_ms > 0 and req.turn_idx > 0:
            time.sleep(min(pause_ms, 5000) / 1000.0)
        psha = prompt_sha256(req.payload)
        logical_seq = executor.allocate_seq()
        last_tr: RequestTraceRecord | None = None
        for attempt in range(ctx.max_retry + 1):
            routed = executor.prepare(req, seq=logical_seq, headers=dict(ctx.headers))
            retried_without_so = False
            while True:
                with totals_lock:
                    disable_so = bool(totals["so_disabled"])
                req_body_dict, injected_so = request_body_with_flags(
                    routed.body, extra, disable_stream_options=disable_so
                )
                req_headers = dict(routed.headers)
                injected_dp = bool(routed.injected_dp)
                body = json.dumps(req_body_dict).encode("utf-8")
                url = normalize_chat_url(routed.url)
                ts_start, t_start = time.time_ns(), time.monotonic()
                first_token_t: float | None = None
                token_times: list[float] = []
                content_chunks: list[str] = []
                reasoning_deltas = 0
                usage: dict[str, Any] | None = None
                finish_reason, http_status, err_code, err_body = "", 200, "", ""
                http_req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
                try:
                    with urllib.request.urlopen(http_req, timeout=ctx.timeout_sec) as resp:  # noqa: S310
                        http_status = getattr(resp, "status", 200)
                        for raw_b in resp:
                            if stop_ev.is_set():
                                err_code = "ABORTED"
                                break
                            parsed = parse_sse_json(raw_b.decode("utf-8", errors="replace"))
                            if parsed is None:
                                continue
                            c_txt, r_txt, fr, frame_usage, is_done = parsed
                            if is_done:
                                break
                            if frame_usage is not None:
                                usage = frame_usage
                            if c_txt:
                                content_chunks.append(c_txt)
                            if r_txt:
                                reasoning_deltas += 1
                            if c_txt or r_txt:
                                now_t = time.monotonic()
                                if first_token_t is None:
                                    first_token_t = now_t
                                token_times.append(now_t)
                            if fr:
                                finish_reason = fr
                        if stop_ev.is_set():
                            err_code = err_code or "ABORTED"
                except urllib.error.HTTPError as exc:
                    http_status, err_code = exc.code, f"HTTP_{exc.code}"
                    if (injected_so and http_status in (400, 422)) or (
                        injected_dp and http_status in (400, 409, 422, 503)
                    ):
                        try:
                            raw_err = exc.read(2048)
                            err_body = (
                                raw_err.decode("utf-8", errors="replace")
                                if isinstance(raw_err, (bytes, bytearray))
                                else str(raw_err)
                            )
                        except Exception:
                            err_body = str(getattr(exc, "reason", "") or "")
                except Exception as exc:
                    http_status, err_code = 0, type(exc).__name__
                elapsed_ms = (time.monotonic() - t_start) * 1000.0
                if (
                    injected_so
                    and not retried_without_so
                    and not stop_ev.is_set()
                    and is_stream_options_rejection(http_status, err_body)
                ):
                    with totals_lock:
                        totals["so_disabled"] = True
                        totals["so_fallback_count"] = int(totals["so_fallback_count"]) + 1
                    retried_without_so = True
                    continue
                outcome = executor.on_response(
                    routed,
                    http_status=http_status,
                    error_body=err_body,
                    elapsed_ms=elapsed_ms,
                    track=record_trace,
                )
                if (
                    outcome.action in ("retry_dp_fallback", "retry_url_fallback")
                    and outcome.retry_attempt is not None
                ):
                    routed = outcome.retry_attempt
                    retried_without_so = False
                    continue
                if outcome.action == "aborted":
                    stop_ev.set()
                    raise RoutingAbortedError(
                        "strict DP routing rejection abort threshold reached",
                        shard_metrics=executor.shard_metrics(),
                    )
                break
            last_tr = finalize_trace(
                req=req,
                prompt_sha=psha,
                ts_start=ts_start,
                t_start=t_start,
                first_token_t=first_token_t,
                token_times=token_times,
                content_chunks=content_chunks,
                finish_reason=finish_reason,
                http_status=http_status,
                err_code=err_code,
                usage=usage,
            )
            if attempt < ctx.max_retry and not stop_ev.is_set() and is_retryable_failure(http_status, err_code):
                time.sleep(backoff_fn(attempt))
                continue
            if captured_responses is not None:
                captured_responses[req.req_id] = "".join(content_chunks)[:8192]
            if trace_writer is not None and record_trace:
                trace_writer.append(last_tr)
            if record_trace:
                usage_tokens = usage_completion_tokens(usage)
                reasoning_tokens = usage_reasoning_tokens(usage)
                if reasoning_tokens is None:
                    reasoning_tokens = reasoning_deltas if usage_tokens is None else 0
                with totals_lock:
                    totals["comp"] += last_tr.completion_tokens
                    totals["reasoning"] += reasoning_tokens
            return last_tr
        assert last_tr is not None
        return last_tr

    acc = (
        LiveAccumulator(
            total_est=len(planned),
            duration_sec=ctx.duration_sec,
            window_sec=ctx.window_sec,
            progress_cb=progress_cb,
            prior_elapsed_sec=0.0,
        )
        if (ctx.duration_sec > 0 or progress_cb is not None)
        else None
    )
    idx_box = [ctx.soak_state.start_seq]

    def _record_cb(tr: RequestTraceRecord) -> bool:
        if ctx.cb is None:
            return True
        if not tr.error_code and 200 <= tr.http_status < 300:
            ctx.cb.record_success()
            return True
        if tr.error_code != "ABORTED" and ctx.cb.record_failure():
            local_stop.set()
            stop_ev.set()
            return False
        return True

    def _maybe_save_urllib_cp(*, force: bool = False, last_req_id: str = "") -> None:
        ctx.soak_state.save_sync(acc=acc, force=force, last_req_id=last_req_id)

    traces: list[RequestTraceRecord] = []
    warmup_sec = 0.0
    measurement_wall_sec: float | None = None
    if not ctx.soak_state.already_completed:
        if ctx.warmup_reqs:
            warmup_started = time.monotonic()
            with ThreadPoolExecutor(max_workers=max(1, min(spec.concurrency, len(ctx.warmup_reqs)))) as wpool:
                list(wpool.map(lambda r: _send_one(r, record_trace=False), ctx.warmup_reqs))
            warmup_sec = max(0.0, time.monotonic() - warmup_started)
        measurement_started = time.monotonic()
        if acc is not None:
            acc.t0 = measurement_started
        if ctx.duration_sec > 0 and acc is not None:
            deadline = time.monotonic() + ctx.soak_state.remaining_duration_sec
            seq_lock = threading.Lock()

            def _soak_worker() -> None:
                while not stop_ev.is_set() and not local_stop.is_set():
                    if time.monotonic() >= deadline or not planned:
                        break
                    with seq_lock:
                        seq = idx_box[0]
                        idx_box[0] += 1
                    req = clone_for_cycle(planned[seq % len(planned)], seq // len(planned))
                    with acc.lock:
                        acc.in_flight += 1
                    try:
                        tr = _send_one(req, record_trace=True)
                    finally:
                        with acc.lock:
                            acc.in_flight = max(0, acc.in_flight - 1)
                    acc.record(tr)
                    ctx.soak_state.mark_seq_done(seq)
                    if trace_writer is None:
                        with seq_lock:
                            traces.append(tr)
                    _maybe_save_urllib_cp(force=False, last_req_id=req.req_id)
                    if not _record_cb(tr):
                        break

            with ThreadPoolExecutor(max_workers=max(1, spec.concurrency)) as pool:
                futs = [pool.submit(_soak_worker) for _ in range(max(1, spec.concurrency))]
                for fut in futs:
                    fut.result()
            _maybe_save_urllib_cp(force=True)
        elif has_causal_groups(planned):
            group_order, group_queues = build_causal_queues(planned)
            ready_q: queue.Queue[str | None] = queue.Queue()
            for gkey in group_order:
                ready_q.put(gkey)
            worker_n = max(1, min(spec.concurrency, len(group_order)))
            state_lock = threading.Lock()
            remaining = [len(planned)]

            def _signal_done() -> None:
                for _ in range(worker_n):
                    ready_q.put(None)

            def _causal_urllib_worker() -> None:
                while not stop_ev.is_set() and not local_stop.is_set():
                    with state_lock:
                        if remaining[0] <= 0:
                            break
                    try:
                        gkey = ready_q.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if gkey is None:
                        break
                    q = group_queues[gkey]
                    if not q:
                        continue
                    _seq, req = q.popleft()
                    if acc is not None:
                        with acc.lock:
                            acc.in_flight += 1
                    try:
                        tr = _send_one(req, record_trace=True)
                    finally:
                        if acc is not None:
                            with acc.lock:
                                acc.in_flight = max(0, acc.in_flight - 1)
                    if acc is not None:
                        acc.record(tr)
                    with state_lock:
                        traces.append(tr)
                        remaining[0] -= 1
                        done_all = remaining[0] <= 0
                    ok_cont = _record_cb(tr)
                    if not ok_cont or stop_ev.is_set() or local_stop.is_set() or done_all:
                        _signal_done()
                        break
                    if q:
                        ready_q.put(gkey)

            with ThreadPoolExecutor(max_workers=worker_n) as pool:
                futs = [pool.submit(_causal_urllib_worker) for _ in range(worker_n)]
                for fut in futs:
                    fut.result()
        else:
            seq_lock = threading.Lock()
            local_idx = [0]

            def _batch_worker() -> None:
                while not stop_ev.is_set() and not local_stop.is_set():
                    with seq_lock:
                        seq = local_idx[0]
                        if seq >= len(planned):
                            break
                        local_idx[0] += 1
                    req = planned[seq]
                    if acc is not None:
                        with acc.lock:
                            acc.in_flight += 1
                    try:
                        tr = _send_one(req, record_trace=True)
                    finally:
                        if acc is not None:
                            with acc.lock:
                                acc.in_flight = max(0, acc.in_flight - 1)
                    if acc is not None:
                        acc.record(tr)
                    with seq_lock:
                        traces.append(tr)
                    if not _record_cb(tr):
                        break

            worker_n = max(1, min(spec.concurrency, len(planned) or 1))
            with ThreadPoolExecutor(max_workers=worker_n) as pool:
                futs = [pool.submit(_batch_worker) for _ in range(worker_n)]
                for fut in futs:
                    fut.result()
        measurement_wall_sec = max(0.0, time.monotonic() - measurement_started)

    meta = finalize_execution_meta(
        transport="urllib_threadpool",
        ctx=ctx,
        prepared=prepared,
        warmup_sec=warmup_sec,
        measurement_wall_sec=measurement_wall_sec,
        stream_options_fallback_count=int(totals["so_fallback_count"]),
        total_comp_tokens=int(totals["comp"]),
        reasoning_tokens=int(totals["reasoning"]),
        acc=acc,
        include_zero_warmup=False,
    )
    return traces, meta
