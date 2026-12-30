"""Built-in async SSE load generator coordinator (httpx2 primary, stdlib urllib fallback)."""

from __future__ import annotations

import asyncio
import threading
import time
import urllib as urllib  # noqa: F401 - re-exported for test monkeypatching
import urllib.request as _urllib_request  # noqa: F401 - re-exported for test monkeypatching
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.dp_routing_executor import RoutingExecutor
from inferbench.adapters.loadgen.dp_shard_coordinator import run_pre_pool_warmup
from inferbench.adapters.loadgen.httpx_transport import execute_httpx, send_one_httpx
from inferbench.adapters.loadgen.mp_coordinator import (
    evaluate_multiprocess_eligibility,
    execute_multiprocess_stage,
    execute_shard_worker_entry,
)
from inferbench.adapters.loadgen.resilience import (
    SoakCheckpointStore,
    StreamingTraceWriter,
    capture_process_resource_snapshot,
    diff_process_resource_snapshots,
    retry_backoff_sec,
)
from inferbench.adapters.loadgen.runtime_routing import PreparedRouting, prepare_runtime_executor
from inferbench.adapters.loadgen.soak_runtime import prepare_soak_artifacts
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
from inferbench.adapters.loadgen.token_calibration import TokenizePostFn, calibrate_stage_spec
from inferbench.adapters.loadgen.transport_common import (
    MAX_IN_MEMORY_TRACES,
    PlannedRequest,
    ProfileBuilder,
    ProgressCallback,
    build_pacer,
    check_open_file_limit,
    crc32_session_route,
    round_robin_route,
)
from inferbench.adapters.loadgen.transport_common import build_causal_queues as _build_causal_queues
from inferbench.adapters.loadgen.transport_common import build_warmup_requests as _build_warmup_requests
from inferbench.adapters.loadgen.transport_common import clone_for_cycle as _clone_for_cycle
from inferbench.adapters.loadgen.transport_common import has_causal_groups as _has_causal_groups
from inferbench.adapters.loadgen.transport_common import is_stream_options_rejection as _is_stream_options_rejection
from inferbench.adapters.loadgen.transport_common import normalize_chat_url as _normalize_chat_url
from inferbench.adapters.loadgen.transport_common import partition_requests as _partition_requests
from inferbench.adapters.loadgen.transport_common import partition_requests_lpt as _partition_requests_lpt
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
from inferbench.domain.routing_policy import ShardRoutingContext
from inferbench.ports.loadgen import LoadGenExecutionResult

try:
    import httpx2  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - stdlib urllib fallback
    httpx2 = None


def _execute_shard_worker(args: tuple[Any, ...]) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Top-level picklable worker entry for multi-process GIL-free SSE load generation."""
    return execute_shard_worker_entry(lambda: HttpxAsyncLoadGen({}), args)


class HttpxAsyncLoadGen:
    """Built-in LoadGenPort implementation covering all custom profiles, gates & 24h soak."""

    def __init__(
        self,
        profile_registry: dict[str, ProfileBuilder],
        *,
        worker_processes: int = 1,
        tokenize_post_fn: TokenizePostFn | None = None,
    ) -> None:
        self._registry = dict(profile_registry)
        self._worker_processes = max(1, int(worker_processes))
        self._tokenize_post_fn = tokenize_post_fn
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

    def _register_active_pool(self, job_id: str, pool: ProcessPoolExecutor) -> None:
        with self._stop_lock:
            self._active_pools[job_id] = pool

    def _unregister_active_pool(self, job_id: str) -> None:
        with self._stop_lock:
            self._active_pools.pop(job_id, None)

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
            spec = replace(spec, profile=resolved_profile)
        work_dir.mkdir(parents=True, exist_ok=True)
        stop_ev = threading.Event()
        if job_id:
            with self._stop_lock:
                self._stop_flags[job_id] = stop_ev
        try:
            spec, token_cal_meta = calibrate_stage_spec(
                spec, resolved_profile=resolved_profile, post_json_fn=self._tokenize_post_fn
            )
            planned = self._registry[resolved_profile](spec)
            capture_eval = should_capture_responses(spec)
            captured_responses: dict[str, str] | None = {} if capture_eval else None
            writer, checkpoint_store, res_before, cp_extra_dirs = prepare_soak_artifacts(
                spec, resolved_profile=resolved_profile, work_dir=work_dir, job_id=job_id
            )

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
            if token_cal_meta is not None:
                meta = {**meta, "token_calibration": token_cal_meta}
            measured_wall = meta.pop("_measurement_wall_sec", None)
            wall_sec = max(0.001, float(measured_wall) if measured_wall is not None else time.monotonic() - t0)
            stream_meta = meta.pop("_stream_stats", None)
            meta.pop("_ol_collector_shard", None)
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
                    meta = {**meta, "eval_archive": str(archive)}
            if alias_warning is not None:
                dep_info = {"requested": orig_profile, "canonical": resolved_profile, "warning": alias_warning}
                normalized = replace(
                    normalized, profile=orig_profile, extra={**normalized.extra, "deprecated_profile_alias": dep_info}
                )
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
        prepared = prepared_routing or prepare_runtime_executor(spec, planned, shard_context=shard_context)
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
            meta = {**meta, "routing_shard_metrics": prepared.executor.shard_metrics()}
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
        can_mp, workers, reasons = evaluate_multiprocess_eligibility(
            planned,
            spec=spec,
            raw_workers=raw_workers,
            stop_ev=stop_ev,
            captured_responses=captured_responses,
            trace_writer=trace_writer,
            checkpoint_store=checkpoint_store,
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
        if raw_workers > 1 and reasons:
            meta["multiprocess_downgraded_reason"] = reasons
        return traces, meta

    def _run_pre_pool_warmup(
        self,
        warmup_reqs: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        prepared: PreparedRouting,
    ) -> float:
        return run_pre_pool_warmup(
            warmup_reqs,
            spec=spec,
            stop_ev=stop_ev,
            prepared=prepared,
            httpx2_mod=httpx2,
            send_one_httpx_fn=send_one_httpx,
            execute_urllib_fn=execute_urllib,
        )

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
        return execute_multiprocess_stage(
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
            httpx2_mod=httpx2,
            pool_cls=ProcessPoolExecutor,
            as_completed_fn=as_completed,
            worker_fn=_execute_shard_worker,
            run_warmup_fn=self._run_pre_pool_warmup,
            send_one_httpx_fn=send_one_httpx,
            execute_urllib_fn=execute_urllib,
            execute_single_fn=self._execute_single_process,
            terminate_pool_fn=self._terminate_pool_processes,
            register_pool_fn=self._register_active_pool,
            unregister_pool_fn=self._unregister_active_pool,
            aborted_trace_fn=self._aborted_trace,
            max_in_memory_traces=MAX_IN_MEMORY_TRACES,
        )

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
            record_routing=False if not record_routing else True,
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
            spec=spec, planned=planned, traces=traces, captured=captured, work_dir=work_dir, job_id=job_id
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
        **kwargs: Any,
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
            **kwargs,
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
    "_partition_requests_lpt",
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
