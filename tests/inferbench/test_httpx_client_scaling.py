"""Deterministic correctness tests for httpx2 client scaling & ceiling analysis (Issue #25)."""

from __future__ import annotations

import asyncio
import unittest

from inferbench.adapters.loadgen.client_scaling import (
    EventLoopLagMonitor,
    analyze_scaling_plateau,
    build_ping_pong_schedule,
    recommend_client_execution_plan,
)


class HttpxClientScalingTests(unittest.TestCase):
    def test_recommend_client_execution_plan_cpu_and_workload_rules(self) -> None:
        # Open-loop pacing or soak stays single-process to preserve shared state
        p_soak = recommend_client_execution_plan(concurrency=128, duration_sec=3600.0, cpu_count=16)
        self.assertEqual(p_soak["worker_processes"], 1)
        self.assertEqual(p_soak["transport"], "httpx_async")

        p_rate = recommend_client_execution_plan(concurrency=128, target_rps=50.0, cpu_count=16)
        self.assertEqual(p_rate["worker_processes"], 1)
        self.assertEqual(p_rate["transport"], "httpx_async")

        # Closed-loop concurrency scaling tiers on 16-CPU host
        self.assertEqual(recommend_client_execution_plan(concurrency=16, cpu_count=16)["worker_processes"], 1)
        self.assertEqual(recommend_client_execution_plan(concurrency=64, cpu_count=16)["worker_processes"], 2)
        self.assertEqual(recommend_client_execution_plan(concurrency=192, cpu_count=16)["worker_processes"], 4)
        self.assertEqual(recommend_client_execution_plan(concurrency=512, cpu_count=16)["worker_processes"], 8)

        # Capped by (cpu_count - 1) on smaller hosts
        p_small = recommend_client_execution_plan(concurrency=512, cpu_count=4)
        self.assertEqual(p_small["worker_processes"], 3)
        self.assertEqual(p_small["transport"], "httpx_multiprocess")

        # Fallback transport when httpx2 is unavailable
        p_fb = recommend_client_execution_plan(concurrency=64, cpu_count=8, httpx_available=False)
        self.assertEqual(p_fb["worker_processes"], 2)
        self.assertEqual(p_fb["transport"], "urllib_multiprocess")

    def test_ping_pong_schedule_cancels_order_bias(self) -> None:
        self.assertEqual(build_ping_pong_schedule([1, 2, 4, 8], repeats=2), [1, 2, 4, 8, 8, 4, 2, 1])
        self.assertEqual(build_ping_pong_schedule([1, 2, 4], repeats=3), [1, 2, 4, 4, 2, 1, 1, 2, 4])
        self.assertEqual(build_ping_pong_schedule([], repeats=2), [])

    def test_event_loop_lag_monitor_captures_samples(self) -> None:
        async def _run() -> dict:
            mon = EventLoopLagMonitor(interval_sec=0.01, warn_p95_ms=50.0)
            mon.start()
            await asyncio.sleep(0.06)
            return await mon.stop()

        summary = asyncio.run(_run())
        self.assertGreaterEqual(summary["samples"], 2)
        self.assertGreaterEqual(summary["lag_p95_ms"], 0.0)
        self.assertGreaterEqual(summary["lag_max_ms"], summary["lag_p50_ms"])

    def test_analyze_scaling_plateau_detects_knee_and_saturation(self) -> None:
        points = [
            # Concurrency 128: 1->2 (+80%), 2->4 (+55%), 4->8 (+3% plateau)
            {"concurrency": 128, "worker_processes": 1, "rps": 100.0, "event_loop_lag_p95_ms": 38.0, "ttft_p95_ms": 45.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 1, "rps": 100.0, "event_loop_lag_p95_ms": 36.0, "ttft_p95_ms": 44.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 2, "rps": 180.0, "event_loop_lag_p95_ms": 14.0, "ttft_p95_ms": 22.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 2, "rps": 180.0, "event_loop_lag_p95_ms": 12.0, "ttft_p95_ms": 21.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 4, "rps": 280.0, "event_loop_lag_p95_ms": 6.0, "ttft_p95_ms": 15.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 4, "rps": 280.0, "event_loop_lag_p95_ms": 6.0, "ttft_p95_ms": 15.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 8, "rps": 288.0, "event_loop_lag_p95_ms": 5.0, "ttft_p95_ms": 15.0, "error_count": 0},
            {"concurrency": 128, "worker_processes": 8, "rps": 288.0, "event_loop_lag_p95_ms": 5.0, "ttft_p95_ms": 15.0, "error_count": 0},
        ]
        analysis = analyze_scaling_plateau(points, min_gain_pct=10.0, lag_p95_warn_ms=25.0)
        self.assertEqual(len(analysis["groups"]), 1)
        grp = analysis["groups"][0]
        self.assertEqual(grp["recommended_worker_processes"], 4)
        self.assertTrue(grp["tiers"][0]["loop_saturated"])
        self.assertFalse(grp["tiers"][2]["loop_saturated"])
        self.assertAlmostEqual(grp["tiers"][2]["speedup_vs_base"], 2.8, places=2)

    def test_analyze_scaling_plateau_skips_erroring_base_tier(self) -> None:
        points = [
            {"concurrency": 64, "worker_processes": 1, "rps": 50.0, "event_loop_lag_p95_ms": 40.0, "ttft_p95_ms": 50.0, "error_count": 3},
            {"concurrency": 64, "worker_processes": 2, "rps": 48.0, "event_loop_lag_p95_ms": 5.0, "ttft_p95_ms": 20.0, "error_count": 0},
            {"concurrency": 64, "worker_processes": 4, "rps": 49.0, "event_loop_lag_p95_ms": 4.0, "ttft_p95_ms": 19.0, "error_count": 0},
        ]
        analysis = analyze_scaling_plateau(points, min_gain_pct=10.0)
        self.assertEqual(analysis["groups"][0]["recommended_worker_processes"], 2)

    def test_httpx_engine_measures_real_event_loop_lag_when_requested(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import inferbench.adapters.loadgen.httpx_engine as httpx_mod
        from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
        from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
        from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec

        class _SlowFakeResp:
            status_code = 200

            async def __aenter__(self):
                await asyncio.sleep(0.03)
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":1}}'
                yield "data: [DONE]"

        class _FakeMod:
            class Timeout:
                def __init__(self, **kw):
                    pass

            class Limits:
                def __init__(self, **kw):
                    pass

            def AsyncClient(self, **kw):
                class _C:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    def stream(self, *args, **kwargs):
                        return _SlowFakeResp()

                return _C()

        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        spec = StageSpec(
            seq_no=1,
            stage_name="lag_test",
            node_id="n1",
            profile="smoke",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            model="m",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=4,
            max_tokens=8,
            extra_params={"measure_event_loop_lag": True, "event_loop_lag_interval_sec": 0.01},
        )
        with tempfile.TemporaryDirectory() as td, patch.object(httpx_mod, "httpx2", _FakeMod()):
            res = engine.run(spec, work_dir=Path(td), job_id="lag_test")
        lag = res.normalized.extra.get("event_loop_lag")
        self.assertIsInstance(lag, dict)
        self.assertGreaterEqual(lag["samples"], 1)


if __name__ == "__main__":
    unittest.main()
