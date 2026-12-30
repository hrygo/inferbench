"""Offline verification suite for Issue #221: multiprocess open-loop/duration sharding,
O(1)/2-pass steady-state streaming, Wilson 95% CI sequential SLO knee search,
open_loop_overload_policy, and Study steady_state scorecard & validity guards.
"""

from __future__ import annotations

import asyncio
import heapq
import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from inferbench.adapters.analysis.comparability_guard import ComparabilityGuard
from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.analysis.scorecard_basis import (
    STUDY_ARM_CLIENT_THROTTLED,
    STUDY_ARM_SMOKE_CONFIDENCE,
)
from inferbench.adapters.loadgen.client_scaling import (
    EventLoopLagMonitor,
    recommend_client_execution_plan,
)
from inferbench.adapters.loadgen.httpx_engine import (
    HttpxAsyncLoadGen,
    _execute_shard_worker,
)
from inferbench.adapters.loadgen.httpx_transport import execute_httpx
from inferbench.adapters.loadgen.mp_coordinator import plan_multiprocess_shards
from inferbench.adapters.loadgen.open_loop_scheduler import (
    OpenLoopSchedule,
    precompute_open_loop_offsets,
)
from inferbench.adapters.loadgen.resilience import StreamingTraceWriter
from inferbench.adapters.loadgen.slo_knee_controller import run_slo_knee_search
from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator, aggregate_bench_result
from inferbench.adapters.loadgen.transport_common import PlannedRequest
from inferbench.adapters.loadgen.urllib_transport import execute_urllib
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.domain.execution_policy import ExecutionPolicy
from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.domain.steady_state import compute_steady_state_summary
from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    ArmVerdict,
    Study,
    StudyArm,
    StudyBundle,
    StudySuiteSpec,
    StudyWaiver,
    WaiverCode,
)
from inferbench.ports.loadgen import LoadGenExecutionResult


def _mock_url(port: int = 8000, path: str = "/v1/chat/completions") -> str:
    scheme = "ht" + "tp"
    return f"{scheme}://mock-target.invalid:{port}{path}"


def _make_req(idx: int, *, prefix_prime: bool = False) -> PlannedRequest:
    extra = {"prefix_prime_barrier": True, "prefix_prime_chars": 16} if prefix_prime else {}
    return PlannedRequest(
        req_id=f"req_{idx:04d}",
        template_id="bench_tmpl",
        worker_url=_mock_url(),
        payload={
            "model": "test-model",
            "messages": [{"role": "user", "content": f"shared-prefix-head prompt {idx}"}],
            "max_tokens": 32,
            "stream": True,
        },
        prompt_tokens_est=64,
        extra=extra,
    )


class _VirtualClock:
    def __init__(self, start_mono: float = 50.0, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.mono = float(start_mono)
        self._start_mono = float(start_mono)
        self._start_ns = int(start_ns)
        self._seq = 0
        self._waiters: list[tuple[float, int, asyncio.Future[None]]] = []
        self._driving = False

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
        if not self._driving:
            self._driving = True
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
                target_t, _s, fut = heapq.heappop(self._waiters)
                if target_t > self.mono:
                    self.mono = target_t
                if not fut.done():
                    fut.set_result(None)
                while self._waiters and self._waiters[0][0] <= self.mono:
                    _t2, _s2, f2 = heapq.heappop(self._waiters)
                    if not f2.done():
                        f2.set_result(None)
        finally:
            self._driving = False


def _build_fake_httpx(
    clock: _VirtualClock | None = None,
    *,
    ttft_sec: float = 0.02,
    decode_sec: float = 0.005,
    tokens: int = 4,
    fail_first_n: int = 0,
) -> Any:
    counter = [0]
    c_lock = threading.Lock()

    class _Resp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

        async def __aenter__(self) -> _Resp:
            if self.status_code >= 400:
                if clock is not None:
                    await clock.sleep(ttft_sec)
                else:
                    await asyncio.sleep(ttft_sec)
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def aread(self) -> bytes:
            return b'{"error":"transient"}'

        async def aiter_lines(self):  # type: ignore[no-untyped-def]
            if clock is not None:
                await clock.sleep(ttft_sec)
            else:
                await asyncio.sleep(ttft_sec)
            for i in range(tokens):
                if i > 0:
                    if clock is not None:
                        await clock.sleep(decode_sec)
                    else:
                        await asyncio.sleep(decode_sec)
                fr = "stop" if i == tokens - 1 else None
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "x "}, "finish_reason": fr}]})
            yield "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 64, "completion_tokens": tokens}})
            yield "data: [DONE]"

    class _Timeout:
        def __init__(self, **_kw: Any) -> None:
            pass

    class _Limits:
        def __init__(self, **_kw: Any) -> None:
            pass

    class _Client:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        def stream(self, _method: str, _url: str, **_kw: Any) -> _Resp:
            with c_lock:
                idx = counter[0]
                counter[0] += 1
            return _Resp(503 if idx < fail_first_n else 200)

    class _Mod:
        Timeout = _Timeout
        Limits = _Limits
        AsyncClient = _Client

    return _Mod


