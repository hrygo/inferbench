"""Regression tests for Issue #214: open-loop Coordinated Omission fix, steady-state windowing, and SLO knee resolution."""

from __future__ import annotations

import asyncio
import heapq
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.toolchain import ToolAvailability, ToolInvocation
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.httpx_transport import execute_httpx
from inferbench.adapters.loadgen.open_loop_scheduler import OpenLoopSchedule
from inferbench.adapters.loadgen.slo_knee_controller import run_slo_knee_search
from inferbench.adapters.loadgen.sse_metrics import aggregate_bench_result
from inferbench.adapters.loadgen.transport_common import PlannedRequest
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.domain.models import LoadGenEngine, RequestTraceRecord, StageSpec
from inferbench.domain.steady_state import classify_sample_confidence, compute_steady_state_summary
from inferbench.domain.study import StudySuiteSpec
from inferbench.ports.runner import CommandResult


def _make_req(idx: int) -> PlannedRequest:
    return PlannedRequest(
        req_id=f"req_{idx:03d}",
        template_id="test_tmpl",
        worker_url="http://mock-target.local:8000/v1/chat/completions",
        payload={"model": "test-model", "messages": [{"role": "user", "content": f"hello {idx}"}], "stream": True},
        prompt_tokens_est=32,
    )


class _VirtualAsyncClock:
    """Deterministic discrete-event virtual clock driving concurrent asyncio tasks without real sleep."""

    def __init__(self, start_mono: float = 100.0, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.mono = float(start_mono)
        self._start_mono = float(start_mono)
        self._start_ns = int(start_ns)
        self._seq = 0
        self._waiters: list[tuple[float, int, asyncio.Future[None]]] = []
        self._driver_running = False

    def now_mono(self) -> float:
        return self.mono

    def now_ns(self) -> int:
        return self._start_ns + int(round((self.mono - self._start_mono) * 1_000_000_000.0))

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (self.mono + float(delay), self._seq, fut))
        if not self._driver_running:
            self._driver_running = True
            loop.create_task(self._drive())
        await fut

    async def _drive(self) -> None:
        try:
            while self._waiters:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                while self._waiters and self._waiters[0][2].done():
                    heapq.heappop(self._waiters)
                if not self._waiters:
                    break
                target_t, _seq, fut = heapq.heappop(self._waiters)
                if target_t > self.mono:
                    self.mono = target_t
                if not fut.done():
                    fut.set_result(None)
                while self._waiters and self._waiters[0][0] <= self.mono:
                    _t2, _s2, f2 = heapq.heappop(self._waiters)
                    if not f2.done():
                        f2.set_result(None)
        finally:
            self._driver_running = False


class _FakeStreamResp:
    def __init__(
        self,
        clock: _VirtualAsyncClock,
        *,
        ttft_sec: float,
        decode_step_sec: float = 0.01,
        tokens: int = 3,
        status_code: int = 200,
    ) -> None:
        self._clock = clock
        self._ttft_sec = ttft_sec
        self._decode_step_sec = decode_step_sec
        self._tokens = tokens
        self.status_code = status_code

    async def __aenter__(self) -> _FakeStreamResp:
        if self.status_code >= 400:
            await self._clock.sleep(self._ttft_sec)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def aread(self) -> bytes:
        return b'{"error":"server overloaded"}'

    async def aiter_lines(self):  # type: ignore[no-untyped-def]
        await self._clock.sleep(self._ttft_sec)
        for i in range(self._tokens):
            if i > 0:
                await self._clock.sleep(self._decode_step_sec)
            fr = "stop" if i == self._tokens - 1 else None
            yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": f"t{i} "}, "finish_reason": fr}]})
        yield "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 32, "completion_tokens": self._tokens}})
        yield "data: [DONE]"


def _build_fake_httpx_module(
    clock: _VirtualAsyncClock,
    *,
    ttft_sec: float,
    decode_step_sec: float = 0.01,
    fail_indices: set[int] | None = None,
) -> Any:
    fail_set = fail_indices or set()
    req_counter = [0]

    class _Timeout:
        def __init__(self, **_kw: Any) -> None:
            pass

    class _Limits:
        def __init__(self, **_kw: Any) -> None:
            pass

    class _AsyncClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _AsyncClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        def stream(self, _method: str, _url: str, **_kw: Any) -> _FakeStreamResp:
            idx = req_counter[0]
            req_counter[0] += 1
            status = 503 if idx in fail_set else 200
            return _FakeStreamResp(
                clock,
                ttft_sec=ttft_sec,
                decode_step_sec=decode_step_sec,
                status_code=status,
            )

    class _Mod:
        Timeout = _Timeout
        Limits = _Limits
        AsyncClient = _AsyncClient

    return _Mod


class _FakeCmdRunner:
    def __init__(self, stdout_json: dict[str, Any]) -> None:
        self.calls: list[list[str]] = []
        self._stdout = json.dumps(stdout_json)

    def run(self, argv: list[str], **_kwargs: Any) -> CommandResult:
        self.calls.append(list(argv))
        return CommandResult(argv=tuple(argv), returncode=0, stdout=self._stdout, stderr="", duration_ms=100.0)

    def stop(self, _job_id: str) -> bool:
        return False


class _FakeToolchain:
    def availability(self, engine: LoadGenEngine, _runner: Any) -> ToolAvailability:
        return ToolAvailability(
            engine=engine,
            available=True,
            source="bundled",
            executable=f"/opt/{engine.value}",
            version="1.0.0",
        )

    def invocation(self, engine: LoadGenEngine) -> ToolInvocation:
        return ToolInvocation(engine=engine, argv_prefix=(f"/opt/{engine.value}",), env={}, source="bundled")


