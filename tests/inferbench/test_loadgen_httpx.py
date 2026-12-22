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
from inferbench.domain import LoadGenEngine, LoadMode, StageSpec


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
        planned = [
            PlannedRequest(
                req_id=f"w_{i}",
                template_id="prefix_warm",
                worker_url=_local_url(30000),
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "x"}]},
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
        self.assertEqual([t.req_id for t in traces], ["w_0", "w_1", "w_2"])
        self.assertEqual(meta["warmup_requests"], 1)
        normalized = engine._aggregate(spec=spec, traces=traces, wall_sec=1.0, meta=meta, planned=planned)
        self.assertEqual(normalized.total_requests, 3)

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
        self.assertAlmostEqual(res.traces[0].tpot_ms or 0.0, 100.0, places=0)
        self.assertEqual(res.normalized.extra["tool_call_validation"]["tool_call_valid_rate"], 1.0)
        self.assertEqual(res.normalized.extra["reasoning_tokens_ratio"], 0.4)


if __name__ == "__main__":
    unittest.main()
