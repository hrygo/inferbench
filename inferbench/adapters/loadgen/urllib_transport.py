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
from inferbench.adapters.loadgen.open_loop_scheduler import (
    OpenLoopPacingCollector,
    build_open_loop_schedule,
    resolve_open_loop_max_in_flight,
    summarize_open_loop_pacing,
)
from inferbench.adapters.loadgen.parity_metrics import LOGPROBS_PREFIX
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
    accumulate_tool_call_deltas,
    finalize_trace,
    ordered_tool_calls,
    parse_sse_frame,
    usage_completion_tokens,
    usage_reasoning_tokens,
)
from inferbench.adapters.loadgen.transport_common import (
    MAX_IN_MEMORY_TRACES,
    PlannedRequest,
    ProgressCallback,
    append_logprob_steps,
    build_causal_queues,
    clone_for_cycle,
    finalize_execution_meta,
    has_causal_groups,
    has_dual_streams,
    init_execution_context,
    is_stream_options_rejection,
    parse_non_stream_json_response,
    prompt_sha256,
    request_body_with_flags,
    resolve_endpoint_url,
    split_dual_streams,
    split_root_barrier_requests,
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
    conc = 1 if bool(extra.get("single_stream")) else max(1, int(spec.concurrency or 1))
    ctx = init_execution_context(
        planned,
        spec=spec,
        checkpoint_store=checkpoint_store,
        default_timeout_sec=120.0,
        routing_policy=prepared.policy,
    )
    schedule = build_open_loop_schedule(spec)
    ol_cap, ol_policy = (
        resolve_open_loop_max_in_flight(spec) if schedule is not None else (conc, "closed_loop")
    )
    effective_ol_cap = max(1, min(ol_cap, 256)) if schedule is not None else conc
    anchor_box = [time.monotonic(), time.time_ns()]
    local_stop = threading.Event()
    totals_lock = threading.Lock()
    ol_collector = OpenLoopPacingCollector() if schedule is not None else None
    totals = {
        "comp": 0,
        "reasoning": 0,
        "so_disabled": False,
        "so_fallback_count": 0,
    }

    def _send_one(
        req: PlannedRequest,
        *,
        record_trace: bool = True,
        probe_seq: int = 0,
        deadline: float = 0.0,
        track_in_flight: bool = False,
    ) -> RequestTraceRecord | None:
        if stop_ev.is_set():
            return aborted_trace(req)
        sched_mono: float | None = None
        sched_ns: int | None = None
        if schedule is not None and record_trace:
            sched_mono, sched_ns = schedule.reserve_slot(float(anchor_box[0]), int(anchor_box[1]))
            if deadline > 0 and sched_mono >= deadline:
                return None
            while not stop_ev.is_set() and not local_stop.is_set():
                rem = sched_mono - time.monotonic()
                if rem <= 0:
                    break
                if deadline > 0 and time.monotonic() >= deadline:
                    return None
                stop_ev.wait(timeout=min(rem, 0.25))
            if stop_ev.is_set() or local_stop.is_set():
                return None
            disp_now = time.monotonic()
            if deadline > 0 and disp_now >= deadline:
                return None
            assert ol_collector is not None
            was_throttled = (
                ol_collector.cur_in_flight >= max(0, effective_ol_cap - 1)
                and (disp_now - sched_mono) >= 0.001
            )
            ol_collector.record_dispatch(sched_mono, disp_now, throttled=was_throttled)
        if track_in_flight and acc is not None:
            with acc.lock:
                acc.in_flight += 1
        try:
            tr = _send_one_inner(
                req,
                record_trace=record_trace,
                probe_seq=probe_seq,
                sched_mono=sched_mono,
                sched_ns=sched_ns,
            )
            if ol_collector is not None and record_trace:
                ol_collector.record(tr)
            return tr
        finally:
            if track_in_flight and acc is not None:
                with acc.lock:
                    acc.in_flight = max(0, acc.in_flight - 1)
            if ol_collector is not None and record_trace:
                ol_collector.on_finish()

    def _send_one_inner(
        req: PlannedRequest,
        *,
        record_trace: bool = True,
        probe_seq: int = 0,
        sched_mono: float | None = None,
        sched_ns: int | None = None,
    ) -> RequestTraceRecord:
        if stop_ev.is_set():
            return aborted_trace(req)
        first_dispatch_mono = time.monotonic()
        first_dispatch_ns = time.time_ns()
        if record_trace:
            pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0) if isinstance(req.extra, dict) else 0
            if pause_ms > 0 and req.turn_idx > 0:
                time.sleep(min(pause_ms, 5000) / 1000.0)
        psha = prompt_sha256(req.payload)
        logical_seq = executor.allocate_seq() if record_trace else int(probe_seq)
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
                endpoint_path = str(req.extra.get("endpoint_path") or "") if isinstance(req.extra, dict) else ""
                url = resolve_endpoint_url(routed.url, endpoint_path)
                is_non_stream_json = endpoint_path in ("/v1/embeddings", "/v1/rerank") or req_body_dict.get("stream") is False
                ts_start, t_start = time.time_ns(), time.monotonic()
                first_token_t: float | None = None
                first_token_ts_ns: int | None = None
                token_times: list[float] = []
                content_chunks: list[str] = []
                tool_call_acc: dict[int, dict[str, Any]] = {}
                logprob_steps: list[dict[str, Any]] = []
                capture_lp = bool(routed.body.get("logprobs")) and captured_responses is not None
                reasoning_deltas = 0
                usage: dict[str, Any] | None = None
                finish_reason, http_status, err_code, err_body = "", 200, "", ""
                http_req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
                try:
                    with urllib.request.urlopen(http_req, timeout=ctx.timeout_sec) as resp:  # noqa: S310
                        http_status = getattr(resp, "status", 200)
                        if is_non_stream_json:
                            raw_bytes = resp.read()
                            raw_text = (
                                raw_bytes.decode("utf-8", errors="replace")
                                if isinstance(raw_bytes, (bytes, bytearray))
                                else str(raw_bytes or "")
                            )
                            if http_status >= 400:
                                err_code = f"HTTP_{http_status}"
                                err_body = raw_text[:2048]
                            else:
                                ok_json, p_tok, out_tok, j_err = parse_non_stream_json_response(endpoint_path, raw_text)
                                if not ok_json:
                                    err_code = j_err
                                else:
                                    now_t = time.monotonic()
                                    first_token_t = now_t
                                    first_token_ts_ns = time.time_ns()
                                    token_times.append(now_t)
                                    finish_reason = "stop"
                                    usage = {"prompt_tokens": p_tok or req.prompt_tokens_est, "completion_tokens": out_tok}
                        else:
                            for raw_b in resp:
                                if stop_ev.is_set():
                                    err_code = "ABORTED"
                                    break
                                frame = parse_sse_frame(raw_b.decode("utf-8", errors="replace"))
                                if frame is None:
                                    continue
                                if frame.is_done:
                                    break
                                if frame.usage is not None:
                                    usage = frame.usage
                                if frame.content:
                                    content_chunks.append(frame.content)
                                if frame.tool_calls:
                                    accumulate_tool_call_deltas(tool_call_acc, frame.tool_calls)
                                if capture_lp and frame.logprobs is not None:
                                    append_logprob_steps(logprob_steps, frame.logprobs)
                                if frame.reasoning:
                                    reasoning_deltas += 1
                                if frame.content or frame.reasoning or frame.tool_calls:
                                    now_t = time.monotonic()
                                    if first_token_t is None:
                                        first_token_t = now_t
                                        first_token_ts_ns = time.time_ns()
                                    token_times.append(now_t)
                                if frame.finish_reason:
                                    finish_reason = frame.finish_reason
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
            final_tool_calls = ordered_tool_calls(tool_call_acc)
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
                tool_calls=final_tool_calls,
                first_token_ts_ns=first_token_ts_ns,
                scheduled_start_ns=sched_ns,
                dispatch_start_ns=first_dispatch_ns,
                scheduled_mono=sched_mono,
                first_dispatch_mono=first_dispatch_mono,
            )
            if attempt < ctx.max_retry and not stop_ev.is_set() and is_retryable_failure(http_status, err_code):
                time.sleep(backoff_fn(attempt))
                continue
            if captured_responses is not None:
                if final_tool_calls:
                    captured_responses[req.req_id] = json.dumps(
                        {"__native_tool_calls__": final_tool_calls}, ensure_ascii=False
                    )
                else:
                    captured_responses[req.req_id] = "".join(content_chunks)[:8192]
                if logprob_steps:
                    captured_responses[f"{LOGPROBS_PREFIX}{req.req_id}"] = json.dumps(logprob_steps, ensure_ascii=False)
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

    raw_slo_ttft = extra.get("slo_ttft_ms")
    raw_slo_tpot = extra.get("slo_tpot_ms")
    slo_ttft_opt = float(raw_slo_ttft) if raw_slo_ttft is not None and str(raw_slo_ttft).strip() != "" else None
    slo_tpot_opt = float(raw_slo_tpot) if raw_slo_tpot is not None and str(raw_slo_tpot).strip() != "" else None
    acc = (
        LiveAccumulator(
            total_est=len(planned),
            duration_sec=ctx.duration_sec,
            window_sec=ctx.window_sec,
            progress_cb=progress_cb,
            prior_elapsed_sec=0.0,
            enable_soak=ctx.soak_enabled,
            slo_ttft_ms=slo_ttft_opt,
            slo_tpot_ms=slo_tpot_opt,
        )
        if (ctx.duration_sec > 0 or progress_cb is not None or len(planned) > MAX_IN_MEMORY_TRACES)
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
    prefix_prime_sec = 0.0
    prefix_prime_ok = 0
    measurement_wall_sec: float | None = None
    if not ctx.soak_state.already_completed:
        if ctx.warmup_reqs:
            warmup_started = time.monotonic()
            with ThreadPoolExecutor(max_workers=max(1, min(conc, len(ctx.warmup_reqs)))) as wpool:
                list(
                    wpool.map(
                        lambda item: _send_one(item[1], record_trace=False, probe_seq=item[0]),
                        enumerate(ctx.warmup_reqs),
                    )
                )
            warmup_sec = max(0.0, time.monotonic() - warmup_started)
        if ctx.prefix_prime_reqs and not stop_ev.is_set():
            prime_started = time.monotonic()
            for p_idx, p_req in enumerate(ctx.prefix_prime_reqs):
                if stop_ev.is_set():
                    break
                p_seq = int(p_req.extra.get("probe_seq", p_idx)) if isinstance(p_req.extra, dict) else p_idx
                p_tr = _send_one(p_req, record_trace=False, probe_seq=p_seq)
                if p_tr is not None and not p_tr.error_code and 200 <= p_tr.http_status < 300:
                    prefix_prime_ok += 1
            prefix_prime_sec = max(0.0, time.monotonic() - prime_started)
        measurement_started = time.monotonic()
        anchor_box[0] = measurement_started
        anchor_box[1] = time.time_ns()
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
                    tr = _send_one(req, record_trace=True, deadline=deadline, track_in_flight=True)
                    if tr is None:
                        break
                    acc.record(tr)
                    ctx.soak_state.mark_seq_done(seq)
                    if trace_writer is None:
                        with seq_lock:
                            if len(traces) < MAX_IN_MEMORY_TRACES:
                                traces.append(tr)
                    _maybe_save_urllib_cp(force=False, last_req_id=req.req_id)
                    if not _record_cb(tr):
                        break

            dur_workers = max(1, effective_ol_cap if schedule is not None else conc)
            with ThreadPoolExecutor(max_workers=dur_workers) as pool:
                futs = [pool.submit(_soak_worker) for _ in range(dur_workers)]
                for fut in futs:
                    fut.result()
            _maybe_save_urllib_cp(force=True)
        elif (
            conc > 1
            and not bool(extra.get("single_stream"))
            and has_dual_streams(planned)
        ):
            bg_items, burst_items = split_dual_streams(planned)
            burst_interval = max(0.0, float(extra.get("burst_interval_sec", 0.05) or 0.0))
            bg_conc = max(1, conc - 1) if conc > 1 else 1
            state_lock = threading.Lock()
            bg_idx = [0]

            def _record_dual(req: PlannedRequest) -> None:
                if acc is not None:
                    with acc.lock:
                        acc.in_flight += 1
                try:
                    tr = _send_one(req, record_trace=True, track_in_flight=True)
                finally:
                    if acc is not None:
                        with acc.lock:
                            acc.in_flight = max(0, acc.in_flight - 1)
                if tr is None:
                    return
                if acc is not None:
                    acc.record(tr)
                with state_lock:
                    traces.append(tr)
                _record_cb(tr)

            def _bg_urllib_worker() -> None:
                while not stop_ev.is_set() and not local_stop.is_set():
                    with state_lock:
                        cur = bg_idx[0]
                        if cur >= len(bg_items):
                            break
                        bg_idx[0] += 1
                    _record_dual(bg_items[cur][1])

            def _burst_urllib_worker() -> None:
                for b_pos, (_seq, req) in enumerate(burst_items):
                    if stop_ev.is_set() or local_stop.is_set():
                        break
                    if b_pos > 0 and burst_interval > 0:
                        time.sleep(burst_interval)
                    _record_dual(req)

            worker_n = min(bg_conc, max(1, len(bg_items))) + 1
            with ThreadPoolExecutor(max_workers=worker_n) as pool:
                futs = [pool.submit(_burst_urllib_worker)]
                for _ in range(min(bg_conc, max(1, len(bg_items)))):
                    futs.append(pool.submit(_bg_urllib_worker))
                for fut in futs:
                    fut.result()
        elif has_causal_groups(planned):
            barrier_items, post_items = split_root_barrier_requests(planned)
            for _b_seq, b_req in barrier_items:
                tr = _send_one(b_req, record_trace=True)
                if tr is None:
                    break
                if acc is not None:
                    acc.record(tr)
                traces.append(tr)
                if not _record_cb(tr):
                    break
            causal_target = [req for _seq, req in post_items]
            group_order, group_queues = build_causal_queues(causal_target)
            ready_q: queue.Queue[str | None] = queue.Queue()
            for gkey in group_order:
                ready_q.put(gkey)
            worker_n = max(1, min(conc, len(group_order))) if group_order else 0
            state_lock = threading.Lock()
            remaining = [len(causal_target)]

            def _signal_done() -> None:
                for _ in range(worker_n):
                    ready_q.put(None)

            drain_contiguous = conc <= 1 or bool((spec.extra_params or {}).get("single_stream"))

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
                    while q and not stop_ev.is_set() and not local_stop.is_set():
                        _seq, req = q.popleft()
                        if acc is not None:
                            with acc.lock:
                                acc.in_flight += 1
                        try:
                            tr = _send_one(req, record_trace=True, track_in_flight=True)
                        finally:
                            if acc is not None:
                                with acc.lock:
                                    acc.in_flight = max(0, acc.in_flight - 1)
                        if tr is None:
                            _signal_done()
                            return
                        if acc is not None:
                            acc.record(tr)
                        with state_lock:
                            traces.append(tr)
                            remaining[0] -= 1
                            done_all = remaining[0] <= 0
                        ok_cont = _record_cb(tr)
                        if not ok_cont or stop_ev.is_set() or local_stop.is_set() or done_all:
                            _signal_done()
                            return
                        if not drain_contiguous:
                            if q:
                                ready_q.put(gkey)
                            break

            if worker_n > 0:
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
                    tr = _send_one(req, record_trace=True, track_in_flight=True)
                    if tr is None:
                        break
                    if acc is not None:
                        acc.record(tr)
                    with seq_lock:
                        if acc is None or len(traces) < MAX_IN_MEMORY_TRACES:
                            traces.append(tr)
                    if not _record_cb(tr):
                        break

            batch_cap = effective_ol_cap if schedule is not None else conc
            worker_n = max(1, min(batch_cap, len(planned) or 1))
            with ThreadPoolExecutor(max_workers=worker_n) as pool:
                futs = [pool.submit(_batch_worker) for _ in range(worker_n)]
                for fut in futs:
                    fut.result()
        measurement_wall_sec = max(0.0, time.monotonic() - measurement_started)

    open_loop_pacing: dict[str, Any] | None = None
    if schedule is not None and ol_collector is not None and ol_collector.dispatched_count > 0:
        open_loop_pacing = summarize_open_loop_pacing(
            target_rps=schedule.rate_rps,
            traces=traces,
            dispatched_count=ol_collector.dispatched_count,
            scheduled_span_sec=ol_collector.scheduled_span_sec,
            dispatch_span_sec=ol_collector.dispatch_span_sec,
            duration_sec=ctx.soak_state.remaining_duration_sec if ctx.duration_sec > 0 else 0.0,
            measurement_wall_sec=measurement_wall_sec or 0.0,
            open_loop_max_in_flight=effective_ol_cap,
            in_flight_policy=ol_policy,
            max_in_flight_observed=ol_collector.max_in_flight_observed,
            throttled_request_count=ol_collector.throttled_request_count,
            collector=ol_collector,
        )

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
        prefix_prime_sec=prefix_prime_sec,
        prefix_prime_ok_count=prefix_prime_ok if ctx.prefix_prime_reqs else None,
        aborted=stop_ev.is_set(),
        open_loop_pacing=open_loop_pacing,
        collected_count=len(traces) if trace_writer is None else None,
    )
    return traces, meta
