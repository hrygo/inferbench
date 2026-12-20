"""Wave 8 tests: optional multi-process pool sharding and fallback for HttpxAsyncLoadGen."""

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from inferbench.adapters.loadgen.httpx_engine import (
    HttpxAsyncLoadGen,
    PlannedRequest,
    _partition_requests,
)
from inferbench.domain.models import RequestTraceRecord, StageSpec


def _make_reqs(count: int) -> list[PlannedRequest]:
    return [
        PlannedRequest(
            req_id=f"r-{i}",
            template_id="tpl",
            worker_url="http://example.invalid:30000",
            payload={"messages": [{"role": "user", "content": f"hi {i}"}]},
            prompt_tokens_est=4,
        )
        for i in range(count)
    ]


def _make_trace(req: PlannedRequest) -> RequestTraceRecord:
    return RequestTraceRecord(
        req_id=req.req_id,
        ts_start_ns=1,
        ts_end_ns=2,
        template_id=req.template_id,
        prompt_sha256="abc",
        prompt_tokens=req.prompt_tokens_est,
        completion_tokens=2,
        ttft_ms=10.0,
        tpot_ms=5.0,
        itl_ms=5.0,
        e2e_ms=15.0,
        finish_reason="stop",
        http_status=200,
        worker_url=req.worker_url,
    )


class _FakePool:
    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers

    def __enter__(self) -> _FakePool:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def map(self, fn: object, items: list[tuple[list[PlannedRequest], int, float, str]]):
        return [([_make_trace(r) for r in shard], {"transport": "fake"}) for shard, _, _, _ in items]


class TestWave8Multiprocess(unittest.TestCase):
    def test_partition_requests_balanced_and_lossless(self) -> None:
        reqs = _make_reqs(5)
        chunks = _partition_requests(reqs, 3)
        self.assertEqual([len(c) for c in chunks], [2, 2, 1])
        self.assertEqual([r.req_id for c in chunks for r in c], [r.req_id for r in reqs])

    def test_multiprocess_pool_dispatch(self) -> None:
        engine = HttpxAsyncLoadGen({}, worker_processes=2)
        reqs = _make_reqs(4)
        spec = StageSpec(
            seq_no=1,
            stage_name="s1",
            node_id="NODE-4",
            profile="coding_long_horizon",
            model="test-model",
            concurrency=4,
            extra_params={"worker_processes": 2},
        )
        with patch("inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", _FakePool):
            traces, meta = engine._execute_requests(reqs, spec=spec, stop_ev=threading.Event())
        self.assertEqual(len(traces), 4)
        self.assertEqual(meta["worker_processes"], 2)
        self.assertTrue(meta["transport"].endswith("_multiprocess"))

    def test_multiprocess_fallback_on_permission_error(self) -> None:
        engine = HttpxAsyncLoadGen({}, worker_processes=2)
        reqs = _make_reqs(3)
        spec = StageSpec(
            seq_no=1,
            stage_name="s1",
            node_id="NODE-4",
            profile="coding_long_horizon",
            model="test-model",
            concurrency=2,
            extra_params={"worker_processes": 2},
        )
        stub_traces = [_make_trace(r) for r in reqs]
        with (
            patch(
                "inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor",
                side_effect=PermissionError("no semaphores"),
            ),
            patch.object(
                engine,
                "_execute_single_process",
                return_value=(stub_traces, {"transport": "urllib_threadpool"}),
            ),
        ):
            traces, meta = engine._execute_requests(reqs, spec=spec, stop_ev=threading.Event())
        self.assertEqual(len(traces), 3)
        self.assertEqual(meta["worker_processes"], 1)
        self.assertEqual(meta["multiprocess_fallback"], "PermissionError")


if __name__ == "__main__":
    unittest.main()
