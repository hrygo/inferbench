"""Wave 9 tests: Control Plane route split, Pydantic schemas, SQLite job/export persistence & wheelhouse hook."""

from __future__ import annotations

import importlib
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
from inferbench.domain.models import (
    ActorKind,
    ExperimentStatus,
    Lease,
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    Run,
    StageSpec,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from tests.inferbench.test_application_usecases import _FakeTransport


class _StubLoadGen:
    engine_name = LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: object = None) -> LoadGenExecutionResult:
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.REMOTE,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=0.1,
                ttft_p95_ms=100.0,
                tpot_p95_ms=10.0,
                agg_output_tps=100.0,
                retracted_delta=0,
            )
        )

    def stop(self, job_id: str) -> bool:
        return True


class _FakeRunner:
    def __init__(self, ok: bool = True, stderr: str = "") -> None:
        self.ok = ok
        self.stderr = stderr
        self.commands: list[list[str]] = []

    def run(self, cmd: list[str], timeout_sec: float = 30.0) -> SimpleNamespace:
        self.commands.append(list(cmd))
        return SimpleNamespace(ok=self.ok, stdout="", stderr=self.stderr, error="" if self.ok else self.stderr)


class TestWave9ControlPersistence(unittest.TestCase):
    def test_route_modules_and_schemas_importable(self) -> None:
        for mod_name in (
            "inferbench.interfaces.control_api.schemas",
            "inferbench.interfaces.control_api.routes_nodes",
            "inferbench.interfaces.control_api.routes_experiments",
            "inferbench.interfaces.control_api.routes_mirrors",
            "inferbench.interfaces.control_api.app",
        ):
            mod = importlib.import_module(mod_name)
            self.assertIsNotNone(mod)

    def test_http_plan_accepts_omitted_optional_seq_no(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi test client unavailable")
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok")
            svc.register_node(
                {"node_id": "NODE-4", "host_ip": "inferbench-agent-node4", "arch": "x86_64", "vendor": "hygon"}
            )
            client = TestClient(create_control_fastapi_app(svc))
            resp = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "tok"},
                json={
                    "name": "pydantic-seq-no",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "node_id": "NODE-4",
                            "profile": "ab",
                            "target_urls": ["http://inferbench-agent-node4:30000"],
                        }
                    ],
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual(body["plan"]["stages"][0]["seq_no"], 1)

    def test_jobs_and_exports_persist_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            svc1 = ControlPlaneService(
                state_dir=state_dir,
                transport=_FakeTransport(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _StubLoadGen()}),
            )
            svc1.register_node(
                {
                    "node_id": "NODE-4",
                    "host_ip": "203.0.113.34",
                    "arch": "x86_64",
                    "vendor": "hygon",
                }
            )
            planned = svc1.plan_experiment(
                {
                    "name": "wave9-persist",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "node_id": "NODE-4",
                            "profile": "ab",
                            "target_urls": ["http://203.0.113.34:30000"],
                        }
                    ],
                },
                actor=ActorKind.DSH_AGENT,
            )
            exp_id = planned["experiment"]["experiment_id"]
            job = svc1.confirm_experiment_async(
                exp_id,
                expected_version=planned["experiment"]["resource_version"],
                idempotency_key="idem-w9-1",
                actor=ActorKind.HUMAN,
            )
            waited = svc1.wait_job(job["job_id"], max_wait_sec=5.0)
            self.assertEqual(waited["status"], "completed")
            exp_rec = svc1.create_mirror_export({"mode": "experiments", "experiment_ids": [exp_id]}, actor=ActorKind.HUMAN)

            # Simulate process restart with a brand new ControlPlaneService on same state_dir
            svc2 = ControlPlaneService(state_dir=state_dir)
            reloaded_job = svc2.get_job(job["job_id"])
            reloaded_export = svc2.get_mirror_export(exp_rec["export_id"])
            self.assertEqual(reloaded_job["experiment_id"], exp_id)
            self.assertEqual(reloaded_export["filename"], exp_rec["filename"])

    def test_orphaned_running_job_reconciled_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            transport = _FakeTransport()
            svc1 = ControlPlaneService(
                state_dir=state_dir,
                transport=transport,
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _StubLoadGen()}),
            )
            svc1.register_node({"node_id": "NODE-4", "host_ip": "203.0.113.34", "arch": "x86_64", "vendor": "hygon"})
            planned = svc1.plan_experiment(
                {
                    "name": "orphan-reconcile",
                    "stages": [{"stage_name": "s1", "node_id": "NODE-4", "profile": "ab"}],
                },
                actor=ActorKind.HUMAN,
            )
            exp_id = planned["experiment"]["experiment_id"]
            exp = svc1.repo.transition_experiment(
                exp_id, expected_version=1, new_status=ExperimentStatus.CONFIRMED
            )
            exp = svc1.repo.transition_experiment(
                exp_id, expected_version=exp.resource_version, new_status=ExperimentStatus.RUNNING
            )
            plan = svc1.repo.get_latest_plan(exp_id)
            assert plan is not None
            run = svc1.repo.create_run(
                Run(
                    run_id="run_orphan_1",
                    experiment_id=exp_id,
                    plan_id=plan.plan_id,
                    idempotency_key="idem-orphan-1",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    status=ExperimentStatus.RUNNING,
                )
            )
            rec = {
                "job_id": "job_orphan_1",
                "experiment_id": exp_id,
                "idempotency_key": "idem-orphan-1",
                "status": "running",
                "run": None,
                "error": None,
            }
            svc1.repo.upsert_job("job_orphan_1", rec, updated_at="2026-12-19T00:00:00+00:00")
            svc1.repo.acquire_lease(
                Lease(
                    node_id="NODE-4",
                    run_id=run.run_id,
                    idempotency_key="idem-orphan-1",
                    holder="control_plane",
                    acquired_at="2026-12-19T00:00:00+00:00",
                    expires_at="2026-12-19T00:10:00+00:00",
                )
            )

            svc2 = ControlPlaneService(state_dir=state_dir, transport=transport)
            reconciled = svc2.reconcile_orphaned_jobs()
            self.assertEqual(reconciled, ["job_orphan_1"])
            self.assertEqual(svc2.reconcile_orphaned_jobs(), [])
            job_after = svc2.get_job("job_orphan_1")
            self.assertEqual(job_after["status"], "failed")
            self.assertIn("restarted", job_after["error"])
            run_after = svc2.repo.get_run(run.run_id)
            self.assertIsNotNone(run_after)
            assert run_after is not None
            self.assertEqual(run_after.status, ExperimentStatus.FAILED)
            self.assertEqual(run_after.summary["error"]["type"], "ControlPlaneRestartError")
            exp_after = svc2.repo.get_experiment(exp_id)
            self.assertIsNotNone(exp_after)
            assert exp_after is not None
            self.assertEqual(exp_after.status, ExperimentStatus.FAILED)
            self.assertIsNone(svc2.repo.get_lease("NODE-4"))
            for _ in range(50):
                if "NODE-4" in transport.released:
                    break
                time.sleep(0.02)
            self.assertIn("NODE-4", transport.released)

    def test_offline_kit_builder_prepare_wheelhouse_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            builder = OfflineKitBuilder(Path(td))
            ok_runner = _FakeRunner(ok=True)
            dest = Path(td) / "wheels"
            out = builder.prepare_wheelhouse(arch="aarch64", target_dir=dest, runner=ok_runner)
            self.assertEqual(out, dest)
            self.assertEqual(ok_runner.commands[0][:3], ["uv", "pip", "install"])
            self.assertIn("--target", ok_runner.commands[0])
            self.assertIn("aarch64-manylinux2014", ok_runner.commands[0])
            self.assertIn("fastapi>=0.167.0", ok_runner.commands[0])
            self.assertIn("httpx2>=2.0.0", ok_runner.commands[0])

            fail_runner = _FakeRunner(ok=False, stderr="network blocked")
            with self.assertRaises(RuntimeError):
                builder.prepare_wheelhouse(arch="x86_64", target_dir=dest, runner=fail_runner)


if __name__ == "__main__":
    unittest.main()
