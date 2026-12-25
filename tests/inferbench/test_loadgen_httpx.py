"""WS-1C unit tests: built-in httpx/SSE load generator, CRC32 routing & all custom profiles (zero port binding)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlunparse

from inferbench.adapters.loadgen import httpx_engine
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain import LoadGenEngine, LoadMode, RequestTraceRecord, StageSpec


def _local_url(port: int) -> str:
    return urlunparse(("http", f"127.0.0.1:{port}", "", "", "", ""))


class _FakeSSEResponse(io.BytesIO):
    status = 200

    def __enter__(self) -> _FakeSSEResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeSSEResponse:
    lines: list[bytes] = []
    for tok in ("Hello", " world", "!"):
        chunk = {"choices": [{"delta": {"content": tok}, "finish_reason": None}]}
        lines.append(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
    done_chunk = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    lines.append(f"data: {json.dumps(done_chunk)}\n\n".encode("utf-8"))
    lines.append(b"data: [DONE]\n\n")
    return _FakeSSEResponse(b"".join(lines))


def _sse_frame(obj: dict[str, object]) -> str:
    return f"data: {json.dumps(obj)}"


class _FakeAsyncSSEStream:
    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self.status_code = status_code
        self._lines = lines

    async def __aenter__(self) -> _FakeAsyncSSEStream:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def aiter_lines(self):  # type: ignore[no-untyped-def]
        for line in self._lines:
            yield line


class _FakeAsyncClient:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.payloads: list[dict[str, object]] = []

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def stream(self, method: str, url: str, *, json: dict[str, object], headers: dict[str, str]) -> _FakeAsyncSSEStream:
        self.payloads.append(json)
        return _FakeAsyncSSEStream(self.lines)


class _TimedWarmupStream(_FakeAsyncSSEStream):
    def __init__(self, lines: list[str], client: _TimedWarmupAsyncClient, delay_sec: float) -> None:
        super().__init__(lines)
        self._client = client
        self._delay_sec = delay_sec

    async def __aenter__(self) -> _TimedWarmupStream:
        self._client.active += 1
        self._client.max_active = max(self._client.max_active, self._client.active)
        return self

    async def __aexit__(self, *args: object) -> bool:
        self._client.active -= 1
        return False

    async def aiter_lines(self):  # type: ignore[no-untyped-def]
        for line in self._lines:
            if self._delay_sec:
                await asyncio.sleep(self._delay_sec)
            yield line


class _TimedWarmupAsyncClient(_FakeAsyncClient):
    def __init__(self, lines: list[str], *, delay_sec: float) -> None:
        super().__init__(lines)
        self.delay_sec = delay_sec
        self.active = 0
        self.max_active = 0

    def stream(
        self, method: str, url: str, *, json: dict[str, object], headers: dict[str, str]
    ) -> _TimedWarmupStream:  # type: ignore[override]
        self.payloads.append(json)
        is_warmup = "inferbench warmup probe" in str(json)
        return _TimedWarmupStream(self.lines, self, self.delay_sec if is_warmup else 0.0)


def _tool_call_lines(tool_json: str) -> list[str]:
    return [
        _sse_frame({"choices": [{"delta": {"reasoning_content": "internal </think> thought"}}]}),
        _sse_frame({"choices": [{"delta": {"content": tool_json}}]}),
        _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_frame(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 24,
                    "completion_tokens": 10,
                    "generation_duration": 0.9,
                    "completion_tokens_details": {"reasoning_tokens": 4},
                },
            }
        ),
        "data: [DONE]",
    ]


class TestLoadGenHttpx(unittest.TestCase):
    def test_httpx2_client_is_loaded(self) -> None:
        if importlib.util.find_spec("httpx2") is None:  # pragma: no cover - dev extra ships httpx2
            self.skipTest("httpx2 not installed")
        self.assertEqual(getattr(httpx_engine.httpx2, "__name__", None), "httpx2")

    def test_crc32_session_affinity_is_deterministic(self) -> None:
        urls = (_local_url(30001), _local_url(30002))
        first = crc32_session_route("user_007", urls)
        for _ in range(10):
            self.assertEqual(crc32_session_route("user_007", urls), first)

    def test_end_to_end_sse_benchmark_via_router(self) -> None:
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        router = LoadGenRouter({LoadGenEngine.HTTPX: engine})
        base_url = _local_url(30000)

        with mock.patch("inferbench.adapters.loadgen.httpx_engine.httpx2", None), mock.patch(
            "urllib.request.urlopen", side_effect=_fake_urlopen
        ):
            for profile in ("ab", "coding_long_horizon", "prefix_cache_zipf", "parity", "intel", "smoke"):
                spec = StageSpec(
                    seq_no=1,
                    stage_name=f"test_{profile}",
                    node_id="node-4",
                    profile=profile,
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    target_urls=(base_url,),
                    concurrency=2,
                    num_requests=4,
                    prompt_tokens=128,
                    max_tokens=16,
                )
                with tempfile.TemporaryDirectory() as td:
                    res = router.run(spec, work_dir=Path(td), job_id=f"job_{profile}")
                    self.assertEqual(res.normalized.ok_count, 4)
                    self.assertEqual(res.normalized.error_count, 0)
                    self.assertIsNotNone(res.normalized.ttft_p95_ms)
                    self.assertEqual(len(res.traces), 4)

    def test_multi_token_sse_usage_recovers_tpot(self) -> None:
        req = PlannedRequest(
            req_id="r1", template_id="smoke", worker_url=_local_url(30000), payload={}, prompt_tokens_est=32
        )
        base = time.monotonic()
        trace = HttpxAsyncLoadGen._finalize_trace(
            req=req,
            prompt_sha="sha",
            ts_start=1,
            t_start=base,
            first_token_t=base + 0.05,
            token_times=[base + 0.05, base + 0.10],
            content_chunks=["Hello", " world"],
            finish_reason="stop",
            http_status=200,
            err_code="",
            usage={
                "completion_tokens": 10,
                "generation_duration": 0.9,
                "completion_tokens_details": {"reasoning_tokens": 4},
            },
        )
        self.assertEqual(trace.completion_tokens, 10)
        self.assertEqual(trace.ttft_ms, 50.0)
        self.assertAlmostEqual(trace.tpot_ms or 0.0, 100.0, places=2)
        self.assertIsNone(trace.itl_ms)
        self.assertFalse(trace.content_empty)
        self.assertFalse(trace.tag_leak_flag)

    def test_httpx_usage_frame_isolates_reasoning_for_tool_call_gate(self) -> None:
        tool_json = '```json\n{"tool": "read_file", "arguments": {"path": "a.py"}}\n```'
        client = _FakeAsyncClient(_tool_call_lines(tool_json))
        req = PlannedRequest(
            req_id="tool_1",
            template_id="tool_call_gate",
            worker_url=_local_url(30000),
            payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            prompt_tokens_est=24,
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        captured: dict[str, str] = {}
        trace, reasoning_tokens = asyncio.run(
            engine._send_one_httpx(
                client,
                req,
                {"Content-Type": "application/json"},
                stop_ev=threading.Event(),
                captured_responses=captured,
            )
        )
        self.assertEqual(trace.completion_tokens, 10)
        self.assertAlmostEqual(trace.tpot_ms or 0.0, 100.0, places=2)
        self.assertIsNone(trace.itl_ms)
        self.assertEqual(reasoning_tokens, 4)
        self.assertEqual(captured["tool_1"], tool_json)
        self.assertNotIn("internal", captured["tool_1"])
        self.assertFalse(trace.content_empty)
        self.assertFalse(trace.tag_leak_flag)
        self.assertEqual(client.payloads[0]["stream_options"], {"include_usage": True})
        opt_out_client = _FakeAsyncClient(_tool_call_lines(tool_json))
        asyncio.run(
            engine._send_one_httpx(
                opt_out_client,
                req,
                {"Content-Type": "application/json"},
                stop_ev=threading.Event(),
                extra_params={"include_usage": False},
            )
        )
        self.assertNotIn("stream_options", opt_out_client.payloads[0])
        kwargs_client = _FakeAsyncClient(_tool_call_lines(tool_json))
        asyncio.run(
            engine._send_one_httpx(
                kwargs_client,
                req,
                {"Content-Type": "application/json"},
                stop_ev=threading.Event(),
                extra_params={"chat_template_kwargs": {"enable_thinking": False}},
            )
        )
        self.assertEqual(kwargs_client.payloads[0]["chat_template_kwargs"], {"enable_thinking": False})
        spec = StageSpec(
            seq_no=1, stage_name="tool_gate", node_id="n1", profile="tool_call_gate", concurrency=1, num_requests=1
        )
        normalized = engine._aggregate(
            spec=spec, traces=[trace], wall_sec=1.0, meta={}, captured_responses=captured
        )
        self.assertEqual(normalized.extra["tool_call_validation"]["tool_call_valid_rate"], 1.0)

    def test_reasoning_only_response_counts_content_empty(self) -> None:
        lines = [
            _sse_frame({"choices": [{"delta": {"reasoning_content": "only thinking </think>"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "length"}]}),
            _sse_frame({"choices": [], "usage": {"completion_tokens": 12}}),
            "data: [DONE]",
        ]
        client = _FakeAsyncClient(lines)
        req = PlannedRequest(
            req_id="r_empty",
            template_id="smoke",
            worker_url=_local_url(30000),
            payload={"model": "m", "stream": True, "messages": []},
            prompt_tokens_est=10,
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        captured: dict[str, str] = {}
        trace, _ = asyncio.run(
            engine._send_one_httpx(
                client,
                req,
                {"Content-Type": "application/json"},
                stop_ev=threading.Event(),
                captured_responses=captured,
            )
        )
        self.assertEqual(trace.completion_tokens, 12)
        self.assertTrue(trace.content_empty)
        self.assertFalse(trace.tag_leak_flag)
        self.assertEqual(captured["r_empty"], "")

    def test_httpx_warmup_requests_are_excluded_from_metrics(self) -> None:
        if httpx_engine.httpx2 is None:  # pragma: no cover - dev extra always ships httpx2
            self.skipTest("httpx2 not installed")
        lines = [
            _sse_frame({"choices": [{"delta": {"content": "hi"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]
        client = _FakeAsyncClient(lines)
        measured_content = "MEASURED-UNIQUE-PROMPT-7f3a"
        planned = [
            PlannedRequest(
                req_id=f"w_{i}",
                template_id="prefix_warm",
                worker_url=_local_url(30000),
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": measured_content}]},
                prompt_tokens_est=64,
                is_cold=False,
            )
            for i in range(3)
        ]
        spec = StageSpec(
            seq_no=1,
            stage_name="prefix_warm",
            node_id="n1",
            profile="prefix_cold_warm",
            concurrency=1,
            num_requests=3,
            extra_params={"phase": "warm", "warmup_requests": 1},
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=client):
            traces, meta = asyncio.run(engine._execute_httpx(planned, spec=spec, stop_ev=threading.Event()))
        self.assertEqual(len(client.payloads), 4)
        self.assertIn("inferbench warmup probe", json.dumps(client.payloads[0], ensure_ascii=False))
        self.assertNotIn(measured_content, json.dumps(client.payloads[0], ensure_ascii=False))
        self.assertTrue(
            all(measured_content in json.dumps(payload, ensure_ascii=False) for payload in client.payloads[1:])
        )
        self.assertEqual(planned[0].payload["messages"][0]["content"], measured_content)
        self.assertTrue(
            all("inferbench warmup probe" not in json.dumps(payload) for payload in client.payloads[1:])
        )
        self.assertEqual([t.req_id for t in traces], ["w_0", "w_1", "w_2"])
        self.assertEqual(meta["warmup_requests"], 1)
        self.assertIn("warmup_sec", meta)
        normalized = engine._aggregate(spec=spec, traces=traces, wall_sec=1.0, meta=meta, planned=planned)
        self.assertEqual(normalized.total_requests, 3)

    def test_httpx_warmup_is_bounded_and_measurement_window_excludes_warmup_time(self) -> None:
        if httpx_engine.httpx2 is None:  # pragma: no cover - dev extra always ships httpx2
            self.skipTest("httpx2 not installed")
        lines = [
            _sse_frame({"choices": [{"delta": {"content": "hi"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]
        client = _TimedWarmupAsyncClient(lines, delay_sec=0.025)
        spec = StageSpec(
            seq_no=1,
            stage_name="smoke_warm",
            node_id="n1",
            profile="smoke",
            concurrency=2,
            num_requests=3,
            extra_params={"warmup_requests": 3, "slo_ttft_ms": 1_000_000, "slo_tpot_ms": 1_000_000},
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            httpx_engine.httpx2, "AsyncClient", return_value=client
        ):
            res = engine.run(spec, work_dir=Path(td), job_id="job_smoke_warm")

        self.assertEqual(res.normalized.total_requests, 3)
        self.assertEqual(len(res.traces), 3)
        self.assertTrue(all("warmup" not in t.req_id for t in res.traces))
        self.assertEqual(len(client.payloads), 6)
        warmups, measured = client.payloads[:3], client.payloads[3:]
        self.assertTrue(all("inferbench warmup probe" in json.dumps(p) for p in warmups))
        self.assertFalse(any("inferbench warmup probe" in json.dumps(p) for p in measured))
        self.assertTrue(all("Repo Snapshot" not in json.dumps(p) for p in warmups))
        self.assertTrue(all("Repo Snapshot" in json.dumps(p) for p in measured))
        self.assertLessEqual(client.max_active, spec.concurrency)
        self.assertGreater(res.extra_metadata["warmup_sec"], 0.05)
        self.assertLess(res.normalized.wall_sec, res.extra_metadata["warmup_sec"])
        total_out = sum(t.completion_tokens for t in res.traces)
        trace_span_sec = max(0.001, (
            max(t.ts_end_ns for t in res.traces) - min(t.ts_start_ns for t in res.traces)
        ) / 1_000_000_000.0)
        self.assertAlmostEqual(res.normalized.wall_sec, round(trace_span_sec, 3), places=3)
        self.assertAlmostEqual(res.normalized.agg_output_tps or 0.0, round(total_out / trace_span_sec, 2), places=2)
        goodput = res.normalized.extra["goodput"]
        self.assertEqual(goodput["slo_compliant_count"], 3)
        self.assertAlmostEqual(goodput["goodput_rps"], round(3 / trace_span_sec, 3), places=3)

    def test_warmup_probes_are_synthetic_and_leave_measured_prompts_untouched(self) -> None:
        measured_prefix = "MEASURED-SHARED-PREFIX-91c4"
        planned = [
            PlannedRequest(
                req_id=f"m_{i}",
                template_id="prefix_warm",
                worker_url=_local_url(30000),
                payload={
                    "model": "m",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": "MEASURED-SYSTEM-55aa"},
                        {"role": "user", "content": f"{measured_prefix} suffix-{i}"},
                    ],
                },
                prompt_tokens_est=64,
                is_cold=(i == 0),
            )
            for i in range(3)
        ]
        before = json.dumps([p.payload for p in planned], sort_keys=True)
        warmups = httpx_engine._build_warmup_requests(planned, 2, use_cache_salt=True)
        self.assertEqual(len(warmups), 2)
        self.assertEqual(json.dumps([p.payload for p in planned], sort_keys=True), before)
        contents = []
        for ordinal, warm in enumerate(warmups):
            dumped = json.dumps(warm.payload, ensure_ascii=False)
            self.assertNotIn("MEASURED", dumped)
            self.assertEqual(warm.payload["model"], "m")
            self.assertTrue(warm.payload["stream"])
            self.assertIn("cache_salt", warm.payload)
            self.assertEqual(len(warm.payload["messages"]), 1)
            content = str(warm.payload["messages"][0]["content"])
            self.assertTrue(content.startswith(f"[inferbench warmup probe {ordinal} salt="))
            self.assertGreaterEqual(len(content), 64)
            contents.append(content)
        self.assertEqual(len(set(contents)), 2)
        prompt_planned = PlannedRequest(
            req_id="p_0", template_id="legacy", worker_url=_local_url(30000),
            payload={"model": "m", "stream": True, "prompt": "MEASURED-PROMPT-TEXT"},
            prompt_tokens_est=32,
        )
        prompt_warm = httpx_engine._build_warmup_requests([prompt_planned], 1)[0]
        self.assertNotIn("MEASURED", str(prompt_warm.payload["prompt"]))
        self.assertTrue(str(prompt_warm.payload["prompt"]).startswith("[inferbench warmup probe 0 salt="))
        hydrated_trace = RequestTraceRecord.from_dict(
            {"req_id": "t_cache", "cache_hit_tokens": 32, "cache_hit_rate": 0.5}
        )
        self.assertEqual(hydrated_trace.cache_hit_tokens, 32)
        self.assertEqual(hydrated_trace.cache_hit_rate, 0.5)

    def test_aggregate_uses_trace_span_and_real_cache_hit_evidence(self) -> None:
        spec = StageSpec(
            seq_no=1, stage_name="prefix_cold_warm", node_id="n1", profile="prefix_cold_warm",
            concurrency=2, num_requests=3,
            extra_params={"slo_ttft_ms": 1000.0, "slo_tpot_ms": 40.0},
        )
        planned = [
            PlannedRequest(req_id=f"p{i}", template_id="prefix_warm", worker_url="", payload={}, prompt_tokens_est=64, is_cold=(i == 0))
            for i in range(3)
        ]
        traces = [
            RequestTraceRecord(
                req_id="p0", ts_start_ns=10_000_000_000, ts_end_ns=11_000_000_000, template_id="prefix_warm",
                prompt_sha256="a", prompt_tokens=64, completion_tokens=10, ttft_ms=100.0, tpot_ms=10.0,
                cache_hit_tokens=48, cache_hit_rate=0.75,
            ),
            RequestTraceRecord(
                req_id="p1", ts_start_ns=12_000_000_000, ts_end_ns=13_000_000_000, template_id="prefix_warm",
                prompt_sha256="b", prompt_tokens=64, completion_tokens=10, ttft_ms=900.0, tpot_ms=10.0,
                cache_hit_tokens=0, cache_hit_rate=0.0,
            ),
            RequestTraceRecord(
                req_id="p2", ts_start_ns=11_000_000_000, ts_end_ns=12_000_000_000, template_id="prefix_warm",
                prompt_sha256="c", prompt_tokens=64, completion_tokens=10, ttft_ms=500.0, tpot_ms=10.0,
            ),
        ]
        norm = httpx_engine.HttpxAsyncLoadGen._aggregate(
            spec=spec, traces=traces, wall_sec=60.0, meta={}, planned=planned,
        )
        self.assertEqual(norm.wall_sec, 3.0)
        self.assertAlmostEqual(norm.agg_output_tps or 0.0, 10.0, places=2)
        self.assertAlmostEqual(norm.extra["goodput"]["goodput_rps"], 1.0, places=3)
        self.assertEqual(norm.ttft_cold_p95_ms, 900.0)
        self.assertEqual(norm.ttft_warm_p95_ms, 100.0)
        self.assertEqual(norm.extra["cold_vs_warm_speedup"], 9.0)
        self.assertEqual(
            norm.extra["cold_warm_evidence"],
            {"basis": "response_usage_cache_hit_tokens", "cold_count": 1, "warm_count": 1, "unknown_count": 1},
        )
        from dataclasses import replace as dataclass_replace
        no_evidence = [dataclass_replace(t, cache_hit_tokens=None, cache_hit_rate=None) for t in traces]
        none_norm = httpx_engine.HttpxAsyncLoadGen._aggregate(
            spec=spec, traces=no_evidence, wall_sec=60.0, meta={}, planned=planned,
        )
        self.assertIsNone(none_norm.ttft_cold_p95_ms)
        self.assertIsNone(none_norm.ttft_warm_p95_ms)
        self.assertNotIn("cold_vs_warm_speedup", none_norm.extra)
        self.assertEqual(none_norm.extra["cold_warm_evidence"]["unknown_count"], 3)
        acc = httpx_engine._LiveAccumulator(total_est=3, duration_sec=0.0, window_sec=5.0, progress_cb=None)
        for trace in traces:
            acc.record(trace)
        self.assertEqual(acc.cold_ttfts.count, 1)
        self.assertEqual(acc.warm_ttfts.count, 1)
        self.assertAlmostEqual(acc.measured_span_sec() or 0.0, 3.0, places=6)

    def test_httpx_trace_records_cache_evidence_from_usage_variants(self) -> None:
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        req = PlannedRequest(
            req_id="r_cache", template_id="smoke", worker_url=_local_url(30000),
            payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            prompt_tokens_est=32,
        )
        cases = [
            ({"prompt_tokens": 100, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 80}}, 80, 0.8),
            ({"prompt_tokens": 100, "completion_tokens": 2, "prompt_cache_hit_tokens": 0}, 0, 0.0),
            ({"input_tokens": 100, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 25}}, 25, 0.25),
            ({"completion_tokens": 2}, None, None),
        ]
        for usage, expected_tokens, expected_rate in cases:
            lines = [
                _sse_frame({"choices": [{"delta": {"content": "hi"}}]}),
                _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
                _sse_frame({"choices": [], "usage": usage}),
                "data: [DONE]",
            ]
            client = _FakeAsyncClient(lines)
            trace, _ = asyncio.run(
                engine._send_one_httpx(
                    client, req, {"Content-Type": "application/json"}, stop_ev=threading.Event(),
                )
            )
            self.assertEqual(trace.cache_hit_tokens, expected_tokens)
            self.assertEqual(trace.cache_hit_rate, expected_rate)

    def test_urllib_fallback_uses_usage_and_separates_reasoning(self) -> None:
        tool_json = '{"tool": "read_file", "arguments": {"path": "a.py"}}'
        body = "".join(f"{line}\n\n" for line in _tool_call_lines(tool_json)).encode("utf-8")
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        base_url = _local_url(30000)
        spec = StageSpec(
            seq_no=1,
            stage_name="tool_gate",
            node_id="n1",
            profile="tool_call_gate",
            target_urls=(base_url,),
            concurrency=1,
            num_requests=1,
            prompt_tokens=32,
            max_tokens=64,
        )
        with (
            mock.patch("inferbench.adapters.loadgen.httpx_engine.httpx2", None),
            mock.patch("urllib.request.urlopen", return_value=_FakeSSEResponse(body)),
            tempfile.TemporaryDirectory() as td,
        ):
            res = engine.run(spec, work_dir=Path(td), job_id="job_tool_gate")
        self.assertEqual(res.normalized.total_requests, 1)
        self.assertEqual(res.traces[0].completion_tokens, 10)
        self.assertEqual(res.traces[0].token_count_source, "usage")
        self.assertEqual(res.traces[0].tpot_basis, "usage_duration")
        self.assertEqual(res.traces[0].itl_basis, "unavailable_multi_token_chunks")
        self.assertEqual(res.traces[0].reasoning_tokens, 4)
        self.assertEqual(res.normalized.extra["token_count_source"], "usage")
        self.assertAlmostEqual(res.traces[0].tpot_ms or 0.0, 100.0, places=0)
        self.assertEqual(res.normalized.extra["tool_call_validation"]["tool_call_valid_rate"], 1.0)
        self.assertEqual(res.normalized.extra["reasoning_tokens_ratio"], 0.4)

    def test_multi_token_chunk_without_generation_duration_uses_usage_and_marks_chunk_approx(self) -> None:
        req = PlannedRequest(
            req_id="r_multi", template_id="smoke", worker_url=_local_url(30000), payload={}, prompt_tokens_est=32
        )
        base = time.monotonic()
        trace = HttpxAsyncLoadGen._finalize_trace(
            req=req,
            prompt_sha="sha",
            ts_start=1,
            t_start=base,
            first_token_t=base + 0.04,
            token_times=[base + 0.04, base + 0.22],
            content_chunks=["hello world foo", "bar baz qux"],
            finish_reason="stop",
            http_status=200,
            err_code="",
            usage={"completion_tokens": 10},
        )
        self.assertEqual(trace.completion_tokens, 10)
        self.assertEqual(trace.token_count_source, "usage")
        self.assertEqual(trace.tpot_basis, "chunk_approx")
        self.assertAlmostEqual(trace.tpot_ms or 0.0, 20.0, places=1)
        self.assertIsNone(trace.itl_ms)
        self.assertEqual(trace.itl_basis, "unavailable_multi_token_chunks")

    def test_missing_usage_marks_chunk_fallback_and_approx_basis(self) -> None:
        lines = [
            _sse_frame({"choices": [{"delta": {"content": "one "}}]}),
            _sse_frame({"choices": [{"delta": {"content": "two "}}]}),
            _sse_frame({"choices": [{"delta": {"content": "three"}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]
        client = _FakeAsyncClient(lines)
        req = PlannedRequest(
            req_id="r_no_usage",
            template_id="smoke",
            worker_url=_local_url(30000),
            payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            prompt_tokens_est=12,
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        trace, _ = asyncio.run(
            engine._send_one_httpx(
                client, req, {"Content-Type": "application/json"}, stop_ev=threading.Event()
            )
        )
        self.assertEqual(trace.completion_tokens, 3)
        self.assertEqual(trace.token_count_source, "chunk_fallback")
        self.assertEqual(trace.tpot_basis, "chunk_approx")
        self.assertEqual(trace.itl_basis, "chunk_approx")
        spec = StageSpec(seq_no=1, stage_name="s", node_id="n1", profile="smoke", concurrency=1, num_requests=1)
        norm = engine._aggregate(spec=spec, traces=[trace], wall_sec=1.0, meta={})
        self.assertEqual(norm.extra["token_count_source"], "chunk_fallback")
        self.assertEqual(norm.extra["token_count_source_breakdown"], {"usage": 0, "chunk_fallback": 1})
        self.assertEqual(norm.extra["timing_basis"]["tpot"], "chunk_approx")
        self.assertEqual(norm.extra["timing_basis"]["itl"], "chunk_approx")

    def test_httpx_falls_back_when_server_rejects_stream_options(self) -> None:
        if httpx_engine.httpx2 is None:  # pragma: no cover
            self.skipTest("httpx2 not installed")
        ok_lines = [
            _sse_frame({"choices": [{"delta": {"content": "hello"}}]}),
            _sse_frame({"choices": [{"delta": {"content": " world"}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]

        class _RejectStreamOptionsStream(_FakeAsyncSSEStream):
            def __init__(self, status_code: int, lines: list[str], error_body: bytes = b"") -> None:
                super().__init__(lines, status_code=status_code)
                self._error_body = error_body

            async def aread(self) -> bytes:
                return self._error_body

        class _RejectingClient:
            def __init__(self) -> None:
                self.payloads: list[dict[str, object]] = []

            async def __aenter__(self) -> _RejectingClient:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

            def stream(self, method: str, url: str, *, json: dict[str, object], headers: dict[str, str]):
                self.payloads.append(json)
                if "stream_options" in json:
                    return _RejectStreamOptionsStream(
                        422,
                        [],
                        b'{"detail":[{"msg":"Extra inputs are not permitted","loc":["body","stream_options"]}]}',
                    )
                return _RejectStreamOptionsStream(200, ok_lines)

        client = _RejectingClient()
        planned = [
            PlannedRequest(
                req_id=f"req_{i}",
                template_id="smoke",
                worker_url=_local_url(30000),
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                prompt_tokens_est=16,
            )
            for i in range(2)
        ]
        spec = StageSpec(seq_no=1, stage_name="so_fb", node_id="n1", profile="smoke", concurrency=1, num_requests=2)
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=client):
            traces, meta = asyncio.run(engine._execute_httpx(planned, spec=spec, stop_ev=threading.Event()))
        self.assertEqual(len(traces), 2)
        self.assertTrue(all(t.http_status == 200 and not t.error_code for t in traces))
        self.assertTrue(all(t.token_count_source == "chunk_fallback" for t in traces))
        self.assertTrue(meta["stream_options_rejected"])
        self.assertEqual(meta["stream_options_fallback_count"], 1)
        self.assertEqual(len(client.payloads), 3)
        self.assertIn("stream_options", client.payloads[0])
        self.assertNotIn("stream_options", client.payloads[1])
        self.assertNotIn("stream_options", client.payloads[2])

    def test_urllib_falls_back_when_server_rejects_stream_options(self) -> None:
        import urllib.error
        import urllib.request

        seen_payloads: list[dict[str, object]] = []
        ok_body = (
            _sse_frame({"choices": [{"delta": {"content": "ok"}}]})
            + "\n\n"
            + _sse_frame({"choices": [{"delta": {"content": "!"}, "finish_reason": "stop"}]})
            + "\n\ndata: [DONE]\n\n"
        ).encode("utf-8")

        def _urlopen(req: urllib.request.Request, timeout: float = 10.0) -> _FakeSSEResponse:
            assert isinstance(req.data, (bytes, bytearray))
            data = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(data)
            if "stream_options" in data:
                raise urllib.error.HTTPError(
                    url="http://127.0.0.1:30000/v1/chat/completions",
                    code=400,
                    msg="Bad Request",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"error":"unrecognized field: stream_options"}'),
                )
            return _FakeSSEResponse(ok_body)

        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        spec = StageSpec(
            seq_no=1,
            stage_name="so_urllib",
            node_id="n1",
            profile="smoke",
            target_urls=(_local_url(30000),),
            concurrency=1,
            num_requests=2,
            prompt_tokens=32,
            max_tokens=16,
        )
        with (
            mock.patch("inferbench.adapters.loadgen.httpx_engine.httpx2", None),
            mock.patch("urllib.request.urlopen", side_effect=_urlopen),
            tempfile.TemporaryDirectory() as td,
        ):
            res = engine.run(spec, work_dir=Path(td), job_id="job_so_urllib")
        self.assertEqual(res.normalized.ok_count, 2)
        self.assertEqual(res.normalized.error_count, 0)
        self.assertTrue(res.normalized.extra["stream_options_rejected"])
        self.assertEqual(res.normalized.extra["token_count_source"], "chunk_fallback")
        self.assertEqual(len(seen_payloads), 3)


if __name__ == "__main__":
    unittest.main()
