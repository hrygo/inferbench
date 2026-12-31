"""Built-in async SSE load generator (httpx2 primary, stdlib urllib fallback) with 24h soak resilience."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import deque
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from inferbench.adapters.loadgen.client_scaling import EventLoopLagMonitor
from inferbench.adapters.loadgen.dp_routing_executor import (
    RoutingAbortedError,
    RoutingExecutor,
)
from inferbench.adapters.loadgen.dp_shard_coordinator import (
    aggregate_aborted_shard_metrics,
    build_shard_context,
    pack_shard_context,
    unpack_shard_context,
)
from inferbench.adapters.loadgen.resilience import (
    BoundedReservoir,
    CircuitBreaker,
    PoissonPacer,
    RollingSoakTracker,
    SoakCheckpointStore,
    StreamingTraceWriter,
    capture_process_resource_snapshot,
    diff_process_resource_snapshots,
    is_retryable_failure,
    retry_backoff_sec,
)
from inferbench.adapters.loadgen.runtime_routing import (
    PreparedRouting,
    attach_routing_metadata,
    prepare_runtime_executor,
)
from inferbench.domain.calculators import percentile
from inferbench.domain.intelligence import normalize_intel_dimension
from inferbench.domain.models import (
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)
from inferbench.domain.policies import TTFT_HARD_TIMEOUT_MS
from inferbench.domain.routing_policy import ShardRoutingContext, normalize_entry_urls
from inferbench.ports.loadgen import LoadGenExecutionResult

try:
    import httpx2  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - stdlib urllib fallback
    httpx2 = None

ProgressCallback = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class PlannedRequest:
    req_id: str
    template_id: str
    worker_url: str
    payload: dict[str, Any]
    prompt_tokens_est: int
    user_id: str = ""
    turn_idx: int = 0
    is_cold: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


ProfileBuilder = Callable[[StageSpec], list[PlannedRequest]]


def check_open_file_limit(min_fd: int = 65535) -> dict[str, int | bool]:
    """Check POSIX RLIMIT_NOFILE against the recommended floor for high-concurrency SSE loadgen."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return {"soft": int(soft), "hard": int(hard), "min_required": min_fd, "ok": soft >= min_fd}
    except (ImportError, ValueError, OSError):
        return {"soft": -1, "hard": -1, "min_required": min_fd, "ok": False}


def crc32_session_route(user_id: str, urls: tuple[str, ...]) -> str:
    if not urls:
        return ""
    return urls[(zlib.crc32(user_id.encode("utf-8")) & 0xFFFFFFFF) % len(urls)]


def round_robin_route(seq_idx: int, urls: tuple[str, ...]) -> str:
    if not urls:
        return ""
    return urls[seq_idx % len(urls)]


def _normalize_chat_url(base_url: str) -> str:
    u = base_url.rstrip("/")
    if u.endswith("/v1/chat/completions") or u.endswith("/v1/completions"):
        return u
    return f"{u}/chat/completions" if u.endswith("/v1") else f"{u}/v1/chat/completions"


def _prompt_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload.get("messages") or payload.get("prompt") or "", sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _partition_requests(planned: list[PlannedRequest], shards: int) -> list[list[PlannedRequest]]:
    count = max(1, min(shards, len(planned))) if planned else 1
    if count == 1:
        return [list(planned)]
    size, rem = divmod(len(planned), count)
    chunks: list[list[PlannedRequest]] = []
    offset = 0
    for i in range(count):
        step = size + (1 if i < rem else 0)
        chunks.append(planned[offset : offset + step])
        offset += step
    return [c for c in chunks if c]


def _group_requests_by_session(planned: list[PlannedRequest]) -> list[list[PlannedRequest]]:
    """Group requests by logical session preserving turn order within each session."""
    buckets: dict[str, list[tuple[int, PlannedRequest]]] = {}
    order: list[str] = []
    for idx, req in enumerate(planned):
        raw_group = req.extra.get("session_group") if isinstance(req.extra, Mapping) else None
        key = str(raw_group or req.user_id or req.req_id or f"req_{idx}").strip()
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append((idx, req))
    grouped: list[list[PlannedRequest]] = []
    for key in order:
        items = sorted(buckets[key], key=lambda pair: (int(pair[1].turn_idx), pair[0]))
        grouped.append([req for _idx, req in items])
    return grouped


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


def _parse_sse_json(raw_line: str) -> tuple[str, str, str, dict[str, Any] | None, bool] | None:
    """Return (content_delta, reasoning_delta, finish_reason, usage, is_done) or None."""
    line = raw_line.strip()
    if not line.startswith("data:"):
        return None
    data_str = line[5:].strip()
    if data_str == "[DONE]":
        return ("", "", "", None, True)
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
    fr = str(choice.get("finish_reason") or "")
    usage = obj.get("usage")
    if not isinstance(usage, dict) or not usage:
        usage = None
    return (c_txt, r_txt, fr, usage, False)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _usage_completion_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    val = _as_int(usage.get("completion_tokens"))
    if val is not None:
        return val
    return _as_int(usage.get("output_tokens"))


def _usage_prompt_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    val = _as_int(usage.get("prompt_tokens"))
    if val is not None:
        return val
    return _as_int(usage.get("input_tokens"))


def _usage_cached_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = _as_int(details.get("cached_tokens"))
            if val is not None:
                return max(0, val)
    for flat_key in ("cached_tokens", "prompt_cache_hit_tokens"):
        val = _as_int(usage.get(flat_key))
        if val is not None:
            return max(0, val)
    return None