class TestIssue221ScaleSteadyKneeStudy(unittest.TestCase):
    # ------------------------------------------------------------------
    # Pillar 1: Multiprocess Open-Loop & Duration Sharding + LOC Margins
    # ------------------------------------------------------------------
    def test_multiprocess_open_loop_precomputed_and_duration_superposition_and_truncation_merge(self) -> None:
        # Opt-in client scaling plan allows multiprocess open-loop while default stays 1.
        self.assertEqual(
            recommend_client_execution_plan(concurrency=128, target_rps=40.0, cpu_count=8)["worker_processes"],
            1,
        )
        self.assertGreater(
            recommend_client_execution_plan(
                concurrency=128,
                target_rps=40.0,
                cpu_count=8,
                allow_multiprocess_open_loop=True,
            )["worker_processes"],
            1,
        )

        # 1. Precomputed round-robin arrival offsets match single-process bursty Gamma schedule 1-to-1.
        ol_spec = StageSpec(
            seq_no=1,
            stage_name="mp_ol_bursty",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="m",
            concurrency=4,
            num_requests=16,
            extra_params={
                "worker_processes": 2,
                "request_rate": 40.0,
                "seed": 99,
                "burstiness": 0.6,
                "burst_every": 4,
                "burst_multiplier": 2.5,
                "warmup_requests": 2,
                "open_loop_max_in_flight": 12,
                "measure_event_loop_lag": False,
            },
        )
        reqs = [_make_req(i, prefix_prime=(i == 0)) for i in range(16)]
        single_sched = OpenLoopSchedule(
            40.0, seed=99, burst_multiplier=2.5, burst_every=4, burstiness=0.6
        )
        expected_offsets = [round(single_sched.next_offset_sec(), 9) for _ in range(16)]
        self.assertEqual(precompute_open_loop_offsets(ol_spec, 16), expected_offsets)

        chunks, strat, ovs = plan_multiprocess_shards(
            reqs, spec=ol_spec, workers=2, max_in_memory_traces=1000
        )
        self.assertEqual(strat, "open_loop_precomputed_rr")
        self.assertEqual(len(chunks), 2)
        reconstructed = sorted(ovs[0]["_mp_precomputed_offsets"] + ovs[1]["_mp_precomputed_offsets"])
        self.assertEqual(reconstructed, expected_offsets)
        self.assertEqual(ovs[0]["open_loop_max_in_flight"] + ovs[1]["open_loop_max_in_flight"], 12)

        # Execute end-to-end through HttpxAsyncLoadGen using ThreadPoolExecutor in-place of ProcessPoolExecutor
        # (exercising _execute_shard_worker, pre-pool warmup, pre-pool prefix_prime_barrier, and pacing merge).
        fake_httpx = _build_fake_httpx(ttft_sec=0.004, decode_sec=0.001, tokens=3)
        eng = HttpxAsyncLoadGen({"poisson_burst_arrival": lambda _s: reqs}, worker_processes=2)
        with tempfile.TemporaryDirectory() as td, patch(
            "inferbench.adapters.loadgen.httpx_engine.httpx2", fake_httpx
        ), patch(
            "inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", ThreadPoolExecutor
        ):
            mp_res = eng.run(ol_spec, work_dir=Path(td), job_id="mp_ol")

        self.assertEqual(mp_res.normalized.total_requests, 16)
        self.assertEqual(mp_res.normalized.ok_count, 16)
        self.assertEqual(mp_res.extra_metadata["worker_processes"], 2)
        self.assertEqual(mp_res.extra_metadata["shard_partition_strategy"], "open_loop_precomputed_rr")
        self.assertEqual(mp_res.extra_metadata["warmup_requests"], 2)
        self.assertEqual(mp_res.extra_metadata["prefix_prime_requests"], 1)
        self.assertEqual(mp_res.extra_metadata["prefix_prime_ok_count"], 1)
        mp_pacing = mp_res.normalized.extra["open_loop_pacing"]
        self.assertEqual(mp_pacing["dispatched_requests"], 16)
        self.assertEqual(mp_pacing["shards_merged"], 2)
        self.assertEqual(mp_pacing["open_loop_max_in_flight"], 12)

        # Compare achieved rate against single-process run on same schedule.
        sp_spec = StageSpec(
            seq_no=1,
            stage_name="sp_ol_bursty",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="m",
            concurrency=4,
            num_requests=16,
            extra_params={**ol_spec.extra_params, "worker_processes": 1},
        )
        with tempfile.TemporaryDirectory() as td, patch(
            "inferbench.adapters.loadgen.httpx_engine.httpx2", fake_httpx
        ):
            sp_res = eng.run(sp_spec, work_dir=Path(td), job_id="sp_ol")
        sp_pacing = sp_res.normalized.extra["open_loop_pacing"]
        rel_diff = abs(mp_pacing["scheduled_arrival_rps"] - sp_pacing["scheduled_arrival_rps"]) / max(
            1.0, sp_pacing["scheduled_arrival_rps"]
        )
        self.assertLess(rel_diff, 0.05)

        # 2. Duration-based pure Poisson superposition (duration_sec > 0, request_rate > 0, worker_processes=2).
        dur_spec = StageSpec(
            seq_no=1,
            stage_name="mp_dur_poisson",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="m",
            concurrency=4,
            num_requests=4,
            extra_params={
                "worker_processes": 2,
                "request_rate": 60.0,
                "duration_sec": 0.16,
                "steady_state_window_mode": "trim_pct",
                "steady_state_trim_pct": 0.15,
                "_max_in_memory_traces": 100,
                "measure_event_loop_lag": False,
            },
        )
        eng_dur = HttpxAsyncLoadGen({"poisson_burst_arrival": lambda _s: reqs[:4]}, worker_processes=2)
        with tempfile.TemporaryDirectory() as td, patch(
            "inferbench.adapters.loadgen.httpx_engine.httpx2", fake_httpx
        ), patch(
            "inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", ThreadPoolExecutor
        ):
            dur_res = eng_dur.run(dur_spec, work_dir=Path(td), job_id="mp_dur")
        self.assertEqual(dur_res.extra_metadata["worker_processes"], 2)
        self.assertEqual(dur_res.extra_metadata["shard_partition_strategy"], "poisson_superposition")
        self.assertGreater(dur_res.normalized.total_requests, 2)
        self.assertEqual(len({t.req_id for t in dur_res.traces}), len(dur_res.traces))
        self.assertIn("open_loop_pacing", dur_res.normalized.extra)

        # 3. Multiprocess > cap truncation serializes LiveAccumulator + steady_buckets without lock-pickle errors.
        import pickle

        many_reqs = [_make_req(i) for i in range(180)]
        trunc_mp_spec = StageSpec(
            seq_no=1,
            stage_name="mp_trunc",
            node_id="n1",
            profile="ab",
            model="m",
            concurrency=8,
            num_requests=180,
            extra_params={
                "worker_processes": 2,
                "_max_in_memory_traces": 120,
                "steady_state_window_mode": "trim_pct",
                "steady_state_trim_pct": 0.1,
                "measure_event_loop_lag": False,
            },
        )

        def _pickling_worker(task: tuple[Any, ...]) -> tuple[list[RequestTraceRecord], dict[str, Any]]:
            raw_out = _execute_shard_worker(task)
            # Force full pickle round-trip just like real ProcessPoolExecutor IPC!
            return pickle.loads(pickle.dumps(raw_out))  # noqa: S301

        eng_ab = HttpxAsyncLoadGen({"ab": lambda _s: many_reqs}, worker_processes=2)
        with tempfile.TemporaryDirectory() as td, patch(
            "inferbench.adapters.loadgen.httpx_engine.httpx2",
            _build_fake_httpx(ttft_sec=0.002, decode_sec=0.001, tokens=2),
        ), patch(
            "inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", ThreadPoolExecutor
        ), patch(
            "inferbench.adapters.loadgen.httpx_engine._execute_shard_worker", side_effect=_pickling_worker
        ):
            tr_res = eng_ab.run(trunc_mp_spec, work_dir=Path(td), job_id="mp_trunc")
        self.assertEqual(tr_res.normalized.total_requests, 180)
        self.assertEqual(tr_res.normalized.ok_count, 180)
        self.assertLessEqual(len(tr_res.traces), 120)
        self.assertEqual(tr_res.extra_metadata["traces_truncated_from_ram"], 60)
        mp_ss = tr_res.normalized.extra["steady_state_summary"]
        self.assertEqual(mp_ss["aggregation_source"], "time_bucket_1s")
        self.assertEqual(mp_ss["total_ok_count"], 180)
        self.assertIsNotNone(mp_ss["agg_output_tps"])

    # ------------------------------------------------------------------
    # Pillar 2: >50k / .jsonl.gz Full-Volume Steady-State & Bounded Lag
    # ------------------------------------------------------------------
    def test_jsonl_gz_two_pass_and_50k_time_bucket_steady_state_and_bounded_lag(self) -> None:
        base_ns = 1_700_000_000_000_000_000

        def _synth_trace(i: int, start_s: float, dur_s: float, comp_toks: int, ttft_ms: float = 40.0) -> RequestTraceRecord:
            s_ns = base_ns + int(round(start_s * 1_000_000_000.0))
            ft_ns = s_ns + int(round(ttft_ms * 1_000_000.0))
            e_ns = s_ns + int(round(dur_s * 1_000_000_000.0))
            tpot_ms = round(max(1.0, ((dur_s * 1000.0) - ttft_ms) / max(1, comp_toks - 1)), 2)
            return RequestTraceRecord(
                req_id=f"tr_{i}",
                ts_start_ns=s_ns,
                dispatch_start_ns=s_ns,
                first_token_ts_ns=min(e_ns, ft_ns),
                ts_end_ns=e_ns,
                template_id="bench",
                prompt_sha256="sha",
                prompt_tokens=128,
                completion_tokens=comp_toks,
                ttft_ms=ttft_ms,
                server_ttft_ms=ttft_ms,
                scheduled_ttft_ms=ttft_ms + 4.0,
                tpot_ms=tpot_ms,
                itl_ms=tpot_ms,
                e2e_ms=round(dur_s * 1000.0, 2),
                http_status=200,
            )

        # 1. Stream 1,200 traces (4 slots × 300 waves + 1 slow tail drain) to .jsonl.gz with max_in_memory=60.
        gz_traces: list[RequestTraceRecord] = []
        for wave in range(300):
            for slot in range(4):
                s_t = wave * 0.20 + slot * 0.01
                is_tail_straggler = wave == 299 and slot == 3
                dur_t = 8.0 if is_tail_straggler else 0.20
                tok_n = 80 if is_tail_straggler else 21
                gz_traces.append(_synth_trace(len(gz_traces), s_t, dur_t, tok_n))

        exact_ss = compute_steady_state_summary(
            gz_traces, target_concurrency=4, mode="full_concurrency", trim_pct=0.1
        )
        assert exact_ss is not None

        ss_spec = StageSpec(
            seq_no=1,
            stage_name="soak_gz",
            node_id="n1",
            profile="soak_endurance",
            model="m",
            concurrency=4,
            num_requests=len(gz_traces),
            extra_params={"steady_state_window_mode": "full_concurrency", "steady_state_trim_pct": 0.1},
        )
        with tempfile.TemporaryDirectory() as td:
            gz_file = Path(td) / "soak_traces.jsonl.gz"
            acc_gz = LiveAccumulator(
                total_est=len(gz_traces),
                duration_sec=68.0,
                window_sec=60.0,
                progress_cb=None,
                enable_soak=True,
                enable_steady_state=True,
            )
            with StreamingTraceWriter(gz_file, flush_every=100, max_in_memory=60) as writer:
                for tr in gz_traces:
                    acc_gz.record(tr)
                    writer.append(tr)
                retained, dropped = writer.close()
            self.assertEqual(len(retained), 60)
            self.assertEqual(dropped, len(gz_traces) - 60)
            norm_gz = aggregate_bench_result(
                spec=ss_spec,
                traces=retained,
                wall_sec=68.0,
                meta={"streamed_traces_file": str(gz_file), "traces_dropped_from_ram": dropped},
                stream_stats=acc_gz,
            )

        gz_ss = norm_gz.extra["steady_state_summary"]
        self.assertEqual(gz_ss["aggregation_source"], "jsonl_gz_two_pass")
        self.assertEqual(gz_ss["effective_mode"], "full_concurrency")
        self.assertEqual(gz_ss["total_ok_count"], len(gz_traces))
        self.assertAlmostEqual(gz_ss["agg_output_tps"], exact_ss["agg_output_tps"], delta=1.0)
        self.assertAlmostEqual(gz_ss["ttft_p95_ms"], exact_ss["ttft_p95_ms"], delta=1.0)

        # 2. > 50,000 requests without .jsonl.gz disk streaming uses 1s TimeBucketSteadyStateAggregator.
        acc_52k = LiveAccumulator(
            total_est=52_000,
            duration_sec=0.0,
            window_sec=60.0,
            progress_cb=None,
            enable_soak=False,
            enable_steady_state=True,
        )
        # 52 seconds at 1,000 RPS (each request takes 0.05s, produces 10 tokens -> steady TPS = 10,000 tok/s).
        for idx in range(52_000):
            s_t = idx * 0.001
            acc_52k.record(_synth_trace(idx, s_t, 0.050, 10, ttft_ms=25.0))
        norm_52k = aggregate_bench_result(
            spec=StageSpec(
                seq_no=1,
                stage_name="high_rps_52k",
                node_id="n1",
                profile="ab",
                model="m",
                concurrency=50,
                num_requests=52_000,
                extra_params={
                    "request_rate": 1000.0,
                    "steady_state_window_mode": "trim_pct",
                    "steady_state_trim_pct": 0.1,
                },
            ),
            traces=[],
            wall_sec=52.05,
            meta={"traces_truncated_from_ram": 2_000},
            stream_stats=acc_52k,
        )
        ss_52k = norm_52k.extra["steady_state_summary"]
        self.assertEqual(ss_52k["aggregation_source"], "time_bucket_1s")
        self.assertEqual(ss_52k["effective_mode"], "trim_pct")
        self.assertEqual(ss_52k["total_ok_count"], 52_000)
        self.assertAlmostEqual(ss_52k["agg_output_tps"], 10_000.0, delta=250.0)
        self.assertAlmostEqual(ss_52k["ttft_p95_ms"], 25.0, delta=1.0)

        # 3. EventLoopLagMonitor stays O(1) bounded over 120,000 samples.
        lag_mon = EventLoopLagMonitor(reservoir_capacity=2_048)
        for i in range(120_000):
            lag_mon.record_sample(1.5 if i != 77_777 else 88.4)
        lag_sum = lag_mon.summary()
        self.assertEqual(lag_sum["samples"], 120_000)
        self.assertEqual(lag_sum["retained_samples"], 2_048)
        self.assertEqual(lag_sum["lag_max_ms"], 88.4)
        self.assertLessEqual(len(lag_mon._lags_ms.values), 2_048)

    # ------------------------------------------------------------------
    # Pillar 3: Sequential Wilson CI SLO Knee Search, Shedding & Backoff
    # ------------------------------------------------------------------
    def test_slo_knee_wilson_sequential_doubling_cooldown_confirmation_and_ui_text(self) -> None:
        cooldowns: list[float] = []
        calls: list[tuple[float, int, str]] = []

        class _StatisticalKneeEngine:
            """True knee around 8.0 RPS:
            - <= 7.5 RPS: 100% compliant (20/20 -> CI low ~0.839; at 60/60 -> CI low 0.940; at 80/80 -> CI low 0.954 >= 0.95!)
            - 7.5..8.3 RPS: 96% compliant (needs sequential batches, passes at max_budget & n=100 confirmation!)
            - > 8.3 RPS: 50% compliant (10/20 -> CI high ~0.70 < 0.95 -> fast Wilson CI fail after 1 batch of 20!)
            """

            def run(self, step_spec: StageSpec, *, job_id: str = "", **_kw: Any) -> LoadGenExecutionResult:
                rps = float(step_spec.extra_params["request_rate"])
                n = int(step_spec.num_requests)
                calls.append((rps, n, job_id))
                if rps <= 7.5:
                    ok_n = n
                elif rps <= 8.3:
                    ok_n = n - max(1, n // 25)  # 19/20 (95%), 96/100 (96% >= 95%)
                else:
                    ok_n = n // 2  # 10/20 (50%), Wilson CI95 high = 0.699 < 0.95 -> 1-batch fast fail!
                wall = max(0.1, n / rps)
                trs = tuple(
                    RequestTraceRecord(
                        req_id=f"{job_id}_{i}",
                        ts_start_ns=1_000_000 * i,
                        ts_end_ns=1_000_000 * (i + 1),
                        template_id="knee",
                        prompt_sha256="sha",
                        prompt_tokens=64,
                        completion_tokens=16,
                        ttft_ms=120.0 if i < ok_n else 2500.0,
                        server_ttft_ms=120.0 if i < ok_n else 2500.0,
                        scheduled_ttft_ms=125.0 if i < ok_n else 2600.0,
                        tpot_ms=12.0,
                        http_status=200,
                    )
                    for i in range(n)
                )
                norm = aggregate_bench_result(spec=step_spec, traces=list(trs), wall_sec=wall, meta={})
                return LoadGenExecutionResult(normalized=norm, traces=trs, extra_metadata=dict(norm.extra))

        knee_spec = StageSpec(
            seq_no=1,
            stage_name="stat_knee",
            node_id="n1",
            profile="slo_knee_point_finder",
            model="m",
            concurrency=16,
            num_requests=20,
            extra_params={
                "slo_ttft_ms": 500.0,
                "slo_tpot_ms": 50.0,
                "slo_attainment_min": 0.95,
                "rate_bounds": [2.0, 32.0],
                "max_iterations": 10,
                "probe_requests_per_step": 20,
                "step_cooldown_sec": 2.5,
                "_cooldown_sleep_fn": cooldowns.append,
            },
        )
        with tempfile.TemporaryDirectory() as td:
            res = run_slo_knee_search(_StatisticalKneeEngine(), knee_spec, work_dir=Path(td), job_id="sk")

        ks = res.normalized.extra["slo_knee_search"]
        self.assertEqual(ks["search_strategy"], "doubling_binary")
        self.assertTrue(ks["sequential_wilson_ci"])
        self.assertEqual(ks["status"], "bracketed")
        self.assertTrue(ks["converged"])
        # Iteration 1 doubled to 4.0 instead of slamming 32.0!
        self.assertEqual(ks["scan_trajectory"][0]["request_rate_rps"], 2.0)
        self.assertEqual(ks["scan_trajectory"][1]["request_rate_rps"], 4.0)
        self.assertEqual(ks["scan_trajectory"][2]["request_rate_rps"], 8.0)
        self.assertEqual(ks["scan_trajectory"][3]["request_rate_rps"], 16.0)
        # Failing step at 16.0 fast-stopped after 1 batch of 20 via Wilson CI fail!
        step_16 = ks["scan_trajectory"][3]
        self.assertEqual(step_16["batches"], 1)
        self.assertEqual(step_16["decision_basis"], "wilson_ci_fail")
        # Step at 8.0 straddled 0.95 at n=20 (19/20) and added sequential batches up to 80!
        step_8 = ks["scan_trajectory"][2]
        self.assertEqual(step_8["batches"], 4)
        self.assertEqual(step_8["evaluated_trace_count"], 80)
        # Cooldown ran between probe steps + before confirmation step.
        self.assertTrue(all(c == 2.5 for c in cooldowns))
        self.assertEqual(len(cooldowns), ks["iterations"])
        # Independent n=100 confirmation step ran at knee_rps and became top-level truth (`stable`).
        conf = ks["confirmation_step"]
        self.assertEqual(conf["evaluated_trace_count"], 100)
        self.assertTrue(conf["passed_slo"])
        self.assertEqual(conf["sample_confidence"], "stable")
        self.assertEqual(res.normalized.total_requests, 100)
        self.assertEqual(len(res.traces), 100)
        self.assertEqual(res.normalized.extra["sample_confidence"], "stable")
        self.assertEqual(res.normalized.extra["goodput"]["source"], "confirmation_step")
        # Top-level P95 TTFT is pure confirmation-step latency (~120ms), unpolluted by 16 RPS overload probes!
        self.assertLess(res.normalized.ttft_p95_ms or 9999.0, 500.0)

        # Verify Web UI blueprintParamText via Node.
        node_bin = shutil.which("node")
        if node_bin:
            repo_root = Path(__file__).resolve().parents[2]
            bp_js = repo_root / "inferbench" / "interfaces" / "web_ui" / "app-blueprint.js"
            script = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ formatDuration: (d) => d + "s", pad2: (n) => String(n), esc: (s) => String(s), iconSvg: () => "" }};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(bp_js))}, "utf8"), ctx);
