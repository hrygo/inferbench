"""Deterministic unit & fault-injection tests for Soak Acceptance (Issue #26)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import inferbench.adapters.loadgen.httpx_engine as httpx_mod
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, _clone_for_cycle
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.resilience import (
    PoissonPacer,
    RollingSoakTracker,
    SoakCheckpointStore,
    capture_process_resource_snapshot,
    classify_soak_evidence_tier,
    diff_process_resource_snapshots,
)
from inferbench.domain.models import LoadGenEngine, LoadMode, RequestTraceRecord, StageSpec


def _make_trace(req_id: str, *, ttft_ms: float = 50.0, tpot_ms: float = 10.0, http_status: int = 200, error_code: str = "") -> RequestTraceRecord:
    return RequestTraceRecord(
        req_id=req_id,
        ts_start_ns=1_000,
        ts_end_ns=2_000,
        template_id="soak",
        prompt_sha256="abc",
        prompt_tokens=64,
        completion_tokens=16 if not error_code else 0,
        ttft_ms=ttft_ms if not error_code else None,
        tpot_ms=tpot_ms if not error_code else None,
        itl_ms=tpot_ms if not error_code else None,
        e2e_ms=200.0,
        finish_reason="stop" if not error_code else "",
        http_status=http_status,
        error_code=error_code,
        worker_url="http://127.0.0.1:8000",
    )


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class _FakeStreamResponse:
    def __init__(self, status_code: int = 200, lines: list[str] | None = None, exc: Exception | None = None) -> None:
        self.status_code = status_code
        self._lines = lines or [
            'data: {"choices":[{"delta":{"content":"hi "}}]}',
            'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}',
            "data: [DONE]",
        ]
        self._exc = exc

    async def __aenter__(self) -> _FakeStreamResponse:
        if self._exc is not None:
            raise self._exc
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b"transient error"


class _FakeHttpxModule:
    class Timeout:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class Limits:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def AsyncClient(self, **kwargs: Any) -> Any:
        handler = self._handler

        class _Client:
            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
                return False

            def stream(self, method: str, url: str, json: Any = None, headers: Any = None) -> _FakeStreamResponse:
                return handler(method, url, json, headers)

        return _Client()


class SoakAcceptanceResilienceTests(unittest.TestCase):
    def test_evidence_tier_classification(self) -> None:
        self.assertEqual(classify_soak_evidence_tier(2.0), "framework_smoke")
        self.assertEqual(classify_soak_evidence_tier(299.9), "framework_smoke")
        self.assertEqual(classify_soak_evidence_tier(300.0), "soak_short_run")
        self.assertEqual(classify_soak_evidence_tier(3600.0), "soak_precheck_1h")
        self.assertEqual(classify_soak_evidence_tier(86400.0), "soak_24h_verified")

    def test_injectable_clock_rolling_windows_gap_and_eviction_zero_wait(self) -> None:
        clock = _FakeClock(start=100.0)
        tracker = RollingSoakTracker(
            window_sec=15.0,
            max_windows=5,
            planned_duration_sec=3600.0,
            clock=clock,
        )
        # Window 0: baseline TTFT=50ms
        tracker.record(_make_trace("r0", ttft_ms=50.0, tpot_ms=10.0))
        clock.advance(16.0)  # Window 1
        flushed = tracker.record(_make_trace("r1", ttft_ms=55.0, tpot_ms=10.5))
        self.assertIsNotNone(flushed)
        self.assertEqual(flushed["window_idx"], 0)
        # Skip window 2 entirely (empty gap) and jump to window 3..7 to test eviction
        clock.advance(30.0)  # now elapsed=46 -> window 3
        tracker.record(_make_trace("r3", ttft_ms=60.0, tpot_ms=11.0))
        for step in range(4, 9):
            clock.advance(15.0)
            tracker.record(_make_trace(f"r{step}", ttft_ms=50.0 + step * 5.0, tpot_ms=10.0 + step * 0.5))

        clock.advance(3500.0)  # total elapsed > 3600s
        windows, summary = tracker.finalize()
        self.assertEqual(len(windows), 5)
        # Anchor window 0 preserved despite eviction
        self.assertEqual(windows[0]["window_idx"], 0)
        self.assertGreaterEqual(summary["actual_duration_sec"], 3600.0)
        self.assertEqual(summary["planned_duration_sec"], 3600.0)
        self.assertEqual(summary["evidence_tier"], "soak_precheck_1h")
        self.assertGreater(summary["ttft_p95_drift_pct"], 35.0)
        self.assertEqual(summary["stability_verdict"], "DEGRADED")

    def test_poisson_pacer_injectable_clock(self) -> None:
        clock = _FakeClock(start=50.0)
        pacer = PoissonPacer(rate_rps=2.0, seed=7, burst_multiplier=4.0, burst_every=3, clock=clock)
        delays = []
        for _ in range(5):
            d = pacer.reserve_delay()
            delays.append(d)
            clock.advance(0.1)
        self.assertEqual(delays[0], 0.0)
        self.assertTrue(any(d > 0.0 for d in delays[1:]))

    def test_atomic_checkpoint_resume_vs_fresh_and_stable_req_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            cp_path = work_dir / "soak_cp.json"
            store = SoakCheckpointStore(cp_path)
            store.save(
                {
                    "stage_name": "soak_test",
                    "profile": "soak_endurance",
                    "resume_mode": "resume",
                    "next_seq": 8,
                    "elapsed_sec": 0.1,
                    "completed_count": 8,
                    "ok_count": 8,
                    "error_count": 0,
                    "total_out_tokens": 128,
                    "last_req_id": "soak_0003_c1",
                }
            )
            self.assertEqual(list(work_dir.glob("*.tmp")), [])

            fake_mod = _FakeHttpxModule(lambda m, u, j, h: _FakeStreamResponse(status_code=200))
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec_resume = StageSpec(
                seq_no=1,
                stage_name="soak_test",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=2,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 0.25,
                    "window_sec": 5.0,
                    "request_rate": 40.0,
                    "warmup_requests": 0,
                    "resume_mode": "resume",
                    "checkpoint_path": str(cp_path),
                    "checkpoint_every_requests": 2,
                },
            )
            with patch.object(httpx_mod, "httpx2", fake_mod):
                res_resume = engine.run(spec_resume, work_dir=work_dir, job_id="soak_resume")

            cp_meta = res_resume.normalized.extra["soak_checkpoint"]
            self.assertTrue(cp_meta["resumed"])
            self.assertEqual(cp_meta["start_seq"], 8)
            self.assertGreater(cp_meta["next_seq"], 8)
            self.assertGreaterEqual(cp_meta["saved_count"], 1)
            # Resumed sequence numbers map to the same deterministic cyclic request IDs.
            # Whether the short deadline also reaches a later cycle is timing-dependent;
            # validate every observed trace against its expected sequence mapping instead.
            planned_resume = BUILTIN_PROFILES["soak_endurance"](spec_resume)
            expected_resume_ids = {
                _clone_for_cycle(
                    planned_resume[seq % len(planned_resume)], seq // len(planned_resume)
                ).req_id
                for seq in range(cp_meta["start_seq"], cp_meta["next_seq"])
            }
            actual_resume_ids = {tr.req_id for tr in res_resume.traces}
            self.assertTrue(actual_resume_ids)
            self.assertLessEqual(actual_resume_ids, expected_resume_ids)
            first_seq = cp_meta["start_seq"]
            first_resumed_id = _clone_for_cycle(
                planned_resume[first_seq % len(planned_resume)], first_seq // len(planned_resume)
            ).req_id
            self.assertIn(first_resumed_id, actual_resume_ids)
            self.assertEqual(res_resume.normalized.extra["soak_drift"]["evidence_tier"], "framework_smoke")
            self.assertTrue(res_resume.normalized.extra["soak_resource_audit"]["clean_exit"])

            # Fresh mode clears prior checkpoint and starts from seq 0
            spec_fresh = StageSpec(
                seq_no=2,
                stage_name="soak_test",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 0.15,
                    "window_sec": 5.0,
                    "request_rate": 40.0,
                    "warmup_requests": 0,
                    "resume_mode": "fresh",
                    "checkpoint_path": str(cp_path),
                    "checkpoint_every_requests": 2,
                },
            )
            with patch.object(httpx_mod, "httpx2", fake_mod):
                res_fresh = engine.run(spec_fresh, work_dir=work_dir, job_id="soak_fresh")
            self.assertFalse(res_fresh.normalized.extra["soak_checkpoint"]["resumed"])
            self.assertEqual(res_fresh.normalized.extra["soak_checkpoint"]["start_seq"], 0)
            self.assertTrue(res_fresh.normalized.extra["soak_resource_audit"]["clean_exit"])

    def test_fault_injection_retry_circuit_breaker_and_resource_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            calls = {"n": 0}

            def _transient_handler(m: str, u: str, j: Any, h: Any) -> _FakeStreamResponse:
                calls["n"] += 1
                if calls["n"] == 1:
                    return _FakeStreamResponse(status_code=503)
                if calls["n"] == 2:
                    return _FakeStreamResponse(exc=TimeoutError("simulated read timeout"))
                return _FakeStreamResponse(status_code=200)

            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec_retry = StageSpec(
                seq_no=1,
                stage_name="soak_retry",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 0.15,
                    "window_sec": 5.0,
                    "request_rate": 40.0,
                    "warmup_requests": 0,
                    "transient_retry_max": 2,
                    "circuit_breaker_threshold": 5,
                },
            )
            with (
                patch.object(httpx_mod, "httpx2", _FakeHttpxModule(_transient_handler)),
                patch.object(httpx_mod, "retry_backoff_sec", return_value=0.001),
            ):
                res_ok = engine.run(spec_retry, work_dir=work_dir, job_id="soak_retry")
            self.assertGreater(res_ok.normalized.ok_count, 0)
            self.assertEqual(res_ok.normalized.error_count, 0)
            self.assertFalse(res_ok.normalized.extra["circuit_breaker_tripped"])
            self.assertTrue(res_ok.normalized.extra["soak_resource_audit"]["clean_exit"])

            # Persistent 500 trips circuit breaker cleanly
            before = capture_process_resource_snapshot(work_dir)
            spec_cb = StageSpec(
                seq_no=2,
                stage_name="soak_cb",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 5.0,
                    "window_sec": 5.0,
                    "request_rate": 100.0,
                    "warmup_requests": 0,
                    "transient_retry_max": 0,
                    "circuit_breaker_threshold": 3,
                },
            )
            with patch.object(httpx_mod, "httpx2", _FakeHttpxModule(lambda m, u, j, h: _FakeStreamResponse(status_code=500))):
                res_cb = engine.run(spec_cb, work_dir=work_dir, job_id="soak_cb")
            after = capture_process_resource_snapshot(work_dir)
            audit = diff_process_resource_snapshots(before, after)
            self.assertTrue(res_cb.normalized.extra["circuit_breaker_tripped"])
            self.assertEqual(res_cb.normalized.error_count, 3)
            self.assertTrue(audit["clean_exit"])
            self.assertEqual(audit["residual_tmp_files"], [])
            self.assertEqual(audit["child_process_count"], 0)

    def test_graceful_cancel_persists_checkpoint_and_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            calls = {"n": 0}

            def _cancel_after_two(m: str, u: str, j: Any, h: Any) -> _FakeStreamResponse:
                calls["n"] += 1
                if calls["n"] >= 2:
                    engine.stop("soak_cancel")
                return _FakeStreamResponse(status_code=200)

            spec = StageSpec(
                seq_no=1,
                stage_name="soak_cancel",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 30.0,
                    "window_sec": 5.0,
                    "request_rate": 100.0,
                    "warmup_requests": 0,
                },
            )
            with patch.object(httpx_mod, "httpx2", _FakeHttpxModule(_cancel_after_two)):
                res = engine.run(spec, work_dir=work_dir, job_id="soak_cancel")
            self.assertLess(res.normalized.wall_sec, 5.0)
            cp_path = Path(res.normalized.extra["soak_checkpoint"]["path"])
            self.assertTrue(cp_path.is_file())
            self.assertTrue(res.normalized.extra["soak_resource_audit"]["clean_exit"])

    def test_checkpoint_validation_cumulative_counts_already_completed_and_extra_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cp_dir:
            work_dir = Path(td)
            ext_dir = Path(cp_dir)
            cp_path = ext_dir / "ext_soak_cp.json"

            # Stale PID tmp file cleaned by clear() and detected by capture_process_resource_snapshot(extra_dirs=...)
            stale_tmp = ext_dir / ".ext_soak_cp.json.99999.tmp"
            stale_tmp.write_text("partial", encoding="utf-8")
            snap_with_tmp = capture_process_resource_snapshot(work_dir, extra_dirs=[ext_dir])
            self.assertTrue(any(stale_tmp.name in p for p in snap_with_tmp["residual_tmp_files"]))
            store = SoakCheckpointStore(cp_path)
            store.clear()
            self.assertFalse(stale_tmp.exists())
            # Engine checkpoints must stay under work_dir; exercise resume there.
            cp_path = work_dir / "ext_soak_cp.json"
            store = SoakCheckpointStore(cp_path)

            # Corrupt NaN numeric field rejected by load()
            cp_path.write_text('{"next_seq": 4, "elapsed_sec": NaN}', encoding="utf-8")
            self.assertIsNone(store.load())

            # Cumulative counts preserved across resume + stage/profile mismatch ignored
            store.save(
                {
                    "stage_name": "soak_cum",
                    "profile": "soak_endurance",
                    "resume_mode": "resume",
                    "next_seq": 10,
                    "elapsed_sec": 0.05,
                    "completed_count": 10,
                    "ok_count": 9,
                    "error_count": 1,
                    "total_out_tokens": 100,
                    "last_req_id": "soak_0001_c2",
                }
            )
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            fake_mod = _FakeHttpxModule(lambda m, u, j, h: _FakeStreamResponse(status_code=200))

            # Mismatched stage_name does not resume foreign checkpoint
            spec_mismatch = StageSpec(
                seq_no=1,
                stage_name="other_stage",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 0.12,
                    "window_sec": 5.0,
                    "request_rate": 40.0,
                    "warmup_requests": 0,
                    "resume_mode": "resume",
                    "checkpoint_path": str(cp_path),
                },
            )
            with patch.object(httpx_mod, "httpx2", fake_mod):
                res_mm = engine.run(spec_mismatch, work_dir=work_dir, job_id="soak_mm")
            self.assertFalse(res_mm.normalized.extra["soak_checkpoint"]["resumed"])
            self.assertIn("checkpoint_mismatch", res_mm.normalized.extra["soak_checkpoint"])

            # Restore valid checkpoint for matching stage and verify cumulative persistence
            store.save(
                {
                    "stage_name": "soak_cum",
                    "profile": "soak_endurance",
                    "resume_mode": "resume",
                    "next_seq": 10,
                    "elapsed_sec": 0.05,
                    "completed_count": 10,
                    "ok_count": 9,
                    "error_count": 1,
                    "total_out_tokens": 100,
                    "last_req_id": "soak_0001_c2",
                }
            )
            spec_match = StageSpec(
                seq_no=2,
                stage_name="soak_cum",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=2,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 0.15,
                    "window_sec": 5.0,
                    "request_rate": 40.0,
                    "warmup_requests": 0,
                    "resume_mode": "resume",
                    "checkpoint_path": str(cp_path),
                    "checkpoint_every_requests": 2,
                },
            )
            with patch.object(httpx_mod, "httpx2", fake_mod):
                res_ok = engine.run(spec_match, work_dir=work_dir, job_id="soak_cum")
            saved = store.load()
            assert saved is not None
            self.assertEqual(saved["completed_count"], res_ok.normalized.total_requests)
            self.assertEqual(saved["ok_count"], res_ok.normalized.ok_count)
            self.assertEqual(saved["error_count"], res_ok.normalized.error_count)
            self.assertEqual(res_ok.normalized.extra["soak_checkpoint"]["evidence_scope"], "post_resume_segment")

            # Already-completed checkpoint short-circuits without opening AsyncClient or overwriting file
            store.save(
                {
                    "stage_name": "soak_cum",
                    "profile": "soak_endurance",
                    "resume_mode": "resume",
                    "next_seq": 99,
                    "elapsed_sec": 10.0,
                    "completed_count": 99,
                    "ok_count": 99,
                    "error_count": 0,
                    "total_out_tokens": 990,
                    "last_req_id": "soak_done",
                }
            )
            opened = {"client": False}

            class _FailIfOpenedHttpx(_FakeHttpxModule):
                def AsyncClient(self, **kwargs: Any) -> Any:
                    opened["client"] = True
                    raise AssertionError("AsyncClient should not open when already completed")

            with patch.object(httpx_mod, "httpx2", _FailIfOpenedHttpx(lambda m, u, j, h: _FakeStreamResponse())):
                res_done = engine.run(spec_match, work_dir=work_dir, job_id="soak_done")
            self.assertFalse(opened["client"])
            self.assertTrue(res_done.normalized.extra["soak_checkpoint"]["already_completed"])
            self.assertEqual(res_done.normalized.extra["soak_checkpoint"]["saved_count"], 0)
            after_done = store.load()
            assert after_done is not None
            self.assertEqual(after_done["next_seq"], 99)

    def test_checkpoint_path_outside_work_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as outside:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1,
                stage_name="escape",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                extra_params={
                    "duration_sec": 5.0,
                    "checkpoint_path": str(Path(outside) / "escaped.json"),
                },
            )
            with self.assertRaisesRegex(ValueError, "inside work_dir"):
                engine.run(spec, work_dir=Path(td), job_id="escape")
            self.assertFalse((Path(outside) / "escaped.json").exists())

    def test_urllib_fallback_supports_soak_checkpoint_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            cp_path = work_dir / "urllib_cp.json"
            store = SoakCheckpointStore(cp_path)
            store.save(
                {
                    "stage_name": "soak_urllib",
                    "profile": "soak_endurance",
                    "resume_mode": "resume",
                    "next_seq": 6,
                    "elapsed_sec": 5.0,
                    "completed_count": 6,
                    "ok_count": 6,
                    "error_count": 0,
                    "total_out_tokens": 60,
                    "last_req_id": "soak_0001_c1",
                }
            )
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1,
                stage_name="soak_urllib",
                node_id="n1",
                profile="soak_endurance",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                model="mock-model",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=1,
                num_requests=4,
                max_tokens=8,
                extra_params={
                    "duration_sec": 5.0,
                    "window_sec": 5.0,
                    "warmup_requests": 0,
                    "resume_mode": "resume",
                    "checkpoint_path": str(cp_path),
                },
            )
            with patch.object(httpx_mod, "httpx2", None):
                res = engine.run(spec, work_dir=work_dir, job_id="soak_urllib")
            self.assertEqual(res.normalized.extra["transport"], "urllib_threadpool")
            self.assertTrue(res.normalized.extra["soak_checkpoint"]["resumed"])
            self.assertTrue(res.normalized.extra["soak_checkpoint"]["already_completed"])


if __name__ == "__main__":
    unittest.main()
