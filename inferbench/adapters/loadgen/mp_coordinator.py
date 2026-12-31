"""Multiprocess open-loop/duration shard coordinator, barrier sync, and cross-shard merge (Issue #221)."""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from inferbench.adapters.loadgen.dp_shard_coordinator import (
    build_multiprocess_shard_tasks,
    collect_shard_pool_results,
    merge_multiprocess_shard_results,
    unpack_shard_context,
)
from inferbench.adapters.loadgen.open_loop_scheduler import (
    merge_shard_open_loop_pacing,
    precompute_open_loop_offsets,
)
from inferbench.adapters.loadgen.resilience import (
    SoakCheckpointStore,
    StreamingTraceWriter,
    retry_backoff_sec,
)
from inferbench.adapters.loadgen.soak_runtime import should_enable_soak_mode
from inferbench.adapters.loadgen.steady_state_stream import TimeBucketSteadyStateAggregator
from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.domain.routing_policy import ShardRoutingContext, compute_dp_rank

if TYPE_CHECKING:
    from inferbench.adapters.loadgen.runtime_routing import PreparedRouting
    from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator
    from inferbench.adapters.loadgen.transport_common import PlannedRequest, ProgressCallback

_MP_BARRIER_LEAD_NS = 35_000_000  # 35ms shared start barrier across child processes
_ACC_RESERVOIR_ATTRS = (
    "ttfts", "tpots", "itls", "e2es", "prefill_tps", "prompt_tokens_res",
    "usage_prompt_tokens_res", "comp_tokens_res", "cold_ttfts", "warm_ttfts",
)