class LoadGenMeasurementAccuracyIssue214Test(unittest.TestCase):
    def test_open_loop_schedule_is_strictly_monotonic_without_clock_reset(self) -> None:
        sched = OpenLoopSchedule(10.0, seed=42, burst_multiplier=3.0, burst_every=5, burst_window_requests=2)
        offsets = [sched.next_offset_sec() for _ in range(25)]
        self.assertEqual(offsets[0], 0.0)
        for prev, curr in zip(offsets, offsets[1:], strict=False):
            self.assertGreater(curr, prev)

    def test_open_loop_eliminates_coordinated_omission_and_records_dual_ttft(self) -> None:
        clock1 = _VirtualAsyncClock()
        fake_mod1 = _build_fake_httpx_module(clock1, ttft_sec=0.60)
        planned1 = [_make_req(i) for i in range(8)]
        spec_elastic = StageSpec(
            seq_no=1,
            stage_name="ol_elastic",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="test-model",
            concurrency=1,
            num_requests=8,
            extra_params={"request_rate": 10.0, "seed": 7, "measure_event_loop_lag": False},
        )
        traces1, meta1 = asyncio.run(
            execute_httpx(
                planned1,
                httpx2_mod=fake_mod1,
                spec=spec_elastic,
                stop_ev=threading.Event(),
                mono_clock=clock1.now_mono,
                wall_ns_clock=clock1.now_ns,
                async_sleep=clock1.sleep,
            )
        )
        self.assertEqual(len(traces1), 8)
        pacing1 = meta1["open_loop_pacing"]
        self.assertEqual(pacing1["in_flight_policy"], "elastic_fd_safe")
        self.assertGreater(pacing1["max_in_flight_observed"], 1)
        self.assertFalse(pacing1["rate_throttled"])
        for tr in traces1:
            self.assertAlmostEqual(tr.client_queue_delay_ms or 0.0, 0.0, places=1)
            self.assertAlmostEqual(tr.server_ttft_ms or 0.0, 600.0, places=1)
            self.assertAlmostEqual(tr.scheduled_ttft_ms or 0.0, 600.0, places=1)

        clock2 = _VirtualAsyncClock()
        fake_mod2 = _build_fake_httpx_module(clock2, ttft_sec=0.60, fail_indices={3})
        planned2 = [_make_req(i) for i in range(6)]
        spec_capped = StageSpec(
            seq_no=1,
            stage_name="ol_capped",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="test-model",
            concurrency=1,
            num_requests=6,
            extra_params={
                "request_rate": 10.0,
                "open_loop_max_in_flight": 1,
                "seed": 7,
                "measure_event_loop_lag": False,
            },
        )
        traces2, meta2 = asyncio.run(
            execute_httpx(
                planned2,
                httpx2_mod=fake_mod2,
                spec=spec_capped,
                stop_ev=threading.Event(),
                mono_clock=clock2.now_mono,
                wall_ns_clock=clock2.now_ns,
                async_sleep=clock2.sleep,
            )
        )
        pacing2 = meta2["open_loop_pacing"]
        self.assertTrue(pacing2["rate_throttled"])
        self.assertGreater(pacing2["throttled_request_count"], 0)
        self.assertGreater(pacing2["scheduled_ttft_p95_ms"], pacing2["server_ttft_p95_ms"] + 500.0)

        failed = [t for t in traces2 if t.http_status == 503]
        self.assertEqual(len(failed), 1)
        self.assertGreater(failed[0].client_queue_delay_ms or 0.0, 0.0)
        self.assertIsNone(failed[0].server_ttft_ms)
        self.assertIsNone(failed[0].scheduled_ttft_ms)

        ok_tail = [t for t in traces2 if t.http_status == 200][-1]
        self.assertGreater(ok_tail.client_queue_delay_ms or 0.0, 1000.0)
        self.assertAlmostEqual(
            ok_tail.scheduled_ttft_ms or 0.0,
            round((ok_tail.server_ttft_ms or 0.0) + (ok_tail.client_queue_delay_ms or 0.0), 2),
            places=2,
        )

    def test_external_runners_omit_max_concurrency_when_open_loop_unbounded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_dir = Path(td) / "tok"
            tok_dir.mkdir()
            (tok_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
            fake_tc = _FakeToolchain()

            vllm_runner = _FakeCmdRunner({"completed": 10, "duration": 2.0, "output_throughput": 120.0})
            vllm_adapter = VLLMBenchAdapter(vllm_runner, toolchain=fake_tc)  # type: ignore[arg-type]
            spec_unb = StageSpec(
                seq_no=1,
                stage_name="ext_vllm",
                node_id="n1",
                profile="ab",
                model="test-model",
                concurrency=4,
                num_requests=10,
                target_urls=("http://mock-target.local:8000",),
                extra_params={
                    "tokenizer_path": str(tok_dir),
                    "request_rate": 12.0,
                    "open_loop_unbounded": True,
                },
            )
            res_v = vllm_adapter.run(spec_unb, work_dir=Path(td) / "v1", job_id="job_v1")
            self.assertNotIn("--max-concurrency", vllm_runner.calls[0])
            self.assertTrue(res_v.normalized.extra.get("open_loop_unbounded"))

            sgl_runner = _FakeCmdRunner({"completed": 10, "duration": 2.0, "output_throughput": 120.0})
            sgl_adapter = SGLangBenchAdapter(sgl_runner, toolchain=fake_tc)  # type: ignore[arg-type]
            res_s = sgl_adapter.run(spec_unb, work_dir=Path(td) / "s1", job_id="job_s1")
            self.assertNotIn("--max-concurrency", sgl_runner.calls[0])
            self.assertTrue(res_s.normalized.extra.get("open_loop_unbounded"))

            spec_closed_unb = StageSpec(
                seq_no=1,
                stage_name="ext_vllm_closed_unb",
                node_id="n1",
                profile="ab",
                model="test-model",
                concurrency=4,
                num_requests=10,
                target_urls=("http://mock-target.local:8000",),
                extra_params={"tokenizer_path": str(tok_dir), "open_loop_unbounded": True},
            )
            res_vc = vllm_adapter.run(spec_closed_unb, work_dir=Path(td) / "v2", job_id="job_v2")
            self.assertIn("--max-concurrency", vllm_runner.calls[1])
            self.assertNotIn("open_loop_unbounded", res_vc.normalized.extra)
            res_sc = sgl_adapter.run(spec_closed_unb, work_dir=Path(td) / "s3", job_id="job_s3")
            self.assertIn("--max-concurrency", sgl_runner.calls[1])
            self.assertNotIn("open_loop_unbounded", res_sc.normalized.extra)

            spec_bounded = StageSpec(
                seq_no=1,
                stage_name="ext_sgl_bounded",
                node_id="n1",
                profile="ab",
                model="test-model",
                concurrency=4,
                num_requests=10,
                target_urls=("http://mock-target.local:8000",),
                extra_params={"tokenizer_path": str(tok_dir), "request_rate": 12.0},
            )
            res_sb = sgl_adapter.run(spec_bounded, work_dir=Path(td) / "s2", job_id="job_s2")
            self.assertIn("--max-concurrency", sgl_runner.calls[2])
            self.assertNotIn("open_loop_unbounded", res_sb.normalized.extra)

    def test_steady_state_windowing_trims_tail_drain_and_supports_multiprocess_merge(self) -> None:
        base_ns = 1_700_000_000_000_000_000

        def _ns(sec: float) -> int:
            return base_ns + int(round(sec * 1_000_000_000.0))

        traces: list[RequestTraceRecord] = []
        wave1_ends: list[float] = []
        for i in range(4):
            s = i * 0.03
            ft = s + 0.05
            e = ft + 1.00
            wave1_ends.append(e)
            traces.append(
                RequestTraceRecord(
                    req_id=f"w1_{i}",
                    ts_start_ns=_ns(s),
                    dispatch_start_ns=_ns(s),
                    first_token_ts_ns=_ns(ft),
                    ts_end_ns=_ns(e),
                    template_id="bench",
                    prompt_sha256="sha",
                    prompt_tokens=128,
                    completion_tokens=101,
                    ttft_ms=50.0,
                    tpot_ms=10.0,
                    itl_ms=10.0,
                    e2e_ms=1050.0,
                    http_status=200,
                )
            )
        # Closed-loop slot handover: each Wave 2 request begins when its Wave 1 slot completes.
        for i in range(4):
            s = wave1_ends[i]
            ft = s + 0.05
            decode_dur = 5.00 if i == 3 else 1.00
            comp = 501 if i == 3 else 101
            e = ft + decode_dur
            traces.append(
                RequestTraceRecord(
                    req_id=f"w2_{i}",
                    ts_start_ns=_ns(s),
                    dispatch_start_ns=_ns(s),
                    first_token_ts_ns=_ns(ft),
                    ts_end_ns=_ns(e),
                    template_id="bench",
                    prompt_sha256="sha",
                    prompt_tokens=128,
                    completion_tokens=comp,
                    ttft_ms=50.0,
                    tpot_ms=10.0,
                    itl_ms=10.0,
                    e2e_ms=round((decode_dur + 0.05) * 1000.0, 2),
                    http_status=200,
                )
            )

        spec = StageSpec(
            seq_no=1,
            stage_name="ss_full",
            node_id="n1",
            profile="ab",
            model="test-model",
            concurrency=4,
            num_requests=8,
            extra_params={"steady_state_window_mode": "full_concurrency"},
        )
        norm = aggregate_bench_result(spec=spec, traces=traces, wall_sec=6.19, meta={})
        ss = norm.extra["steady_state_summary"]
        self.assertEqual(ss["effective_mode"], "full_concurrency")
        self.assertEqual(ss["peak_concurrency_observed"], 4)
        self.assertEqual(ss["throughput_basis"], "token_overlap")
        self.assertLess(norm.agg_output_tps or 0.0, 220.0)
        self.assertGreater(ss["agg_output_tps"], 350.0)

        degraded = compute_steady_state_summary(traces, target_concurrency=8, mode="full_concurrency", trim_pct=0.15)
        assert degraded is not None
        self.assertEqual(degraded["effective_mode"], "trim_pct")
        self.assertIn("target_concurrency_not_sustained", str(degraded["degraded_reason"]))
        self.assertIn("full_concurrency_duty_ratio", ss)
        self.assertGreater(ss["full_concurrency_duty_ratio"], 0.8)

        # Failed requests during overload still occupy concurrency slots.
        failed_traces = list(traces)
        failed_traces[0] = RequestTraceRecord(
            **{**traces[0].to_dict(), "http_status": 503, "error_code": "HTTP_503"}
        )
        ss_with_fail = compute_steady_state_summary(failed_traces, target_concurrency=4, mode="full_concurrency")
        assert ss_with_fail is not None
        self.assertEqual(ss_with_fail["peak_concurrency_observed"], 4)
        self.assertEqual(ss_with_fail["effective_mode"], "full_concurrency")

        engine = HttpxAsyncLoadGen({"ab": lambda _s: [_make_req(i) for i in range(8)]}, worker_processes=2)
        with tempfile.TemporaryDirectory() as td, patch.object(
            engine,
            "_execute_multiprocess",
            return_value=(traces, {"transport": "httpx_multiprocess", "worker_processes": 2}),
        ):
            mp_res = engine.run(spec, work_dir=Path(td), job_id="mp_ss")
        mp_ss = mp_res.normalized.extra["steady_state_summary"]
        self.assertEqual(mp_ss["target_concurrency"], 4)
        self.assertEqual(mp_ss["peak_concurrency_observed"], 4)
        self.assertGreater(mp_ss["agg_output_tps"], 350.0)

    def test_duration_sec_on_throughput_stage_avoids_soak_checkpoint_artifacts(self) -> None:
        composed = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["goodput_concurrency_sweep"],
            overrides={"goodput_concurrency_sweep": {"concurrency_steps": [2], "duration_sec": 0.12}},
            execution_policy={"steady_state_window_mode": "trim_pct", "steady_state_trim_pct": 0.1},
            strict_policy=True,
        )
        st = composed["stages"][0]
        self.assertEqual(st["extra_params"]["duration_sec"], 0.12)
        self.assertEqual(st["extra_params"]["steady_state_window_mode"], "trim_pct")

        custom_stage_composed = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["goodput_concurrency_sweep"],
            overrides={"goodput_concurrency_sweep": {"stages": [{"concurrency": 2, "duration_sec": 15}]}},
            strict_policy=True,
        )
        custom_st = custom_stage_composed["stages"][0]
        self.assertEqual(custom_st["extra_params"]["duration_sec"], 15.0)
        self.assertGreaterEqual(custom_st["estimated_duration_sec"], 15)

        clock = _VirtualAsyncClock()
        fake_mod = _build_fake_httpx_module(clock, ttft_sec=0.01, decode_step_sec=0.005)
        engine = HttpxAsyncLoadGen({"ab": lambda _s: [_make_req(0), _make_req(1)]})
        stage_spec = StageSpec(
            seq_no=1,
            stage_name=st["stage_name"],
            node_id="node-1",
            profile=st["profile"],
            model="test-model",
            concurrency=2,
            num_requests=2,
            extra_params={**st["extra_params"], "measure_event_loop_lag": False},
        )

        async def _fast_exec(planned: list[PlannedRequest], **kw: Any) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
            return await execute_httpx(
                planned,
                httpx2_mod=fake_mod,
                spec=kw["spec"],
                stop_ev=kw["stop_ev"],
                trace_writer=kw.get("trace_writer"),
                checkpoint_store=kw.get("checkpoint_store"),
                prepared_routing=kw.get("prepared_routing"),
                mono_clock=clock.now_mono,
                wall_ns_clock=clock.now_ns,
                async_sleep=clock.sleep,
            )

        with tempfile.TemporaryDirectory() as td, patch(
            "inferbench.adapters.loadgen.httpx_engine.httpx2", fake_mod
        ), patch(
            "inferbench.adapters.loadgen.httpx_engine.execute_httpx", side_effect=_fast_exec
        ):
            res = engine.run(stage_spec, work_dir=Path(td), job_id="dur_goodput")
            files = [p.name for p in Path(td).iterdir()]
            self.assertEqual([f for f in files if f.startswith("soak_")], [])

        self.assertGreater(res.normalized.total_requests, 2)
        self.assertNotIn("soak_windows", res.normalized.extra)
        self.assertNotIn("soak_resource_audit", res.normalized.extra)
        self.assertIn("steady_state_summary", res.normalized.extra)
        self.assertIn("goodput", res.normalized.extra)

    def test_slo_knee_resolution_wilson_ci_scheduled_ttft_basis_and_sample_confidence(self) -> None:
        std_spec = compose_experiment_spec(node_id="node-1", atom_ids=["slo_knee_point_finder"])
        std_stage = std_spec["stages"][0]
        self.assertEqual(std_stage["num_requests"], 20)
        self.assertEqual(std_stage["extra_params"]["probe_requests_per_step"], 20)

        quick_spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["slo_knee_point_finder"],
            intensity="quick",
        )
        self.assertEqual(quick_spec["stages"][0]["extra_params"]["probe_requests_per_step"], 10)

        class _KneeFakeEngine:
            def run(self, step_spec: StageSpec, **_kw: Any) -> Any:
                rps = float(step_spec.extra_params["request_rate"])
                n = int(step_spec.num_requests)
                overloaded = rps > 8.0
                traces = tuple(
                    RequestTraceRecord(
                        req_id=f"k_{i}",
                        ts_start_ns=1_000_000 * i,
                        ts_end_ns=1_000_000 * (i + 1),
                        template_id="knee",
                        prompt_sha256="sha",
                        prompt_tokens=64,
                        completion_tokens=16,
                        ttft_ms=120.0,
                        server_ttft_ms=120.0,
                        client_queue_delay_ms=780.0 if overloaded else 5.0,
                        scheduled_ttft_ms=900.0 if overloaded else 125.0,
                        tpot_ms=12.0,
                        http_status=200,
                    )
                    for i in range(n)
                )
                norm = aggregate_bench_result(spec=step_spec, traces=list(traces), wall_sec=max(0.1, n / rps), meta={})
                from inferbench.ports.loadgen import LoadGenExecutionResult

                return LoadGenExecutionResult(normalized=norm, traces=traces, extra_metadata={})

        knee_spec = StageSpec(
            seq_no=1,
            stage_name="knee_low_res",
            node_id="node-1",
            profile="slo_knee_point_finder",
            model="test-model",
            concurrency=8,
            num_requests=6,
            extra_params={
                "slo_ttft_ms": 500.0,
                "slo_tpot_ms": 50.0,
                "slo_attainment_min": 0.95,
                "rate_bounds": [4.0, 12.0],
                "max_iterations": 4,
                "probe_requests_per_step": 6,
            },
        )
        with tempfile.TemporaryDirectory() as td:
            knee_res = run_slo_knee_search(_KneeFakeEngine(), knee_spec, work_dir=Path(td), job_id="knee1")
        summary = knee_res.normalized.extra["slo_knee_search"]
        self.assertEqual(summary["ttft_slo_basis"], "scheduled_ttft_ms")
        self.assertEqual(summary["min_resolution_n"], 20)
        self.assertTrue(summary["low_resolution"])
        self.assertIn("low_resolution_warning", summary)
        self.assertLessEqual(summary["knee_request_rate_rps"], 8.0)
        self.assertEqual(len(summary["knee_attainment_ci95"]), 2)
        self.assertTrue(all(len(step["attainment_ci95"]) == 2 for step in summary["scan_trajectory"]))

        self.assertEqual(classify_sample_confidence(10), "smoke")
        self.assertEqual(classify_sample_confidence(40), "indicative")
        self.assertEqual(classify_sample_confidence(120), "stable")

        # Client-side throttling warning propagation and aligned knee/best CI.
        class _ThrottledKneeEngine:
            def run(self, step_spec: StageSpec, **_kw: Any) -> Any:
                rps = float(step_spec.extra_params["request_rate"])
                n = int(step_spec.num_requests)
                traces = tuple(
                    RequestTraceRecord(
                        req_id=f"tk_{i}",
                        ts_start_ns=1_000_000 * i,
                        ts_end_ns=1_000_000 * (i + 1),
                        template_id="knee",
                        prompt_sha256="sha",
                        prompt_tokens=32,
                        completion_tokens=16,
                        ttft_ms=100.0,
                        server_ttft_ms=100.0,
                        scheduled_ttft_ms=100.0 if rps <= 4.0 else 900.0,
                        tpot_ms=10.0,
                        http_status=200,
                    )
                    for i in range(n)
                )
                norm = aggregate_bench_result(
                    spec=step_spec,
                    traces=list(traces),
                    wall_sec=max(0.1, n / rps),
                    meta={"open_loop_pacing": {"rate_throttled": rps > 4.0, "achieved_dispatch_rps": min(rps, 4.0)}},
                )
                from inferbench.ports.loadgen import LoadGenExecutionResult

                return LoadGenExecutionResult(normalized=norm, traces=traces, extra_metadata=dict(norm.extra))

        thr_spec = StageSpec(
            seq_no=1,
            stage_name="knee_thr",
            node_id="node-1",
            profile="slo_knee_point_finder",
            model="test-model",
            concurrency=4,
            num_requests=6,
            extra_params={
                "slo_ttft_ms": 500.0,
                "slo_tpot_ms": 50.0,
                "slo_attainment_min": 0.95,
                "rate_bounds": [4.0, 8.0],
                "max_iterations": 2,
                "probe_requests_per_step": 6,
            },
        )
        with tempfile.TemporaryDirectory() as td:
            thr_res = run_slo_knee_search(_ThrottledKneeEngine(), thr_spec, work_dir=Path(td), job_id="kthr")
        thr_sum = thr_res.normalized.extra["slo_knee_search"]
        self.assertTrue(thr_sum["any_step_rate_throttled"])
        self.assertIn("client_throttled_warning", thr_sum)
        self.assertEqual(thr_res.normalized.extra["open_loop_pacing"]["scope"], "best_step")

        # Explicit slo_attainment_min=0.0 must not fall back to 0.95.
        zero_att_spec = StageSpec(
            seq_no=1,
            stage_name="knee_zero",
            node_id="node-1",
            profile="slo_knee_point_finder",
            model="test-model",
            concurrency=4,
            num_requests=4,
            extra_params={"slo_attainment_min": 0.0, "rate_bounds": [4.0, 4.0], "max_iterations": 1, "probe_requests_per_step": 4},
        )
        with tempfile.TemporaryDirectory() as td:
            zero_res = run_slo_knee_search(_KneeFakeEngine(), zero_att_spec, work_dir=Path(td), job_id="kzero")
        self.assertEqual(zero_res.normalized.extra["slo_knee_search"]["slo_attainment_min"], 0.0)

    def test_study_suite_spec_preserves_default_checksum_and_forwards_new_policies(self) -> None:
        default_suite = StudySuiteSpec(atoms=["baseline_smoke"])
        legacy_payload = {
            "atoms": ["baseline_smoke"],
            "ignore_eos_perf": True,
            "max_tokens_by_atom": {},
            "rounds_by_atom": {},
            "prompt_seed": 20261222,
            "warmup_requests": 8,
            "telemetry_t1_enabled": True,
            "telemetry_interval_sec": 5,
        }
        self.assertEqual(default_suite.checksum_payload(), legacy_payload)

        tuned_suite = StudySuiteSpec(
            atoms=["goodput_concurrency_sweep"],
            steady_state_window_mode="full_concurrency",
            steady_state_trim_pct=0.15,
            open_loop_unbounded=True,
        )
        restored = StudySuiteSpec.from_dict(tuned_suite.to_dict())
        self.assertEqual(restored.steady_state_window_mode, "full_concurrency")
        self.assertEqual(restored.steady_state_trim_pct, 0.15)
        self.assertTrue(restored.open_loop_unbounded)

        with self.assertRaises(ValueError):
            StudySuiteSpec(atoms=["baseline_smoke"], steady_state_window_mode="trim_pct", steady_state_trim_pct=0.0)

        from types import SimpleNamespace

        fake_study = SimpleNamespace(
            study_id="st-1",
            name="Test Study",
            suite_spec=tuned_suite,
            common_invariants={
                "load_mode": "remote",
                "steady_state_window_mode": "off",
                "steady_state_trim_pct": 0.0,
                "open_loop_unbounded": False,
                "open_loop_max_in_flight": 128,
            },
        )
        fake_arm = SimpleNamespace(arm_id="arm-a", label="A", role=None, service_id="svc-1", lightweight_atoms=())
        runner = object.__new__(ExperimentStudyRunner)
        built = runner._build_compose_kwargs(fake_study, fake_arm)
        ep = built["execution_policy"]
        self.assertEqual(ep["steady_state_window_mode"], "full_concurrency")
        self.assertEqual(ep["steady_state_trim_pct"], 0.15)
        self.assertTrue(ep["open_loop_unbounded"])
        self.assertEqual(ep["open_loop_max_in_flight"], 128)

    def test_soak_open_loop_pacing_collector_and_policy_validation(self) -> None:
        from inferbench.adapters.loadgen.open_loop_scheduler import (
            OpenLoopPacingCollector,
            summarize_open_loop_pacing,
        )
        from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator
        from inferbench.adapters.loadgen.transport_common import finalize_execution_meta, init_execution_context
        from inferbench.application.atom_catalog_validation import collect_stage_semantic_warnings
        from inferbench.domain.execution_policy import ExecutionPolicy

        pol = ExecutionPolicy.from_mapping(
            {"open_loop_cap_by_concurrency": True, "enable_soak_checkpoint": True},
            strict=True,
        )
        self.assertTrue(pol.open_loop_cap_by_concurrency)
        self.assertTrue(pol.enable_soak_checkpoint)

        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["goodput_concurrency_sweep"],
                overrides={"goodput_concurrency_sweep": {"duration_sec": float("nan")}},
                strict_policy=True,
            )

        cleared = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["goodput_concurrency_sweep"],
            overrides={
                "goodput_concurrency_sweep": {"duration_sec": 30},
                "goodput_concurrency_sweep.goodput_c4": {"duration_sec": 0},
            },
            strict_policy=True,
        )
        dur_by_suffix = {s["stage_name"].split("_", 1)[1]: s["extra_params"].get("duration_sec") for s in cleared["stages"]}
        self.assertNotIn("goodput_c4", {k for k, v in dur_by_suffix.items() if v is not None})
        for suffix, dval in dur_by_suffix.items():
            if suffix != "goodput_c4":
                self.assertEqual(dval, 30)

        # Open-loop warning clarifies elastic httpx vs concurrency-capped runners.
        w_elastic = collect_stage_semantic_warnings(
            [{"stage_name": "s1", "profile": "poisson_burst_arrival", "engine": "httpx", "concurrency": 1, "extra_params": {"request_rate": 10.0}}]
        )
        self.assertEqual(len(w_elastic), 1)
        self.assertIn("elastic", w_elastic[0])
        w_capped = collect_stage_semantic_warnings(
            [{"stage_name": "s2", "profile": "poisson_burst_arrival", "engine": "httpx", "concurrency": 1, "extra_params": {"request_rate": 10.0, "open_loop_cap_by_concurrency": True}}]
        )
        self.assertEqual(len(w_capped), 1)
        self.assertIn("may cap client dispatch", w_capped[0])

        # OpenLoopPacingCollector preserves delay percentiles even when traces list is empty (soak writer active).
        collector = OpenLoopPacingCollector()
        collector.record(
            RequestTraceRecord(
                req_id="c1",
                ts_start_ns=1_000_000,
                ts_end_ns=2_000_000,
                template_id="soak",
                prompt_sha256="sha",
                prompt_tokens=10,
                completion_tokens=5,
                ttft_ms=50.0,
                server_ttft_ms=50.0,
                client_queue_delay_ms=250.0,
                scheduled_ttft_ms=300.0,
                http_status=200,
            )
        )
        pacing = summarize_open_loop_pacing(
            target_rps=10.0,
            traces=[],
            dispatched_count=5,
            scheduled_span_sec=0.4,
            dispatch_span_sec=1.0,
            duration_sec=0.0,
            measurement_wall_sec=1.5,
            open_loop_max_in_flight=1,
            in_flight_policy="explicit_open_loop_max_in_flight",
            max_in_flight_observed=1,
            throttled_request_count=2,
            collector=collector,
        )
        self.assertEqual(pacing["client_queue_delay_p95_ms"], 250.0)
        self.assertEqual(pacing["scheduled_ttft_p95_ms"], 300.0)
        self.assertTrue(pacing["rate_throttled"])

        from inferbench.adapters.loadgen.runtime_routing import prepare_runtime_executor

        # Non-soak truncation sets _stream_stats so top-level totals remain exact.
        trunc_spec = StageSpec(seq_no=1, stage_name="tr", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=2)
        ctx = init_execution_context([], spec=trunc_spec, checkpoint_store=None, default_timeout_sec=10.0)
        acc = LiveAccumulator(total_est=2, duration_sec=0.0, window_sec=60.0, progress_cb=None, enable_soak=False)
        acc.count = 50_005
        meta = finalize_execution_meta(
            transport="httpx_async",
            ctx=ctx,
            prepared=prepare_runtime_executor(trunc_spec, []),
            warmup_sec=0.0,
            measurement_wall_sec=1.0,
            stream_options_fallback_count=0,
            total_comp_tokens=0,
            reasoning_tokens=0,
            acc=acc,
            include_zero_warmup=False,
            collected_count=50_000,
        )
        self.assertIs(meta["_stream_stats"], acc)
        self.assertEqual(meta["traces_truncated_from_ram"], 5)

    def test_httpx_open_loop_limits_match_cap_and_urllib_respects_deadline(self) -> None:
        observed_max_conn: list[int] = []
        clock = _VirtualAsyncClock()
        base_mod = _build_fake_httpx_module(clock, ttft_sec=0.01)

        class _CapLimits:
            def __init__(self, *, max_connections: int, max_keepalive_connections: int) -> None:
                observed_max_conn.append(max_connections)
                self.max_keepalive_connections = max_keepalive_connections

        base_mod.Limits = _CapLimits
        spec = StageSpec(
            seq_no=1,
            stage_name="ol_high_cap",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="test-model",
            concurrency=2,
            num_requests=2,
            extra_params={"request_rate": 20.0, "open_loop_max_in_flight": 2500, "measure_event_loop_lag": False},
        )
        with patch(
            "inferbench.adapters.loadgen.open_loop_scheduler.check_open_file_limit",
            return_value={"soft": 65535, "hard": 65535, "ok": True},
        ), patch(
            "inferbench.adapters.loadgen.httpx_transport.check_open_file_limit",
            return_value={"soft": 65535, "hard": 65535, "ok": True},
        ):
            asyncio.run(
                execute_httpx(
                    [_make_req(0), _make_req(1)],
                    httpx2_mod=base_mod,
                    spec=spec,
                    stop_ev=threading.Event(),
                    mono_clock=clock.now_mono,
                    wall_ns_clock=clock.now_ns,
                    async_sleep=clock.sleep,
                )
            )
        self.assertGreaterEqual(observed_max_conn[0], 2500)

        # urllib fallback aligns open_loop_max_in_flight with its 256-worker ceiling and stops at deadline.
        import io

        from inferbench.adapters.loadgen.urllib_transport import execute_urllib

        class _FakeUrllibResp:
            status = 200

            def __enter__(self) -> _FakeUrllibResp:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def __iter__(self):  # type: ignore[no-untyped-def]
                yield b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n'
                yield b'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":1}}\n'
                yield b"data: [DONE]\n"

            def read(self) -> bytes:
                return io.BytesIO(b"{}").read()

        u_spec = StageSpec(
            seq_no=1,
            stage_name="urllib_ol",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="test-model",
            concurrency=2,
            num_requests=4,
            extra_params={"request_rate": 50.0, "open_loop_max_in_flight": 1024, "duration_sec": 0.08},
        )
        with patch("inferbench.adapters.loadgen.urllib_transport.urllib.request.urlopen", return_value=_FakeUrllibResp()):
            _u_traces, u_meta = execute_urllib([_make_req(0), _make_req(1)], spec=u_spec, stop_ev=threading.Event())
        u_pacing = u_meta["open_loop_pacing"]
        self.assertEqual(u_pacing["open_loop_max_in_flight"], 256)
        self.assertGreater(u_pacing["dispatched_requests"], 0)

    def test_egm_review_fixes_issue214(self) -> None:
        from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError
        from inferbench.adapters.loadgen.external.base import is_open_loop_unbounded, parse_positive_request_rate
        from inferbench.adapters.loadgen.httpx_transport import send_one_httpx
        from inferbench.adapters.loadgen.open_loop_scheduler import (
            execute_open_loop_httpx,
            resolve_open_loop_max_in_flight,
            summarize_open_loop_pacing,
        )
        from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator
        from inferbench.application.atom_catalog_validation import collect_stage_semantic_warnings
        from inferbench.domain.execution_policy import ExecutionPolicy
        from inferbench.ports.loadgen import LoadGenExecutionResult

        # 1. compose_experiment_spec does not auto-inject single_stream on open-loop c=1; explicit cap wins.
        ol_c1 = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["poisson_burst_arrival"],
            overrides={"poisson_burst_arrival": {"concurrency": 1}},
            execution_policy={"request_rate": 10.0, "open_loop_max_in_flight": 64},
            strict_policy=True,
        )
        self.assertNotIn("single_stream", ol_c1["stages"][0]["extra_params"])
        cap_exp, pol_exp = resolve_open_loop_max_in_flight(
            StageSpec(
                seq_no=1,
                stage_name="s",
                node_id="n1",
                profile="poisson_burst_arrival",
                model="m",
                concurrency=1,
                extra_params={"single_stream": True, "open_loop_max_in_flight": 32},
            )
        )
        self.assertEqual((cap_exp, pol_exp), (32, "explicit_open_loop_max_in_flight"))

        # 2. Low-FD host (soft_fd=256) clamps safely instead of falling back to 2048; unbounded uses safe_fd_cap.
        low_cap, low_pol = resolve_open_loop_max_in_flight(
            StageSpec(seq_no=1, stage_name="s", node_id="n1", profile="ab", model="m", concurrency=8),
            check_fd_fn=lambda: {"soft": 256, "hard": 256},
        )
        self.assertEqual(low_pol, "elastic_fd_safe")
        self.assertLessEqual(low_cap, 96)
        unb_cap, unb_pol = resolve_open_loop_max_in_flight(
            StageSpec(
                seq_no=1,
                stage_name="s",
                node_id="n1",
                profile="ab",
                model="m",
                concurrency=2,
                extra_params={"open_loop_unbounded": True},
            ),
            check_fd_fn=lambda: {"soft": 4096, "hard": 4096},
        )
        self.assertEqual(unb_pol, "unbounded_fd_safe")
        self.assertGreater(unb_cap, 256)

        # 3. execute_open_loop_httpx propagates RoutingAbortedError instead of swallowing it.
        async def _boom(*_args: Any) -> bool:
            raise RoutingAbortedError("strict DP rejected")

        with self.assertRaises(RoutingAbortedError):
            asyncio.run(
                execute_open_loop_httpx(
                    [_make_req(0)],
                    spec=StageSpec(seq_no=1, stage_name="s", node_id="n1", profile="ab", model="m", concurrency=2),
                    schedule=OpenLoopSchedule(10.0),
                    start_seq=0,
                    duration_sec=0.0,
                    remaining_duration_sec=0.0,
                    stop_ev=threading.Event(),
                    local_stop=threading.Event(),
                    dispatch_fn=_boom,
                )
            )

        # 4. Pacing rate_throttled avoids 2ms jitter false positive and catches throttled fast-Poisson draws.
        jitter_tr = RequestTraceRecord(
            req_id="j1",
            ts_start_ns=1_000_000,
            ts_end_ns=2_000_000,
            template_id="t",
            prompt_sha256="s",
            prompt_tokens=8,
            completion_tokens=4,
            ttft_ms=10.0,
            client_queue_delay_ms=2.0,
            http_status=200,
        )
        p_jitter = summarize_open_loop_pacing(
            target_rps=10.0,
            traces=[jitter_tr],
            dispatched_count=10,
            scheduled_span_sec=1.0,
            dispatch_span_sec=1.0,
            duration_sec=0.0,
            measurement_wall_sec=1.1,
            open_loop_max_in_flight=64,
            in_flight_policy="elastic_fd_safe",
            max_in_flight_observed=2,
            throttled_request_count=0,
        )
        self.assertFalse(p_jitter["rate_throttled"])
        p_fast_thr = summarize_open_loop_pacing(
            target_rps=10.0,
            traces=[jitter_tr],
            dispatched_count=10,
            scheduled_span_sec=0.6,  # scheduled_rps = 15.0
            dispatch_span_sec=0.92,  # achieved_rps = 9.78 (< 15*0.95)
            duration_sec=0.0,
            measurement_wall_sec=1.0,
            open_loop_max_in_flight=1,
            in_flight_policy="explicit_open_loop_max_in_flight",
            max_in_flight_observed=1,
            throttled_request_count=5,
        )
        self.assertTrue(p_fast_thr["rate_throttled"])

        # 5. send_one_httpx isolates client_queue_delay_ms from retry backoff and uses injected async_sleep.
        rclock = _VirtualAsyncClock(start_mono=10.0)
        sleep_calls: list[float] = []

        async def _rec_sleep(d: float) -> None:
            sleep_calls.append(d)
            await rclock.sleep(d)

        rmod = _build_fake_httpx_module(rclock, ttft_sec=0.05, fail_indices={0})
        tr_retry, _ = asyncio.run(
            send_one_httpx(
                rmod.AsyncClient(),
                _make_req(0),
                {},
                stop_ev=threading.Event(),
                max_retry=1,
                retry_backoff_fn=lambda _a: 0.5,
                scheduled_mono=10.0,
                mono_clock=rclock.now_mono,
                wall_ns_clock=rclock.now_ns,
                async_sleep=_rec_sleep,
            )
        )
        self.assertEqual(sleep_calls, [0.5])
        self.assertAlmostEqual(tr_retry.client_queue_delay_ms or 0.0, 0.0, places=2)
        self.assertGreater(tr_retry.scheduled_ttft_ms or 0.0, 500.0)

        # 6. StudySuiteSpec rounds before checking trim_pct > 0; ExecutionPolicy rejects trim_pct=0/NaN.
        with self.assertRaises(ValueError):
            StudySuiteSpec(atoms=["baseline_smoke"], steady_state_window_mode="trim_pct", steady_state_trim_pct=0.00001)
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"steady_state_window_mode": "trim_pct", "steady_state_trim_pct": 0.0}, strict=True)
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"steady_state_trim_pct": float("nan")}, strict=True)

        # 7. Auto routes duration_sec / steady_state_window_mode to httpx; rejects incompatible profiles; custom stages clear cleanly.
        dur_auto = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["goodput_concurrency_sweep"],
            engine="auto",
            available_engines=["httpx", "vllm_bench", "evalscope"],
            overrides={"goodput_concurrency_sweep": {"duration_sec": 30}},
            strict_policy=True,
        )
        self.assertEqual(dur_auto["stages"][0]["engine"], "httpx")
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["goodput_concurrency_sweep"],
                engine="vllm_bench",
                available_engines=["httpx", "vllm_bench"],
                execution_policy={"steady_state_window_mode": "trim_pct", "steady_state_trim_pct": 0.1},
                strict_policy=True,
            )
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["coding_multiturn_session"],
                overrides={"coding_multiturn_session": {"duration_sec": 10}},
                strict_policy=True,
            )
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["parity_logprob_check"],
                overrides={"parity_logprob_check": {"duration_sec": 10}},
                strict_policy=True,
            )
        custom_pri = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["goodput_concurrency_sweep"],
            overrides={
                "goodput_concurrency_sweep": {
                    "duration_sec": 30,
                    "stages": [
                        {"concurrency": 2, "duration_sec": 10},
                        {"concurrency": 4, "duration_sec": 0},
                    ],
                }
            },
            strict_policy=True,
        )
        self.assertEqual(custom_pri["stages"][0]["extra_params"]["duration_sec"], 10)
        self.assertNotIn("duration_sec", custom_pri["stages"][1]["extra_params"])

        # 8. atom_catalog_validation classifies evalscope as capped and explicit cap names open_loop_max_in_flight.
        w_eval = collect_stage_semantic_warnings(
            [{"stage_name": "es", "profile": "ab", "engine": "evalscope", "concurrency": 2, "extra_params": {"request_rate": 10.0}}]
        )
        self.assertIn("may cap client dispatch", w_eval[0])
        w_exp = collect_stage_semantic_warnings(
            [{"stage_name": "ex", "profile": "ab", "engine": "httpx", "concurrency": 16, "extra_params": {"request_rate": 10.0, "open_loop_max_in_flight": 4}}]
        )
        self.assertIn("open_loop_max_in_flight=4", w_exp[0])

        # 9. Steady-state auto-derives trim_pct from None mode, handles open-loop full_concurrency, skipped stream_stats + O(1) goodput, ABORTED exclusion, fallback_all_ok.
        base_ns = 1_700_000_000_000_000_000
        ss_traces = [
            RequestTraceRecord(
                req_id=f"s{i}",
                ts_start_ns=base_ns + i * 100_000_000,
                ts_end_ns=base_ns + i * 100_000_000 + 500_000_000,
                template_id="t",
                prompt_sha256="p",
                prompt_tokens=16,
                completion_tokens=10,
                ttft_ms=50.0,
                tpot_ms=10.0,
                http_status=200,
            )
            for i in range(6)
        ]
        ss_traces.append(
            RequestTraceRecord(
                req_id="aborted",
                ts_start_ns=base_ns + 200_000_000,
                ts_end_ns=base_ns + 200_000_000,
                template_id="t",
                prompt_sha256="p",
                prompt_tokens=0,
                completion_tokens=0,
                http_status=0,
                error_code="ABORTED",
            )
        )
        auto_trim_norm = aggregate_bench_result(
            spec=StageSpec(seq_no=1, stage_name="st", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=6, extra_params={"steady_state_trim_pct": 0.15}),
            traces=ss_traces,
            wall_sec=1.0,
            meta={},
        )
        self.assertEqual(auto_trim_norm.extra["steady_state_summary"]["effective_mode"], "trim_pct")
        ol_ss_norm = aggregate_bench_result(
            spec=StageSpec(seq_no=1, stage_name="st", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=6, extra_params={"request_rate": 10.0, "steady_state_window_mode": "full_concurrency"}),
            traces=ss_traces,
            wall_sec=1.0,
            meta={},
        )
        self.assertEqual(ol_ss_norm.extra["steady_state_summary"]["effective_mode"], "trim_pct")
        self.assertIn("open_loop_uses_trim_pct", ol_ss_norm.extra["steady_state_summary"]["degraded_reason"])

        acc_slo = LiveAccumulator(total_est=2, duration_sec=1.0, window_sec=60.0, progress_cb=None, enable_soak=False, slo_ttft_ms=100.0, slo_tpot_ms=20.0)
        acc_slo.record(ss_traces[0])
        skipped_norm = aggregate_bench_result(
            spec=StageSpec(seq_no=1, stage_name="st", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=1, extra_params={"steady_state_window_mode": "trim_pct", "steady_state_trim_pct": 0.1, "slo_ttft_ms": 100.0, "slo_tpot_ms": 20.0}),
            traces=[],
            wall_sec=1.0,
            meta={},
            stream_stats=acc_slo,
        )
        self.assertEqual(skipped_norm.extra["steady_state_summary"]["effective_mode"], "skipped_stream_truncated")
        self.assertEqual(skipped_norm.extra["goodput"]["slo_compliant_count"], 1)

        # Empty overlap window labels fallback_all_ok instead of active_overlap.
        fail_win = [
            RequestTraceRecord(
                req_id=f"ok_{i}",
                ts_start_ns=base_ns + i * 100_000_000,
                ts_end_ns=base_ns + i * 100_000_000 + 50_000_000,
                template_id="t",
                prompt_sha256="p",
                prompt_tokens=8,
                completion_tokens=4,
                ttft_ms=20.0,
                http_status=200,
            )
            for i in range(4)
        ] + [
            RequestTraceRecord(
                req_id=f"f_{i}",
                ts_start_ns=base_ns + 5_000_000_000,
                ts_end_ns=base_ns + 5_500_000_000,
                template_id="t",
                prompt_sha256="p",
                prompt_tokens=8,
                completion_tokens=0,
                http_status=503,
                error_code="HTTP_503",
            )
            for i in range(4)
        ]
        fb_ss = compute_steady_state_summary(fail_win, target_concurrency=4, mode="full_concurrency")
        assert fb_ss is not None
        self.assertEqual(fb_ss["latency_filter_basis"], "fallback_all_ok")
        self.assertIn("no_ok_overlap_in_window", str(fb_ss["degraded_reason"]))

        # 10. SLO knee separates knee_attainment_ci95 vs best_step_attainment_ci95, flags client_throttled, strips cross-rate steady-state.
        class _SplitCiEngine:
            def run(self, step_spec: StageSpec, **_kw: Any) -> Any:
                rps = float(step_spec.extra_params["request_rate"])
                n = int(step_spec.num_requests)
                if rps <= 4.0:
                    ok_n, wall = n, 1.0  # 10/10 attainment, higher goodput = 10.0 rps
                elif rps <= 6.0:
                    ok_n, wall = n - 1, 2.0  # 9/10 = 0.9 >= 0.9 attainment, lower goodput = 4.5 rps, higher RPS
                else:
                    ok_n, wall = 0, 1.0
                step_ns = int((wall * 1_000_000_000) // n)
                trs = tuple(
                    RequestTraceRecord(
                        req_id=f"sc_{i}",
                        ts_start_ns=base_ns + i * step_ns,
                        ts_end_ns=base_ns + (i + 1) * step_ns,
                        template_id="k",
                        prompt_sha256="s",
                        prompt_tokens=16,
                        completion_tokens=8,
                        ttft_ms=50.0 if i < ok_n else 900.0,
                        scheduled_ttft_ms=50.0 if i < ok_n else 900.0,
                        tpot_ms=10.0,
                        http_status=200,
                    )
                    for i in range(n)
                )
                norm = aggregate_bench_result(
                    spec=step_spec,
                    traces=list(trs),
                    wall_sec=wall,
                    meta={"open_loop_pacing": {"rate_throttled": rps > 6.0}},
                )
                return LoadGenExecutionResult(normalized=norm, traces=trs, extra_metadata=dict(norm.extra))

        split_spec = StageSpec(
            seq_no=1,
            stage_name="split_knee",
            node_id="n1",
            profile="slo_knee_point_finder",
            model="m",
            concurrency=8,
            num_requests=10,
            extra_params={"slo_ttft_ms": 200.0, "slo_attainment_min": 0.9, "rate_bounds": [4.0, 8.0], "max_iterations": 3, "probe_requests_per_step": 10, "steady_state_window_mode": "trim_pct", "steady_state_trim_pct": 0.1},
        )
        with tempfile.TemporaryDirectory() as td:
            split_res = run_slo_knee_search(_SplitCiEngine(), split_spec, work_dir=Path(td), job_id="sk")
        sk_sum = split_res.normalized.extra["slo_knee_search"]
        self.assertEqual(sk_sum["status"], "client_throttled")
        self.assertFalse(sk_sum["converged"])
        self.assertNotIn("steady_state_summary", split_res.normalized.extra)
        self.assertNotIn("steady_state_summary", split_res.extra_metadata)
        self.assertEqual(sk_sum["knee_request_rate_rps"], 6.0)
        self.assertEqual(sk_sum["best_step_request_rate_rps"], 4.0)
        self.assertNotEqual(sk_sum["knee_attainment_ci95"], sk_sum["best_step_attainment_ci95"])
        self.assertEqual(split_res.normalized.extra["goodput"]["attainment_ci95"], sk_sum["best_step_attainment_ci95"])

        # 11. RequestTraceRecord 6-field round-trip + external empty request_rate + sample_confidence.
        rt = RequestTraceRecord(
            req_id="rt1",
            ts_start_ns=10,
            ts_end_ns=20,
            template_id="t",
            prompt_sha256="sha",
            prompt_tokens=16,
            completion_tokens=8,
            scheduled_start_ns=5,
            dispatch_start_ns=10,
            first_token_ts_ns=15,
            client_queue_delay_ms=5.0,
            server_ttft_ms=5.0,
            scheduled_ttft_ms=10.0,
            http_status=200,
        )
        self.assertEqual(RequestTraceRecord.from_dict(rt.to_dict()), rt)
        self.assertEqual(parse_positive_request_rate({"request_rate": ""}), 0.0)
        self.assertFalse(is_open_loop_unbounded({"open_loop_unbounded": True, "request_rate": ""}))
        with tempfile.TemporaryDirectory() as td:
            tok_dir = Path(td) / "tok"
            tok_dir.mkdir()
            (tok_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
            v_runner = _FakeCmdRunner({"completed": 10, "duration": 1.0, "output_throughput": 50.0})
            v_res = VLLMBenchAdapter(v_runner, toolchain=_FakeToolchain()).run(  # type: ignore[arg-type]
                StageSpec(seq_no=1, stage_name="ve", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=10, target_urls=("http://mock-target.local:8000",), extra_params={"tokenizer_path": str(tok_dir), "request_rate": ""}),
                work_dir=Path(td) / "out",
                job_id="ve1",
            )
            self.assertEqual(v_res.normalized.extra["sample_confidence"], "smoke")

        # 12. httpx_engine lifts request_rate > 0 into multiprocess and exposes multiprocess_downgraded_reason when gated off.
        mp_eng = HttpxAsyncLoadGen({"ab": lambda _s: [_make_req(0), _make_req(1)]}, worker_processes=2)
        with tempfile.TemporaryDirectory() as td, patch.object(
            mp_eng,
            "_execute_multiprocess",
            return_value=([], {"transport": "httpx_multiprocess", "worker_processes": 2}),
        ) as mp_mock:
            mp_ol_res = mp_eng.run(
                StageSpec(seq_no=1, stage_name="mp_ol", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=2, extra_params={"request_rate": 5.0}),
                work_dir=Path(td),
                job_id="mp_ol1",
            )
            self.assertEqual(mp_mock.call_count, 1)
            self.assertNotIn("multiprocess_downgraded_reason", mp_ol_res.extra_metadata)
        with tempfile.TemporaryDirectory() as td, patch.object(
            mp_eng,
            "_execute_single_process",
            return_value=([], {"transport": "httpx_async", "worker_processes": 1}),
        ):
            dg_res = mp_eng.run(
                StageSpec(seq_no=1, stage_name="dg", node_id="n1", profile="ab", model="m", concurrency=2, num_requests=2, extra_params={"duration_sec": 30.0, "enable_soak_checkpoint": True}),
                work_dir=Path(td),
                job_id="dg1",
            )
        self.assertIn("soak_checkpoint", dg_res.extra_metadata["multiprocess_downgraded_reason"])


if __name__ == "__main__":
    unittest.main()
