"""WS-2B unit tests: FleetService, PlanExperimentUseCase, AutonomousRunUseCase & ExportScopedBundleUseCase."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.export import ExportScope, HandbackV2Exporter
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage import LeaseConflictError, LocalArtifactStore, SqliteExperimentRepo
from inferbench.adapters.transport import NodeTransportError
from inferbench.application import (
    AutonomousRunUseCase,
    ExportScopedBundleUseCase,
    FleetService,
    PlanExperimentUseCase,
)
from inferbench.domain import (
    ActorKind,
    Arch,
    ErrorEnvelope,
    ErrorLayer,
    ExperimentStatus,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NodeStatus,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.ports.loadgen import LoadGenExecutionResult


class _FakeLoadGen:
    engine_name = LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=12.0,
                ttft_p95_ms=5000.0,
                tpot_p95_ms=28.0,
                agg_output_tps=320.0,
                hbm_peak_pct=84.0,
                retracted_delta=0,
            )
        )

    def stop(self, job_id: str) -> bool:
        return True


class _BlockingLoadGen(_FakeLoadGen):
    def __init__(self, started: threading.Event, release: threading.Event) -> None:
        self.started = started
        self.release = release

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        self.started.set()
        if not self.release.wait(timeout=5.0):
            raise TimeoutError("test release event was not set")
        return super().run(spec, work_dir=work_dir, job_id=job_id)


class _FakeTransport:
    def __init__(self, *, fail_first_metrics: bool = False) -> None:
        self.fail_first_metrics = fail_first_metrics
        self.metrics_calls = 0
        self.metrics_urls_seen: list[tuple[str, ...]] = []
        self.local_bench_run_ids: list[str] = []
        self.renewed: list[str] = []
        self.released: list[str] = []

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True}

    def capabilities(self, node: Node) -> NodeCapabilities:
        return NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_count=8)

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Lease:
        return Lease(node.node_id, run_id, idempotency_key, "ctrl", "2026-12-19T00:00:00Z", "2026-12-19T01:00:00Z")

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        self.renewed.append(run_id)
        return self.acquire_lease(node, run_id=run_id, idempotency_key=run_id, ttl_sec=ttl_sec)

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        self.released.append(node.node_id)
        return True

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.metrics_calls += 1
        self.metrics_urls_seen.append(metrics_urls)
        if self.fail_first_metrics and self.metrics_calls == 1:
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="AGENT_TIMEOUT",
                    message="transient timeout",
                    retryable=True,
                )
            )
        return TelemetrySample(ts_ns=time.time_ns(), node_id=node.node_id, vendor=node.vendor, hbm_peak_pct=82.0)

    def collect_preflight(self, node: Node) -> bytes:
        return b""

    def start_local_bench(
        self,
        node: Node,
        *,
        job_id: str,
        spec: StageSpec,
        run_id: str = "",
    ) -> dict[str, Any]:
        self.local_bench_run_ids.append(run_id)
        return {"ok": True, "job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {
            "status": "completed",
            "result": {
                "model": "DeepSeek-V4-Flash",
                "concurrency": 4,
                "total_requests": 4,
                "ok_count": 4,
                "error_count": 0,
                "wall_sec": 5.0,
                "ttft_p95_ms": 3000.0,
                "tpot_p95_ms": 25.0,
                "agg_output_tps": 280.0,
                "hbm_peak_pct": 80.0,
                "retracted_delta": 0,
            },
        }

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        return True


class TestApplicationUseCases(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = SqliteExperimentRepo(self.root / "state.db")
        self.artifacts = LocalArtifactStore(self.root / "artifacts")
        self.fleet = FleetService(self.repo)
        self.fleet.register_node(node_id="node-4", hostname="node-4", host_ip="203.0.113.234")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_heartbeat_detects_excessive_clock_skew(self) -> None:
        skewed_ns = time.time_ns() + 500_000_000  # +500ms
        node = self.fleet.record_heartbeat("node-4", peer_wall_clock_ns=skewed_ns)
        self.assertEqual(node.status, NodeStatus.DEGRADED)

    def test_plan_confirm_autonomous_run_with_retry_and_export(self) -> None:
        planner = PlanExperimentUseCase(self.repo)
        planned = planner.execute(
            name="Unattended Dual-Mode Test",
            stages=[
                StageSpec(seq_no=1, stage_name="remote_ab", node_id="node-4", profile="ab", load_mode=LoadMode.REMOTE),
                StageSpec(
                    seq_no=2,
                    stage_name="local_smoke",
                    node_id="node-4",
                    profile="smoke",
                    load_mode=LoadMode.LOCAL_AGENT,
                ),
            ],
            actor=ActorKind.DSH_AGENT,
        )
        self.assertEqual(planned.experiment.status, ExperimentStatus.DRAFT)

        transport = _FakeTransport(fail_first_metrics=True)
        router = LoadGenRouter({LoadGenEngine.HTTPX: _FakeLoadGen()})
        events: list[dict[str, Any]] = []
        orch = AutonomousRunUseCase(
            repo=self.repo,
            artifacts=self.artifacts,
            transport=transport,
            loadgen_router=router,
            event_callback=events.append,
        )
        run = orch.confirm_and_run(
            planned.experiment.experiment_id,
            expected_version=1,
            idempotency_key="idem_auto_1",
            actor=ActorKind.DSH_AGENT,
        )
        self.assertEqual(run.status, ExperimentStatus.COMPLETED)
        self.assertEqual(transport.released, ["node-4"])
        self.assertIsNone(self.repo.get_lease("node-4"))

        # Idempotent replay returns exact same run
        replay = orch.confirm_and_run(
            planned.experiment.experiment_id,
            expected_version=1,
            idempotency_key="idem_auto_1",
        )
        self.assertEqual(replay.run_id, run.run_id)

        exporter = ExportScopedBundleUseCase(self.repo, HandbackV2Exporter(self.repo, self.artifacts))
        tar_path, manifest = exporter.execute(
            ExportScope(experiment_ids=(planned.experiment.experiment_id,)),
            output_dir=self.root / "exports",
            actor=ActorKind.DSH_AGENT,
        )
        self.assertTrue(tar_path.is_file())
        self.assertGreater(len(manifest.files), 0)

    def test_lease_conflict_fails_second_run_cleanly_and_releases_first(self) -> None:
        planner = PlanExperimentUseCase(self.repo)
        first = planner.execute(
            name="First",
            stages=[StageSpec(seq_no=1, stage_name="s1", node_id="node-4", profile="ab")],
        )
        second = planner.execute(
            name="Second",
            stages=[StageSpec(seq_no=1, stage_name="s1", node_id="node-4", profile="ab")],
        )
        started = threading.Event()
        release = threading.Event()
        transport = _FakeTransport()
        router = LoadGenRouter({LoadGenEngine.HTTPX: _BlockingLoadGen(started, release)})
        orch = AutonomousRunUseCase(
            repo=self.repo,
            artifacts=self.artifacts,
            transport=transport,
            loadgen_router=router,
        )
        first_run: list[Any] = []
        worker = threading.Thread(
            target=lambda: first_run.append(
                orch.confirm_and_run(
                    first.experiment.experiment_id,
                    expected_version=1,
                    idempotency_key="idem_conflict_1",
                )
            )
        )
        worker.start()
        self.assertTrue(started.wait(timeout=5.0), "first run did not start")
        self.assertTrue(self.repo.get_lease("node-4") is not None)

        with self.assertRaises(LeaseConflictError):
            orch.confirm_and_run(
                second.experiment.experiment_id,
                expected_version=1,
                idempotency_key="idem_conflict_2",
            )
        second_exp = self.repo.get_experiment(second.experiment.experiment_id)
        second_run = self.repo.get_run_by_idempotency_key("idem_conflict_2")
        self.assertIsNotNone(second_exp)
        self.assertIsNotNone(second_run)
        assert second_exp is not None and second_run is not None
        self.assertEqual(second_exp.status, ExperimentStatus.FAILED)
        self.assertEqual(second_run.status, ExperimentStatus.FAILED)
        self.assertEqual(second_run.summary["overall_verdict"], "FAIL")
        self.assertIn("leased by run", second_run.summary["error"]["message"])

        release.set()
        worker.join(timeout=5.0)
        self.assertEqual(len(first_run), 1)
        self.assertEqual(first_run[0].status, ExperimentStatus.COMPLETED)
        self.assertIsNone(self.repo.get_lease("node-4"))


if __name__ == "__main__":
    unittest.main()
