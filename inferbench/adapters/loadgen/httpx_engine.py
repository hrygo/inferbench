"""Built-in async SSE load generator coordinator (httpx2 primary, stdlib urllib fallback)."""

from __future__ import annotations

import asyncio
import threading
import time
import urllib as urllib  # noqa: F401 - re-exported for test monkeypatching
import urllib.request as _urllib_request  # noqa: F401 - re-exported for test monkeypatching
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError, RoutingExecutor
from inferbench.adapters.loadgen.dp_shard_coordinator import (
    aggregate_aborted_shard_metrics,
    build_shard_context,
    pack_shard_context,
    unpack_shard_context,
)
from inferbench.adapters.loadgen.httpx_transport import execute_httpx, send_one_httpx
from inferbench.adapters.loadgen.resilience import (
    SoakCheckpointStore,
    StreamingTraceWriter,
    capture_process_resource_snapshot,
    diff_process_resource_snapshots,
    retry_backoff_sec,
)
from inferbench.adapters.loadgen.runtime_routing import (
    PreparedRouting,
    attach_routing_metadata,
    prepare_runtime_executor,
)
from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator as _LiveAccumulator
from inferbench.adapters.loadgen.sse_metrics import (
    aborted_trace,
    aggregate_bench_result,
    finalize_trace,
)
from inferbench.adapters.loadgen.sse_metrics import measured_trace_span_sec as _measured_trace_span_sec
from inferbench.adapters.loadgen.sse_metrics import parse_sse_json as _parse_sse_json
from inferbench.adapters.loadgen.sse_metrics import trace_cache_is_cold as _trace_cache_is_cold
from inferbench.adapters.loadgen.sse_metrics import usage_cache_hit_tokens as _usage_cache_hit_tokens
from inferbench.adapters.loadgen.sse_metrics import usage_completion_tokens as _usage_completion_tokens
from inferbench.adapters.loadgen.sse_metrics import usage_generation_duration_sec as _usage_generation_duration_sec
from inferbench.adapters.loadgen.sse_metrics import usage_prompt_tokens as _usage_prompt_tokens
from inferbench.adapters.loadgen.sse_metrics import usage_reasoning_tokens as _usage_reasoning_tokens
from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    ProfileBuilder,
    ProgressCallback,
    build_pacer,
    check_open_file_limit,
    crc32_session_route,
    extract_shard_transport_extra,
    format_client_saturation_warning,
    parse_optional_bool,
    round_robin_route,
    should_measure_event_loop_lag,
)
from inferbench.adapters.loadgen.transport_common import build_causal_queues as _build_causal_queues
from inferbench.adapters.loadgen.transport_common import build_warmup_requests as _build_warmup_requests
from inferbench.adapters.loadgen.transport_common import clone_for_cycle as _clone_for_cycle
from inferbench.adapters.loadgen.transport_common import has_causal_groups as _has_causal_groups
from inferbench.adapters.loadgen.transport_common import is_stream_options_rejection as _is_stream_options_rejection
from inferbench.adapters.loadgen.transport_common import normalize_chat_url as _normalize_chat_url
from inferbench.adapters.loadgen.transport_common import partition_requests as _partition_requests
from inferbench.adapters.loadgen.transport_common import prompt_sha256 as _prompt_sha256
from inferbench.adapters.loadgen.transport_common import request_body as _request_body
from inferbench.adapters.loadgen.transport_common import request_body_with_flags as _request_body_with_flags
from inferbench.adapters.loadgen.urllib_transport import execute_urllib
from inferbench.adapters.loadgen.validators import (
    should_capture_responses,
    should_write_eval_archive,
    validate_json_schema_responses,
    validate_tool_call_responses,
    write_eval_archive,
)
from inferbench.domain.models import (
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)
from inferbench.domain.routing_policy import ShardRoutingContext, normalize_entry_urls
from inferbench.ports.loadgen import LoadGenExecutionResult

try:
    import httpx2  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - stdlib urllib fallback
    httpx2 = None


