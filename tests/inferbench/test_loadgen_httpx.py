"""WS-1C unit tests: built-in httpx/SSE load generator, CRC32 routing & all custom profiles (zero port binding)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlunparse

from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, crc32_session_route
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


class TestLoadGenHttpx(unittest.TestCase):
    def test_crc32_session_affinity_is_deterministic(self) -> None:
        urls = (_local_url(30001), _local_url(30002))
        first = crc32_session_route("user_007", urls)
        for _ in range(10):
            self.assertEqual(crc32_session_route("user_007", urls), first)

    def test_end_to_end_sse_benchmark_via_router(self) -> None:
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        router = LoadGenRouter({LoadGenEngine.HTTPX: engine})
        base_url = _local_url(30000)

        with mock.patch("inferbench.adapters.loadgen.httpx_engine.httpx", None), mock.patch(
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


if __name__ == "__main__":
    unittest.main()
