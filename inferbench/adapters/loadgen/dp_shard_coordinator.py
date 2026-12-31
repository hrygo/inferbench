"""Cross-process shard routing context packing, pre-pool warmup, and parent-side metric merge."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError
from inferbench.adapters.loadgen.resilience import retry_backoff_sec
from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.domain.routing_metrics import (
    DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    DEFAULT_DP_SKEW_RATIO_THRESHOLD,
    evaluate_dp_skew,
    merge_shard_routing_metrics,
)
from inferbench.domain.routing_policy import (
    DPRoutingPolicy,
    ShardRoutingContext,
    normalize_entry_urls,
)

if TYPE_CHECKING:
    from inferbench.adapters.loadgen.runtime_routing import PreparedRouting
    from inferbench.adapters.loadgen.transport_common import PlannedRequest


def build_shard_context(
    policy: DPRoutingPolicy,
    *,
    shard_id: int,
    num_shards: int,
    entry_urls: Sequence[str] = (),
) -> ShardRoutingContext:
    return ShardRoutingContext(
        policy=policy,
        shard_id=max(0, int(shard_id)),
        num_shards=max(1, int(num_shards)),
        sorted_urls=normalize_entry_urls(entry_urls),
    )


def pack_shard_context(ctx: ShardRoutingContext | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if ctx is None:
        return None
    if isinstance(ctx, Mapping):
        return ShardRoutingContext.from_dict(ctx).to_dict()
    return ctx.to_dict()


def unpack_shard_context(raw: ShardRoutingContext | Mapping[str, Any] | None) -> ShardRoutingContext | None:
    if raw is None:
        return None
    if isinstance(raw, ShardRoutingContext):
        return raw
    if isinstance(raw, Mapping):
        return ShardRoutingContext.from_dict(raw)
    return None


def merge_shard_metrics(
    shards: Sequence[Mapping[str, Any]],
    *,
    effective_dp_size: int | None = None,
    min_samples_per_rank: int = DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    ratio_threshold: float = DEFAULT_DP_SKEW_RATIO_THRESHOLD,
) -> dict[str, Any]:
    return merge_shard_routing_metrics(
        shards,
        effective_dp_size=effective_dp_size,
        min_samples_per_rank=min_samples_per_rank,
        ratio_threshold=ratio_threshold,
    )


def aggregate_aborted_shard_metrics(
    shards: Sequence[Mapping[str, Any]],
    *,
    effective_dp_size: int | None = None,
) -> dict[str, Any]:
    """Merge all returned/aborted shards into one terminal failure snapshot."""
    sources = tuple(shards)
    merged = merge_shard_metrics(sources, effective_dp_size=effective_dp_size)
    merged["injected_count"] = sum(int(m.get("injected_count", 0) or 0) for m in sources)
    merged["routed_completed"] = int((merged.get("dp_skew") or {}).get("routed_completed", 0) or 0)
    merged["unrouted_completed"] = sum(int(m.get("unrouted_completed", 0) or 0) for m in sources)
    merged["aborted"] = True
    merged["tainted"] = True
    merged["state"] = "ABORTED"
    return merged


def run_pre_pool_warmup(
    warmup_reqs: list[PlannedRequest],
    *,
    spec: StageSpec,
    stop_ev: threading.Event,
    prepared: PreparedRouting,
    httpx2_mod: Any,
    send_one_httpx_fn: Callable[..., Any],
    execute_urllib_fn: Callable[..., Any],
) -> float:
    """Execute synthetic warmup probes in the parent process and close sockets before spawning shards."""
    if not warmup_reqs or stop_ev.is_set():
        return 0.0
    extra = spec.extra_params or {}
    conc = max(1, min(int(spec.concurrency or 1), len(warmup_reqs)))
    api_key = str(extra.get("api_key") or "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    started = time.monotonic()
    if httpx2_mod is not None:
        timeout_sec = float(extra.get("request_timeout_sec", 300.0))
        read_timeout = float(extra.get("read_timeout_sec", min(timeout_sec, 120.0)))
        timeout = httpx2_mod.Timeout(connect=15.0, read=read_timeout, write=30.0, pool=30.0)
        limits = httpx2_mod.Limits(
            max_connections=max(32, conc + 16),
            max_keepalive_connections=min(conc, 64),
        )
        so_state: dict[str, Any] = {"disabled": False, "fallback_count": 0}

        async def _drain_warmups() -> None:
            sem = asyncio.Semaphore(conc)
            async with httpx2_mod.AsyncClient(timeout=timeout, limits=limits) as client:
                async def _one(idx: int, wreq: PlannedRequest) -> None:
                    async with sem:
                        await send_one_httpx_fn(
                            client,
                            wreq,
                            headers,
                            stop_ev=stop_ev,
                            captured_responses=None,
                            max_retry=0,
                            extra_params=dict(extra),
                            stream_options_state=so_state,
                            executor=prepared.executor,
                            record_routing=False,
                            probe_seq=idx,
                            retry_backoff_fn=retry_backoff_sec,
                        )

                await asyncio.gather(*(_one(i, w) for i, w in enumerate(warmup_reqs)))

        asyncio.run(_drain_warmups())
    else:
        warmup_spec = replace(
            spec,
            concurrency=conc,
            num_requests=len(warmup_reqs),
            extra_params={
                **dict(extra),
                "warmup_requests": 0,
                "prefix_prime_barrier": False,
                "duration_sec": 0,
                "request_rate": 0,
            },
        )
        with ThreadPoolExecutor(max_workers=1) as wexec:
            wexec.submit(
                execute_urllib_fn,
                warmup_reqs,
                spec=warmup_spec,
                stop_ev=stop_ev,
                prepared_routing=prepared,
                retry_backoff_fn=retry_backoff_sec,
            ).result()
    return max(0.0, time.monotonic() - started)


def build_multiprocess_shard_tasks(
    chunks: list[list[PlannedRequest]],
    *,
    spec: StageSpec,
    prepared: PreparedRouting,
    default_timeout_sec: float,
    per_shard_extra: Sequence[Mapping[str, Any]] | None = None,
) -> list[tuple[Any, ...]]:
    """Build picklable worker arguments for each multiprocess shard."""
    from inferbench.adapters.loadgen.transport_common import (
        extract_shard_transport_extra,
        should_measure_event_loop_lag,
    )

    base_conc, rem_conc = divmod(max(1, int(spec.concurrency or 1)), len(chunks))
    shard_concs = [max(1, base_conc + (1 if i < rem_conc else 0)) for i in range(len(chunks))]
    timeout_sec = float(spec.extra_params.get("request_timeout_sec", default_timeout_sec))
    api_key = str(spec.extra_params.get("api_key") or "").strip()
    measure_lag = should_measure_event_loop_lag(spec)
    entry_urls = normalize_entry_urls([str(u) for u in (getattr(spec, "target_urls", ()) or ())])
    num_shards = len(chunks)
    base_extra = extract_shard_transport_extra(spec.extra_params)
    return [
        (
            chunk,
            shard_concs[shard_idx],
            timeout_sec,
            api_key,
            measure_lag,
            {
                "shard_context": pack_shard_context(
                    build_shard_context(
                        prepared.policy,
                        shard_id=shard_idx,
                        num_shards=num_shards,
                        entry_urls=entry_urls,
                    )
                ),
                "routing_sensitivity": prepared.routing_sensitivity,
                "routing_resolution_source": prepared.resolution_source,
                "routing_warnings": list(prepared.warnings),
                "routing_legacy": bool(prepared.legacy),
                "transport_extra": {
                    **base_extra,
                    **(
                        dict(per_shard_extra[shard_idx])
                        if per_shard_extra is not None and shard_idx < len(per_shard_extra)
                        else {}
                    ),
                },
            },
        )
        for shard_idx, chunk in enumerate(chunks)
    ]


def collect_shard_pool_results(
    pool: ProcessPoolExecutor,
    tasks: list[tuple[Any, ...]],
    *,
    prepared: PreparedRouting,
    worker_fn: Callable[[Any], tuple[list[RequestTraceRecord], dict[str, Any]]],
    terminate_pool_fn: Callable[[ProcessPoolExecutor], None],
    as_completed_fn: Callable[..., Any] = as_completed,
) -> list[tuple[list[RequestTraceRecord], dict[str, Any]]]:
    """Collect shard futures while merging partial routing metrics on strict abort."""
    if not hasattr(pool, "submit"):
        return list(pool.map(worker_fn, [task[:4] for task in tasks]))
    futures = [pool.submit(worker_fn, task) for task in tasks]
    results: list[tuple[list[RequestTraceRecord], dict[str, Any]]] = []
    processed_futures: set[int] = set()
    for fut in as_completed_fn(futures):
        try:
            result = fut.result()
        except RoutingAbortedError as exc:
            shard_metrics: list[dict[str, Any]] = []
            for prior_result in results:
                prior_meta = (
                    prior_result[1]
                    if isinstance(prior_result, tuple) and len(prior_result) > 1
                    else {}
                )
                raw_prior = (
                    prior_meta.get("routing_shard_metrics") if isinstance(prior_meta, Mapping) else None
                )
                if isinstance(raw_prior, Mapping):
                    shard_metrics.append(dict(raw_prior))
            for other in futures:
                if (
                    other is fut
                    or id(other) in processed_futures
                    or other.cancelled()
                    or not other.done()
                ):
                    continue
                try:
                    other_result = other.result()
                except RoutingAbortedError as other_exc:
                    if isinstance(other_exc.shard_metrics, Mapping) and other_exc.shard_metrics:
                        shard_metrics.append(dict(other_exc.shard_metrics))
                    continue
                except Exception:
                    continue
                other_meta = (
                    other_result[1]
                    if isinstance(other_result, tuple) and len(other_result) > 1
                    else {}
                )
                raw_metrics = (
                    other_meta.get("routing_shard_metrics") if isinstance(other_meta, Mapping) else None
                )
                if isinstance(raw_metrics, Mapping):
                    shard_metrics.append(dict(raw_metrics))
            if isinstance(exc.shard_metrics, Mapping) and exc.shard_metrics:
                shard_metrics.append(dict(exc.shard_metrics))
            for pending in futures:
                pending.cancel()
            terminate_pool_fn(pool)
            if shard_metrics:
                merged = aggregate_aborted_shard_metrics(
                    shard_metrics,
                    effective_dp_size=prepared.policy.effective_dp_size,
                )
                raise RoutingAbortedError(str(exc), shard_metrics=merged) from exc
            raise
        results.append(result)
        processed_futures.add(id(fut))
    return results


def merge_multiprocess_shard_results(
    results: Sequence[tuple[list[RequestTraceRecord], dict[str, Any]]],
    *,
    transport: str,
    worker_count: int,
    partition_strategy: str,
    wall_sec: float,
    warmup_count: int,
    warmup_sec: float,
    prepared: PreparedRouting,
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Combine per-shard traces, event-loop lag summaries, and DP routing metrics."""
    from inferbench.adapters.loadgen.runtime_routing import attach_routing_metadata
    from inferbench.adapters.loadgen.transport_common import format_client_saturation_warning

    traces: list[RequestTraceRecord] = []
    lag_metas: list[dict[str, Any]] = []
    for shard_traces, shard_meta in results:
        traces.extend(shard_traces)
        if isinstance(shard_meta, dict) and isinstance(shard_meta.get("event_loop_lag"), dict):
            lag_metas.append(shard_meta["event_loop_lag"])
    mp_meta: dict[str, Any] = {
        "transport": transport,
        "worker_processes": worker_count,
        "shard_partition_strategy": partition_strategy,
        "_measurement_wall_sec": wall_sec,
    }
    if warmup_count > 0:
        mp_meta["warmup_requests"] = warmup_count
        mp_meta["warmup_sec"] = round(warmup_sec, 4)
    if lag_metas:
        mp_meta["event_loop_lag"] = {
            "samples": sum(int(m.get("samples", 0) or 0) for m in lag_metas),
            "lag_p50_ms": round(max(float(m.get("lag_p50_ms", 0.0) or 0.0) for m in lag_metas), 3),
            "lag_p95_ms": round(max(float(m.get("lag_p95_ms", 0.0) or 0.0) for m in lag_metas), 3),
            "lag_max_ms": round(max(float(m.get("lag_max_ms", 0.0) or 0.0) for m in lag_metas), 3),
            "saturated": any(bool(m.get("saturated", False)) for m in lag_metas),
            "shards_measured": len(lag_metas),
        }
        if mp_meta["event_loop_lag"]["saturated"]:
            mp_meta["client_saturation_warning"] = format_client_saturation_warning(mp_meta["event_loop_lag"])
    shard_metrics = [
        m.get("routing_shard_metrics")
        for _t, m in results
        if isinstance(m, dict) and isinstance(m.get("routing_shard_metrics"), dict)
    ]
    if shard_metrics:
        mp_meta = attach_routing_metadata(mp_meta, prepared, shard_metas=shard_metrics)
    return traces, mp_meta


__all__ = [
    "DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK",
    "DEFAULT_DP_SKEW_RATIO_THRESHOLD",
    "DPRoutingPolicy",
    "ShardRoutingContext",
    "aggregate_aborted_shard_metrics",
    "build_multiprocess_shard_tasks",
    "build_shard_context",
    "collect_shard_pool_results",
    "evaluate_dp_skew",
    "merge_multiprocess_shard_results",
    "merge_shard_metrics",
    "merge_shard_routing_metrics",
    "pack_shard_context",
    "run_pre_pool_warmup",
    "unpack_shard_context",
]
