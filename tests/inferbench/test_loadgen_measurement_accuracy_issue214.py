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
            sgl_adapter.run(spec_bounded, work_dir=Path(td) / "s2", job_id="job_s2")
            self.assertIn("--max-concurrency", sgl_runner.calls[1])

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

        kwargs = ExperimentStudyRunner._build_compose_kwargs
        self.assertTrue(callable(kwargs))


if __name__ == "__main__":
    unittest.main()
