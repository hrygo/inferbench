"""Async httpx2 SSE transport executor sharing context/metrics helpers with urllib fallback."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

from inferbench.adapters.loadgen.client_scaling import EventLoopLagMonitor
from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError, RoutingExecutor
from inferbench.adapters.loadgen.open_loop_scheduler import (
    OpenLoopPacingCollector,
    build_open_loop_schedule,
    execute_open_loop_httpx,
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
    check_open_file_limit,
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
    should_measure_event_loop_lag,
    split_dual_streams,
    split_root_barrier_requests,
)
from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.domain.routing_policy import ShardRoutingContext


async def send_one_httpx(
    client: Any,
    req: PlannedRequest,
    headers: dict[str, str],
    *,
    stop_ev: threading.Event,
    captured_responses: dict[str, str] | None = None,
    max_retry: int = 0,
    extra_params: dict[str, Any] | None = None,
    stream_options_state: dict[str, Any] | None = None,
    executor: RoutingExecutor | None = None,
    record_routing: bool = True,
    probe_seq: int | None = None,
    retry_backoff_fn: Any = None,
    scheduled_start_ns: int | None = None,
    scheduled_mono: float | None = None,
    mono_clock: Any = None,
    wall_ns_clock: Any = None,
    async_sleep: Any = None,
) -> tuple[RequestTraceRecord, int]:
    """Send a single streaming chat/completions request over an httpx2 AsyncClient."""
    backoff_fn = retry_backoff_fn or retry_backoff_sec
    now_mono = mono_clock or time.monotonic
    now_ns = wall_ns_clock or time.time_ns
    sleep_fn = async_sleep or asyncio.sleep
    first_dispatch_mono = now_mono()
    first_dispatch_ns = now_ns()
    psha = prompt_sha256(req.payload)
    so_state = (
        stream_options_state
        if stream_options_state is not None
        else {"disabled": False, "fallback_count": 0}
    )
    if executor is None:
        single_spec = StageSpec(
            seq_no=0,
            stage_name="request",
            node_id="",
            profile="_shard",
            model="",
            concurrency=1,
            extra_params=dict(extra_params or {}),
        )
        executor = prepare_runtime_executor(single_spec, [req]).executor
    base_headers = dict(headers)
    logical_seq = executor.allocate_seq() if record_routing else (int(probe_seq) if probe_seq is not None else 0)
    last_res: tuple[RequestTraceRecord, int] | None = None
    for attempt in range(max_retry + 1):
        routed = executor.prepare(req, seq=logical_seq, headers=base_headers)
        retried_without_stream_options = False
        while True:
            body, injected_so = request_body_with_flags(
                routed.body,
                extra_params,
                disable_stream_options=bool(so_state.get("disabled", False)),
            )
            req_headers = dict(routed.headers)
            endpoint_path = str(req.extra.get("endpoint_path") or "") if isinstance(req.extra, dict) else ""
            url = resolve_endpoint_url(routed.url, endpoint_path)
            is_non_stream_json = endpoint_path in ("/v1/embeddings", "/v1/rerank") or body.get("stream") is False
            injected_dp = bool(routed.injected_dp)
            ts_start = now_ns()
            t_start = now_mono()
            first_token_t: float | None = None
            first_token_ts_ns: int | None = None
            token_times: list[float] = []
            content_chunks: list[str] = []
            tool_call_acc: dict[int, dict[str, Any]] = {}
            logprob_steps: list[dict[str, Any]] = []
            capture_lp = bool(routed.body.get("logprobs")) and captured_responses is not None
            reasoning_deltas = 0
            usage: dict[str, Any] | None = None
            finish_reason = ""
            http_status = 200
            err_code = ""
            err_body = ""
            if is_non_stream_json:
                try:
                    resp = await client.post(url, json=body, headers=req_headers)
                    http_status = int(resp.status_code)
                    raw_text = resp.text if isinstance(getattr(resp, "text", None), str) else ""
                    if http_status >= 400:
                        err_code = f"HTTP_{http_status}"
                        err_body = raw_text[:2048]
                    else:
                        ok_json, p_tok, out_tok, j_err = parse_non_stream_json_response(endpoint_path, raw_text)
                        if not ok_json:
                            err_code = j_err
                        else:
                            now_t = now_mono()
                            first_token_t = now_t
                            first_token_ts_ns = now_ns()
                            token_times.append(now_t)
                            finish_reason = "stop"
                            usage = {"prompt_tokens": p_tok or req.prompt_tokens_est, "completion_tokens": out_tok}
                except Exception as exc:
                    http_status = 0
                    err_code = type(exc).__name__
            else:
                try:
                    async with client.stream("POST", url, json=body, headers=req_headers) as resp:
                        http_status = resp.status_code
                        if http_status >= 400:
                            err_code = f"HTTP_{http_status}"
                            if (injected_so and http_status in (400, 422)) or (
                                injected_dp and http_status in (400, 409, 422, 503)
                            ):
                                aread = getattr(resp, "aread", None)
                                if callable(aread):
                                    try:
                                        raw_err = await aread()
                                        err_body = (
                                            raw_err[:2048].decode("utf-8", errors="replace")
                                            if isinstance(raw_err, (bytes, bytearray))
                                            else str(raw_err)[:2048]
                                        )
                                    except Exception:
                                        err_body = ""
                                elif hasattr(resp, "error_body"):
                                    err_body = str(resp.error_body or "")[:2048]
                        else:
                            async for raw_line in resp.aiter_lines():
                                if stop_ev.is_set():
                                    err_code = "ABORTED"
                                    break
                                frame = parse_sse_frame(raw_line)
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
                                    now_t = now_mono()
                                    if first_token_t is None:
                                        first_token_t = now_t
                                        first_token_ts_ns = now_ns()
                                    token_times.append(now_t)
                                if frame.finish_reason:
                                    finish_reason = frame.finish_reason
                            if stop_ev.is_set():
                                err_code = err_code or "ABORTED"
                except Exception as exc:
                    http_status = 0
                    err_code = type(exc).__name__
            elapsed_ms = (now_mono() - t_start) * 1000.0

            if (
                injected_so
                and not retried_without_stream_options
                and not stop_ev.is_set()
                and is_stream_options_rejection(http_status, err_body)
            ):
                so_state["disabled"] = True
                so_state["fallback_count"] = int(so_state.get("fallback_count", 0)) + 1
                retried_without_stream_options = True
                continue
            outcome = executor.on_response(
                routed,
                http_status=http_status,
                error_body=err_body,
                elapsed_ms=elapsed_ms,
                track=record_routing,
            )
            if (
                outcome.action in ("retry_dp_fallback", "retry_url_fallback")
                and outcome.retry_attempt is not None
            ):
                routed = outcome.retry_attempt
                retried_without_stream_options = False
                continue
            if outcome.action == "aborted":
                stop_ev.set()
                raise RoutingAbortedError(
                    "strict DP routing rejection abort threshold reached",
                    shard_metrics=executor.shard_metrics(),
                )
            break

        final_tool_calls = ordered_tool_calls(tool_call_acc)
        tr = finalize_trace(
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
            scheduled_start_ns=scheduled_start_ns,
            dispatch_start_ns=first_dispatch_ns,
            scheduled_mono=scheduled_mono,
            first_dispatch_mono=first_dispatch_mono,
            t_end_override=now_mono(),
            ts_end_override=now_ns(),
        )
        usage_tokens = usage_completion_tokens(usage)
        reasoning_tokens = usage_reasoning_tokens(usage)
        if reasoning_tokens is None:
            reasoning_tokens = reasoning_deltas if usage_tokens is None else 0
        last_res = (tr, reasoning_tokens)
        if attempt < max_retry and not stop_ev.is_set() and is_retryable_failure(http_status, err_code):
            await sleep_fn(backoff_fn(attempt))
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
        return last_res
    assert last_res is not None
    return last_res


async def execute_httpx(
    planned: list[PlannedRequest],
    *,
    httpx2_mod: Any,
    spec: StageSpec,
    stop_ev: threading.Event,
    captured_responses: dict[str, str] | None = None,
    progress_cb: ProgressCallback | None = None,
    trace_writer: StreamingTraceWriter | None = None,
    checkpoint_store: SoakCheckpointStore | None = None,
    prepared_routing: PreparedRouting | None = None,
    shard_context: ShardRoutingContext | None = None,
    retry_backoff_fn: Any = None,
    mono_clock: Any = None,
    wall_ns_clock: Any = None,
    async_sleep: Any = None,
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Execute planned requests asynchronously using the provided ``httpx2`` module."""
    now_mono = mono_clock or time.monotonic
    now_ns = wall_ns_clock or time.time_ns
    sleep_fn = async_sleep or asyncio.sleep
    prepared = prepared_routing or prepare_runtime_executor(spec, planned, shard_context=shard_context)
    executor = prepared.executor
    extra = spec.extra_params
    conc = 1 if bool(extra.get("single_stream")) else max(1, spec.concurrency)
    ctx = init_execution_context(
        planned,
        spec=spec,
        checkpoint_store=checkpoint_store,
        default_timeout_sec=300.0,
        routing_policy=prepared.policy,
    )
    schedule = build_open_loop_schedule(spec)
    ol_cap, _ = resolve_open_loop_max_in_flight(spec) if schedule is not None else (conc, "closed_loop")
    conn_target = max(conc, ol_cap)
    soft_fd = int(check_open_file_limit().get("soft", -1) or -1)
    fd_conn_cap = max(32, soft_fd - 64) if soft_fd > 0 else 32_768
    max_conn = (
        min(max(conn_target + 64, min(256, fd_conn_cap)), fd_conn_cap)
        if conn_target <= fd_conn_cap
        else conn_target
    )
    max_keepalive = max(16, min(conn_target, max_conn, 1024))
    measure_lag = should_measure_event_loop_lag(spec)
    timeout = httpx2_mod.Timeout(connect=15.0, read=ctx.read_timeout, write=30.0, pool=30.0)
    limits = httpx2_mod.Limits(
        max_connections=max_conn,
        max_keepalive_connections=max_keepalive,
    )
    raw_slo_ttft = extra.get("slo_ttft_ms")
    raw_slo_tpot = extra.get("slo_tpot_ms")
    slo_ttft_opt = float(raw_slo_ttft) if raw_slo_ttft is not None and str(raw_slo_ttft).strip() != "" else None
    slo_tpot_opt = float(raw_slo_tpot) if raw_slo_tpot is not None and str(raw_slo_tpot).strip() != "" else None
    acc = LiveAccumulator(
        total_est=len(planned),
        duration_sec=ctx.duration_sec,
        window_sec=ctx.window_sec,
        progress_cb=progress_cb,
        prior_elapsed_sec=0.0,
        enable_soak=ctx.soak_enabled,
        slo_ttft_ms=slo_ttft_opt,
        slo_tpot_ms=slo_tpot_opt,
    )
    collected: list[RequestTraceRecord] = []
    reasoning_toks = 0
    total_comp_toks = 0
    token_lock = threading.Lock()
    cp_io_lock = asyncio.Lock()
    stream_options_state: dict[str, Any] = {"disabled": False, "fallback_count": 0}
    idx_box = [ctx.soak_state.start_seq]
    deadline = (now_mono() + ctx.soak_state.remaining_duration_sec) if ctx.duration_sec > 0 else 0.0
    local_stop = threading.Event()
    lag_summary: dict[str, Any] | None = None
    open_loop_pacing: dict[str, Any] | None = None
    ol_collector = OpenLoopPacingCollector() if schedule is not None else None

    async def _maybe_save_checkpoint(*, force: bool = False, last_req_id: str = "") -> None:
        payload = ctx.soak_state.prepare_checkpoint_payload(acc=acc, force=force, last_req_id=last_req_id)
        if payload is not None and checkpoint_store is not None:
            async with cp_io_lock:
                await asyncio.to_thread(checkpoint_store.save, payload)

    warmup_sec = 0.0
    prefix_prime_sec = 0.0
    prefix_prime_ok = 0
    measurement_wall_sec: float | None = None
    if not ctx.soak_state.already_completed:
        async with httpx2_mod.AsyncClient(timeout=timeout, limits=limits) as client:
            if ctx.warmup_reqs:
                warmup_started = now_mono()
                warmup_sem = asyncio.Semaphore(conc)

                async def _warmup_one(w_idx: int, w: PlannedRequest) -> None:
                    async with warmup_sem:
                        await send_one_httpx(
                            client,
                            w,
                            ctx.headers,
                            stop_ev=stop_ev,
                            captured_responses=None,
                            max_retry=0,
                            extra_params=extra,
                            stream_options_state=stream_options_state,
                            executor=executor,
                            record_routing=False,
                            probe_seq=w_idx,
                            retry_backoff_fn=retry_backoff_fn,
                            mono_clock=now_mono,
                            wall_ns_clock=now_ns,
                        )

                await asyncio.gather(*(_warmup_one(i, w) for i, w in enumerate(ctx.warmup_reqs)))
                warmup_sec = max(0.0, now_mono() - warmup_started)
            if ctx.prefix_prime_reqs and not stop_ev.is_set():
                prime_started = now_mono()
                for p_idx, p_req in enumerate(ctx.prefix_prime_reqs):
                    if stop_ev.is_set():
                        break
                    p_seq = int(p_req.extra.get("probe_seq", p_idx)) if isinstance(p_req.extra, dict) else p_idx
                    p_tr, _ = await send_one_httpx(
                        client,
                        p_req,
                        ctx.headers,
                        stop_ev=stop_ev,
                        captured_responses=None,
                        max_retry=0,
                        extra_params=extra,
                        stream_options_state=stream_options_state,
                        executor=executor,
                        record_routing=False,
                        probe_seq=p_seq,
                        retry_backoff_fn=retry_backoff_fn,
                        mono_clock=now_mono,
                        wall_ns_clock=now_ns,
                    )
                    if not p_tr.error_code and 200 <= p_tr.http_status < 300:
                        prefix_prime_ok += 1
                prefix_prime_sec = max(0.0, now_mono() - prime_started)
            measurement_started = now_mono()
            measurement_started_ns = now_ns()
            if ctx.duration_sec > 0:
                deadline = measurement_started + ctx.soak_state.remaining_duration_sec
            acc.t0 = measurement_started
            use_dual = (
                ctx.duration_sec <= 0
                and conc > 1
                and not bool(extra.get("single_stream"))
                and has_dual_streams(planned)
            )
            use_causal = (not use_dual) and ctx.duration_sec <= 0 and has_causal_groups(planned)
            use_true_open_loop = (schedule is not None) and (not use_dual) and (not use_causal)

            async def _dispatch_one(
                seq: int,
                req: PlannedRequest,
                *,
                scheduled_start_ns: int | None = None,
                scheduled_mono: float | None = None,
                skip_pacer: bool = False,
            ) -> bool:
                nonlocal reasoning_toks, total_comp_toks
                if not skip_pacer and schedule is not None:
                    sched_m, sched_n = schedule.reserve_slot(measurement_started, measurement_started_ns)
                    scheduled_mono = sched_m
                    scheduled_start_ns = sched_n
                    delay = sched_m - now_mono()
                    if delay > 0:
                        await sleep_fn(delay)
                if stop_ev.is_set() or local_stop.is_set():
                    return False
                pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0)
                if pause_ms > 0 and req.turn_idx > 0:
                    await sleep_fn(min(pause_ms, 5000) / 1000.0)
                with acc.lock:
                    acc.in_flight += 1
                try:
                    tr, r_tok = await send_one_httpx(
                        client,
                        req,
                        ctx.headers,
                        stop_ev=stop_ev,
                        captured_responses=captured_responses,
                        max_retry=ctx.max_retry,
                        extra_params=extra,
                        stream_options_state=stream_options_state,
                        executor=executor,
                        retry_backoff_fn=retry_backoff_fn,
                        scheduled_start_ns=scheduled_start_ns,
                        scheduled_mono=scheduled_mono,
                        mono_clock=now_mono,
                        wall_ns_clock=now_ns,
                        async_sleep=sleep_fn,
                    )
                finally:
                    with acc.lock:
                        acc.in_flight = max(0, acc.in_flight - 1)
                with token_lock:
                    reasoning_toks += r_tok
                    total_comp_toks += tr.completion_tokens
                acc.record(tr)
                if use_true_open_loop and ol_collector is not None:
                    ol_collector.record(tr)
                ctx.soak_state.mark_seq_done(seq)
                if trace_writer is not None:
                    trace_writer.append(tr)
                elif len(collected) < MAX_IN_MEMORY_TRACES:
                    collected.append(tr)
                await _maybe_save_checkpoint(force=False, last_req_id=req.req_id)
                if ctx.cb is not None:
                    if not tr.error_code and 200 <= tr.http_status < 300:
                        ctx.cb.record_success()
                    elif tr.error_code != "ABORTED" and ctx.cb.record_failure():
                        local_stop.set()
                        stop_ev.set()
                        return False
                return True

            async def _worker() -> None:
                while not stop_ev.is_set() and not local_stop.is_set():
                    if ctx.duration_sec > 0:
                        if now_mono() >= deadline or not planned:
                            break
                        seq = idx_box[0]
                        idx_box[0] += 1
                        req = clone_for_cycle(planned[seq % len(planned)], seq // len(planned))
                    else:
                        seq = idx_box[0]
                        if seq >= len(planned):
                            break
                        idx_box[0] += 1
                        req = planned[seq]
                    if not await _dispatch_one(seq, req):
                        break

            lag_monitor = (
                EventLoopLagMonitor(
                    interval_sec=float(extra.get("event_loop_lag_interval_sec", 0.02) or 0.02)
                )
                if measure_lag
                else None
            )
            if lag_monitor is not None:
                lag_monitor.start()
            ol_stats: dict[str, Any] | None = None
            try:
                if use_true_open_loop and schedule is not None:
                    ol_stats = await execute_open_loop_httpx(
                        planned,
                        spec=spec,
                        schedule=schedule,
                        start_seq=ctx.soak_state.start_seq,
                        duration_sec=ctx.duration_sec,
                        remaining_duration_sec=ctx.soak_state.remaining_duration_sec,
                        stop_ev=stop_ev,
                        local_stop=local_stop,
                        dispatch_fn=lambda s, r, sns, sm: _dispatch_one(
                            s,
                            r,
                            scheduled_start_ns=sns,
                            scheduled_mono=sm,
                            skip_pacer=True,
                        ),
                        mono_clock=now_mono,
                        wall_ns_clock=now_ns,
                        async_sleep=sleep_fn,
                    )
                elif use_dual:
                    bg_items, burst_items = split_dual_streams(planned)
                    burst_interval = max(0.0, float(extra.get("burst_interval_sec", 0.05) or 0.0))
                    bg_conc = max(1, conc - 1) if conc > 1 else 1
                    bg_idx = [0]

                    async def _bg_worker() -> None:
                        while not stop_ev.is_set() and not local_stop.is_set():
                            cur = bg_idx[0]
                            if cur >= len(bg_items):
                                break
                            bg_idx[0] += 1
                            seq, req = bg_items[cur]
                            if not await _dispatch_one(seq, req):
                                break

                    async def _burst_stream() -> None:
                        for b_pos, (seq, req) in enumerate(burst_items):
                            if stop_ev.is_set() or local_stop.is_set():
                                break
                            if b_pos > 0 and burst_interval > 0:
                                await sleep_fn(burst_interval)
                            if not await _dispatch_one(seq, req):
                                break

                    await asyncio.gather(
                        _burst_stream(),
                        *(_bg_worker() for _ in range(min(bg_conc, max(1, len(bg_items))))),
                    )
                elif use_causal:
                    barrier_items, post_items = split_root_barrier_requests(planned)
                    for b_seq, b_req in barrier_items:
                        if not await _dispatch_one(b_seq, b_req):
                            break
                    causal_target = [req for _seq, req in post_items]
                    group_order, group_queues = build_causal_queues(causal_target)
                    ready_q: asyncio.Queue[str | None] = asyncio.Queue()
                    for gkey in group_order:
                        ready_q.put_nowait(gkey)
                    worker_n = max(1, min(conc, len(group_order))) if group_order else 0
                    remaining = [len(causal_target)]

                    def _signal_done() -> None:
                        for _ in range(worker_n):
                            ready_q.put_nowait(None)

                    drain_contiguous = conc <= 1 or bool((spec.extra_params or {}).get("single_stream"))

                    async def _causal_worker() -> None:
                        while not stop_ev.is_set() and not local_stop.is_set():
                            if remaining[0] <= 0:
                                break
                            try:
                                gkey = await asyncio.wait_for(ready_q.get(), timeout=0.2)
                            except asyncio.TimeoutError:
                                continue
                            if gkey is None:
                                break
                            q = group_queues[gkey]
                            while q and not stop_ev.is_set() and not local_stop.is_set():
                                seq, req = q.popleft()
                                ok_cont = await _dispatch_one(seq, req)
                                remaining[0] -= 1
                                if not ok_cont or stop_ev.is_set() or local_stop.is_set() or remaining[0] <= 0:
                                    _signal_done()
                                    return
                                if not drain_contiguous:
                                    if q:
                                        ready_q.put_nowait(gkey)
                                    break

                    if worker_n > 0:
                        await asyncio.gather(*(_causal_worker() for _ in range(worker_n)))
                else:
                    worker_n = max(1, min(conc, len(planned) if ctx.duration_sec <= 0 else conc))
                    await asyncio.gather(*(_worker() for _ in range(worker_n)))
            finally:
                measurement_wall_sec = max(0.0, now_mono() - measurement_started)
                if lag_monitor is not None:
                    lag_summary = await lag_monitor.stop()
            if ol_stats is not None and schedule is not None:
                pacing_traces = collected
                open_loop_pacing = summarize_open_loop_pacing(
                    target_rps=schedule.rate_rps,
                    traces=pacing_traces,
                    dispatched_count=int(ol_stats["dispatched_count"]),
                    scheduled_span_sec=float(ol_stats["scheduled_span_sec"]),
                    dispatch_span_sec=float(ol_stats["dispatch_span_sec"]),
                    duration_sec=ctx.soak_state.remaining_duration_sec if ctx.duration_sec > 0 else 0.0,
                    measurement_wall_sec=measurement_wall_sec or 0.0,
                    open_loop_max_in_flight=int(ol_stats["open_loop_max_in_flight"]),
                    in_flight_policy=str(ol_stats["in_flight_policy"]),
                    max_in_flight_observed=int(ol_stats["max_in_flight_observed"]),
                    throttled_request_count=int(ol_stats["throttled_request_count"]),
                    collector=ol_collector,
                )

        await _maybe_save_checkpoint(force=True)

    meta = finalize_execution_meta(
        transport="httpx_async",
        ctx=ctx,
        prepared=prepared,
        warmup_sec=warmup_sec,
        measurement_wall_sec=measurement_wall_sec,
        stream_options_fallback_count=int(stream_options_state["fallback_count"]),
        total_comp_tokens=total_comp_toks,
        reasoning_tokens=reasoning_toks,
        acc=acc,
        include_zero_warmup=True,
        lag_summary=lag_summary,
        prefix_prime_sec=prefix_prime_sec,
        prefix_prime_ok_count=prefix_prime_ok if ctx.prefix_prime_reqs else None,
        aborted=stop_ev.is_set(),
        open_loop_pacing=open_loop_pacing,
        collected_count=len(collected) if trace_writer is None else None,
    )
    if stop_ev.is_set() and not (ctx.cb and ctx.cb.tripped) and ctx.duration_sec <= 0:
        seen_ids = {t.req_id for t in collected}
        for r in planned:
            if r.req_id not in seen_ids:
                collected.append(aborted_trace(r))
    return collected, meta