def _execute_shard_worker(
    args: tuple[list[PlannedRequest], int, float, str]
    | tuple[list[PlannedRequest], int, float, str, bool],
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Top-level picklable worker entry for multi-process GIL-free SSE load generation."""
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
    engine = HttpxAsyncLoadGen({})
    extra_params: dict[str, Any] = {
        "request_timeout_sec": timeout_sec,
        "api_key": api_key,
        "worker_processes": 1,
        "measure_event_loop_lag": measure_lag,
        **routing_extra,
    }
    if shard_context is not None:
        extra_params["routing_policy"] = shard_context.policy.to_dict()
    spec = StageSpec(
        seq_no=0,
        stage_name="shard",
        node_id="",
        profile="_shard",
        model="",
        concurrency=max(1, concurrency),
        extra_params=extra_params,
    )
    return engine._execute_single_process(
        shard, spec=spec, stop_ev=threading.Event(), shard_context=shard_context
    )


class HttpxAsyncLoadGen:
    """Built-in LoadGenPort implementation covering all custom profiles, gates & 24h soak."""

    def __init__(self, profile_registry: dict[str, ProfileBuilder], *, worker_processes: int = 1) -> None:
        self._registry = dict(profile_registry)
        self._worker_processes = max(1, int(worker_processes))
        self._stop_lock = threading.RLock()
        self._stop_flags: dict[str, threading.Event] = {}
        self._active_pools: dict[str, ProcessPoolExecutor] = {}

    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.HTTPX

    def _resolve_profile(self, profile: str) -> tuple[str, str | None]:
        if profile in self._registry:
            return profile, None
        from inferbench.adapters.loadgen.profiles import resolve_profile_name

        canonical, warning = resolve_profile_name(profile)
        return (canonical, warning) if canonical in self._registry else (profile, None)

    def supports(self, profile: str) -> bool:
        resolved, _ = self._resolve_profile(profile)
        return resolved in self._registry

    def stop(self, job_id: str) -> bool:
        with self._stop_lock:
            ev = self._stop_flags.get(job_id)
            pool = self._active_pools.get(job_id)
        stopped = False
        if ev is not None:
            ev.set()
            stopped = True
        if pool is not None:
            self._terminate_pool_processes(pool)
            stopped = True
        return stopped

    @staticmethod
    def _terminate_pool_processes(pool: ProcessPoolExecutor) -> None:
        for proc in list((getattr(pool, "_processes", None) or {}).values()):
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: ProgressCallback | None = None,
    ) -> LoadGenExecutionResult:
        resolved_profile, alias_warning = self._resolve_profile(spec.profile)
        if resolved_profile not in self._registry:
            raise ValueError(f"Unsupported built-in profile: {spec.profile}")
        orig_profile = spec.profile
        if resolved_profile == "slo_knee_point_finder" and not spec.extra_params.get("_slo_knee_inner"):
            from inferbench.adapters.loadgen.slo_knee_controller import run_slo_knee_search

            return run_slo_knee_search(self, spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
        if alias_warning is not None:
            from dataclasses import replace

            spec = replace(spec, profile=resolved_profile)
        work_dir.mkdir(parents=True, exist_ok=True)
        stop_ev = threading.Event()
        if job_id:
            with self._stop_lock:
                self._stop_flags[job_id] = stop_ev
        try:
            planned = self._registry[resolved_profile](spec)
            capture_eval = should_capture_responses(spec)
            captured_responses: dict[str, str] | None = {} if capture_eval else None
            duration_sec = max(0.0, float(spec.extra_params.get("duration_sec", 0.0) or 0.0))
            writer: StreamingTraceWriter | None = None
            checkpoint_store: SoakCheckpointStore | None = None
            res_before: dict[str, Any] | None = None
            cp_extra_dirs: list[Path] = []
            if duration_sec > 0:
                safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or spec.stage_name))[:48]
                writer = StreamingTraceWriter(work_dir / f"soak_traces_{safe}.jsonl.gz")
                cp_raw = str(spec.extra_params.get("checkpoint_path") or "").strip()
                work_root = work_dir.resolve()
                if cp_raw:
                    candidate = Path(cp_raw)
                    if not candidate.is_absolute():
                        candidate = work_dir / candidate
                    cp_path = candidate.resolve()
                    if cp_path == work_root or work_root not in cp_path.parents:
                        raise ValueError("checkpoint_path must stay inside work_dir")
                else:
                    cp_path = (work_dir / f"soak_checkpoint_{safe}.json").resolve()
                checkpoint_store = SoakCheckpointStore(cp_path)
                res_before = capture_process_resource_snapshot(work_dir, extra_dirs=cp_extra_dirs)

            t0 = time.monotonic()
            prepared_routing = prepare_runtime_executor(spec, planned)
            traces, meta = self._execute_requests(
                planned,
                spec=spec,
                stop_ev=stop_ev,
                captured_responses=captured_responses,
                job_id=job_id,
                progress_cb=progress_cb,
                trace_writer=writer,
                checkpoint_store=checkpoint_store,
                prepared_routing=prepared_routing,
            )
            measured_wall = meta.pop("_measurement_wall_sec", None)
            wall_sec = max(0.001, float(measured_wall) if measured_wall is not None else time.monotonic() - t0)
            stream_meta = meta.pop("_stream_stats", None)
            if writer is not None:
                traces, dropped = writer.close()
                meta["streamed_traces_file"] = str(writer._path)
                meta["traces_dropped_from_ram"] = dropped
            if res_before is not None:
                res_after = capture_process_resource_snapshot(work_dir, extra_dirs=cp_extra_dirs)
                meta["soak_resource_audit"] = diff_process_resource_snapshots(res_before, res_after)

            normalized = self._aggregate(
                spec=spec,
                traces=traces,
                wall_sec=wall_sec,
                meta=meta,
                planned=planned,
                captured_responses=captured_responses,
                stream_stats=stream_meta,
            )
            if capture_eval and captured_responses is not None and should_write_eval_archive(spec):
                archive = self._write_eval_archive(
                    spec=spec,
                    planned=planned,
                    traces=traces,
                    captured=captured_responses,
                    work_dir=work_dir,
                    job_id=job_id or spec.stage_name,
                )
                if archive is not None:
                    meta = dict(meta)
                    meta["eval_archive"] = str(archive)
            if alias_warning is not None:
                from dataclasses import replace

                dep_info = {"requested": orig_profile, "canonical": resolved_profile, "warning": alias_warning}
                norm_extra = {**normalized.extra, "deprecated_profile_alias": dep_info}
                normalized = replace(normalized, profile=orig_profile, extra=norm_extra)
                meta = {**meta, "deprecated_profile_alias": dep_info}
            return LoadGenExecutionResult(normalized=normalized, traces=tuple(traces), extra_metadata=meta)
        finally:
            if job_id:
                with self._stop_lock:
                    self._stop_flags.pop(job_id, None)
                    self._active_pools.pop(job_id, None)

    def _execute_single_process(
        self,
        planned: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
        progress_cb: ProgressCallback | None = None,
        trace_writer: StreamingTraceWriter | None = None,
        checkpoint_store: SoakCheckpointStore | None = None,
        shard_context: ShardRoutingContext | None = None,
        prepared_routing: PreparedRouting | None = None,
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        prepared = prepared_routing or prepare_runtime_executor(
            spec, planned, shard_context=shard_context
        )
        if httpx2 is not None:
            traces, meta = asyncio.run(
                execute_httpx(
                    planned,
                    httpx2_mod=httpx2,
                    spec=spec,
                    stop_ev=stop_ev,
                    captured_responses=captured_responses,
                    progress_cb=progress_cb,
                    trace_writer=trace_writer,
                    checkpoint_store=checkpoint_store,
                    prepared_routing=prepared,
                    shard_context=shard_context,
                    retry_backoff_fn=retry_backoff_sec,
                )
            )
        else:
            traces, meta = execute_urllib(
                planned,
                spec=spec,
                stop_ev=stop_ev,
                captured_responses=captured_responses,
                progress_cb=progress_cb,
                trace_writer=trace_writer,
                checkpoint_store=checkpoint_store,
                prepared_routing=prepared,
                shard_context=shard_context,
                retry_backoff_fn=retry_backoff_sec,
            )
        if shard_context is not None:
            meta = dict(meta)
            meta["routing_shard_metrics"] = prepared.executor.shard_metrics()
        return traces, meta

    def _execute_requests(
        self,
        planned: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
        job_id: str = "",
        progress_cb: ProgressCallback | None = None,
        trace_writer: StreamingTraceWriter | None = None,
        checkpoint_store: SoakCheckpointStore | None = None,
        prepared_routing: PreparedRouting | None = None,
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        prepared = prepared_routing or prepare_runtime_executor(spec, planned)
        raw_workers = max(1, int(spec.extra_params.get("worker_processes", self._worker_processes)))
        conc_val = int(spec.concurrency or 0)
        workers = min(raw_workers, max(1, conc_val), max(1, len(planned)))
        duration_sec = max(0.0, float(spec.extra_params.get("duration_sec", 0.0) or 0.0))
        request_rate = max(0.0, float(spec.extra_params.get("request_rate", 0.0) or 0.0))
        can_mp = (
            workers > 1
            and conc_val > 1
            and not bool(spec.extra_params.get("single_stream"))
            and len(planned) > 1
            and not stop_ev.is_set()
            and captured_responses is None
            and duration_sec <= 0
            and request_rate <= 0
            and int(spec.extra_params.get("warmup_requests", 0) or 0) <= 0
            and not (
                parse_optional_bool(spec.extra_params.get("prefix_prime_barrier"), default=True)
                and any(isinstance(getattr(r, "extra", None), dict) and r.extra.get("prefix_prime_barrier") for r in planned)
            )
            and not _has_causal_groups(planned)
        )
        if can_mp:
            return self._execute_multiprocess(
                planned,
                spec=spec,
                workers=workers,
                stop_ev=stop_ev,
                captured_responses=captured_responses,
                job_id=job_id,
                progress_cb=progress_cb,
                trace_writer=trace_writer,
                checkpoint_store=checkpoint_store,
                prepared=prepared,
            )
        traces, meta = self._execute_single_process(
            planned,
            spec=spec,
            stop_ev=stop_ev,
            captured_responses=captured_responses,
            progress_cb=progress_cb,
            trace_writer=trace_writer,
            checkpoint_store=checkpoint_store,
            prepared_routing=prepared,
        )
        meta = dict(meta)
        meta.setdefault("worker_processes", 1)
        return traces, meta

    def _execute_multiprocess(
        self,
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
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        chunks = _partition_requests(planned, workers)
        base_conc, rem_conc = divmod(max(1, spec.concurrency), len(chunks))
        shard_concs = [base_conc + (1 if i < rem_conc else 0) for i in range(len(chunks))]
        timeout_sec = float(spec.extra_params.get("request_timeout_sec", 300.0 if httpx2 is not None else 120.0))
        api_key = str(spec.extra_params.get("api_key") or "").strip()
        measure_lag = should_measure_event_loop_lag(spec)
        entry_urls = normalize_entry_urls([str(u) for u in (spec.target_urls or ())])
        num_shards = len(chunks)
        tasks = [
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
                    "transport_extra": extract_shard_transport_extra(spec.extra_params),
                },
            )
            for shard_idx, chunk in enumerate(chunks)
        ]
        transport = "httpx_multiprocess" if httpx2 is not None else "urllib_multiprocess"
        try:
            with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
                if job_id:
                    with self._stop_lock:
                        self._active_pools[job_id] = pool
                if stop_ev.is_set():
                    self._terminate_pool_processes(pool)
                    pool.shutdown(wait=False, cancel_futures=True)
                    return (
                        [self._aborted_trace(r) for r in planned],
                        {"transport": transport, "worker_processes": len(chunks), "aborted": True},
                    )
                results = self._collect_pool_results(pool, tasks, prepared=prepared)
            traces: list[RequestTraceRecord] = []
            lag_metas: list[dict[str, Any]] = []
            for shard_traces, shard_meta in results:
                traces.extend(shard_traces)
                if isinstance(shard_meta, dict) and isinstance(shard_meta.get("event_loop_lag"), dict):
                    lag_metas.append(shard_meta["event_loop_lag"])
            mp_meta: dict[str, Any] = {"transport": transport, "worker_processes": len(chunks)}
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
        except (PermissionError, OSError) as exc:
            traces, meta = self._execute_single_process(
                planned,
                spec=spec,
                stop_ev=stop_ev,
                captured_responses=captured_responses,
                progress_cb=progress_cb,
                trace_writer=trace_writer,
                checkpoint_store=checkpoint_store,
                prepared_routing=prepared,
            )
            meta = dict(meta)
            meta["worker_processes"] = 1
            meta["multiprocess_fallback"] = type(exc).__name__
            return traces, meta
        except Exception:
            if stop_ev.is_set():
                return (
                    [self._aborted_trace(r) for r in planned],
                    {"transport": transport, "worker_processes": len(chunks), "aborted": True},
                )
            raise
        finally:
            if job_id:
                with self._stop_lock:
                    self._active_pools.pop(job_id, None)

    def _collect_pool_results(
        self,
        pool: ProcessPoolExecutor,
        tasks: list[tuple[Any, ...]],
        *,
        prepared: PreparedRouting,
    ) -> list[tuple[list[RequestTraceRecord], dict[str, Any]]]:
        if not hasattr(pool, "submit"):
            # Minimal test doubles implement only map(); legacy tuple shape.
            return list(pool.map(_execute_shard_worker, [task[:4] for task in tasks]))
        futures = [pool.submit(_execute_shard_worker, task) for task in tasks]
        results: list[tuple[list[RequestTraceRecord], dict[str, Any]]] = []
        processed_futures: set[int] = set()
        for fut in as_completed(futures):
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
                self._terminate_pool_processes(pool)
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

    def _build_pacer(self, spec: StageSpec) -> Any:
        return build_pacer(spec)

    async def _execute_httpx(
        self,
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
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        return await execute_httpx(
            planned,
            httpx2_mod=httpx2,
            spec=spec,
            stop_ev=stop_ev,
            captured_responses=captured_responses,
            progress_cb=progress_cb,
            trace_writer=trace_writer,
            checkpoint_store=checkpoint_store,
            prepared_routing=prepared_routing,
            shard_context=shard_context,
            retry_backoff_fn=retry_backoff_sec,
        )

    async def _send_one_httpx(
        self,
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
    ) -> tuple[RequestTraceRecord, int]:
        return await send_one_httpx(
            client,
            req,
            headers,
            stop_ev=stop_ev,
            captured_responses=captured_responses,
            max_retry=max_retry,
            extra_params=extra_params,
            stream_options_state=stream_options_state,
            executor=executor,
            record_routing=record_routing,
            retry_backoff_fn=retry_backoff_sec,
        )

    def _execute_urllib(
        self,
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
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        return execute_urllib(
            planned,
            spec=spec,
            stop_ev=stop_ev,
            captured_responses=captured_responses,
            progress_cb=progress_cb,
            trace_writer=trace_writer,
            checkpoint_store=checkpoint_store,
            prepared_routing=prepared_routing,
            shard_context=shard_context,
            retry_backoff_fn=retry_backoff_sec,
        )

    @staticmethod
    def _write_eval_archive(
        *,
        spec: StageSpec,
        planned: list[PlannedRequest],
        traces: list[RequestTraceRecord],
        captured: dict[str, str],
        work_dir: Path,
        job_id: str,
    ) -> Path | None:
        return write_eval_archive(
            spec=spec,
            planned=planned,
            traces=traces,
            captured=captured,
            work_dir=work_dir,
            job_id=job_id,
        )

    @staticmethod
    def _aborted_trace(req: PlannedRequest) -> RequestTraceRecord:
        return aborted_trace(req)

    @staticmethod
    def _finalize_trace(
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
    ) -> RequestTraceRecord:
        return finalize_trace(
            req=req,
            prompt_sha=prompt_sha,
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

    @staticmethod
    def _validate_tool_call_responses(captured: dict[str, str]) -> dict[str, Any]:
        return validate_tool_call_responses(captured)

    @staticmethod
    def _validate_json_schema_responses(captured: dict[str, str]) -> dict[str, Any]:
        return validate_json_schema_responses(captured)

    @staticmethod
    def _aggregate(
        *,
        spec: StageSpec,
        traces: list[RequestTraceRecord],
        wall_sec: float,
        meta: dict[str, Any],
        planned: list[PlannedRequest] | None = None,
        captured_responses: dict[str, str] | None = None,
        stream_stats: _LiveAccumulator | None = None,
    ) -> NormalizedBenchResult:
        return aggregate_bench_result(
            spec=spec,
            traces=traces,
            wall_sec=wall_sec,
            meta=meta,
            planned=planned,
            captured_responses=captured_responses,
            stream_stats=stream_stats,
        )


__all__ = [
    "HttpxAsyncLoadGen",
    "PlannedRequest",
    "ProfileBuilder",
    "ProgressCallback",
    "_LiveAccumulator",
    "_build_causal_queues",
    "_build_warmup_requests",
    "_clone_for_cycle",
    "_has_causal_groups",
    "_is_stream_options_rejection",
    "_measured_trace_span_sec",
    "_normalize_chat_url",
    "_parse_sse_json",
    "_partition_requests",
    "_prompt_sha256",
    "_request_body",
    "_request_body_with_flags",
    "_trace_cache_is_cold",
    "_usage_cache_hit_tokens",
    "_usage_completion_tokens",
    "_usage_generation_duration_sec",
    "_usage_prompt_tokens",
    "_usage_reasoning_tokens",
    "check_open_file_limit",
    "crc32_session_route",
    "round_robin_route",
]
