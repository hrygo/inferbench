"""Built-in async SSE load generator (httpx primary, stdlib urllib fallback) & profile payload contract."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from inferbench.domain.calculators import percentile
from inferbench.domain.models import (
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)
from inferbench.domain.policies import TTFT_HARD_TIMEOUT_MS
from inferbench.ports.loadgen import LoadGenExecutionResult

try:
    import httpx  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    httpx = None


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
    idx = (zlib.crc32(user_id.encode("utf-8")) & 0xFFFFFFFF) % len(urls)
    return urls[idx]


def round_robin_route(seq_idx: int, urls: tuple[str, ...]) -> str:
    if not urls:
        return ""
    return urls[seq_idx % len(urls)]


def _normalize_chat_url(base_url: str) -> str:
    u = base_url.rstrip("/")
    if u.endswith("/v1/chat/completions") or u.endswith("/v1/completions"):
        return u
    if u.endswith("/v1"):
        return f"{u}/chat/completions"
    return f"{u}/v1/chat/completions"


def _prompt_sha256(payload: dict[str, Any]) -> str:
    msgs = payload.get("messages") or payload.get("prompt") or ""
    raw = json.dumps(msgs, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _partition_requests(planned: list[PlannedRequest], shards: int) -> list[list[PlannedRequest]]:
    """Partition planned requests into up to `shards` balanced non-empty chunks."""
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


def _execute_shard_worker(
    args: tuple[list[PlannedRequest], int, float, str],
) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
    """Top-level picklable worker entry for multi-process GIL-free SSE load generation."""
    shard, concurrency, timeout_sec, api_key = args
    engine = HttpxAsyncLoadGen({})
    spec = StageSpec(
        seq_no=0,
        stage_name="shard",
        node_id="",
        profile="_shard",
        model="",
        concurrency=max(1, concurrency),
        extra_params={"request_timeout_sec": timeout_sec, "api_key": api_key, "worker_processes": 1},
    )
    return engine._execute_single_process(shard, spec=spec, stop_ev=threading.Event())


class HttpxAsyncLoadGen:
    """Built-in LoadGenPort implementation covering all custom cluster profiles & gates."""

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
        procs = getattr(pool, "_processes", None) or {}
        for proc in list(procs.values()):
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
                spec.profile in ("intel", "tool_call_gate")
                or spec.extra_params.get("sub_profile") == "tp_quality_probe"
            )
            captured_responses: dict[str, str] | None = {} if capture_eval else None
            t0 = time.monotonic()
            traces, meta = self._execute_requests(
                planned, spec=spec, stop_ev=stop_ev, captured_responses=captured_responses, job_id=job_id
            )
            wall_sec = max(0.001, time.monotonic() - t0)
            normalized = self._aggregate(
                spec=spec,
                traces=traces,
                wall_sec=wall_sec,
                meta=meta,
                planned=planned,
                captured_responses=captured_responses,
            )
            if capture_eval and captured_responses is not None:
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
            return LoadGenExecutionResult(
                normalized=normalized,
                traces=tuple(traces),
                extra_metadata=meta,
            )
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
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        if httpx is not None:
            return asyncio.run(
                self._execute_httpx(
                    planned, spec=spec, stop_ev=stop_ev, captured_responses=captured_responses
                )
            )
        return self._execute_urllib(planned, spec=spec, stop_ev=stop_ev, captured_responses=captured_responses)

    def _execute_requests(
        self,
        planned: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
        job_id: str = "",
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        workers = max(1, int(spec.extra_params.get("worker_processes", self._worker_processes)))
        if workers > 1 and len(planned) > 1 and not stop_ev.is_set() and captured_responses is None:
            chunks = _partition_requests(planned, workers)
            per_worker_conc = max(1, (spec.concurrency + len(chunks) - 1) // len(chunks))
            timeout_sec = float(spec.extra_params.get("request_timeout_sec", 300.0 if httpx is not None else 120.0))
            api_key = str(spec.extra_params.get("api_key") or "").strip()
            tasks = [(chunk, per_worker_conc, timeout_sec, api_key) for chunk in chunks]
            try:
                with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
                    if job_id:
                        with self._stop_lock:
                            self._active_pools[job_id] = pool
                    if stop_ev.is_set():
                        self._terminate_pool_processes(pool)
                        if hasattr(pool, "shutdown"):
                            pool.shutdown(wait=False, cancel_futures=True)
                        return [self._aborted_trace(r) for r in planned], {
                            "transport": "httpx_multiprocess" if httpx is not None else "urllib_multiprocess",
                            "worker_processes": len(chunks),
                            "aborted": True,
                        }
                    results = list(pool.map(_execute_shard_worker, tasks))
                traces: list[RequestTraceRecord] = []
                for shard_traces, _ in results:
                    traces.extend(shard_traces)
                transport = "httpx_multiprocess" if httpx is not None else "urllib_multiprocess"
                return traces, {"transport": transport, "worker_processes": len(chunks)}
            except (PermissionError, OSError) as exc:
                traces, meta = self._execute_single_process(
                    planned, spec=spec, stop_ev=stop_ev, captured_responses=captured_responses
                )
                meta = dict(meta)
                meta["worker_processes"] = 1
                meta["multiprocess_fallback"] = type(exc).__name__
                return traces, meta
            except Exception:
                if stop_ev.is_set():
                    return [self._aborted_trace(r) for r in planned], {
                        "transport": "httpx_multiprocess" if httpx is not None else "urllib_multiprocess",
                        "worker_processes": len(chunks),
                        "aborted": True,
                    }
                raise
            finally:
                if job_id:
                    with self._stop_lock:
                        self._active_pools.pop(job_id, None)
        traces, meta = self._execute_single_process(
            planned, spec=spec, stop_ev=stop_ev, captured_responses=captured_responses
        )
        meta = dict(meta)
        meta.setdefault("worker_processes", 1)
        return traces, meta

    async def _execute_httpx(
        self,
        planned: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        conc = max(1, spec.concurrency)
        sem = asyncio.Semaphore(conc)
        timeout_sec = float(spec.extra_params.get("request_timeout_sec", 300.0))
        headers = {"Content-Type": "application/json"}
        api_key = str(spec.extra_params.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        limits = httpx.Limits(
            max_connections=max(256, conc * 2),
            max_keepalive_connections=max(64, conc),
        )
        async with httpx.AsyncClient(timeout=timeout_sec, limits=limits) as client:
            async def _one(req: PlannedRequest) -> RequestTraceRecord:
                async with sem:
                    if stop_ev.is_set():
                        return self._aborted_trace(req)
                    pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0)
                    if pause_ms > 0 and req.turn_idx > 0:
                        await asyncio.sleep(min(pause_ms, 5000) / 1000.0)
                    return await self._send_one_httpx(
                        client, req, headers, stop_ev=stop_ev, captured_responses=captured_responses
                    )

            traces = list(await asyncio.gather(*(_one(r) for r in planned)))
        return traces, {"transport": "httpx_async"}

    async def _send_one_httpx(
        self,
        client: Any,
        req: PlannedRequest,
        headers: dict[str, str],
        *,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
    ) -> RequestTraceRecord:
        url = _normalize_chat_url(req.worker_url)
        psha = _prompt_sha256(req.payload)
        ts_start = time.time_ns()
        t_start = time.monotonic()
        first_token_t: float | None = None
        token_times: list[float] = []
        chunks_text: list[str] = []
        finish_reason = ""
        http_status = 200
        err_code = ""

        try:
            async with client.stream("POST", url, json=req.payload, headers=headers) as resp:
                http_status = resp.status_code
                if http_status >= 400:
                    err_code = f"HTTP_{http_status}"
                else:
                    async for raw_line in resp.aiter_lines():
                        if stop_ev.is_set():
                            err_code = "ABORTED"
                            break
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choice = (obj.get("choices") or [{}])[0]
                        delta = choice.get("delta") or {}
                        content = delta.get("content") or delta.get("reasoning_content") or ""
                        if content:
                            now_t = time.monotonic()
                            if first_token_t is None:
                                first_token_t = now_t
                            token_times.append(now_t)
                            chunks_text.append(str(content))
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                    if stop_ev.is_set():
                        err_code = err_code or "ABORTED"
        except Exception as exc:
            http_status = 0
            err_code = type(exc).__name__

        if captured_responses is not None:
            captured_responses[req.req_id] = "".join(chunks_text)[:8192]
        return self._finalize_trace(
            req=req,
            prompt_sha=psha,
            ts_start=ts_start,
            t_start=t_start,
            first_token_t=first_token_t,
            token_times=token_times,
            chunks_text=chunks_text,
            finish_reason=finish_reason,
            http_status=http_status,
            err_code=err_code,
        )

    def _execute_urllib(
        self,
        planned: list[PlannedRequest],
        *,
        spec: StageSpec,
        stop_ev: threading.Event,
        captured_responses: dict[str, str] | None = None,
    ) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
        from concurrent.futures import ThreadPoolExecutor

        timeout_sec = float(spec.extra_params.get("request_timeout_sec", 120.0))
        api_key = str(spec.extra_params.get("api_key") or "").strip()

        def _send_one(req: PlannedRequest) -> RequestTraceRecord:
            if stop_ev.is_set():
                return self._aborted_trace(req)
            pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0)
            if pause_ms > 0 and req.turn_idx > 0:
                time.sleep(min(pause_ms, 5000) / 1000.0)
            url = _normalize_chat_url(req.worker_url)
            psha = _prompt_sha256(req.payload)
            ts_start = time.time_ns()
            t_start = time.monotonic()
            first_token_t: float | None = None
            token_times: list[float] = []
            chunks_text: list[str] = []
            finish_reason = ""
            http_status = 200
            err_code = ""

            body = json.dumps(req.payload).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            http_req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(http_req, timeout=timeout_sec) as resp:  # noqa: S310
                    http_status = getattr(resp, "status", 200)
                    for raw_b in resp:
                        if stop_ev.is_set():
                            err_code = "ABORTED"
                            break
                        line = raw_b.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choice = (obj.get("choices") or [{}])[0]
                        delta = choice.get("delta") or {}
                        content = delta.get("content") or delta.get("reasoning_content") or ""
                        if content:
                            now_t = time.monotonic()
                            if first_token_t is None:
                                first_token_t = now_t
                            token_times.append(now_t)
                            chunks_text.append(str(content))
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                    if stop_ev.is_set():
                        err_code = err_code or "ABORTED"
            except urllib.error.HTTPError as exc:
                http_status = exc.code
                err_code = f"HTTP_{exc.code}"
            except Exception as exc:
                http_status = 0
                err_code = type(exc).__name__

            if captured_responses is not None:
                captured_responses[req.req_id] = "".join(chunks_text)[:8192]
            return self._finalize_trace(
                req=req,
                prompt_sha=psha,
                ts_start=ts_start,
                t_start=t_start,
                first_token_t=first_token_t,
                token_times=token_times,
                chunks_text=chunks_text,
                finish_reason=finish_reason,
                http_status=http_status,
                err_code=err_code,
            )

        with ThreadPoolExecutor(max_workers=max(1, spec.concurrency)) as pool:
            traces = list(pool.map(_send_one, planned))
        return traces, {"transport": "urllib_threadpool"}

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
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or "stage"))[:48]
        by_id = {t.req_id: t for t in traces}
        lines: list[str] = []
        if spec.profile == "intel":
            archive_name = f"intel_{safe_id}.tar.gz"
            inner_name = "intel_results.jsonl"
            for req in planned:
                tr = by_id.get(req.req_id)
                resp_text = captured.get(req.req_id, "")
                dim = str(req.extra.get("dimension") or "general")
                rec: dict[str, Any] = {
                    "req_id": req.req_id,
                    "case_id": req.extra.get("case_id", req.req_id),
                    "dimension": dim,
                    "response": resp_text,
                    "output": resp_text,
                    "http_status": tr.http_status if tr else 0,
                    "error_code": tr.error_code if tr else "",
                    "content_empty": tr.content_empty if tr else True,
                    "tag_leak_flag": tr.tag_leak_flag if tr else False,
                }
                for key in ("expected", "needles", "tests"):
                    if key in req.extra:
                        rec[key] = req.extra[key]
                if dim == "parity" and "expected" in req.extra:
                    rec["exact_match"] = str(req.extra["expected"]).strip() in resp_text
                lines.append(json.dumps(rec, ensure_ascii=False))
        else:
            archive_name = f"tp_probe_{safe_id}.tar.gz"
            inner_name = "tp_probe.jsonl"
            for req in planned:
                tr = by_id.get(req.req_id)
                rec = {
                    "req_id": req.req_id,
                    "template_id": req.template_id,
                    "http_status": tr.http_status if tr else 0,
                    "error_code": tr.error_code if tr else "",
                    "content_empty": tr.content_empty if tr else True,
                    "tag_leak_flag": tr.tag_leak_flag if tr else False,
                    "finish_reason": tr.finish_reason if tr else "",
                    "ttft_ms": tr.ttft_ms if tr else None,
                    "e2e_ms": tr.e2e_ms if tr else None,
                }
                lines.append(json.dumps(rec, ensure_ascii=False))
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
            req_id=req.req_id,
            ts_start_ns=now_ns,
            ts_end_ns=now_ns,
            template_id=req.template_id,
            prompt_sha256=_prompt_sha256(req.payload),
            prompt_tokens=req.prompt_tokens_est,
            completion_tokens=0,
            http_status=0,
            error_code="ABORTED",
            worker_url=req.worker_url,
            user_id=req.user_id,
            turn_idx=req.turn_idx,
        )

    @staticmethod
    def _finalize_trace(
        *,
        req: PlannedRequest,
        prompt_sha: str,
        ts_start: int,
        t_start: float,
        first_token_t: float | None,
        token_times: list[float],
        chunks_text: list[str],
        finish_reason: str,
        http_status: int,
        err_code: str,
    ) -> RequestTraceRecord:
        t_end = time.monotonic()
        ts_end = time.time_ns()
        e2e_ms = round((t_end - t_start) * 1000.0, 2)
        ttft_ms = round((first_token_t - t_start) * 1000.0, 2) if first_token_t is not None else None
        comp_tokens = len(token_times)
        tpot_ms: float | None = None
        itl_ms: float | None = None
        if comp_tokens >= 2 and first_token_t is not None:
            tpot_ms = round(((token_times[-1] - first_token_t) * 1000.0) / (comp_tokens - 1), 2)
            deltas = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, comp_tokens)]
            itl_ms = round(percentile(deltas, 95.0) or 0.0, 2)
        full_text = "".join(chunks_text)
        tag_leak = ("</think>" in full_text and "<think>" not in full_text) or ("<|tool_call" in full_text)
        return RequestTraceRecord(
            req_id=req.req_id,
            ts_start_ns=ts_start,
            ts_end_ns=ts_end,
            template_id=req.template_id,
            prompt_sha256=prompt_sha,
            prompt_tokens=req.prompt_tokens_est,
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
            content_empty=(not err_code and not full_text.strip()),
            tag_leak_flag=tag_leak,
        )

    @staticmethod
    def _validate_tool_call_responses(captured: dict[str, str]) -> dict[str, Any]:
        total = len(captured)
        valid_json = 0
        valid_schema = 0
        for raw_text in captured.values():
            txt = raw_text.strip()
            if txt.startswith("```"):
                lines = txt.splitlines()
                if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                    txt = "\n".join(lines[1:-1]).strip()
            try:
                obj = json.loads(txt)
            except (ValueError, TypeError):
                continue
            valid_json += 1
            if (
                isinstance(obj, dict)
                and isinstance(obj.get("tool"), str)
                and bool(obj["tool"].strip())
                and isinstance(obj.get("arguments"), dict)
            ):
                valid_schema += 1
        return {
            "total": total,
            "valid_json_count": valid_json,
            "valid_schema_count": valid_schema,
            "tool_call_valid_rate": round(valid_schema / total, 4) if total else 0.0,
        }

    @staticmethod
    def _aggregate(
        *,
        spec: StageSpec,
        traces: list[RequestTraceRecord],
        wall_sec: float,
        meta: dict[str, Any],
        planned: list[PlannedRequest] | None = None,
        captured_responses: dict[str, str] | None = None,
    ) -> NormalizedBenchResult:
        ok_traces = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
        err_count = len(traces) - len(ok_traces)
        ttfts = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None]
        tpots = [t.tpot_ms for t in ok_traces if t.tpot_ms is not None]
        itls = [t.itl_ms for t in ok_traces if t.itl_ms is not None]
        e2es = [t.e2e_ms for t in ok_traces if t.e2e_ms is not None]
        total_out_tokens = sum(t.completion_tokens for t in ok_traces)

        extra_out = dict(meta)
        ttft_cold_p95: float | None = None
        ttft_warm_p95: float | None = None
        if planned:
            cold_map = {r.req_id: r.is_cold for r in planned}
            cold_ttfts = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None and cold_map.get(t.req_id, True)]
            warm_ttfts = [t.ttft_ms for t in ok_traces if t.ttft_ms is not None and not cold_map.get(t.req_id, True)]
            if cold_ttfts:
                ttft_cold_p95 = round(percentile(cold_ttfts, 95.0), 2)
            if warm_ttfts:
                ttft_warm_p95 = round(percentile(warm_ttfts, 95.0), 2)
            if ttft_cold_p95 and ttft_warm_p95 and ttft_warm_p95 > 0:
                extra_out["cold_vs_warm_speedup"] = round(ttft_cold_p95 / ttft_warm_p95, 3)

        pos_tpots = [x for x in tpots if x > 0]
        single_stream_tps = round(sum(1000.0 / x for x in pos_tpots) / len(pos_tpots), 2) if pos_tpots else None

        if "slo_ttft_ms" in spec.extra_params or "slo_tpot_ms" in spec.extra_params:
            slo_ttft = float(spec.extra_params.get("slo_ttft_ms", 2000.0))
            slo_tpot = float(spec.extra_params.get("slo_tpot_ms", 50.0))
            compliant = sum(
                1
                for t in ok_traces
                if t.ttft_ms is not None
                and t.ttft_ms <= slo_ttft
                and (t.tpot_ms is None or t.tpot_ms <= slo_tpot)
            )
            eff_wall = max(0.001, wall_sec)
            extra_out["goodput"] = {
                "total_requests": len(traces),
                "slo_compliant_count": compliant,
                "slo_attainment_rate": round(compliant / len(traces), 4) if traces else 0.0,
                "goodput_rps": round(compliant / eff_wall, 3),
                "slo_ttft_ms": slo_ttft,
                "slo_tpot_ms": slo_tpot,
            }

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
                breakdown[tid] = {
                    "count": len(rows),
                    "ok_count": len(ok_r),
                    "ttft_p50_ms": round(percentile(r_ttft, 50.0), 2) if r_ttft else None,
                    "ttft_p95_ms": round(percentile(r_ttft, 95.0), 2) if r_ttft else None,
                    "tpot_p95_ms": round(percentile(r_tpot, 95.0), 2) if r_tpot else None,
                    "itl_p95_ms": round(percentile(r_itl, 95.0), 2) if r_itl else None,
                }
            extra_out["template_breakdown"] = breakdown

        if spec.profile == "tool_call_gate" and captured_responses is not None:
            extra_out["tool_call_validation"] = HttpxAsyncLoadGen._validate_tool_call_responses(captured_responses)

        return NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=len(traces),
            ok_count=len(ok_traces),
            error_count=err_count,
            wall_sec=round(wall_sec, 3),
            ttft_p50_ms=round(percentile(ttfts, 50.0), 2) if ttfts else None,
            ttft_p95_ms=round(percentile(ttfts, 95.0), 2) if ttfts else None,
            ttft_p99_ms=round(percentile(ttfts, 99.0), 2) if ttfts else None,
            ttft_max_ms=round(max(ttfts), 2) if ttfts else None,
            ttft_cold_p95_ms=ttft_cold_p95,
            ttft_warm_p95_ms=ttft_warm_p95,
            tpot_p50_ms=round(percentile(tpots, 50.0), 2) if tpots else None,
            tpot_p95_ms=round(percentile(tpots, 95.0), 2) if tpots else None,
            tpot_p99_ms=round(percentile(tpots, 99.0), 2) if tpots else None,
            itl_p95_ms=round(percentile(itls, 95.0), 2) if itls else None,
            e2e_p95_ms=round(percentile(e2es, 95.0), 2) if e2es else None,
            agg_output_tps=round(total_out_tokens / wall_sec, 2) if total_out_tokens else 0.0,
            single_stream_tps=single_stream_tps,
            ttft_gt_120s_count=sum(1 for x in ttfts if x > TTFT_HARD_TIMEOUT_MS),
            finish_length_count=sum(1 for t in ok_traces if t.finish_reason == "length"),
            empty_content_count=sum(1 for t in ok_traces if t.content_empty),
            tag_leak_count=sum(1 for t in ok_traces if t.tag_leak_flag),
            extra=extra_out,
        )