def _usage_reasoning_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("completion_tokens_details", "output_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            val = _as_int(details.get("reasoning_tokens"))
            if val is not None:
                return val
    return _as_int(usage.get("reasoning_tokens"))


def _usage_generation_duration_sec(usage: dict[str, Any] | None) -> float | None:
    if not isinstance(usage, dict):
        return None
    raw = usage.get("generation_duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return None


_JSON_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _strip_code_fence(raw_text: str) -> str:
    txt = raw_text.strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    for block in _JSON_FENCE_BLOCK_RE.findall(txt):
        candidate = block.strip()
        if candidate:
            return candidate
    return txt


def _loads_json_response(raw_text: str) -> Any:
    """Parse a JSON response tolerating Markdown fences and surrounding prose."""
    text = _strip_code_fence(raw_text)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(text[start : end + 1])
        except (ValueError, TypeError):
            pass
    raise ValueError("response is not valid JSON")


_STREAM_OPTIONS_REJECT_HINTS: tuple[str, ...] = (
    "stream_options",
    "include_usage",
    "extra_forbidden",
    "extra inputs",
    "unrecognized",
    "unknown field",
    "unexpected keyword",
    "additional properties",
)


def _is_stream_options_rejection(http_status: int, error_body: str) -> bool:
    if http_status not in (400, 422):
        return False
    low = (error_body or "").strip().lower()
    if not low:
        return True
    return any(hint in low for hint in _STREAM_OPTIONS_REJECT_HINTS)


def _request_body_with_flags(
    payload: dict[str, Any],
    extra_params: dict[str, Any] | None = None,
    *,
    disable_stream_options: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Return (payload_copy, injected_stream_options) with streaming usage and chat-template kwargs."""
    extra = extra_params or {}
    body: dict[str, Any] | None = None
    injected_stream_options = False
    if not disable_stream_options and payload.get("stream") and "stream_options" not in payload:
        flag = extra.get("include_usage")
        if not (flag is False or (flag is not None and str(flag).strip().lower() in ("0", "false", "no", "off"))):
            body = dict(payload)
            body["stream_options"] = {"include_usage": True}
            injected_stream_options = True
    if "ignore_eos" not in payload:
        ignore_eos_val = extra.get("ignore_eos")
        if ignore_eos_val is True or (
            ignore_eos_val is not None and str(ignore_eos_val).strip().lower() in ("1", "true", "yes", "on")
        ):
            if body is None:
                body = dict(payload)
            body["ignore_eos"] = True
    extra_kwargs = extra.get("chat_template_kwargs")
    if isinstance(extra_kwargs, dict) and extra_kwargs:
        if body is None:
            body = dict(payload)
        existing = body.get("chat_template_kwargs")
        merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        merged.update(extra_kwargs)
        body["chat_template_kwargs"] = merged
    return (payload if body is None else body), injected_stream_options


def _request_body(
    payload: dict[str, Any],
    extra_params: dict[str, Any] | None = None,
    *,
    disable_stream_options: bool = False,
) -> dict[str, Any]:
    """Return a payload copy with streaming usage and optional chat-template kwargs applied."""
    body, _ = _request_body_with_flags(payload, extra_params, disable_stream_options=disable_stream_options)
    return body


def _clone_for_cycle(req: PlannedRequest, cycle: int) -> PlannedRequest:
    if cycle == 0:
        return req
    return PlannedRequest(
        req_id=f"{req.req_id}_c{cycle}",
        template_id=req.template_id,
        worker_url=req.worker_url,
        payload=req.payload,
        prompt_tokens_est=req.prompt_tokens_est,
        user_id=f"{req.user_id}_c{cycle}",
        turn_idx=req.turn_idx,
        is_cold=False,
        extra=req.extra,
    )


class _LiveAccumulator:
    """Thread-safe bounded streaming accumulator for 24h runs."""

    def __init__(
        self,
        *,
        total_est: int,
        duration_sec: float,
        window_sec: float,
        progress_cb: ProgressCallback | None,
        prior_elapsed_sec: float = 0.0,
    ) -> None:
        self.t0 = time.monotonic()
        self.prior_elapsed_sec = max(0.0, float(prior_elapsed_sec))
        self.total_est = max(0, int(total_est))
        self.duration_sec = max(0.0, float(duration_sec))
        self.progress_cb = progress_cb
        self.lock = threading.Lock()
        self.count = 0
        self.ok_count = 0
        self.error_count = 0
        self.in_flight = 0
        self.total_out_tokens = 0
        self.usage_token_count = 0
        self.chunk_fallback_count = 0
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
        self.cold_ttfts = BoundedReservoir(capacity=5_000)
        self.warm_ttfts = BoundedReservoir(capacity=5_000)
        self.soak = (
            RollingSoakTracker(
                window_sec=window_sec,
                planned_duration_sec=self.duration_sec,
                prior_elapsed_sec=self.prior_elapsed_sec,
            )
            if self.duration_sec > 0
            else None
        )
        self.win_sec = 15.0
        self._win_events: deque[tuple[float, bool, int, float | None, float | None, float | None]] = deque()
        self.last_emit = 0.0

    def record(self, tr: RequestTraceRecord, is_cold: bool) -> None:
        snap: dict[str, Any] | None = None
        now_rec = time.monotonic()
        with self.lock:
            self.count += 1
            ok = not tr.error_code and 200 <= tr.http_status < 300
            if ok:
                self.ok_count += 1
                self.total_out_tokens += tr.completion_tokens
                if tr.token_count_source == "usage":
                    self.usage_token_count += 1
                elif tr.token_count_source == "chunk_fallback":
                    self.chunk_fallback_count += 1
                if tr.tpot_basis:
                    self.tpot_bases.add(tr.tpot_basis)
                if tr.itl_basis:
                    self.itl_bases.add(tr.itl_basis)
                self.ttfts.add(tr.ttft_ms)
                self.tpots.add(tr.tpot_ms)
                self.itls.add(tr.itl_ms)
                self.e2es.add(tr.e2e_ms)
                if is_cold:
                    self.cold_ttfts.add(tr.ttft_ms)
                else:
                    self.warm_ttfts.add(tr.ttft_ms)
                if tr.ttft_ms is not None and tr.ttft_ms > TTFT_HARD_TIMEOUT_MS:
                    self.ttft_gt_120s += 1
                if tr.finish_reason == "length":
                    self.finish_length += 1
                if tr.content_empty:
                    self.empty_content += 1
                if tr.tag_leak_flag:
                    self.tag_leak += 1
            else:
                self.error_count += 1
            self._win_events.append(
                (now_rec, ok, tr.completion_tokens if ok else 0, tr.ttft_ms if ok else None, tr.tpot_ms if ok else None, tr.itl_ms if ok else None)
            )
            cutoff = now_rec - self.win_sec
            while self._win_events and self._win_events[0][0] < cutoff:
                self._win_events.popleft()
            if self.soak is not None:
                self.soak.record(tr)
            now = now_rec
            if self.progress_cb is not None and (now - self.last_emit >= 1.0 or (self.duration_sec <= 0 and self.count == self.total_est)):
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

    def supports(self, profile: str) -> bool:
        return profile in self._registry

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
        if not self.supports(spec.profile):
            raise ValueError(f"Unsupported built-in profile: {spec.profile}")
        work_dir.mkdir(parents=True, exist_ok=True)
        stop_ev = threading.Event()
        if job_id:
            with self._stop_lock:
                self._stop_flags[job_id] = stop_ev
        try:
            planned = self._registry[spec.profile](spec)
            capture_eval = (
                spec.profile in ("intel", "tool_call_gate", "structured_json_constrained")
                or spec.extra_params.get("sub_profile") == "tp_quality_probe"
            )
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
            wall_sec = max(0.001, time.monotonic() - t0)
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
            if capture_eval and captured_responses is not None and spec.profile != "structured_json_constrained":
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
                self._execute_httpx(
                    planned,
                    spec=spec,
                    stop_ev=stop_ev,
                    captured_responses=captured_responses,
                    progress_cb=progress_cb,
                    trace_writer=trace_writer,
                    checkpoint_store=checkpoint_store,
                    prepared_routing=prepared,
                    shard_context=shard_context,
                )
            )
        else:
            traces, meta = self._execute_urllib(
                planned,
                spec=spec,
                stop_ev=stop_ev,
                captured_responses=captured_responses,
                progress_cb=progress_cb,
                trace_writer=trace_writer,
                checkpoint_store=checkpoint_store,
                prepared_routing=prepared,
                shard_context=shard_context,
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
        workers = max(1, int(spec.extra_params.get("worker_processes", self._worker_processes)))
        duration_sec = max(0.0, float(spec.extra_params.get("duration_sec", 0.0) or 0.0))
        request_rate = max(0.0, float(spec.extra_params.get("request_rate", 0.0) or 0.0))
        can_mp = (
            workers > 1
            and len(planned) > 1
            and not stop_ev.is_set()
            and captured_responses is None
            and duration_sec <= 0
            and request_rate <= 0
            and int(spec.extra_params.get("warmup_requests", 0) or 0) <= 0
            and not bool(spec.extra_params.get("ordered_by_session", False))
        )
        if can_mp:
            chunks = _partition_requests(planned, workers)
            per_worker_conc = max(1, (spec.concurrency + len(chunks) - 1) // len(chunks))
            timeout_sec = float(spec.extra_params.get("request_timeout_sec", 300.0 if httpx2 is not None else 120.0))
            api_key = str(spec.extra_params.get("api_key") or "").strip()
            measure_lag = bool(spec.extra_params.get("measure_event_loop_lag", False))
            entry_urls = normalize_entry_urls([str(u) for u in (spec.target_urls or ())])
            num_shards = len(chunks)
            tasks = []
            for shard_idx, chunk in enumerate(chunks):
                ctx = build_shard_context(
                    prepared.policy,
                    shard_id=shard_idx,
                    num_shards=num_shards,
                    entry_urls=entry_urls,
                )
                routing_payload = {
                    "shard_context": pack_shard_context(ctx),
                    "routing_sensitivity": prepared.routing_sensitivity,
                    "routing_resolution_source": prepared.resolution_source,
                    "routing_warnings": list(prepared.warnings),
                    "routing_legacy": bool(prepared.legacy),
                }
                tasks.append(
                    (chunk, per_worker_conc, timeout_sec, api_key, measure_lag, routing_payload)
                )
            transport = "httpx_multiprocess" if httpx2 is not None else "urllib_multiprocess"
            try:
                with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
                    if job_id:
                        with self._stop_lock:
                            self._active_pools[job_id] = pool
                    if stop_ev.is_set():
                        self._terminate_pool_processes(pool)
                        pool.shutdown(wait=False, cancel_futures=True)
                        return [self._aborted_trace(r) for r in planned], {"transport": transport, "worker_processes": len(chunks), "aborted": True}
                    results = []
                    if hasattr(pool, "submit"):
                        futures = [pool.submit(_execute_shard_worker, task) for task in tasks]
                        processed_futures: set[int] = set()
                        try:
                            from concurrent.futures import as_completed

                            for fut in as_completed(futures):
                                try:
                                    result = fut.result()
                                except RoutingAbortedError as exc:
                                    shard_metrics: list[dict[str, Any]] = []
                                    for prior_result in results:
                                        prior_meta = prior_result[1] if isinstance(prior_result, tuple) and len(prior_result) > 1 else {}
                                        raw_prior = prior_meta.get("routing_shard_metrics") if isinstance(prior_meta, Mapping) else None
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
                                        other_meta = other_result[1] if isinstance(other_result, tuple) and len(other_result) > 1 else {}
                                        raw_metrics = other_meta.get("routing_shard_metrics") if isinstance(other_meta, Mapping) else None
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
                        except RoutingAbortedError:
                            raise
                    else:
                        # Minimal test doubles implement only map(); legacy tuple shape.
                        legacy_tasks = [task[:4] for task in tasks]
                        results = list(pool.map(_execute_shard_worker, legacy_tasks))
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
                    return [self._aborted_trace(r) for r in planned], {"transport": transport, "worker_processes": len(chunks), "aborted": True}
                raise
            finally:
                if job_id:
                    with self._stop_lock:
                        self._active_pools.pop(job_id, None)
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

    def _build_pacer(self, spec: StageSpec) -> PoissonPacer | None:
        rr = float(spec.extra_params.get("request_rate", 0.0) or 0.0)
        if rr <= 0:
            return None
        return PoissonPacer(
            rr,
            seed=int(spec.extra_params.get("seed", 42)),
            burst_multiplier=float(spec.extra_params.get("burst_multiplier", 1.0) or 1.0),
            burst_every=int(spec.extra_params.get("burst_every", 0) or 0),
        )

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
        prepared = prepared_routing or prepare_runtime_executor(
            spec, planned, shard_context=shard_context
        )
        executor = prepared.executor
        conc = max(1, spec.concurrency)
        extra = spec.extra_params
        timeout_sec = float(extra.get("request_timeout_sec", 300.0))
        read_timeout = float(extra.get("read_timeout_sec", min(timeout_sec, 120.0)))
        duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
        window_sec = max(5.0, float(extra.get("window_sec", 60.0) or 60.0))
        warmup_n = max(0, int(extra.get("warmup_requests", 0) or 0))
        max_retry = max(0, int(extra.get("transient_retry_max", 0) or 0))
        cb = CircuitBreaker(int(extra.get("circuit_breaker_threshold", 15) or 15)) if extra.get("circuit_breaker_threshold") else None
        pacer = self._build_pacer(spec)

        resume_mode = str(extra.get("resume_mode", "fresh") or "fresh").strip().lower()
        checkpoint_every_requests = max(1, int(extra.get("checkpoint_every_requests", 25) or 25))
        checkpoint_every_sec = max(0.5, float(extra.get("checkpoint_every_sec", 15.0) or 15.0))
        measure_lag = bool(extra.get("measure_event_loop_lag", False))
        start_seq = 0
        prior_elapsed_sec = 0.0
        prior_last_req_id = ""
        resumed_from_checkpoint = False
        checkpoint_mismatch = ""
        if duration_sec > 0 and checkpoint_store is not None:
            if resume_mode == "resume":
                prior_cp = checkpoint_store.load()
                if prior_cp is not None:
                    cp_stage = str(prior_cp.get("stage_name") or "").strip()
                    cp_profile = str(prior_cp.get("profile") or "").strip()
                    if (cp_stage and cp_stage != spec.stage_name) or (cp_profile and cp_profile != spec.profile):
                        checkpoint_mismatch = (
                            f"checkpoint stage/profile ({cp_stage}/{cp_profile}) "
                            f"does not match ({spec.stage_name}/{spec.profile})"
                        )
                    else:
                        expected_fields: dict[str, Any] = {
                            "model": spec.model,
                            "concurrency": int(spec.concurrency),
                            "prompt_tokens": int(spec.prompt_tokens),
                            "max_tokens": int(spec.max_tokens),
                            "target_urls": sorted(str(u) for u in spec.target_urls),
                            "duration_sec": round(duration_sec, 3),
                            "request_rate": float(extra.get("request_rate", 0.0) or 0.0),
                        }
                        mismatched = [
                            key for key, expected in expected_fields.items()
                            if key in prior_cp and prior_cp[key] != expected
                        ]
                        if mismatched:
                            checkpoint_mismatch = (
                                "checkpoint workload mismatch: " + ", ".join(sorted(mismatched))
                            )
                        else:
                            start_seq = max(0, int(prior_cp.get("next_seq", 0) or 0))
                            prior_elapsed_sec = max(0.0, float(prior_cp.get("elapsed_sec", 0.0) or 0.0))
                            prior_last_req_id = str(prior_cp.get("last_req_id") or "")
                            resumed_from_checkpoint = True
            else:
                checkpoint_store.clear()

        headers = {"Content-Type": "application/json"}
        api_key = str(extra.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        timeout = httpx2.Timeout(connect=15.0, read=read_timeout, write=30.0, pool=30.0)
        limits = httpx2.Limits(max_connections=max(256, conc * 2), max_keepalive_connections=max(64, conc))
        acc = _LiveAccumulator(
            total_est=len(planned),
            duration_sec=duration_sec,
            window_sec=window_sec,
            progress_cb=progress_cb,
            prior_elapsed_sec=0.0,
        )
        collected: list[RequestTraceRecord] = []
        reasoning_toks = 0
        total_comp_toks = 0
        token_lock = threading.Lock()
        cp_lock = threading.Lock()
        cp_io_lock = asyncio.Lock()
        watermark_lock = threading.Lock()
        completed_seqs: set[int] = set()
        next_seq_box = [start_seq]

        def _mark_seq_done(seq_no: int) -> None:
            with watermark_lock:
                completed_seqs.add(int(seq_no))
                while next_seq_box[0] in completed_seqs:
                    next_seq_box[0] += 1

        cp_state: dict[str, Any] = {
            "saves": 0,
            "last_save_t": time.monotonic(),
            "last_save_count": 0,
            "last_req_id": prior_last_req_id,
        }
        stream_options_state: dict[str, Any] = {"disabled": False, "fallback_count": 0}
        idx_box = [start_seq]
        already_completed = resumed_from_checkpoint and duration_sec > 0 and prior_elapsed_sec >= duration_sec
        remaining_duration = max(0.0, duration_sec - prior_elapsed_sec) if resumed_from_checkpoint else duration_sec
        deadline = (time.monotonic() + remaining_duration) if duration_sec > 0 else 0.0
        local_stop = threading.Event()
        lag_summary: dict[str, Any] | None = None

        async def _maybe_save_checkpoint(*, force: bool = False, last_req_id: str = "") -> None:
            if duration_sec <= 0 or checkpoint_store is None:
                return
            now_cp = time.monotonic()
            payload: dict[str, Any] | None = None
            with cp_lock:
                if last_req_id:
                    cp_state["last_req_id"] = last_req_id
                if not force:
                    due_count = acc.count > 0 and (
                        acc.count - int(cp_state["last_save_count"])
                    ) >= checkpoint_every_requests
                    due_time = (now_cp - float(cp_state["last_save_t"])) >= checkpoint_every_sec
                    if not (due_count or due_time):
                        return
                elapsed_total = round(prior_elapsed_sec + max(0.0, now_cp - acc.t0), 2)
                payload = {
                    "stage_name": spec.stage_name,
                    "profile": spec.profile,
                    "resume_mode": resume_mode,
                    "next_seq": next_seq_box[0],
                    "model": spec.model,
                    "concurrency": int(spec.concurrency),
                    "prompt_tokens": int(spec.prompt_tokens),
                    "max_tokens": int(spec.max_tokens),
                    "target_urls": sorted(str(u) for u in spec.target_urls),
                    "duration_sec": round(duration_sec, 3),
                    "request_rate": float(extra.get("request_rate", 0.0) or 0.0),
                    "elapsed_sec": elapsed_total,
                    "completed_count": acc.count,
                    "ok_count": acc.ok_count,
                    "error_count": acc.error_count,
                    "total_out_tokens": acc.total_out_tokens,
                    "last_req_id": cp_state["last_req_id"],
                }
                cp_state["saves"] = int(cp_state["saves"]) + 1
                cp_state["last_save_t"] = now_cp
                cp_state["last_save_count"] = acc.count
            if payload is not None:
                async with cp_io_lock:
                    await asyncio.to_thread(checkpoint_store.save, payload)

        if not already_completed:
            async with httpx2.AsyncClient(timeout=timeout, limits=limits) as client:
                if warmup_n > 0 and spec.profile not in ("env_probe", "intel") and planned:
                    w_reqs = planned[: min(warmup_n, len(planned))]
                    await asyncio.gather(
                        *(
                            self._send_one_httpx(
                                client,
                                w,
                                headers,
                                stop_ev=stop_ev,
                                captured_responses=None,
                                max_retry=0,
                                extra_params=extra,
                                stream_options_state=stream_options_state,
                                executor=executor,
                                record_routing=False,
                            )
                            for w in w_reqs
                        )
                    )
                    acc.t0 = time.monotonic()

                ordered_by_session = bool(extra.get("ordered_by_session", False)) and duration_sec <= 0
                session_groups = _group_requests_by_session(planned) if ordered_by_session else []
                group_idx_box = [0]

                async def _dispatch_one(req: PlannedRequest, seq_no: int) -> bool:
                    nonlocal reasoning_toks, total_comp_toks
                    if pacer is not None:
                        delay = pacer.reserve_delay()
                        if delay > 0:
                            await asyncio.sleep(delay)
                    if stop_ev.is_set() or local_stop.is_set():
                        return False
                    pause_ms = int(req.extra.get("tool_pause_ms", req.extra.get("turn_pause_ms", 0)) or 0)
                    if pause_ms > 0 and req.turn_idx > 0:
                        await asyncio.sleep(min(pause_ms, 5000) / 1000.0)
                    with acc.lock:
                        acc.in_flight += 1
                    try:
                        tr, r_tok = await self._send_one_httpx(
                            client,
                            req,
                            headers,
                            stop_ev=stop_ev,
                            captured_responses=captured_responses,
                            max_retry=max_retry,
                            extra_params=extra,
                            stream_options_state=stream_options_state,
                            executor=executor,
                        )
                    finally:
                        with acc.lock:
                            acc.in_flight = max(0, acc.in_flight - 1)
                    with token_lock:
                        reasoning_toks += r_tok
                        total_comp_toks += tr.completion_tokens
                    acc.record(tr, req.is_cold)
                    _mark_seq_done(seq_no)
                    if trace_writer is not None:
                        trace_writer.append(tr)
                    else:
                        collected.append(tr)
                    await _maybe_save_checkpoint(force=False, last_req_id=req.req_id)
                    if cb is not None:
                        if not tr.error_code and 200 <= tr.http_status < 300:
                            cb.record_success()
                        elif tr.error_code != "ABORTED" and cb.record_failure():
                            local_stop.set()
                            stop_ev.set()
                            return False
                    return True

                async def _worker() -> None:
                    while not stop_ev.is_set() and not local_stop.is_set():
                        if ordered_by_session:
                            g_idx = group_idx_box[0]
                            if g_idx >= len(session_groups):
                                break
                            group_idx_box[0] += 1
                            for req in session_groups[g_idx]:
                                if stop_ev.is_set() or local_stop.is_set():
                                    break
                                seq = idx_box[0]
                                idx_box[0] += 1
                                if not await _dispatch_one(req, seq):
                                    break
                            continue
                        if duration_sec > 0:
                            if time.monotonic() >= deadline or not planned:
                                break
                            seq = idx_box[0]
                            idx_box[0] += 1
                            req = _clone_for_cycle(planned[seq % len(planned)], seq // len(planned))
                        else:
                            seq = idx_box[0]
                            if seq >= len(planned):
                                break
                            idx_box[0] += 1
                            req = planned[seq]
                        if not await _dispatch_one(req, seq):
                            break

                lag_monitor = (
                    EventLoopLagMonitor(interval_sec=float(extra.get("event_loop_lag_interval_sec", 0.02) or 0.02))
                    if measure_lag
                    else None
                )
                if lag_monitor is not None:
                    lag_monitor.start()
                try:
                    if ordered_by_session:
                        worker_n = max(1, min(conc, len(session_groups)))
                    else:
                        worker_n = max(1, min(conc, len(planned) if duration_sec <= 0 else conc))
                    await asyncio.gather(*(_worker() for _ in range(worker_n)))
                finally:
                    if lag_monitor is not None:
                        lag_summary = await lag_monitor.stop()

            await _maybe_save_checkpoint(force=True)
        meta: dict[str, Any] = {
            "transport": "httpx_async",
            "circuit_breaker_tripped": bool(cb and cb.tripped),
            "warmup_requests": min(warmup_n, len(planned)) if spec.profile not in ("env_probe", "intel") else 0,
        }
        meta = attach_routing_metadata(meta, prepared)
        if lag_summary is not None:
            meta["event_loop_lag"] = lag_summary
        if stream_options_state["fallback_count"] > 0:
            meta["stream_options_rejected"] = True
            meta["stream_options_fallback_count"] = int(stream_options_state["fallback_count"])
        if total_comp_toks > 0 and reasoning_toks > 0:
            meta["reasoning_tokens_ratio"] = round(reasoning_toks / total_comp_toks, 4)
        if duration_sec > 0 and acc.soak is not None:
            windows, drift = acc.soak.finalize()
            meta["soak_windows"] = windows
            meta["soak_drift"] = drift
            meta["_stream_stats"] = acc
            if checkpoint_store is not None:
                cp_meta_out: dict[str, Any] = {
                    "path": str(checkpoint_store.path),
                    "resume_mode": resume_mode,
                    "resumed": resumed_from_checkpoint,
                    "already_completed": already_completed,
                    "start_seq": start_seq,
                    "next_seq": next_seq_box[0],
                    "prior_elapsed_sec": round(prior_elapsed_sec, 2),
                    "evidence_scope": "post_resume_segment" if resumed_from_checkpoint else "full",
                    "saved_count": int(cp_state["saves"]),
                }
                if checkpoint_mismatch:
                    cp_meta_out["checkpoint_mismatch"] = checkpoint_mismatch
                meta["soak_checkpoint"] = cp_meta_out
        if stop_ev.is_set() and not (cb and cb.tripped) and duration_sec <= 0:
            seen_ids = {t.req_id for t in collected}
            for r in planned:
                if r.req_id not in seen_ids:
                    collected.append(self._aborted_trace(r))
        return collected, meta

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
        psha = _prompt_sha256(req.payload)
        so_state = stream_options_state if stream_options_state is not None else {"disabled": False, "fallback_count": 0}
        if executor is None:
            single_spec = StageSpec(
                seq_no=0, stage_name="request", node_id="", profile="_shard",
                model="", concurrency=1, extra_params=dict(extra_params or {}),
            )
            executor = prepare_runtime_executor(single_spec, [req]).executor
        base_headers = dict(headers)
        logical_seq = executor.allocate_seq()
        last_res: tuple[RequestTraceRecord, int] | None = None
        for attempt in range(max_retry + 1):
            routed = executor.prepare(req, seq=logical_seq, headers=base_headers)
            retried_without_stream_options = False
            while True:
                body, injected_so = _request_body_with_flags(
                    routed.body,
                    extra_params,
                    disable_stream_options=bool(so_state.get("disabled", False)),
                )
                req_headers = dict(routed.headers)
                url = _normalize_chat_url(routed.url)
                injected_dp = bool(routed.injected_dp)
                ts_start = time.time_ns()
                t_start = time.monotonic()
                first_token_t: float | None = None
                token_times: list[float] = []
                content_chunks: list[str] = []
                reasoning_deltas = 0
                usage: dict[str, Any] | None = None
                finish_reason = ""
                http_status = 200
                err_code = ""
                err_body = ""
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
                                        err_body = raw_err[:2048].decode("utf-8", errors="replace") if isinstance(raw_err, (bytes, bytearray)) else str(raw_err)[:2048]
                                    except Exception:
                                        err_body = ""
                                elif hasattr(resp, "error_body"):
                                    err_body = str(resp.error_body or "")[:2048]
                        else:
                            async for raw_line in resp.aiter_lines():
                                if stop_ev.is_set():
                                    err_code = "ABORTED"
                                    break
                                parsed = _parse_sse_json(raw_line)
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
                except Exception as exc:
                    http_status = 0
                    err_code = type(exc).__name__
                elapsed_ms = (time.monotonic() - t_start) * 1000.0

                if (
                    injected_so
                    and not retried_without_stream_options
                    and not stop_ev.is_set()
                    and _is_stream_options_rejection(http_status, err_body)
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
                if outcome.action in ("retry_dp_fallback", "retry_url_fallback") and outcome.retry_attempt is not None:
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

            tr = self._finalize_trace(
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
            usage_tokens = _usage_completion_tokens(usage)
            reasoning_tokens = _usage_reasoning_tokens(usage)
            if reasoning_tokens is None:
                reasoning_tokens = reasoning_deltas if usage_tokens is None else 0
            last_res = (tr, reasoning_tokens)
            if attempt < max_retry and not stop_ev.is_set() and is_retryable_failure(http_status, err_code):
                await asyncio.sleep(retry_backoff_sec(attempt))
                continue
            if captured_responses is not None:
                captured_responses[req.req_id] = "".join(content_chunks)[:8192]
            return last_res
        assert last_res is not None
        return last_res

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
        prepared = prepared_routing or prepare_runtime_executor(
            spec, planned, shard_context=shard_context
        )
        executor = prepared.executor
        extra = spec.extra_params
        timeout_sec = float(extra.get("request_timeout_sec", 120.0))
        api_key = str(extra.get("api_key") or "").strip()
        max_retry = max(0, int(extra.get("transient_retry_max", 0) or 0))
        duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
        window_sec = max(5.0, float(extra.get("window_sec", 60.0) or 60.0))
        pacer = self._build_pacer(spec)
        warmup_n = max(0, int(extra.get("warmup_requests", 0) or 0))
        warmup_reqs = (
            planned[: min(warmup_n, len(planned))]
            if warmup_n > 0 and spec.profile not in ("env_probe", "intel") and planned
            else []
        )
        resume_mode = str(extra.get("resume_mode", "fresh") or "fresh").strip().lower()
        checkpoint_every_requests = max(1, int(extra.get("checkpoint_every_requests", 25) or 25))
        checkpoint_every_sec = max(0.5, float(extra.get("checkpoint_every_sec", 15.0) or 15.0))
        start_seq = 0
        prior_elapsed_sec = 0.0
        prior_last_req_id = ""
        resumed_from_checkpoint = False
        checkpoint_mismatch = ""
        if duration_sec > 0 and checkpoint_store is not None:
            if resume_mode == "resume":
                prior_cp = checkpoint_store.load()
                if prior_cp is not None:
                    cp_stage = str(prior_cp.get("stage_name") or "").strip()
                    cp_profile = str(prior_cp.get("profile") or "").strip()
                    if (cp_stage and cp_stage != spec.stage_name) or (cp_profile and cp_profile != spec.profile):
                        checkpoint_mismatch = (
                            f"checkpoint stage/profile ({cp_stage}/{cp_profile}) "
                            f"does not match ({spec.stage_name}/{spec.profile})"
                        )
                    else:
                        expected_fields: dict[str, Any] = {
                            "model": spec.model,
                            "concurrency": int(spec.concurrency),
                            "prompt_tokens": int(spec.prompt_tokens),
                            "max_tokens": int(spec.max_tokens),
                            "target_urls": sorted(str(u) for u in spec.target_urls),
                            "duration_sec": round(duration_sec, 3),
                            "request_rate": float(extra.get("request_rate", 0.0) or 0.0),
                        }
                        mismatched = [
                            key for key, expected in expected_fields.items()
                            if key in prior_cp and prior_cp[key] != expected
                        ]
                        if mismatched:
                            checkpoint_mismatch = (
                                "checkpoint workload mismatch: " + ", ".join(sorted(mismatched))
                            )
                        else:
                            start_seq = max(0, int(prior_cp.get("next_seq", 0) or 0))
                            prior_elapsed_sec = max(0.0, float(prior_cp.get("elapsed_sec", 0.0) or 0.0))
                            prior_last_req_id = str(prior_cp.get("last_req_id") or "")
                            resumed_from_checkpoint = True
            else:
                checkpoint_store.clear()
        totals_lock = threading.Lock()
        totals = {
            "comp": 0,
            "reasoning": 0,
            "so_disabled": False,
            "so_fallback_count": 0,
        }

        def _send_one(req: PlannedRequest, *, record_trace: bool = True) -> RequestTraceRecord:
            if stop_ev.is_set():
                return self._aborted_trace(req)
            if pacer is not None:
                delay = pacer.reserve_delay()
                if delay > 0:
                    time.sleep(delay)
            pause_ms = int(req.extra.get("tool_pause_ms", req.extra.get("turn_pause_ms", 0)) or 0)
            if pause_ms > 0 and req.turn_idx > 0:
                time.sleep(min(pause_ms, 5000) / 1000.0)
            psha = _prompt_sha256(req.payload)
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            logical_seq = executor.allocate_seq()
            last_tr: RequestTraceRecord | None = None
            for attempt in range(max_retry + 1):
                routed = executor.prepare(req, seq=logical_seq, headers=headers)
                retried_without_so = False
                while True:
                    with totals_lock:
                        disable_so = bool(totals["so_disabled"])
                    req_body_dict, injected_so = _request_body_with_flags(
                        routed.body, extra, disable_stream_options=disable_so
                    )
                    req_headers = dict(routed.headers)
                    injected_dp = bool(routed.injected_dp)
                    body = json.dumps(req_body_dict).encode("utf-8")
                    url = _normalize_chat_url(routed.url)
                    ts_start, t_start = time.time_ns(), time.monotonic()
                    first_token_t: float | None = None
                    token_times: list[float] = []
                    content_chunks: list[str] = []
                    reasoning_deltas = 0
                    usage: dict[str, Any] | None = None
                    finish_reason, http_status, err_code, err_body = "", 200, "", ""
                    http_req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
                    try:
                        with urllib.request.urlopen(http_req, timeout=timeout_sec) as resp:  # noqa: S310
                            http_status = getattr(resp, "status", 200)
                            for raw_b in resp:
                                if stop_ev.is_set():
                                    err_code = "ABORTED"
                                    break
                                parsed = _parse_sse_json(raw_b.decode("utf-8", errors="replace"))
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
                                err_body = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, (bytes, bytearray)) else str(raw_err)
                            except Exception:
                                err_body = str(getattr(exc, "reason", "") or "")
                    except Exception as exc:
                        http_status, err_code = 0, type(exc).__name__
                    elapsed_ms = (time.monotonic() - t_start) * 1000.0
                    if (
                        injected_so
                        and not retried_without_so
                        and not stop_ev.is_set()
                        and _is_stream_options_rejection(http_status, err_body)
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
                    if outcome.action in ("retry_dp_fallback", "retry_url_fallback") and outcome.retry_attempt is not None:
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
                last_tr = self._finalize_trace(
                    req=req, prompt_sha=psha, ts_start=ts_start, t_start=t_start,
                    first_token_t=first_token_t, token_times=token_times,
                    content_chunks=content_chunks, finish_reason=finish_reason,
                    http_status=http_status, err_code=err_code, usage=usage,
                )
                if attempt < max_retry and not stop_ev.is_set() and is_retryable_failure(http_status, err_code):
                    time.sleep(retry_backoff_sec(attempt))
                    continue
                if captured_responses is not None:
                    captured_responses[req.req_id] = "".join(content_chunks)[:8192]
                if trace_writer is not None and record_trace:
                    trace_writer.append(last_tr)
                if record_trace:
                    usage_tokens = _usage_completion_tokens(usage)
                    reasoning_tokens = _usage_reasoning_tokens(usage)
                    if reasoning_tokens is None:
                        reasoning_tokens = reasoning_deltas if usage_tokens is None else 0
                    with totals_lock:
                        totals["comp"] += last_tr.completion_tokens
                        totals["reasoning"] += reasoning_tokens
                return last_tr
            assert last_tr is not None
            return last_tr

        already_completed = resumed_from_checkpoint and duration_sec > 0 and prior_elapsed_sec >= duration_sec
        acc = (
            _LiveAccumulator(
                total_est=len(planned),
                duration_sec=duration_sec,
                window_sec=window_sec,
                progress_cb=progress_cb,
                prior_elapsed_sec=0.0,
            )
            if duration_sec > 0
            else None
        )
        cp_lock = threading.Lock()
        watermark_lock = threading.Lock()
        completed_seqs: set[int] = set()
        next_seq_box = [start_seq]

        def _mark_seq_done(seq_no: int) -> None:
            with watermark_lock:
                completed_seqs.add(int(seq_no))
                while next_seq_box[0] in completed_seqs:
                    next_seq_box[0] += 1
        cp_state: dict[str, Any] = {
            "saves": 0,
            "last_save_t": time.monotonic(),
            "last_save_count": 0,
            "last_req_id": prior_last_req_id,
        }
        idx_box = [start_seq]

        def _maybe_save_urllib_cp(*, force: bool = False, last_req_id: str = "") -> None:
            if duration_sec <= 0 or checkpoint_store is None or acc is None:
                return
            now_cp = time.monotonic()
            with cp_lock:
                if last_req_id:
                    cp_state["last_req_id"] = last_req_id
                if not force:
                    due_count = acc.count > 0 and (
                        acc.count - int(cp_state["last_save_count"])
                    ) >= checkpoint_every_requests
                    due_time = (now_cp - float(cp_state["last_save_t"])) >= checkpoint_every_sec
                    if not (due_count or due_time):
                        return
                elapsed_total = round(prior_elapsed_sec + max(0.0, now_cp - acc.t0), 2)
                checkpoint_store.save(
                    {
                    "stage_name": spec.stage_name,
                    "profile": spec.profile,
                    "resume_mode": resume_mode,
                    "next_seq": next_seq_box[0],
                    "model": spec.model,
                    "concurrency": int(spec.concurrency),
                    "prompt_tokens": int(spec.prompt_tokens),
                    "max_tokens": int(spec.max_tokens),
                    "target_urls": sorted(str(u) for u in spec.target_urls),
                    "duration_sec": round(duration_sec, 3),
                    "request_rate": float(extra.get("request_rate", 0.0) or 0.0),
                    "elapsed_sec": elapsed_total,
                    "completed_count": acc.count,
                    "ok_count": acc.ok_count,
                    "error_count": acc.error_count,
                    "total_out_tokens": acc.total_out_tokens,
                        "last_req_id": cp_state["last_req_id"],
                    }
                )
                cp_state["saves"] = int(cp_state["saves"]) + 1
                cp_state["last_save_t"] = now_cp
                cp_state["last_save_count"] = acc.count

        traces: list[RequestTraceRecord] = []
        if not already_completed:
            if warmup_reqs:
                with ThreadPoolExecutor(max_workers=max(1, min(spec.concurrency, len(warmup_reqs)))) as wpool:
                    list(wpool.map(lambda r: _send_one(r, record_trace=False), warmup_reqs))
                if acc is not None:
                    acc.t0 = time.monotonic()
            if duration_sec > 0 and acc is not None:
                remaining_duration = max(0.0, duration_sec - prior_elapsed_sec) if resumed_from_checkpoint else duration_sec
                deadline = time.monotonic() + remaining_duration
                seq_lock = threading.Lock()

                def _soak_worker() -> None:
                    while not stop_ev.is_set():
                        if time.monotonic() >= deadline or not planned:
                            break
                        with seq_lock:
                            seq = idx_box[0]
                            idx_box[0] += 1
                        req = _clone_for_cycle(planned[seq % len(planned)], seq // len(planned))
                        tr = _send_one(req, record_trace=True)
                        acc.record(tr, req.is_cold)
                        _mark_seq_done(seq)
                        if trace_writer is None:
                            with seq_lock:
                                traces.append(tr)
                        _maybe_save_urllib_cp(force=False, last_req_id=req.req_id)

                with ThreadPoolExecutor(max_workers=max(1, spec.concurrency)) as pool:
                    futs = [pool.submit(_soak_worker) for _ in range(max(1, spec.concurrency))]
                    for fut in futs:
                        fut.result()
                _maybe_save_urllib_cp(force=True)
            elif bool(extra.get("ordered_by_session", False)):
                session_groups = _group_requests_by_session(planned)

                def _run_session_group(group: list[PlannedRequest]) -> list[RequestTraceRecord]:
                    out_rows: list[RequestTraceRecord] = []
                    for req in group:
                        if stop_ev.is_set():
                            out_rows.append(self._aborted_trace(req))
                            continue
                        out_rows.append(_send_one(req))
                    return out_rows

                with ThreadPoolExecutor(max_workers=max(1, min(spec.concurrency, len(session_groups) or 1))) as pool:
                    for group_traces in pool.map(_run_session_group, session_groups):
                        traces.extend(group_traces)
            else:
                with ThreadPoolExecutor(max_workers=max(1, spec.concurrency)) as pool:
                    traces = list(pool.map(_send_one, planned))
        meta: dict[str, Any] = {
            "transport": "urllib_threadpool",
        }
        meta = attach_routing_metadata(meta, prepared)
        if warmup_reqs:
            meta["warmup_requests"] = len(warmup_reqs)
        if totals["so_fallback_count"] > 0:
            meta["stream_options_rejected"] = True
            meta["stream_options_fallback_count"] = int(totals["so_fallback_count"])
        if totals["comp"] > 0 and totals["reasoning"] > 0:
            meta["reasoning_tokens_ratio"] = round(totals["reasoning"] / totals["comp"], 4)
        if duration_sec > 0 and acc is not None and acc.soak is not None:
            windows, drift = acc.soak.finalize()
            meta["soak_windows"] = windows
            meta["soak_drift"] = drift
            meta["_stream_stats"] = acc
            if checkpoint_store is not None:
                cp_meta_out: dict[str, Any] = {
                    "path": str(checkpoint_store.path),
                    "resume_mode": resume_mode,
                    "resumed": resumed_from_checkpoint,
                    "already_completed": already_completed,
                    "start_seq": start_seq,
                    "next_seq": next_seq_box[0],
                    "prior_elapsed_sec": round(prior_elapsed_sec, 2),
                    "evidence_scope": "post_resume_segment" if resumed_from_checkpoint else "full",
                    "saved_count": int(cp_state["saves"]),
                }
                if checkpoint_mismatch:
                    cp_meta_out["checkpoint_mismatch"] = checkpoint_mismatch
                meta["soak_checkpoint"] = cp_meta_out
        return traces, meta

    @staticmethod
    def _write_eval_archive(
        *, spec: StageSpec, planned: list[PlannedRequest], traces: list[RequestTraceRecord],
        captured: dict[str, str], work_dir: Path, job_id: str,
    ) -> Path | None:
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or "stage"))[:48]
        by_id = {t.req_id: t for t in traces}
        lines: list[str] = []
        if spec.profile == "intel":
            archive_name, inner_name = f"intel_{safe_id}.tar.gz", "intel_results.jsonl"
            for req in planned:
                tr = by_id.get(req.req_id)
                resp_text = captured.get(req.req_id, "")
                dim = normalize_intel_dimension(req.extra.get("dimension"))
                http_status = tr.http_status if tr else 0
                finish_reason = tr.finish_reason if tr else ""
                rec: dict[str, Any] = {
                    "req_id": req.req_id, "case_id": req.extra.get("case_id", req.req_id),
                    "dimension": dim, "response": resp_text, "output": resp_text,
                    "http_status": http_status, "error_code": tr.error_code if tr else "",
                    "ok": bool(tr and http_status == 200 and not tr.error_code),
                    "error": tr.error_code if tr else "missing_trace",
                    "finish_reason": finish_reason,
                    "truncated": finish_reason.lower() in {"length", "max_tokens"},
                    "completion_tokens": tr.completion_tokens if tr else 0,
                    "content_empty": tr.content_empty if tr else True, "tag_leak_flag": tr.tag_leak_flag if tr else False,
                }
                for key in (
                    "grader_type",
                    "expected",
                    "expected_needles",
                    "needles",
                    "tests",
                    "difficulty",
                    "category",
                    "suite_version",
                    "source_suite",
                    "source_version",
                    "lang",
                ):
                    if key in req.extra:
                        rec[key] = req.extra[key]
                if dim == "deterministic_execution" and "expected" in req.extra:
                    expected_text = str(req.extra["expected"]).strip()
                    rec["exact_match"] = resp_text.strip().strip("`").strip() == expected_text
                lines.append(json.dumps(rec, ensure_ascii=False))
        else:
            archive_name, inner_name = f"tp_probe_{safe_id}.tar.gz", "tp_probe.jsonl"
            for req in planned:
                tr = by_id.get(req.req_id)
                lines.append(json.dumps({
                    "req_id": req.req_id, "template_id": req.template_id,
                    "http_status": tr.http_status if tr else 0, "error_code": tr.error_code if tr else "",
                    "content_empty": tr.content_empty if tr else True, "tag_leak_flag": tr.tag_leak_flag if tr else False,
                    "finish_reason": tr.finish_reason if tr else "", "ttft_ms": tr.ttft_ms if tr else None, "e2e_ms": tr.e2e_ms if tr else None,
                }, ensure_ascii=False))
        if not lines:
            return None
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        out_path = work_dir / archive_name
        with tarfile.open(out_path, "w:gz") as tar:
            info = tarfile.TarInfo(name=inner_name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        return out_path

    @staticmethod
    def _aborted_trace(req: PlannedRequest) -> RequestTraceRecord:
        now_ns = time.time_ns()
        return RequestTraceRecord(
            req_id=req.req_id, ts_start_ns=now_ns, ts_end_ns=now_ns, template_id=req.template_id,
            prompt_sha256=_prompt_sha256(req.payload), prompt_tokens=req.prompt_tokens_est,
            completion_tokens=0, http_status=0, error_code="ABORTED",
            worker_url=req.worker_url, user_id=req.user_id, turn_idx=req.turn_idx,
        )

    @staticmethod
    def _finalize_trace(
        *, req: PlannedRequest, prompt_sha: str, ts_start: int, t_start: float,
        first_token_t: float | None, token_times: list[float], content_chunks: list[str],
        finish_reason: str, http_status: int, err_code: str,
        usage: dict[str, Any] | None = None,
    ) -> RequestTraceRecord:
        t_end, ts_end = time.monotonic(), time.time_ns()
        e2e_ms = round((t_end - t_start) * 1000.0, 2)
        ttft_ms = round((first_token_t - t_start) * 1000.0, 2) if first_token_t is not None else None
        ok = not err_code and 200 <= http_status < 300
        usage_tokens = _usage_completion_tokens(usage)
        usage_prompt_tokens = _usage_prompt_tokens(usage)
        usage_cached_tokens = _usage_cached_tokens(usage)
        reasoning_tokens = _usage_reasoning_tokens(usage)
        prompt_tokens_final = (
            usage_prompt_tokens if (usage_prompt_tokens is not None and usage_prompt_tokens > 0) else req.prompt_tokens_est
        )
        if usage_tokens is not None:
            comp_tokens = usage_tokens
            token_count_source = "usage"
        else:
            comp_tokens = len(token_times)
            token_count_source = "chunk_fallback" if ok else ""
        gen_duration_sec = _usage_generation_duration_sec(usage)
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
        tag_leak = ("</think>" in full_text and "<think>" not in full_text) or ("<|tool_call" in full_text)
        return RequestTraceRecord(
            req_id=req.req_id, ts_start_ns=ts_start, ts_end_ns=ts_end,
            template_id=req.template_id, prompt_sha256=prompt_sha,
            prompt_tokens=prompt_tokens_final, completion_tokens=comp_tokens,
            ttft_ms=ttft_ms, tpot_ms=tpot_ms, itl_ms=itl_ms, e2e_ms=e2e_ms,
            finish_reason=finish_reason, http_status=http_status, error_code=err_code,
            worker_url=req.worker_url, user_id=req.user_id, turn_idx=req.turn_idx,
            content_empty=(not err_code and not full_text.strip()), tag_leak_flag=tag_leak,
            token_count_source=token_count_source, tpot_basis=tpot_basis,
            itl_basis=itl_basis, reasoning_tokens=reasoning_tokens,
            cached_tokens=usage_cached_tokens,
        )

    @staticmethod
    def _validate_tool_call_responses(captured: dict[str, str]) -> dict[str, Any]:
        total, valid_json, valid_schema = len(captured), 0, 0
        for raw_text in captured.values():
            try:
                obj = _loads_json_response(raw_text)
            except (ValueError, TypeError):
                continue
            valid_json += 1
            if isinstance(obj, dict) and isinstance(obj.get("tool"), str) and bool(obj["tool"].strip()) and isinstance(obj.get("arguments"), dict):
                valid_schema += 1
        return {
            "total": total, "valid_json_count": valid_json, "valid_schema_count": valid_schema,
            "tool_call_valid_rate": round(valid_schema / total, 4) if total else 0.0,
        }

    @staticmethod
    def _validate_json_schema_responses(captured: dict[str, str]) -> dict[str, Any]:
        total, valid_json, valid_schema = len(captured), 0, 0
        for raw_text in captured.values():
            try:
                obj = _loads_json_response(raw_text)
            except (ValueError, TypeError):
                continue
            valid_json += 1
            if (
                isinstance(obj, dict)
                and isinstance(obj.get("summary"), str)
                and obj.get("severity") in ("low", "medium", "high")
                and isinstance(obj.get("findings"), list)
                and isinstance(obj.get("actions"), list)
            ):
                valid_schema += 1
        return {
            "total": total, "valid_json_count": valid_json, "valid_schema_count": valid_schema,
            "schema_valid_rate": round(valid_schema / total, 4) if total else 0.0,
        }

    @staticmethod
    def _aggregate(
        *, spec: StageSpec, traces: list[RequestTraceRecord], wall_sec: float, meta: dict[str, Any],
        planned: list[PlannedRequest] | None = None, captured_responses: dict[str, str] | None = None,
        stream_stats: _LiveAccumulator | None = None,
    ) -> NormalizedBenchResult:
        extra_out = dict(meta)
        if stream_stats is not None:
            total_req, ok_cnt, err_cnt = stream_stats.count, stream_stats.ok_count, stream_stats.error_count
            ttfts, tpots, itls, e2es = stream_stats.ttfts.values, stream_stats.tpots.values, stream_stats.itls.values, stream_stats.e2es.values
            total_out_tokens = stream_stats.total_out_tokens
            ttft_cold_p95 = stream_stats.cold_ttfts.pct(95.0)
            ttft_warm_p95 = stream_stats.warm_ttfts.pct(95.0)
            ttft_gt_120s, finish_len, empty_cnt, tag_leak = stream_stats.ttft_gt_120s, stream_stats.finish_length, stream_stats.empty_content, stream_stats.tag_leak
            usage_cnt = stream_stats.usage_token_count
            chunk_fb_cnt = stream_stats.chunk_fallback_count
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
            tpot_bases = {t.tpot_basis for t in ok_traces if t.tpot_basis}
            itl_bases = {t.itl_basis for t in ok_traces if t.itl_basis}
            ttft_cold_p95 = ttft_warm_p95 = None
            if planned:
                cold_map = {r.req_id: r.is_cold for r in planned}
                c_vals = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None and cold_map.get(t.req_id, True)]
                w_vals = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None and not cold_map.get(t.req_id, True)]
                ttft_cold_p95 = round(percentile(c_vals, 95.0), 2) if c_vals else None
                ttft_warm_p95 = round(percentile(w_vals, 95.0), 2) if w_vals else None
            ttft_gt_120s = sum(1 for x in ttfts if x > TTFT_HARD_TIMEOUT_MS)
            finish_len = sum(1 for t in ok_traces if t.finish_reason == "length")
            empty_cnt = sum(1 for t in ok_traces if t.content_empty)
            tag_leak = sum(1 for t in ok_traces if t.tag_leak_flag)

        if usage_cnt > 0 or chunk_fb_cnt > 0:
            extra_out["token_count_source"] = (
                "usage" if chunk_fb_cnt == 0 else ("chunk_fallback" if usage_cnt == 0 else "mixed")
            )
            extra_out["token_count_source_breakdown"] = {"usage": usage_cnt, "chunk_fallback": chunk_fb_cnt}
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

        if ttft_cold_p95 and ttft_warm_p95 and ttft_warm_p95 > 0:
            extra_out["cold_vs_warm_speedup"] = round(ttft_cold_p95 / ttft_warm_p95, 3)

        pos_tpots = [x for x in tpots if x > 0]
        single_stream_tps = round(sum(1000.0 / x for x in pos_tpots) / len(pos_tpots), 2) if pos_tpots else None

        if ("slo_ttft_ms" in spec.extra_params or "slo_tpot_ms" in spec.extra_params) and stream_stats is None:
            slo_ttft = float(spec.extra_params.get("slo_ttft_ms", 2000.0))
            slo_tpot = float(spec.extra_params.get("slo_tpot_ms", 50.0))
            ok_t = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
            compliant = sum(1 for t in ok_t if t.ttft_ms is not None and t.ttft_ms <= slo_ttft and (t.tpot_ms is None or t.tpot_ms <= slo_tpot))
            extra_out["goodput"] = {
                "total_requests": total_req, "slo_compliant_count": compliant,
                "slo_attainment_rate": round(compliant / total_req, 4) if total_req else 0.0,
                "goodput_rps": round(compliant / max(0.001, wall_sec), 3),
                "slo_ttft_ms": slo_ttft, "slo_tpot_ms": slo_tpot,
            }

        usage_cache_hit_rate: float | None = None
        if stream_stats is None:
            ok_with_cache = [
                t
                for t in traces
                if not t.error_code and 200 <= t.http_status < 300 and t.cached_tokens is not None and t.prompt_tokens > 0
            ]
            if ok_with_cache:
                total_prompt = sum(t.prompt_tokens for t in ok_with_cache)
                total_cached = sum(min(t.prompt_tokens, max(0, int(t.cached_tokens or 0))) for t in ok_with_cache)
                if total_prompt > 0:
                    usage_cache_hit_rate = round(max(0.0, min(1.0, total_cached / total_prompt)), 4)
                cold_map_cache = {r.req_id: r.is_cold for r in planned} if planned else {}
                warm_cache_rows = [t for t in ok_with_cache if not cold_map_cache.get(t.req_id, t.turn_idx == 0)]
                warm_hit_rate: float | None = None
                warm_hit_consistency: float | None = None
                hit_threshold = max(0.05, min(0.95, float(spec.extra_params.get("warm_hit_threshold", 0.5) or 0.5)))
                if warm_cache_rows:
                    w_prompt = sum(t.prompt_tokens for t in warm_cache_rows)
                    w_cached = sum(min(t.prompt_tokens, max(0, int(t.cached_tokens or 0))) for t in warm_cache_rows)
                    if w_prompt > 0:
                        warm_hit_rate = round(max(0.0, min(1.0, w_cached / w_prompt)), 4)
                    consistent_hits = sum(
                        1
                        for t in warm_cache_rows
                        if (min(t.prompt_tokens, max(0, int(t.cached_tokens or 0))) / t.prompt_tokens) >= hit_threshold
                    )
                    warm_hit_consistency = round(consistent_hits / len(warm_cache_rows), 4)
                extra_out["kv_cache_usage"] = {
                    "reported_requests": len(ok_with_cache),
                    "prompt_tokens_total": total_prompt,
                    "cached_tokens_total": total_cached,
                    "usage_cache_hit_rate": usage_cache_hit_rate,
                    "warm_reported_requests": len(warm_cache_rows),
                    "warm_cache_hit_rate": warm_hit_rate,
                    "warm_hit_consistency": warm_hit_consistency,
                    "warm_hit_threshold": hit_threshold,
                }
                if warm_hit_rate is not None:
                    extra_out["warm_cache_hit_rate"] = warm_hit_rate
                if warm_hit_consistency is not None:
                    extra_out["warm_hit_consistency"] = warm_hit_consistency

        if stream_stats is None:
            tmpl_buckets: dict[str, list[RequestTraceRecord]] = {}
            for t in traces:
                tmpl_buckets.setdefault(t.template_id or "default", []).append(t)
            if len(tmpl_buckets) >= 2:
                breakdown: dict[str, dict[str, Any]] = {}
                for tid, rows in sorted(tmpl_buckets.items()):
                    ok_r = [r for r in rows if not r.error_code and 200 <= r.http_status < 300]
                    r_ttft = [r.ttft_ms for r in ok_r if r.ttft_ms is not None]
                    r_tpot = [r.tpot_ms for r in ok_r if r.tpot_ms is not None]
                    r_itl = [r.itl_ms for r in ok_r if r.itl_ms is not None]
                    r_cache_rows = [r for r in ok_r if r.cached_tokens is not None and r.prompt_tokens > 0]
                    r_cache_rate: float | None = None
                    if r_cache_rows:
                        rp = sum(r.prompt_tokens for r in r_cache_rows)
                        rc = sum(min(r.prompt_tokens, max(0, int(r.cached_tokens or 0))) for r in r_cache_rows)
                        if rp > 0:
                            r_cache_rate = round(max(0.0, min(1.0, rc / rp)), 4)
                    entry: dict[str, Any] = {
                        "count": len(rows), "ok_count": len(ok_r),
                        "ttft_p50_ms": round(percentile(r_ttft, 50.0), 2) if r_ttft else None,
                        "ttft_p95_ms": round(percentile(r_ttft, 95.0), 2) if r_ttft else None,
                        "tpot_p95_ms": round(percentile(r_tpot, 95.0), 2) if r_tpot else None,
                        "itl_p95_ms": round(percentile(r_itl, 95.0), 2) if r_itl else None,
                    }
                    if r_cache_rate is not None:
                        entry["cache_hit_rate"] = r_cache_rate
                    breakdown[tid] = entry
                extra_out["template_breakdown"] = breakdown

        if spec.profile == "tool_call_gate" and captured_responses is not None:
            extra_out["tool_call_validation"] = HttpxAsyncLoadGen._validate_tool_call_responses(captured_responses)
        if spec.profile == "structured_json_constrained" and captured_responses is not None:
            extra_out["schema_validation"] = HttpxAsyncLoadGen._validate_json_schema_responses(captured_responses)

        return NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX, profile=spec.profile, load_mode=spec.load_mode, model=spec.model,
            concurrency=spec.concurrency, total_requests=total_req, ok_count=ok_cnt, error_count=err_cnt,
            wall_sec=round(wall_sec, 3),
            ttft_p50_ms=round(percentile(ttfts, 50.0), 2) if ttfts else None,
            ttft_p95_ms=round(percentile(ttfts, 95.0), 2) if ttfts else None,
            ttft_p99_ms=round(percentile(ttfts, 99.0), 2) if ttfts else None,
            ttft_max_ms=round(max(ttfts), 2) if ttfts else None,
            ttft_cold_p95_ms=ttft_cold_p95, ttft_warm_p95_ms=ttft_warm_p95,
            tpot_p50_ms=round(percentile(tpots, 50.0), 2) if tpots else None,
            tpot_p95_ms=round(percentile(tpots, 95.0), 2) if tpots else None,
            tpot_p99_ms=round(percentile(tpots, 99.0), 2) if tpots else None,
            itl_p95_ms=round(percentile(itls, 95.0), 2) if itls else None,
            e2e_p95_ms=round(percentile(e2es, 95.0), 2) if e2es else None,
            agg_output_tps=round(total_out_tokens / wall_sec, 2) if total_out_tokens else 0.0,
            single_stream_tps=single_stream_tps,
            cache_hit_rate=usage_cache_hit_rate,
            ttft_gt_120s_count=ttft_gt_120s, finish_length_count=finish_len,
            empty_content_count=empty_cnt, tag_leak_count=tag_leak, extra=extra_out,
        )
