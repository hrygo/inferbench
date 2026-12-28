"""WS-3A end-to-end tests: ControlPlaneService plan -> confirm -> wait -> export & static Web UI presence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain import ActorKind, LoadGenEngine, LoadMode, NormalizedBenchResult, StageSpec
from inferbench.interfaces.control_api import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from tests.inferbench.test_application_usecases import _FakeTransport


class _FastLoadGen:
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
                wall_sec=2.0,
                ttft_p95_ms=2500.0,
                tpot_p95_ms=22.0,
                agg_output_tps=400.0,
                hbm_peak_pct=79.0,
                retracted_delta=0,
            )
        )

    def stop(self, job_id: str) -> bool:
        return True


class TestControlApiAndAutonomousRun(unittest.TestCase):
    def test_openapi_contract_includes_control_routes(self) -> None:
        from fastapi.testclient import TestClient

        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_e2e")
            client = TestClient(create_control_fastapi_app(svc))
            response = client.get("/openapi.json")

        self.assertEqual(response.status_code, 200)
        paths = set(response.json()["paths"])
        self.assertTrue(
            {"/v1/events", "/v1/experiments/plan", "/v1/mirrors/export", "/v1/nodes"} <= paths
        )

    def test_e2e_plan_confirm_wait_export_and_web_ui_assets(self) -> None:
        web_ui_dir = Path(__file__).resolve().parents[2] / "inferbench" / "interfaces" / "web_ui"
        for asset in ("index.html", "app.js", "styles.css"):
            self.assertTrue((web_ui_dir / asset).is_file())

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="tok_e2e",
                transport=_FakeTransport(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _FastLoadGen()}),
            )
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon", "arch": "x86_64"})
            planned = svc.plan_experiment(
                {
                    "name": "E2E S1 Gate",
                    "stages": [{"stage_name": "s1_ab", "node_id": "node-4", "profile": "ab", "num_requests": 4}],
                },
                actor=ActorKind.DSH_AGENT,
            )
            exp_id = planned["experiment"]["experiment_id"]
            job = svc.confirm_experiment_async(
                exp_id,
                expected_version=1,
                idempotency_key="idem_e2e_1",
                actor=ActorKind.DSH_AGENT,
            )
            waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")
            self.assertEqual(waited["run"]["status"], "COMPLETED")

            exp_rec = svc.create_mirror_export({"mode": "experiments", "experiment_ids": [exp_id]}, actor=ActorKind.DSH_AGENT)
            self.assertEqual(exp_rec["status"], "completed")
            self.assertTrue(Path(exp_rec["archive_path"]).is_file())
            self.assertGreater(len(svc.recent_events()), 0)


if __name__ == "__main__":
    unittest.main()