def _make_prefix_prime_probe(req: PlannedRequest, probe_idx: int) -> PlannedRequest:
    from inferbench.adapters.loadgen.transport_common import PlannedRequest as _PR

    extra = req.extra if isinstance(req.extra, dict) else {}
    payload = copy.deepcopy(req.payload)
    prime_chars = int(extra.get("prefix_prime_chars", 0) or 0)
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        orig = str(messages[0].get("content") or "")
        prefix_text = orig[:prime_chars] if prime_chars > 0 else orig
        messages[0]["content"] = f"{prefix_text}\n\n# Prefix Cache Prime\nAcknowledge readiness."
    elif isinstance(payload.get("prompt"), str):
        orig = str(payload["prompt"])
        prefix_text = orig[:prime_chars] if prime_chars > 0 else orig
        payload["prompt"] = f"{prefix_text}\n\n# Prefix Cache Prime\nAcknowledge readiness."
    payload["max_tokens"] = min(16, max(1, int(payload.get("max_tokens") or 16)))
    return _PR(
        req_id=f"{req.req_id}__prefix_prime_{probe_idx}",
        template_id=req.template_id,
        worker_url=req.worker_url,
        payload=payload,
        prompt_tokens_est=max(1, prime_chars // 4) if prime_chars > 0 else req.prompt_tokens_est,
        user_id=req.user_id,
        turn_idx=0,
        is_cold=True,
        extra={"prefix_prime_probe": True, "probe_seq": probe_idx},
    )


def build_prefix_prime_requests(
    planned: list[PlannedRequest],
    *,
    routing_policy: Any = None,
) -> list[PlannedRequest]:
    """Build serial shared-prefix prime barrier requests covering target URLs and active DP ranks."""
    injects_dp = bool(getattr(routing_policy, "injects_dp_rank", False))
    dp_size = max(1, int(getattr(routing_policy, "effective_dp_size", 1) or 1)) if injects_dp else 1
    routing_mode = str(getattr(routing_policy, "routing_mode", "") or "").strip().lower()
    primes: list[PlannedRequest] = []

    if dp_size > 1 and routing_mode == "round_robin":
        by_url: dict[str, list[PlannedRequest]] = {}
        for req in planned:
            req_ex = getattr(req, "extra", None)
            if isinstance(req_ex, dict) and req_ex.get("prefix_prime_barrier") is True:
                by_url.setdefault(str(getattr(req, "worker_url", "") or ""), []).append(req)
        for candidates in by_url.values():
            for rank_idx in range(min(dp_size, len(candidates))):
                primes.append(_make_prefix_prime_probe(candidates[rank_idx], len(primes)))
        return primes

    seen_targets: set[tuple[str, int]] = set()
    for idx, req in enumerate(planned):
        req_ex = getattr(req, "extra", None)
        if not (isinstance(req_ex, dict) and req_ex.get("prefix_prime_barrier") is True):
            continue
        url_key = str(req.worker_url or "")
        session_key = str(req.user_id or "").strip()
        rank_key = (compute_dp_rank(session_key, dp_size) if session_key else (idx % dp_size)) if dp_size > 1 else 0
        if (url_key, rank_key) not in seen_targets:
            seen_targets.add((url_key, rank_key))
            primes.append(_make_prefix_prime_probe(req, len(primes)))
    return primes


def run_pre_pool_prefix_primes(
    prime_reqs: list[PlannedRequest],
    *,
    spec: StageSpec,
    stop_ev: threading.Event,
    prepared: PreparedRouting,
    httpx2_mod: Any,
    send_one_httpx_fn: Callable[..., Any],
    execute_urllib_fn: Callable[..., Any],
) -> tuple[float, int]:
    """Execute shared-prefix prime barrier probes serially in the parent process before spawning shards."""
    if not prime_reqs or stop_ev.is_set():
        return 0.0, 0
    extra = spec.extra_params or {}
    api_key = str(extra.get("api_key") or "").strip()
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {api_key}"} if api_key else {})}
    started = time.monotonic()
    if httpx2_mod is not None:
        timeout_sec = float(extra.get("request_timeout_sec", 300.0))
        read_timeout = float(extra.get("read_timeout_sec", min(timeout_sec, 120.0)))
        timeout = httpx2_mod.Timeout(connect=15.0, read=read_timeout, write=30.0, pool=30.0)
        limits = httpx2_mod.Limits(max_connections=16, max_keepalive_connections=8)
        so_state: dict[str, Any] = {"disabled": False, "fallback_count": 0}

        async def _serial_primes() -> int:
            ok_local = 0
            async with httpx2_mod.AsyncClient(timeout=timeout, limits=limits) as client:
                for p_idx, p_req in enumerate(prime_reqs):
                    if stop_ev.is_set():
                        break
                    p_seq = int(p_req.extra.get("probe_seq", p_idx)) if isinstance(p_req.extra, dict) else p_idx
                    tr, _ = await send_one_httpx_fn(
                        client, p_req, headers, stop_ev=stop_ev, captured_responses=None,
                        max_retry=0, extra_params=dict(extra), stream_options_state=so_state,
                        executor=prepared.executor, record_routing=False, probe_seq=p_seq,
                        retry_backoff_fn=retry_backoff_sec,
                    )
                    if not tr.error_code and 200 <= tr.http_status < 300:
                        ok_local += 1
            return ok_local

        ok_count = asyncio.run(_serial_primes())
    else:
        prime_spec = replace(
            spec, concurrency=1, num_requests=len(prime_reqs),
            extra_params={
                **dict(extra), "single_stream": True, "warmup_requests": 0,
                "prefix_prime_barrier": False, "duration_sec": 0, "request_rate": 0,
            },
        )
        with ThreadPoolExecutor(max_workers=1) as pexec:
            p_traces, _ = pexec.submit(
                execute_urllib_fn, prime_reqs, spec=prime_spec, stop_ev=stop_ev,
                prepared_routing=prepared, retry_backoff_fn=retry_backoff_sec,
            ).result()
        ok_count = sum(1 for tr in p_traces if not tr.error_code and 200 <= tr.http_status < 300)
    return max(0.0, time.monotonic() - started), ok_count


def pack_live_accumulator(acc: LiveAccumulator) -> dict[str, Any]:
    """Serialize a child-process ``LiveAccumulator`` without pickling ``threading.Lock``."""
    out: dict[str, Any] = {
        "count": acc.count, "ok_count": acc.ok_count, "error_count": acc.error_count,
        "total_out_tokens": acc.total_out_tokens, "total_e2e_ms": acc.total_e2e_ms,
        "usage_token_count": acc.usage_token_count, "chunk_fallback_count": acc.chunk_fallback_count,
        "prompt_usage_count": acc.prompt_usage_count, "prompt_estimated_count": acc.prompt_estimated_count,
        "tpot_bases": sorted(acc.tpot_bases), "itl_bases": sorted(acc.itl_bases),
        "finish_length": acc.finish_length, "empty_content": acc.empty_content,
        "tag_leak": acc.tag_leak, "ttft_gt_120s": acc.ttft_gt_120s,
        "slo_compliant_count": acc.slo_compliant_count,
        "slo_has_scheduled_ttft": acc.slo_has_scheduled_ttft,
        "first_trace_start_ns": acc.first_trace_start_ns,
        "last_trace_end_ns": acc.last_trace_end_ns,
        "steady_buckets": acc.steady_buckets.to_dict() if acc.steady_buckets is not None else None,
    }
    for attr in _ACC_RESERVOIR_ATTRS:
        out[attr] = list(getattr(acc, attr).values)
    return out


def merge_packed_live_accumulators(payloads: Sequence[Mapping[str, Any]]) -> LiveAccumulator | None:
    """Reconstruct one parent ``LiveAccumulator`` from packed multiprocess shard accumulators."""
    from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator

    valid = [p for p in payloads if isinstance(p, Mapping)]
    if not valid:
        return None
    merged = LiveAccumulator(
        total_est=sum(int(p.get("count") or 0) for p in valid),
        duration_sec=0.0, window_sec=60.0, progress_cb=None,
        enable_soak=False, enable_steady_state=False,
    )
    sb_dicts: list[Mapping[str, Any]] = []
    int_fields = (
        "count", "ok_count", "error_count", "total_out_tokens", "usage_token_count",
        "chunk_fallback_count", "prompt_usage_count", "prompt_estimated_count",
        "finish_length", "empty_content", "tag_leak", "ttft_gt_120s", "slo_compliant_count",
    )
    for p in valid:
        for k in int_fields:
            setattr(merged, k, getattr(merged, k) + int(p.get(k) or 0))
        merged.total_e2e_ms += float(p.get("total_e2e_ms") or 0.0)
        merged.tpot_bases.update(str(x) for x in (p.get("tpot_bases") or ()))
        merged.itl_bases.update(str(x) for x in (p.get("itl_bases") or ()))
        merged.slo_has_scheduled_ttft = merged.slo_has_scheduled_ttft or bool(p.get("slo_has_scheduled_ttft"))
        s_ns, e_ns = p.get("first_trace_start_ns"), p.get("last_trace_end_ns")
        if s_ns is not None and (merged.first_trace_start_ns is None or int(s_ns) < merged.first_trace_start_ns):
            merged.first_trace_start_ns = int(s_ns)
        if e_ns is not None and (merged.last_trace_end_ns is None or int(e_ns) > merged.last_trace_end_ns):
            merged.last_trace_end_ns = int(e_ns)
        for attr in _ACC_RESERVOIR_ATTRS:
            res = getattr(merged, attr)
            for v in p.get(attr) or ():
                res.add(float(v))
        if isinstance(p.get("steady_buckets"), Mapping):
            sb_dicts.append(p["steady_buckets"])
    merged.steady_buckets = TimeBucketSteadyStateAggregator.merge_from_dicts(sb_dicts)
    return merged


def evaluate_multiprocess_eligibility(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    raw_workers: int,
    stop_ev: threading.Event,
    captured_responses: dict[str, str] | None,
    trace_writer: StreamingTraceWriter | None,
    checkpoint_store: SoakCheckpointStore | None,
) -> tuple[bool, int, list[str]]:
    """Evaluate whether a stage can run across multiple GIL-free worker processes."""
    from inferbench.adapters.loadgen.transport_common import has_causal_groups, has_dual_streams

    extra = getattr(spec, "extra_params", None) or {}
    conc_val = int(getattr(spec, "concurrency", 0) or 0)
    duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
    request_rate = max(0.0, float(extra.get("request_rate", 0.0) or 0.0))
    single_stream = bool(extra.get("single_stream"))
    soak_enabled = should_enable_soak_mode(spec, resolved_profile=str(getattr(spec, "profile", "") or ""))
    has_soak_io = (soak_enabled and duration_sec > 0) or trace_writer is not None or checkpoint_store is not None
    is_dual = duration_sec <= 0 and conc_val > 1 and not single_stream and has_dual_streams(planned)
    is_causal = has_causal_groups(planned)

    conc_cap = raw_workers if (request_rate > 0 and not single_stream) else max(1, conc_val)
    req_cap = raw_workers if duration_sec > 0 else max(1, len(planned))
    workers = min(raw_workers, conc_cap, req_cap)
    reasons = [
        label
        for cond, label in (
            (conc_val <= 1 and request_rate <= 0, "concurrency<=1"),
            (single_stream, "single_stream"),
            ((len(planned) <= 1 and duration_sec <= 0) or not planned, "single_request"),
            (stop_ev.is_set(), "aborted"),
            (captured_responses is not None, "capture_responses"),
            (has_soak_io, "soak_checkpoint"),
            (is_dual, "dual_streams"),
            (is_causal, "causal_groups"),
        )
        if cond
    ]
    return (workers > 1 and not reasons), workers, reasons


def _tag_shard_seed_pool(planned: list[PlannedRequest], shard_id: int) -> list[PlannedRequest]:
    from inferbench.adapters.loadgen.transport_common import PlannedRequest as _PR

    if not planned:
        return []
    rot = shard_id % len(planned)
    return [
        _PR(
            req_id=f"{r.req_id}_s{shard_id}", template_id=r.template_id,
            worker_url=r.worker_url, payload=r.payload, prompt_tokens_est=r.prompt_tokens_est,
            user_id=f"{r.user_id}_s{shard_id}" if r.user_id else "",
            turn_idx=r.turn_idx, is_cold=r.is_cold, extra=r.extra, causal_group_key="",
        )
        for r in (planned[rot:] + planned[:rot])
    ]


def plan_multiprocess_shards(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    workers: int,
    max_in_memory_traces: int,
) -> tuple[list[list[PlannedRequest]], str, list[dict[str, Any]]]:
    """Build per-shard request chunks, partition label, and extra_params overrides."""
    from inferbench.adapters.loadgen.transport_common import partition_requests_lpt

    extra = spec.extra_params or {}
    duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
    request_rate = max(0.0, float(extra.get("request_rate", 0.0) or 0.0))
    base_seed = int(extra.get("seed", 42) or 42)
    burst_every = int(extra.get("burst_every", 0) or 0)
    burstiness = float(extra.get("burstiness", 1.0) or 1.0)

    if request_rate <= 0 and duration_sec <= 0:
        chunks, strategy = partition_requests_lpt(planned, workers)
        num_shards = max(1, len(chunks))
        mem_base, mem_rem = divmod(max(1, max_in_memory_traces), num_shards)
        overrides = [
            {
                "warmup_requests": 0,
                "prefix_prime_barrier": False,
                "_max_in_memory_traces": max(1, mem_base + (1 if sid < mem_rem else 0)),
            }
            for sid in range(num_shards)
        ]
        return chunks, strategy, overrides

    t0_epoch_ns = time.time_ns() + _MP_BARRIER_LEAD_NS
    deadline_epoch_ns = (
        t0_epoch_ns + int(round(duration_sec * 1_000_000_000.0)) if duration_sec > 0 else None
    )
    if duration_sec <= 0:
        num_shards = max(1, min(workers, len(planned)))
        offsets = precompute_open_loop_offsets(spec, len(planned))
        chunks = [[] for _ in range(num_shards)]
        shard_offsets: list[list[float]] = [[] for _ in range(num_shards)]
        for seq, (req, off) in enumerate(zip(planned, offsets, strict=False)):
            sid = seq % num_shards
            chunks[sid].append(req)
            shard_offsets[sid].append(off)
        strategy = "open_loop_precomputed_rr"
    else:
        num_shards = max(1, workers)
        chunks = [_tag_shard_seed_pool(planned, sid) for sid in range(num_shards)]
        shard_offsets = []
        strategy = (
            "duration_cycled"
            if request_rate <= 0
            else ("poisson_superposition" if (abs(burstiness - 1.0) < 1e-6 and burst_every <= 0) else "open_loop_strided")
        )

    mem_base, mem_rem = divmod(max(1, max_in_memory_traces), num_shards)
    raw_ol_cap = extra.get("open_loop_max_in_flight")
    explicit_ol_total = max(1, int(raw_ol_cap)) if (raw_ol_cap is not None and str(raw_ol_cap).strip() != "") else None
    ol_base, ol_rem = divmod(explicit_ol_total, num_shards) if explicit_ol_total is not None else (0, 0)

    overrides = []
    for sid in range(num_shards):
        ov: dict[str, Any] = {
            "warmup_requests": 0,
            "prefix_prime_barrier": False,
            "_max_in_memory_traces": max(1, mem_base + (1 if sid < mem_rem else 0)),
            "_mp_t0_epoch_ns": t0_epoch_ns,
        }
        if deadline_epoch_ns is not None:
            ov["_mp_deadline_epoch_ns"] = deadline_epoch_ns
        if explicit_ol_total is not None:
            ov["open_loop_max_in_flight"] = max(1, ol_base + (1 if sid < ol_rem else 0))
        if strategy == "open_loop_precomputed_rr":
            ov["request_rate"] = round(request_rate / num_shards, 6)
            ov["_mp_precomputed_offsets"] = shard_offsets[sid]
        elif strategy == "poisson_superposition":
            ov["request_rate"] = round(request_rate / num_shards, 6)
            ov["seed"] = base_seed + sid * 10007
        elif strategy == "open_loop_strided":
            ov["request_rate"] = request_rate
            ov["seed"] = base_seed
            ov["_mp_shard_id"] = sid
            ov["_mp_shard_stride"] = num_shards
        overrides.append(ov)
    return chunks, strategy, overrides


def execute_shard_worker_entry(
    engine_factory: Callable[[], Any],
    args: tuple[Any, ...],
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Worker implementation converting unpicklable ``_stream_stats`` into pure dict payload."""
    shard, concurrency, timeout_sec, api_key = args[:4]
    measure_lag = False
    shard_context: ShardRoutingContext | None = None
    routing_extra: dict[str, Any] = {}
    for item in args[4:]:
        if isinstance(item, bool):
            measure_lag = item
        elif isinstance(item, ShardRoutingContext):
            shard_context = item
        elif isinstance(item, Mapping):
            if isinstance(item.get("transport_extra"), Mapping):
                routing_extra.update(dict(item["transport_extra"]))
            if "shard_context" in item:
                shard_context = unpack_shard_context(item.get("shard_context"))
            elif "policy" in item and ("shard_id" in item or "sorted_urls" in item):
                shard_context = unpack_shard_context(item)
            for key in ("routing_sensitivity", "routing_resolution_source", "routing_warnings", "routing_legacy"):
                if key in item:
                    routing_extra[key] = item[key]
    engine = engine_factory()
    extra_params: dict[str, Any] = {
        "request_timeout_sec": timeout_sec, "api_key": api_key,
        "worker_processes": 1, "measure_event_loop_lag": measure_lag, **routing_extra,
    }
    if shard_context is not None:
        extra_params["routing_policy"] = shard_context.policy.to_dict()
    spec = StageSpec(
        seq_no=0, stage_name="shard", node_id="", profile="_shard",
        model="", concurrency=max(1, concurrency), extra_params=extra_params,
    )
    traces, meta = engine._execute_single_process(
        shard, spec=spec, stop_ev=threading.Event(), shard_context=shard_context
    )
    stream_acc = meta.pop("_stream_stats", None)
    if stream_acc is not None:
        meta = {**dict(meta), "_packed_stream_stats": pack_live_accumulator(stream_acc)}
    return traces, meta


def execute_multiprocess_stage(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    workers: int,
    stop_ev: threading.Event,
    captured_responses: dict[str, str] | None,
    job_id: str,
    progress_cb: ProgressCallback | None,
    trace_writer: StreamingTraceWriter | None,
    checkpoint_store: SoakCheckpointStore | None,
    prepared: PreparedRouting,
    httpx2_mod: Any,
    pool_cls: Any,
    as_completed_fn: Callable[..., Any],
    worker_fn: Callable[[Any], tuple[list[RequestTraceRecord], dict[str, Any]]],
    run_warmup_fn: Callable[..., float],
    send_one_httpx_fn: Callable[..., Any],
    execute_urllib_fn: Callable[..., Any],
    execute_single_fn: Callable[..., tuple[list[RequestTraceRecord], dict[str, Any]]],
    terminate_pool_fn: Callable[[ProcessPoolExecutor], None],
    register_pool_fn: Callable[[str, ProcessPoolExecutor], None],
    unregister_pool_fn: Callable[[str], None],
    aborted_trace_fn: Callable[[PlannedRequest], RequestTraceRecord],
    max_in_memory_traces: int,
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Run parent warmups/prefix-primes, fan out shards across ``ProcessPoolExecutor``, and merge results."""
    from inferbench.adapters.loadgen.transport_common import build_warmup_requests, parse_optional_bool

    extra = spec.extra_params or {}
    warmup_n = max(0, int(extra.get("warmup_requests", 0) or 0))
    profile_name = str(getattr(spec, "profile", "") or "")
    warmup_reqs = (
        build_warmup_requests(planned, min(warmup_n, len(planned)), use_cache_salt=bool(extra.get("warmup_use_cache_salt", False)))
        if warmup_n > 0 and profile_name not in ("env_probe", "intel") and planned
        else []
    )
    warmup_sec = (
        run_warmup_fn(warmup_reqs, spec=spec, stop_ev=stop_ev, prepared=prepared)
        if warmup_reqs and not stop_ev.is_set()
        else 0.0
    )
    prime_reqs = (
        build_prefix_prime_requests(planned, routing_policy=prepared.policy)
        if profile_name not in ("env_probe", "intel", "cache_cleanup")
        and parse_optional_bool(extra.get("prefix_prime_barrier"), default=True)
        and planned
        else []
    )
    prime_sec, prime_ok = (
        run_pre_pool_prefix_primes(
            prime_reqs, spec=spec, stop_ev=stop_ev, prepared=prepared,
            httpx2_mod=httpx2_mod, send_one_httpx_fn=send_one_httpx_fn, execute_urllib_fn=execute_urllib_fn,
        )
        if prime_reqs and not stop_ev.is_set()
        else (0.0, 0)
    )

    eff_max_mem = max(1, int(extra.get("_max_in_memory_traces", max_in_memory_traces) or max_in_memory_traces))
    chunks, partition_strategy, shard_overrides = plan_multiprocess_shards(
        planned, spec=spec, workers=workers, max_in_memory_traces=eff_max_mem,
    )
    tasks = build_multiprocess_shard_tasks(
        chunks, spec=spec, prepared=prepared,
        default_timeout_sec=300.0 if httpx2_mod is not None else 120.0,
        per_shard_extra=shard_overrides,
    )
    transport = "httpx_multiprocess" if httpx2_mod is not None else "urllib_multiprocess"
    try:
        mp_t0 = time.monotonic()
        with pool_cls(max_workers=len(chunks)) as pool:
            if job_id:
                register_pool_fn(job_id, pool)
            if stop_ev.is_set():
                terminate_pool_fn(pool)
                if hasattr(pool, "shutdown"):
                    pool.shutdown(wait=False, cancel_futures=True)
                return (
                    [aborted_trace_fn(r) for r in planned],
                    {"transport": transport, "worker_processes": len(chunks), "aborted": True},
                )
            results = collect_shard_pool_results(
                pool, tasks, prepared=prepared, worker_fn=worker_fn,
                terminate_pool_fn=terminate_pool_fn, as_completed_fn=as_completed_fn,
            )

        shard_walls = [
            float(m["_measurement_wall_sec"])
            for _t, m in results
            if isinstance(m, Mapping) and m.get("_measurement_wall_sec") is not None
        ]
        eff_wall_sec = max(0.001, max(shard_walls) if shard_walls else (time.monotonic() - mp_t0))
        traces, mp_meta = merge_multiprocess_shard_results(
            results, transport=transport, worker_count=len(chunks),
            partition_strategy=partition_strategy, wall_sec=eff_wall_sec,
            warmup_count=len(warmup_reqs), warmup_sec=warmup_sec, prepared=prepared,
        )
        if prime_reqs:
            total_primes = len(prime_reqs)
            mp_meta["prefix_prime_requests"] = total_primes
            mp_meta["prefix_prime_sec"] = round(prime_sec, 4)
            mp_meta["prefix_prime_ok_count"] = int(prime_ok)
            if int(prime_ok) < total_primes and not stop_ev.is_set():
                mp_meta["prefix_prime_warning"] = (
                    f"Shared-prefix prime barrier incomplete ({int(prime_ok)}/{total_primes} "
                    "succeeded); warm KV prefix cache state is unverified."
                )

        request_rate = max(0.0, float(extra.get("request_rate", 0.0) or 0.0))
        duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
        if request_rate > 0:
            shard_pacings = [m["open_loop_pacing"] for _t, m in results if isinstance(m, Mapping) and isinstance(m.get("open_loop_pacing"), Mapping)]
            shard_collectors = [m["_ol_collector_shard"] for _t, m in results if isinstance(m, Mapping) and isinstance(m.get("_ol_collector_shard"), Mapping)]
            merged_pacing = merge_shard_open_loop_pacing(
                shard_pacings, shard_collectors, target_rps=request_rate,
                duration_sec=duration_sec, measurement_wall_sec=eff_wall_sec,
            )
            if merged_pacing is not None:
                mp_meta["open_loop_pacing"] = merged_pacing

        packed_streams = [m["_packed_stream_stats"] for _t, m in results if isinstance(m, Mapping) and isinstance(m.get("_packed_stream_stats"), Mapping)]
        trunc_total = sum(int(m.get("traces_truncated_from_ram", 0) or 0) for _t, m in results if isinstance(m, Mapping))
        if packed_streams and trunc_total > 0:
            merged_acc = merge_packed_live_accumulators(packed_streams)
            if merged_acc is not None:
                mp_meta["_stream_stats"] = merged_acc
                mp_meta["traces_truncated_from_ram"] = trunc_total
        return traces, mp_meta
    except (PermissionError, OSError) as exc:
        fb_extra = dict(spec.extra_params)
        if warmup_reqs:
            fb_extra["warmup_requests"] = 0
        if prime_reqs:
            fb_extra["prefix_prime_barrier"] = False
        fallback_spec = replace(spec, extra_params=fb_extra) if (warmup_reqs or prime_reqs) else spec
        traces, meta = execute_single_fn(
            planned, spec=fallback_spec, stop_ev=stop_ev,
            captured_responses=captured_responses, progress_cb=progress_cb,
            trace_writer=trace_writer, checkpoint_store=checkpoint_store, prepared_routing=prepared,
        )
        meta = {**dict(meta), "worker_processes": 1, "multiprocess_fallback": type(exc).__name__}
        if warmup_reqs:
            meta["warmup_requests"] = len(warmup_reqs)
            meta["warmup_sec"] = round(warmup_sec, 4)
        if prime_reqs:
            meta["prefix_prime_requests"] = len(prime_reqs)
            meta["prefix_prime_sec"] = round(prime_sec, 4)
            meta["prefix_prime_ok_count"] = int(prime_ok)
        return traces, meta
    except Exception:
        if stop_ev.is_set():
            return (
                [aborted_trace_fn(r) for r in planned],
                {"transport": transport, "worker_processes": len(chunks), "aborted": True},
            )
        raise
    finally:
        if job_id:
            unregister_pool_fn(job_id)


__all__ = [
    "build_prefix_prime_requests", "evaluate_multiprocess_eligibility",
    "execute_multiprocess_stage", "execute_shard_worker_entry",
    "merge_packed_live_accumulators", "pack_live_accumulator",
    "plan_multiprocess_shards", "run_pre_pool_prefix_primes",
]
