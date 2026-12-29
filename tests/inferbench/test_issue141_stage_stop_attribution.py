"""Issue #141 acceptance: active stage stops keep their real reason instead of tool stderr."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Sequence

from inferbench.adapters.loadgen.external import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.toolchain import ToolAvailability
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage import LocalArtifactStore, SqliteExperimentRepo
from inferbench.application import AutonomousRunUseCase, PlanExperimentUseCase
from inferbench.domain import (
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.models import Lease
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.runner import CommandResult


class _StubSGLangAdapter(SGLangBenchAdapter):
    def availability(self) -> ToolAvailability:
        return ToolAvailability(
            engine=LoadGenEngine.SGLANG_BENCH,
            available=True,
            version="stub",
            source="test",
            executable=("sglang",),
        )


class _StopAwareRunner:
    def __init__(self, *, returncode: int | None, timed_out: bool = False, on_run: Any = None) -> None:
        self.returncode = returncode
        self.timed_out = timed_out
        self.on_run = on_run
        self.stopped: list[str] = []

    def run(self, argv: Sequence[str], **kwargs: Any) -> CommandResult:
        return self._result(argv)

    def run_job(self, argv: Sequence[str], *, job_id: str, **kwargs: Any) -> CommandResult:
        if self.on_run is not None:
            self.on_run(job_id)
        return self._result(argv)

    def stop(self, job_id: str) -> bool:
        self.stopped.append(job_id)
        return True

    def _result(self, argv: Sequence[str]) -> CommandResult:
        return CommandResult(
            argv=tuple(argv),
            returncode=self.returncode,
            stdout="",
            stderr="PerfBenchmarkInterrupted(signal_state)" if not self.timed_out else "",
            timed_out=self.timed_out,
            error="command timed out after 1s" if self.timed_out else "",
        )


class _FakeEngine:
    engine_name = LoadGenEngine.EVALSCOPE

    def __init__(self, *, error: Exception, wait_event: threading.Event | None = None) -> None:
        self.error = error
        self.wait_event = wait_event
        self.run_calls = 0
        self.stop_calls = 0

    def supports(self, profile: str) -> bool:
        return True

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        self.run_calls += 1
        if self.wait_event is not None and not self.wait_event.wait(timeout=5.0):
            raise AssertionError("stage was not stopped by the monitor in time")
        raise self.error

    def stop(self, job_id: str) -> bool:
        self.stop_calls += 1
        if self.wait_event is not None:
            self.wait_event.set()
        return True


class _FakeTransport:
    def __init__(
        self,
        *,
        pre_hbm: float = 72.0,
        live_hbm: float = 72.0,
        on_start_local_bench: Any = None,
        fail_renew: bool = False,
    ) -> None:
        self.pre_hbm = pre_hbm
        self.live_hbm = live_hbm
        self.on_start_local_bench = on_start_local_bench
        self.fail_renew = fail_renew
        self.metrics_calls = 0
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.renewed: list[str] = []

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, **_kw: Any) -> Lease:
        return Lease(node.node_id, run_id, idempotency_key, "ctrl", "2026-12-25T00:00:00Z", "2026-12-25T01:00:00Z")

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        if self.fail_renew:
            raise RuntimeError("agent unreachable")
        self.renewed.append(run_id)
        return self.acquire_lease(node, run_id=run_id, idempotency_key=run_id, ttl_sec=ttl_sec)

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        return True

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.metrics_calls += 1
        hbm = self.pre_hbm if self.metrics_calls == 1 else self.live_hbm
        return TelemetrySample(ts_ns=time.time_ns(), node_id=node.node_id, vendor=Vendor.HYGON, hbm_peak_pct=hbm)

    def start_local_bench(self, node: Node, *, job_id: str, spec: StageSpec, run_id: str = "") -> dict[str, Any]:
        self.started.append(job_id)
        if self.on_start_local_bench is not None:
            self.on_start_local_bench()
        return {"ok": True, "job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        if job_id in self.stopped:
            return {"status": "aborted", "error": "stopped by platform"}
        return {"status": "running", "progress": {}}

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        self.stopped.append(job_id)
        return True


def _build_run(
    tmp: Path,
    *,
    stage: StageSpec,
    engine: _FakeEngine,
    transport: _FakeTransport,
    lease_ttl_sec: int = 600,
    orchestrator_ref: list[AutonomousRunUseCase] | None = None,
) -> tuple[Any, AutonomousRunUseCase]:
    repo = SqliteExperimentRepo(tmp / "state.db")
    artifacts = LocalArtifactStore(tmp / "artifacts")
    repo.upsert_node(Node(node_id="node-1", hostname="node-1", host_ip="203.0.113.40", status=NodeStatus.ONLINE))
    planner = PlanExperimentUseCase(repo)
    planned = planner.execute(name="issue141", stages=[stage])
    orch = AutonomousRunUseCase(
        repo=repo,
        artifacts=artifacts,
        transport=transport,  # type: ignore[arg-type]
        loadgen_router=LoadGenRouter({engine.engine_name: engine}),  # type: ignore[arg-type]
        telemetry_interval_sec=0.05,
        max_retries=2,
        retry_sleep_sec=0.0,
    )
    if orchestrator_ref is not None:
        orchestrator_ref.append(orch)
    run = orch.confirm_and_run(
        planned.experiment.experiment_id,
        expected_version=1,
        idempotency_key="idem-issue141",
        lease_ttl_sec=lease_ttl_sec,
    )
    return run, orch


class StageStopAttributionTest(unittest.TestCase):
    def test_external_engine_hbm_trip_keeps_safety_gate_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            engine = _FakeEngine(
                error=RuntimeError(
                    "evalscope failed (rc=-15, timed_out=False): PerfBenchmarkInterrupted(signal_state)"
                ),
                wait_event=threading.Event(),
            )
            transport = _FakeTransport(pre_hbm=72.0, live_hbm=97.0)
            run, _orch = _build_run(
                tmp,
                stage=StageSpec(
                    seq_no=1,
                    stage_name="ext_stage",
                    node_id="node-1",
                    profile="smoke",
                    engine=LoadGenEngine.EVALSCOPE,
                    load_mode=LoadMode.REMOTE,
                    # Live HBM gates are warn-only by default (#134); opt into the explicit trip.
                    extra_params={"execution_policy": {"hbm_abort_pct": 95.0}},
                ),
                engine=engine,
                transport=transport,
            )
            self.assertEqual(engine.run_calls, 1, "trip must not retry the stopped stage")
            self.assertEqual(engine.stop_calls, 1)
            stages = SqliteExperimentRepo(tmp / "state.db").list_run_stages(run.run_id)
            err = stages[0].error
            self.assertIsNotNone(err)
            assert err is not None
            self.assertEqual(err.code, "LIVE_SAFETY_GATE_TRIPPED")
            self.assertFalse(err.retryable)
            self.assertIn("Stage aborted mid-flight", err.message)
            self.assertIn("HBM_REDLINE:97.0%", err.message)
            self.assertNotIn("PerfBenchmarkInterrupted", err.message)
            self.assertIn("PerfBenchmarkInterrupted", err.hint)

    def test_local_agent_actor_abort_reports_aborted_by_actor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ref: list[AutonomousRunUseCase] = []

            def _request_abort() -> None:
                orch = ref[0]
                experiment_id = SqliteExperimentRepo(tmp / "state.db").list_experiments()[0].experiment_id
                orch.request_abort(experiment_id)

            engine = _FakeEngine(error=RuntimeError("local bench should not run via router"))
            transport = _FakeTransport(on_start_local_bench=_request_abort)
            run, _orch = _build_run(
                tmp,
                stage=StageSpec(
                    seq_no=1,
                    stage_name="local_stage",
                    node_id="node-1",
                    profile="smoke",
                    engine=LoadGenEngine.HTTPX,
                    load_mode=LoadMode.LOCAL_AGENT,
                ),
                engine=engine,
                transport=transport,
                orchestrator_ref=ref,
            )
            self.assertEqual(len(transport.started), 1)
            self.assertEqual(len(transport.stopped), 1)
            stages = SqliteExperimentRepo(tmp / "state.db").list_run_stages(run.run_id)
            err = stages[0].error
            self.assertIsNotNone(err)
            assert err is not None
            self.assertEqual(err.code, "ABORTED_BY_ACTOR")
            self.assertFalse(err.retryable)
            self.assertIn("ABORTED_BY_ACTOR", err.message)

    def test_local_agent_lease_lost_reports_lease_renewal_failed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            engine = _FakeEngine(error=RuntimeError("local bench should not run via router"))
            transport = _FakeTransport(fail_renew=True)
            run, _orch = _build_run(
                tmp,
                stage=StageSpec(
                    seq_no=1,
                    stage_name="lease_lost_stage",
                    node_id="node-1",
                    profile="smoke",
                    engine=LoadGenEngine.HTTPX,
                    load_mode=LoadMode.LOCAL_AGENT,
                ),
                engine=engine,
                transport=transport,
                lease_ttl_sec=1,
            )
            self.assertEqual(len(transport.stopped), 1)
            stages = SqliteExperimentRepo(tmp / "state.db").list_run_stages(run.run_id)
            err = stages[0].error
            self.assertIsNotNone(err)
            assert err is not None
            self.assertEqual(err.code, "LEASE_RENEWAL_FAILED")
            self.assertFalse(err.retryable)

    def test_independent_signal_exit_stays_stage_execution_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            engine = _FakeEngine(
                error=RuntimeError(
                    "sglang_bench failed (rc=-15, timed_out=False): "
                    "PerfBenchmarkInterrupted(signal_state) [terminated by SIGTERM; no platform stop requested]"
                )
            )
            transport = _FakeTransport(pre_hbm=72.0, live_hbm=72.0)
            run, _orch = _build_run(
                tmp,
                stage=StageSpec(
                    seq_no=1,
                    stage_name="crash_stage",
                    node_id="node-1",
                    profile="smoke",
                    engine=LoadGenEngine.EVALSCOPE,
                    load_mode=LoadMode.REMOTE,
                ),
                engine=engine,
                transport=transport,
            )
            stages = SqliteExperimentRepo(tmp / "state.db").list_run_stages(run.run_id)
            err = stages[0].error
            self.assertIsNotNone(err)
            assert err is not None
            self.assertEqual(err.code, "STAGE_EXECUTION_ERROR")
            self.assertIn("SIGTERM", err.message)
            self.assertIn("no platform stop requested", err.message)

    def test_adapter_annotates_signal_and_platform_stop(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="signal-stage",
            node_id="node-1",
            profile="long_context",
            engine=LoadGenEngine.SGLANG_BENCH,
            concurrency=1,
            num_requests=1,
            extra_params={"tokenizer_path": "/tmp/tokenizer-placeholder", "allow_tokenizer_download": True},
        )
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            runner = _StopAwareRunner(returncode=-15)
            adapter = _StubSGLangAdapter(runner)
            with self.assertRaisesRegex(RuntimeError, "SIGTERM") as ctx:
                adapter.run(spec, work_dir=work, job_id="job-crash")
            self.assertIn("no platform stop requested", str(ctx.exception))

            adapter2 = _StubSGLangAdapter(
                _StopAwareRunner(returncode=-15, on_run=lambda job_id: adapter2.stop(job_id))
            )
            with self.assertRaisesRegex(RuntimeError, "SIGTERM") as ctx2:
                adapter2.run(spec, work_dir=work, job_id="job-stopped")
            self.assertIn("platform stop requested", str(ctx2.exception))

            adapter3 = _StubSGLangAdapter(_StopAwareRunner(returncode=None, timed_out=True))
            with self.assertRaisesRegex(RuntimeError, "timed_out=True") as ctx3:
                adapter3.run(spec, work_dir=work, job_id="job-timeout")
            self.assertNotIn("SIGTERM", str(ctx3.exception))


if __name__ == "__main__":
    unittest.main()