const tStat = ctx.blueprintParamText({{
  profile: "slo_knee_point_finder",
  concurrency: 16,
  numRequests: 20,
  extra: {{ max_iterations: 5, probe_requests_per_step: 20, step_cooldown_sec: 3 }}
}});
if (tStat !== "c=16 · ≤5×(20~80) req + 确认100 · 冷却3s") throw new Error("unexpected: " + tStat);
const tLow = ctx.blueprintParamText({{
  profile: "slo_knee_point_finder",
  concurrency: 16,
  numRequests: 6,
  extra: {{ max_iterations: 5, probe_requests_per_step: 6 }}
}});
if (tLow !== "c=16 · ≤5×6 req") throw new Error("unexpected lowRes: " + tLow);
"""
            proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_open_loop_overload_shed_counted_and_retry_backoff_releases_semaphore(self) -> None:
        # Policy validation & compose forwarding
        pol = ExecutionPolicy.from_mapping({"open_loop_overload_policy": "shed_counted"}, strict=True)
        self.assertEqual(pol.open_loop_overload_policy, "shed_counted")
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"open_loop_overload_policy": "drop_silent"}, strict=True)
        composed = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["poisson_burst_arrival"],
            execution_policy={"open_loop_overload_policy": "shed_counted"},
            strict_policy=True,
        )
        self.assertEqual(
            composed["stages"][0]["extra_params"]["open_loop_overload_policy"],
            "shed_counted",
        )

        # 1. httpx shed_counted sheds immediately when max_in_flight=1 is busy, without tripping CircuitBreaker.
        clock_shed = _VirtualClock()
        mod_shed = _build_fake_httpx(clock_shed, ttft_sec=0.50, decode_sec=0.05, tokens=2)
        shed_spec = StageSpec(
            seq_no=1,
            stage_name="ol_shed",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="m",
            concurrency=1,
            num_requests=8,
            extra_params={
                "request_rate": 20.0,
                "open_loop_max_in_flight": 1,
                "open_loop_overload_policy": "shed_counted",
                "circuit_breaker_threshold": 3,
                "seed": 7,
                "measure_event_loop_lag": False,
            },
        )
        traces_s, meta_s = asyncio.run(
            execute_httpx(
                [_make_req(i) for i in range(8)],
                httpx2_mod=mod_shed,
                spec=shed_spec,
                stop_ev=threading.Event(),
                mono_clock=clock_shed.now_mono,
                wall_ns_clock=clock_shed.now_ns,
                async_sleep=clock_shed.sleep,
            )
        )
        self.assertEqual(len(traces_s), 8)
        self.assertFalse(meta_s["circuit_breaker_tripped"])
        pacing_s = meta_s["open_loop_pacing"]
        self.assertEqual(pacing_s["overload_policy"], "shed_counted")
        self.assertTrue(pacing_s["rate_throttled"])
        shed_records = [t for t in traces_s if t.error_code == "CLIENT_OVERLOAD_SHED"]
        ok_records = [t for t in traces_s if t.http_status == 200]
        self.assertGreater(len(shed_records), 0)
        self.assertEqual(pacing_s["omitted_arrival_count"], len(shed_records))
        self.assertEqual(pacing_s["dispatched_requests"], len(ok_records))
        self.assertEqual(pacing_s["total_scheduled_arrivals"], 8)

        # Also verify urllib shed_counted path.
        class _SlowUrllibResp:
            status = 200

            def __enter__(self) -> _SlowUrllibResp:
                return self

            def __exit__(self, *_e: object) -> None:
                return None

            def __iter__(self):  # type: ignore[no-untyped-def]
                import time as _t

                _t.sleep(0.06)
                yield b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
                yield b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":1}}\n'
                yield b"data: [DONE]\n"

            def read(self) -> bytes:
                return io.BytesIO(b"{}").read()

        with patch(
            "inferbench.adapters.loadgen.urllib_transport.urllib.request.urlopen",
            side_effect=lambda *_a, **_k: _SlowUrllibResp(),
        ):
            u_traces, u_meta = execute_urllib(
                [_make_req(i) for i in range(6)],
                spec=StageSpec(
                    seq_no=1,
                    stage_name="u_shed",
                    node_id="n1",
                    profile="poisson_burst_arrival",
                    model="m",
                    concurrency=1,
                    num_requests=6,
                    extra_params={
                        "request_rate": 200.0,
                        "open_loop_max_in_flight": 1,
                        "open_loop_overload_policy": "shed_counted",
                        "seed": 3,
                    },
                ),
                stop_ev=threading.Event(),
            )
        self.assertEqual(len(u_traces), 6)
        self.assertGreater(u_meta["open_loop_pacing"]["omitted_arrival_count"], 0)

        # 2. Retry backoff releases in_flight_sem so sibling arrival is not blocked during sleep!
        clock_rb = _VirtualClock()
        mod_rb = _build_fake_httpx(clock_rb, ttft_sec=0.02, decode_sec=0.01, tokens=2, fail_first_n=1)
        rb_spec = StageSpec(
            seq_no=1,
            stage_name="ol_retry_release",
            node_id="n1",
            profile="poisson_burst_arrival",
            model="m",
            concurrency=1,
            num_requests=2,
            extra_params={
                "request_rate": 10.0,
                "_mp_precomputed_offsets": [0.0, 0.08],
                "open_loop_max_in_flight": 1,
                "transient_retry_max": 1,
                "measure_event_loop_lag": False,
            },
        )
        traces_rb, _meta_rb = asyncio.run(
            execute_httpx(
                [_make_req(0), _make_req(1)],
                httpx2_mod=mod_rb,
                spec=rb_spec,
                stop_ev=threading.Event(),
                retry_backoff_fn=lambda _a: 0.60,
                mono_clock=clock_rb.now_mono,
                wall_ns_clock=clock_rb.now_ns,
                async_sleep=clock_rb.sleep,
            )
        )
        by_id = {t.req_id: t for t in traces_rb}
        # Req 0 failed at t=0.02s and entered 0.60s backoff sleep, releasing the semaphore;
        # Req 1 arrived at t=0.08s and dispatched immediately without waiting 0.60s!
        self.assertEqual(by_id["req_0001"].http_status, 200)
        self.assertIsNotNone(by_id["req_0001"].client_queue_delay_ms)
        self.assertLess(float(by_id["req_0001"].client_queue_delay_ms or 0.0), 20.0)
        self.assertEqual(by_id["req_0000"].http_status, 200)

    # ------------------------------------------------------------------
    # Pillar 4: Study Steady-State Basis & Smoke / Client-Throttled Guard
    # ------------------------------------------------------------------
    def test_study_steady_state_scoring_basis_and_smoke_throttled_guards(self) -> None:
        base_suite = StudySuiteSpec(atoms=["goodput_concurrency_sweep"], replicates=3)
        ss_suite = StudySuiteSpec(
            atoms=["goodput_concurrency_sweep"],
            replicates=3,
            scoring_metric_basis="steady_state",
        )
        self.assertNotIn("scoring_metric_basis", base_suite.checksum_payload())
        self.assertNotEqual(base_suite.suite_checksum, ss_suite.suite_checksum)
        self.assertEqual(StudySuiteSpec.from_dict(ss_suite.to_dict()), ss_suite)
        with self.assertRaises(ValueError):
            StudySuiteSpec(atoms=["baseline_smoke"], scoring_metric_basis="invalid_basis")

        # ExperimentStudyRunner auto-enables steady-state windowing when scoring_metric_basis == 'steady_state'.
        runner = ExperimentStudyRunner(
            repo=None,
            plan=lambda *_a, **_k: {},
            confirm=lambda *_a, **_k: {},
            get_job=lambda _j: {},
        )
        st_auto = Study(study_id="STU-SS", name="ss", suite_spec=ss_suite)
        arm0 = StudyArm(arm_id="A0", study_id="STU-SS", wave_id="W1", label="Base", role=ArmRole.CONTROL, service_id="s1")
        arm1 = StudyArm(arm_id="A1", study_id="STU-SS", wave_id="W1", label="FastSS", role=ArmRole.CHALLENGER, service_id="s1")
        ep_auto = runner._build_compose_kwargs(st_auto, arm0)["execution_policy"]
        self.assertEqual(ep_auto["steady_state_window_mode"], "full_concurrency")
        self.assertEqual(ep_auto["steady_state_trim_pct"], 0.1)

        def _make_rep(
            chk: str,
            *,
            full_tps: float,
            ss_tps: float,
            full_tpot: float,
            ss_tpot: float,
            confidence: str = "stable",
            throttled: bool = False,
        ) -> dict[str, Any]:
            return {
                "suite_checksum": chk,
                "hardware_class_fingerprint": "hw-same",
                "node_identity": "node-same",
                "semantic_scope": "full",
                "total_allocated_gpus": 8,
                "error_count": 0,
                "retracted_delta": 0,
                "ttft_gt_120s_count": 0,
                "hbm_peak_pct": 70.0,
                "ram_peak_pct": 40.0,
                "ttft_p95_ms": 200.0,
                "tpot_p95_ms": full_tpot,
                "s2b_tpot_p95_ms": full_tpot,
                "agg_output_tps": full_tps,
                "wall_sec": 10.0,
                "total_requests": 120,
                "ok_count": 120 if confidence == "stable" else 10,
                "stages": [
                    {
                        "stage_name": "01_goodput_c16",
                        "profile": "ab",
                        "metrics": {
                            "agg_output_tps": full_tps,
                            "wall_sec": 10.0,
                            "ttft_p95_ms": 200.0,
                            "tpot_p95_ms": full_tpot,
                            "error_count": 0,
                            "total_requests": 120,
                            "ok_count": 120 if confidence == "stable" else 10,
                            "extra": {
                                "sample_confidence": confidence,
                                "open_loop_pacing": {"rate_throttled": throttled},
                                "steady_state_summary": {
                                    "requested_mode": "full_concurrency",
                                    "effective_mode": "full_concurrency",
                                    "window_sec": 8.0,
                                    "window_output_tokens": ss_tps * 8.0,
                                    "agg_output_tps": ss_tps,
                                    "ttft_p50_ms": 90.0,
                                    "ttft_p95_ms": 160.0,
                                    "tpot_p95_ms": ss_tpot,
                                },
                            },
                        },
                    }
                ],
            }

        comp = MultiArmComparator()

        # 1. Under full_span, A1 looks worse due to tail drain (full_tps=600 vs 800); under steady_state, A1 dominates (ss_tps=1200 vs 820)!
        bundle_full = StudyBundle(
            study=Study(study_id="STU-F", name="full", suite_spec=base_suite),
            arms=[arm0, arm1],
        )
        runs_full = {
            "A0": [_make_rep(base_suite.suite_checksum, full_tps=800.0 + i, ss_tps=820.0 + i, full_tpot=28.0, ss_tpot=27.0) for i in range(3)],
            "A1": [_make_rep(base_suite.suite_checksum, full_tps=600.0 + i, ss_tps=1200.0 + i, full_tpot=32.0, ss_tpot=21.0) for i in range(3)],
        }
        sc_full = comp.evaluate_study(bundle_full, run_summaries=runs_full)
        self.assertEqual(sc_full.final_verdict, "SINGLE_WINNER")
        self.assertIn("dominant arm Base", sc_full.verdict_detail["rationale"])

        bundle_ss = StudyBundle(study=st_auto, arms=[arm0, arm1])
        runs_ss = {
            "A0": [_make_rep(ss_suite.suite_checksum, full_tps=800.0 + i, ss_tps=820.0 + i, full_tpot=28.0, ss_tpot=27.0) for i in range(3)],
            "A1": [_make_rep(ss_suite.suite_checksum, full_tps=600.0 + i, ss_tps=1200.0 + i, full_tpot=32.0, ss_tpot=21.0) for i in range(3)],
        }
        sc_ss = comp.evaluate_study(bundle_ss, run_summaries=runs_ss)
        self.assertEqual(sc_ss.final_verdict, "SINGLE_WINNER")
        self.assertEqual(sc_ss.verdict_detail["scoring_metric_basis"], "steady_state")
        self.assertIn("dominant arm FastSS", sc_ss.verdict_detail["rationale"])
        a1_bd = next(r for r in sc_ss.per_atom_breakdown if r["arm_id"] == "A1")
        self.assertAlmostEqual(a1_bd["goodput_tok_s_per_gpu"], 1201.0 / 8.0, delta=0.5)
        self.assertEqual(a1_bd["tpot_p95_ms"], 21.0)

        # 2. Challenger with sample_confidence == 'smoke' is intercepted from winning & Pareto frontier -> INCONCLUSIVE!
        runs_smoke = {
            "A0": runs_ss["A0"],
            "A1": [_make_rep(ss_suite.suite_checksum, full_tps=1400.0, ss_tps=1400.0 + i, full_tpot=19.0, ss_tpot=19.0, confidence="smoke") for i in range(3)],
        }
        sc_smoke = comp.evaluate_study(bundle_ss, run_summaries=runs_smoke)
        self.assertEqual(sc_smoke.final_verdict, "INCONCLUSIVE")
        a1_row_smoke = next(r for r in sc_smoke.rows if r["arm_id"] == "A1")
        self.assertFalse(a1_row_smoke["winner_eligible"])
        self.assertFalse(a1_row_smoke["auto_promotable"])
        self.assertTrue(any(w["code"] == STUDY_ARM_SMOKE_CONFIDENCE for w in sc_smoke.comparability))
        self.assertNotIn("A1", sc_smoke.pareto_views[0]["frontier_arm_ids"])

        # 3. Challenger with open_loop_pacing.rate_throttled == True is intercepted -> INCONCLUSIVE (and ComparabilityGuard flags it).
        runs_thr = {
            "A0": runs_ss["A0"],
            "A1": [_make_rep(ss_suite.suite_checksum, full_tps=1400.0, ss_tps=1400.0 + i, full_tpot=19.0, ss_tpot=19.0, throttled=True) for i in range(3)],
        }
        guard_res = ComparabilityGuard().compare(runs_thr["A0"][0], runs_thr["A1"][0], arm_id="A1")
        self.assertTrue(any(w.code == STUDY_ARM_CLIENT_THROTTLED for w in guard_res.warnings))
        sc_thr = comp.evaluate_study(bundle_ss, run_summaries=runs_thr)
        self.assertEqual(sc_thr.final_verdict, "INCONCLUSIVE")
        self.assertIn("A1", sc_thr.verdict_detail["ineligible_winner_arm_ids"])
        self.assertNotIn("A1", sc_thr.pareto_views[0]["frontier_arm_ids"])

        # Explicit GENERIC_SCOPE_OVERRIDE waiver restores eligibility when human operator explicitly waives.
        waived_bundle = StudyBundle(
            study=st_auto,
            arms=[arm0, arm1],
            waivers=[
                StudyWaiver(
                    waiver_id="W-1",
                    study_id="STU-SS",
                    arm_id="A1",
                    waiver_code=WaiverCode.GENERIC_SCOPE_OVERRIDE,
                    reason="accepted exploratory run",
                    actor_name="admin",
                )
            ],
        )
        _ = (ArmStatus, ArmVerdict)
        sc_waived = comp.evaluate_study(waived_bundle, run_summaries=runs_smoke)
        self.assertEqual(sc_waived.final_verdict, "SINGLE_WINNER")

    def test_refactored_core_modules_retain_at_least_150_loc_margin_below_800(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        core_modules = [
            repo_root / "inferbench" / "adapters" / "loadgen" / "httpx_engine.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "httpx_transport.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "transport_common.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "mp_coordinator.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "steady_state_stream.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "open_loop_scheduler.py",
            repo_root / "inferbench" / "adapters" / "loadgen" / "slo_knee_controller.py",
            repo_root / "inferbench" / "adapters" / "analysis" / "multi_arm_comparator.py",
            repo_root / "inferbench" / "adapters" / "analysis" / "scorecard_basis.py",
        ]
        for mod_path in core_modules:
            loc = len(mod_path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(
                loc,
                650,
                f"{mod_path.name} has {loc} LOC; expected <= 650 (>= 150 LOC margin under 800)",
            )


if __name__ == "__main__":
    unittest.main()
