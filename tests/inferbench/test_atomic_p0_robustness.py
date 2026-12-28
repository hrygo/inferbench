"""Offline unit tests for Issue #1 (P0 Runtime Robustness & Measurement Fidelity)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from typing import Any

from inferbench.adapters.loadgen import httpx_engine
from inferbench.adapters.loadgen.httpx_engine import (
    HttpxAsyncLoadGen,
    PlannedRequest,
    _build_warmup_requests,
    _has_causal_groups,
)
from inferbench.adapters.loadgen.profiles._common import build_deterministic_corpus
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    _build_repo_context,
    build_coding_branching_tree_requests,
)
from inferbench.adapters.loadgen.profiles.coding_long_horizon import build_coding_long_horizon_requests
from inferbench.adapters.loadgen.profiles.conversation_replay import build_conversation_replay_requests
from inferbench.adapters.loadgen.profiles.zipf_multiturn import build_zipf_multiturn_requests
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.domain.models import (
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)

_LOOPBACK_HOST = "127.0.0.1"
_MOCK_URL = f"http://{_LOOPBACK_HOST}:8000"


class _StubTransport:
    def __init__(self, status_payload: dict[str, Any]) -> None:
        self._payload = status_payload

    def get_local_bench_status(self, _node: Any, *, job_id: str) -> dict[str, Any]:
        return dict(self._payload)

    def stop_local_bench(self, _node: Any, *, job_id: str) -> dict[str, Any]:
        return {"ok": True}


class TestP0LocalBenchFidelity(unittest.TestCase):
    def test_models_from_dict_round_trip_and_unknown_keys(self) -> None:
        trace = RequestTraceRecord(
            req_id="req_001",
            ts_start_ns=1000,
            ts_end_ns=2000,
            template_id="bg_decode",
            prompt_sha256="abc123",
            prompt_tokens=1024,
            completion_tokens=64,
            ttft_ms=42.5,
            tpot_ms=11.2,
            itl_ms=13.4,
            e2e_ms=750.0,
            finish_reason="stop",
            http_status=200,
            worker_url=_MOCK_URL,
            user_id="u1",
            turn_idx=2,
            content_empty=False,
            tag_leak_flag=True,
            token_count_source="usage",
            tpot_basis="exact_per_token",
            itl_basis="exact_per_token",
            reasoning_tokens=12,
        )
        raw_trace = trace.to_dict()
        raw_trace["future_unknown_field"] = "ignored"
        self.assertEqual(RequestTraceRecord.from_dict(raw_trace), trace)

        result = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="prefill_decode_interference",
            load_mode=LoadMode.LOCAL_AGENT,
            model="test-model",
            concurrency=8,
            total_requests=20,
            ok_count=19,
            error_count=1,
            wall_sec=12.345,
            ttft_p50_ms=30.0,
            ttft_p95_ms=55.0,
            ttft_p99_ms=80.0,
            ttft_max_ms=99.0,
            ttft_cold_p95_ms=70.0,
            ttft_warm_p95_ms=25.0,
            tpot_p50_ms=10.0,
            tpot_p95_ms=14.0,
            tpot_p99_ms=18.0,
            itl_p95_ms=16.5,
            e2e_p95_ms=900.0,
            agg_output_tps=512.0,
            single_stream_tps=85.5,
            cache_hit_rate=0.72,
            hbm_peak_pct=68.4,
            ram_peak_pct=41.2,
            retracted_delta=0,
            ttft_gt_120s_count=0,
            finish_length_count=2,
            empty_content_count=1,
            tag_leak_count=1,
            extra={
                "goodput": {"goodput_rps": 1.5, "slo_attainment_rate": 0.95},
                "template_breakdown": {"bg_decode": {"itl_p95_ms": 14.2}},
                "tool_call_validation": {"tool_call_valid_rate": 1.0},
                "reasoning_tokens_ratio": 0.25,
                "soak_drift": {"ttft_drift_pct": 3.1},
                "cold_vs_warm_speedup": 2.8,
            },
        )
        raw_res = result.to_dict()
        raw_res["unknown_extra_root_key"] = 123
        hydrated = NormalizedBenchResult.from_dict(raw_res)
        self.assertEqual(hydrated, result)
        raw_res["extra"]["goodput"]["goodput_rps"] = 999.0
        self.assertEqual(hydrated.extra["goodput"]["goodput_rps"], 1.5)

    def test_poll_local_bench_preserves_all_fields_and_extra(self) -> None:
        expected = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="goodput_sweep",
            load_mode=LoadMode.LOCAL_AGENT,
            model="test-model",
            concurrency=4,
            total_requests=10,
            ok_count=10,
            error_count=0,
            wall_sec=5.0,
            ttft_p50_ms=20.0,
            ttft_p95_ms=40.0,
            ttft_p99_ms=50.0,
            ttft_max_ms=55.0,
            ttft_cold_p95_ms=48.0,
            ttft_warm_p95_ms=15.0,
            tpot_p50_ms=9.0,
            tpot_p95_ms=12.0,
            tpot_p99_ms=15.0,
            itl_p95_ms=13.0,
            e2e_p95_ms=400.0,
            agg_output_tps=200.0,
            single_stream_tps=90.0,
            finish_length_count=1,
            empty_content_count=0,
            tag_leak_count=0,
            extra={
                "goodput": {"goodput_rps": 2.0, "slo_attainment_rate": 1.0},
                "timing_basis": {"tpot": "exact_per_token", "itl": "exact_per_token"},
            },
        )
        expected_trace = RequestTraceRecord(
            req_id="r1",
            ts_start_ns=10,
            ts_end_ns=20,
            template_id="t1",
            prompt_sha256="sha",
            prompt_tokens=100,
            completion_tokens=20,
            ttft_ms=12.0,
            tpot_ms=8.0,
            token_count_source="usage",
            tpot_basis="exact_per_token",
            itl_basis="exact_per_token",
            reasoning_tokens=4,
        )
        uc = AutonomousRunUseCase(
            repo=None,  # type: ignore[arg-type]
            artifacts=None,  # type: ignore[arg-type]
            transport=_StubTransport(
                {
                    "status": "completed",
                    "result": expected.to_dict(),
                    "traces": [expected_trace.to_dict()],
                }
            ),  # type: ignore[arg-type]
            loadgen_router=None,  # type: ignore[arg-type]
        )
        spec = StageSpec(
            seq_no=1,
            stage_name="01_goodput",
            node_id="N-1",
            profile="goodput_sweep",
            load_mode=LoadMode.LOCAL_AGENT,
            engine=LoadGenEngine.HTTPX,
            model="test-model",
            concurrency=4,
            num_requests=10,
        )
        norm, traces = uc._poll_local_bench(object(), job_id="job_1", spec=spec)
        self.assertEqual(norm.ttft_p99_ms, 50.0)
        self.assertEqual(norm.tpot_p99_ms, 15.0)
        self.assertEqual(norm.itl_p95_ms, 13.0)
        self.assertEqual(norm.single_stream_tps, 90.0)
        self.assertEqual(norm.finish_length_count, 1)
        self.assertEqual(norm.extra["goodput"]["goodput_rps"], 2.0)
        self.assertEqual(norm.extra["timing_basis"]["tpot"], "exact_per_token")
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0].token_count_source, "usage")
        self.assertEqual(traces[0].reasoning_tokens, 4)

    def test_request_trace_from_dict_coerces_explicit_null_ints(self) -> None:
        trace = RequestTraceRecord.from_dict({"req_id": "r1", "http_status": None, "turn_idx": None})
        self.assertEqual(trace.http_status, 200)
        self.assertEqual(trace.turn_idx, 0)

    def test_poll_local_bench_falls_back_on_explicit_null_required_fields(self) -> None:
        uc = AutonomousRunUseCase(
            repo=None,  # type: ignore[arg-type]
            artifacts=None,  # type: ignore[arg-type]
            transport=_StubTransport(
                {
                    "status": "completed",
                    "result": {
                        "model": "",
                        "concurrency": None,
                        "total_requests": None,
                        "ok_count": None,
                        "error_count": None,
                        "wall_sec": None,
                    },
                    "traces": [],
                }
            ),  # type: ignore[arg-type]
            loadgen_router=None,  # type: ignore[arg-type]
        )
        spec = StageSpec(
            seq_no=1,
            stage_name="01_null_fallback",
            node_id="N-1",
            profile="smoke",
            load_mode=LoadMode.LOCAL_AGENT,
            engine=LoadGenEngine.HTTPX,
            model="fallback-model",
            concurrency=6,
            num_requests=12,
        )
        norm, traces = uc._poll_local_bench(object(), job_id="job_null", spec=spec)
        self.assertEqual(norm.model, "fallback-model")
        self.assertEqual(norm.concurrency, 6)
        self.assertEqual(norm.total_requests, 12)
        self.assertEqual(norm.ok_count, 0)
        self.assertEqual(norm.error_count, 0)
        self.assertEqual(norm.wall_sec, 0.0)
        self.assertEqual(traces, ())


class TestP0WarmupPrefixIsolation(unittest.TestCase):
    def test_warmup_prepends_unique_prefix_salt(self) -> None:
        shared_prefix = "SYSTEM_SHARED_PREFIX_" + ("X" * 200)
        planned = [
            PlannedRequest(
                req_id=f"req_{i}",
                template_id="prefix_cold",
                worker_url=_MOCK_URL,
                payload={
                    "model": "test",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": shared_prefix},
                        {"role": "user", "content": "Review code"},
                    ],
                },
                prompt_tokens_est=256,
            )
            for i in range(3)
        ]
        warmups = _build_warmup_requests(planned, 2, use_cache_salt=True)
        self.assertEqual(len(warmups), 2)
        c0 = warmups[0].payload["messages"][0]["content"]
        c1 = warmups[1].payload["messages"][0]["content"]
        self.assertTrue(c0.startswith("[inferbench warmup probe 0 salt="))
        self.assertTrue(c1.startswith("[inferbench warmup probe 1 salt="))
        self.assertNotEqual(c0[:48], shared_prefix[:48])
        self.assertNotEqual(c0[:48], c1[:48])
        self.assertIn("cache_salt", warmups[0].payload)
        self.assertEqual(planned[0].payload["messages"][0]["content"], shared_prefix)


class TestP0CausalScheduling(unittest.TestCase):
    def test_multiturn_profiles_attach_causal_group_key(self) -> None:
        base_spec = StageSpec(
            seq_no=1,
            stage_name="01_multi",
            node_id="N-1",
            profile="coding_long_horizon",
            model="test",
            concurrency=4,
            num_requests=8,
            prompt_tokens=256,
            max_tokens=32,
            target_urls=(_MOCK_URL,),
            extra_params={"sessions": 2, "turns_per_user": 4, "branch_factor": 2, "users": 2},
        )
        for builder in (
            build_coding_long_horizon_requests,
            build_coding_branching_tree_requests,
            build_conversation_replay_requests,
            build_zipf_multiturn_requests,
        ):
            reqs = builder(base_spec)
            self.assertTrue(all(bool(r.causal_group_key) for r in reqs), builder.__name__)
            self.assertTrue(_has_causal_groups(reqs), builder.__name__)

    def test_urllib_enforces_strict_per_session_causal_order(self) -> None:
        planned = [
            PlannedRequest(
                req_id=f"{sess}_t{turn}",
                template_id="coding_long_horizon",
                worker_url=_MOCK_URL,
                payload={
                    "model": "m",
                    "stream": True,
                    "messages": [{"role": "user", "content": f"{sess}:{turn}"}],
                },
                prompt_tokens_est=64,
                user_id=sess,
                turn_idx=turn,
                is_cold=(turn == 0),
                causal_group_key=sess,
            )
            for turn in range(3)
            for sess in ("sA", "sB")
        ]

        events: list[tuple[str, str, int, float]] = []
        ev_lock = threading.Lock()
        active_by_group: dict[str, int] = {}
        overlap_detected = [False]
        max_global_active = [0]
        global_active = [0]

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}\n'
                yield b"data: [DONE]\n"

        orig_urlopen = httpx_engine.urllib.request.urlopen

        def _tracking_urlopen(http_req: Any, timeout: float = 10.0) -> _FakeResp:
            body = json.loads(http_req.data.decode("utf-8"))
            tag = body["messages"][0]["content"]
            sess, turn_s = tag.split(":")
            turn = int(turn_s)
            t_start = time.monotonic()
            with ev_lock:
                active_by_group[sess] = active_by_group.get(sess, 0) + 1
                if active_by_group[sess] > 1:
                    overlap_detected[0] = True
                global_active[0] += 1
                max_global_active[0] = max(max_global_active[0], global_active[0])
                events.append(("start", sess, turn, t_start))
            time.sleep(0.02)
            t_end = time.monotonic()
            with ev_lock:
                active_by_group[sess] -= 1
                global_active[0] -= 1
                events.append(("end", sess, turn, t_end))
            return _FakeResp()

        httpx_engine.urllib.request.urlopen = _tracking_urlopen  # type: ignore[assignment]
        try:
            engine = HttpxAsyncLoadGen({"custom": lambda _s: planned})
            spec = StageSpec(
                seq_no=1,
                stage_name="01_causal",
                node_id="N-1",
                profile="custom",
                model="m",
                concurrency=4,
                num_requests=len(planned),
                target_urls=(_MOCK_URL,),
            )
            progress_snaps: list[dict[str, Any]] = []
            traces, _meta = engine._execute_urllib(
                planned,
                spec=spec,
                stop_ev=threading.Event(),
                progress_cb=progress_snaps.append,
            )
        finally:
            httpx_engine.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]

        self.assertEqual(len(traces), 6)
        self.assertFalse(overlap_detected[0], "Same session must never have >1 in-flight turn")
        self.assertGreaterEqual(max_global_active[0], 2, "Distinct sessions should execute concurrently")
        self.assertTrue(len(progress_snaps) >= 1, "Non-soak urllib must emit progress_cb snapshots")

        for sess in ("sA", "sB"):
            starts = {t: ts for kind, s, t, ts in events if kind == "start" and s == sess}
            ends = {t: ts for kind, s, t, ts in events if kind == "end" and s == sess}
            self.assertGreaterEqual(starts[1], ends[0])
            self.assertGreaterEqual(starts[2], ends[1])


class TestP0CorpusEntropyAndUrllibCB(unittest.TestCase):
    def test_deterministic_high_entropy_corpus(self) -> None:
        a1 = build_deterministic_corpus(1024, seed=42, salt="shared")
        a2 = build_deterministic_corpus(1024, seed=42, salt="shared")
        b1 = build_deterministic_corpus(1024, seed=42, salt="different")
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1.splitlines()[0], b1.splitlines()[0])
        self.assertEqual(len(a1), 1024 * 4)
        cls_lines = [line for line in a1.splitlines() if line.startswith("class ")]
        self.assertGreater(len(cls_lines), 4)
        self.assertEqual(len(set(cls_lines)), len(cls_lines))
        self.assertEqual(_build_repo_context(256, seed=7, salt="x"), build_deterministic_corpus(256, seed=7, salt="x"))

    def test_urllib_circuit_breaker_trips_early(self) -> None:
        planned = [
            PlannedRequest(
                req_id=f"fail_{i}",
                template_id="standard",
                worker_url=_MOCK_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                prompt_tokens_est=32,
            )
            for i in range(12)
        ]
        orig_urlopen = httpx_engine.urllib.request.urlopen

        def _always_fail(_req: Any, timeout: float = 10.0) -> Any:
            raise OSError("connection refused")

        httpx_engine.urllib.request.urlopen = _always_fail  # type: ignore[assignment]
        try:
            engine = HttpxAsyncLoadGen({"custom": lambda _s: planned})
            spec = StageSpec(
                seq_no=1,
                stage_name="01_cb",
                node_id="N-1",
                profile="custom",
                model="m",
                concurrency=1,
                num_requests=12,
                target_urls=(_MOCK_URL,),
                extra_params={"circuit_breaker_threshold": 3},
            )
            traces, meta = engine._execute_urllib(planned, spec=spec, stop_ev=threading.Event())
        finally:
            httpx_engine.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]

        self.assertTrue(meta.get("circuit_breaker_tripped"))
        self.assertEqual(len(traces), 3)

    def test_compose_syncs_slo_policy_to_goodput_string(self) -> None:
        composed = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("goodput_concurrency_sweep",),
            execution_policy={"slo_ttft_ms": 1500, "slo_tpot_ms": 35},
            available_engines=("httpx", "vllm_bench"),
        )
        stages = composed["stages"]
        self.assertTrue(len(stages) >= 1)
        for st in stages:
            extra = st["extra_params"]
            self.assertEqual(extra["slo_ttft_ms"], 1500.0)
            self.assertEqual(extra["slo_tpot_ms"], 35.0)
            self.assertEqual(extra["goodput"], "ttft:1500 tpot:35")


if __name__ == "__main__":
    unittest.main()
