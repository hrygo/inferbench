"""Wave 10 follow-up security, concurrency, memory-bound and final-audit hardening tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain.models import (
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from tests.inferbench.wave10_support import _BlockingLoadGen, _TripTransport


class TestWave10SecurityAuditHardening(unittest.TestCase):
    def test_wave13_concurrency_security_and_memory_bounds(self) -> None:
        import time

        from inferbench.application.presets import build_preset_spec
        from inferbench.interfaces.agent_api.app import NodeAgentService

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl_host = "203.0.113.230"

            # SEC-2: build_bootstrap_command safely quotes shell metacharacters
            svc = ControlPlaneService(
                state_dir=root / "ctrl",
                transport=_TripTransport(trip_hbm=False),
                max_cached_jobs=2,
                max_cached_exports=2,
            )
            bs = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "cluster_token": "tok; rm -rf /",
                    "kit_tar": "kit $(id).tar.gz",
                    "node_id": "node-4;whoami",
                }
            )
            self.assertNotIn("tok; rm -rf /", bs["command"])
            self.assertIn("--token-stdin", bs["command"])
            self.assertNotIn("--token-file", bs["command"])
            self.assertIsNone(bs["token_file"])
            self.assertTrue(bs["token_transfer_required"])
            self.assertIn("control.env", bs["token_setup_hint"])
            self.assertIn("无需手工创建 Token 文件", bs["token_setup_hint"])
            self.assertIn("'kit $(id).tar.gz'", bs["command"])
            self.assertIn("'node-4;whoami'", bs["command"])

            bs_run = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "cluster_token": "must-not-leak",
                    "kit_tar": "inferbench-installer-x86_64.run",
                    "token_file": "/root/tokens/cluster token",
                }
            )
            self.assertNotIn("must-not-leak", bs_run["command"])
            self.assertIn("--mode agent", bs_run["command"])
            self.assertIn("--token-file '/root/tokens/cluster token'", bs_run["command"])
            self.assertTrue(bs_run["token_transfer_required"])

            # SEC-1: confirm_experiment_async deduplicates same (experiment_id, idempotency_key)
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            svc.orchestrator._telemetry_interval = 0.05
            svc.orchestrator._max_retries = 0
            blocker = _BlockingLoadGen()
            svc.orchestrator._router = LoadGenRouter({LoadGenEngine.HTTPX: blocker})
            p1 = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            exp_id = p1["experiment"]["experiment_id"]
            j1 = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="idem_dup_1")
            j2 = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="idem_dup_1")
            self.assertEqual(j1["job_id"], j2["job_id"])
            blocker.stop_event.set()
            svc.wait_job(j1["job_id"], max_wait_sec=5.0)

            # MEM-1 (ControlPlaneService): bounded _jobs & _exports caches with transparent SQLite fallback
            job_ids: list[str] = [j1["job_id"]]
            for i in range(4):
                pi = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
                ji = svc.confirm_experiment_async(
                    pi["experiment"]["experiment_id"],
                    expected_version=1,
                    idempotency_key=f"idem_cap_{i}",
                )
                svc.wait_job(ji["job_id"], max_wait_sec=5.0)
                job_ids.append(ji["job_id"])
            self.assertLessEqual(len(svc._jobs), 2)
            # Evicted earliest job is still transparently readable from SQLite
            reloaded = svc.get_job(job_ids[0])
            self.assertEqual(reloaded["job_id"], job_ids[0])

            exp_ids: list[str] = []
            for _ in range(4):
                er = svc.create_mirror_export({"mode": "experiments", "experiment_ids": [exp_id]})
                exp_ids.append(er["export_id"])
            self.assertLessEqual(len(svc._exports), 2)
            self.assertEqual(svc.get_mirror_export(exp_ids[0])["export_id"], exp_ids[0])

            # SEC-3, MEM-1 (NodeAgentService), CONC-1
            class _QuickLoadGen:
                @property
                def engine_name(self) -> LoadGenEngine:
                    return LoadGenEngine.HTTPX

                def supports(self, profile: str) -> bool:
                    return True

                def stop(self, job_id: str) -> bool:
                    return True

                def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "") -> LoadGenExecutionResult:
                    work_dir.mkdir(parents=True, exist_ok=True)
                    (work_dir / "marker.txt").write_text(job_id, encoding="utf-8")
                    return LoadGenExecutionResult(
                        normalized=NormalizedBenchResult(
                            engine=LoadGenEngine.HTTPX,
                            profile=spec.profile,
                            load_mode=LoadMode.LOCAL_AGENT,
                            model=spec.model,
                            concurrency=1,
                            total_requests=1,
                            ok_count=1,
                            error_count=0,
                            wall_sec=0.01,
                        ),
                        traces=(),
                    )

            class _StubCollector:
                def capabilities(self) -> Any:
                    raise NotImplementedError

                def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
                    return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)

                def preflight(self, *, node_id: str, output_dir: Path) -> Path:
                    raise NotImplementedError

            agent_work = root / "agent_work"
            agent = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_agent",
                collector=_StubCollector(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _QuickLoadGen()}),
                work_root=agent_work,
                max_retained_jobs=2,
            )
            agent.acquire_lease(run_id="run_a1", idempotency_key="ik_a1", holder="ctrl", ttl_sec=120)

            # SEC-3: reject path traversal job_id
            with self.assertRaises(ValueError):
                agent.start_local_bench(job_id="../escape", run_id="run_a1", spec_dict={"profile": "ab"})

            # MEM-1: evict oldest terminal jobs & delete their job_dir on disk
            for i in range(4):
                jid = f"job_mem_{i}"
                agent.start_local_bench(job_id=jid, run_id="run_a1", spec_dict={"profile": "ab"})
                for _ in range(50):
                    if agent.get_local_bench(jid)["status"] != "running":
                        break
                    time.sleep(0.02)
            self.assertLessEqual(len(agent._jobs), 2)
            self.assertFalse((agent_work / "jobs" / "job_mem_0").exists())

            # CONC-1: stop_local_bench stops only target job without releasing active run lease
            block_agent_lg = _BlockingLoadGen()
            agent2 = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_agent",
                collector=_StubCollector(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: block_agent_lg}),
                work_root=root / "agent_work_2",
            )
            agent2.acquire_lease(run_id="run_c1", idempotency_key="ik_c1", holder="ctrl", ttl_sec=120)
            agent2.start_local_bench(job_id="job_stop_1", run_id="run_c1", spec_dict={"profile": "ab"})
            stop_res = agent2.stop_local_bench("job_stop_1")
            self.assertTrue(stop_res["stopped"])
            self.assertIn("job_stop_1", block_agent_lg.stopped_job_ids)
            self.assertIsNotNone(agent2.health()["active_lease"])
            self.assertEqual(agent2.health()["active_lease"]["run_id"], "run_c1")

    def test_wave14_final_audit_hardening(self) -> None:
        import json

        from inferbench.adapters.storage.sqlite_repo import OptimisticLockError
        from inferbench.application.presets import build_preset_spec

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc = ControlPlaneService(state_dir=root / "ctrl", transport=_TripTransport(trip_hbm=False))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            planned = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            exp_id = planned["experiment"]["experiment_id"]

            # API-1: synchronous pre-validation rejects missing experiment & stale version without creating junk jobs
            with self.assertRaises(KeyError):
                svc.confirm_experiment_async("exp_missing", expected_version=1, idempotency_key="ik_missing")
            with self.assertRaises(OptimisticLockError):
                svc.confirm_experiment_async(exp_id, expected_version=99, idempotency_key="ik_stale")
            self.assertEqual(len(svc.repo.list_jobs()), 0)

            # DEPLOY-1: atomic upgrade restarts services rather than `enable --now`
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            bootstrap_sh = (repo_root / "deploy" / "bootstrap-agent.sh").read_text(encoding="utf-8")
            self.assertIn("systemctl restart inferbench-control.service", install_sh)
            self.assertNotIn("systemctl enable --now inferbench-control.service", install_sh)
            self.assertIn("systemctl restart inferbench-agent.service", bootstrap_sh)
            self.assertNotIn("systemctl enable --now inferbench-agent.service", bootstrap_sh)

            # OPS-1: control plane systemd template enforces MemoryMax & KillMode=control-group
            ctrl_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-control.service.tmpl").read_text(encoding="utf-8")
            self.assertIn("MemoryMax=4G", ctrl_tmpl)
            self.assertIn("KillMode=control-group", ctrl_tmpl)

            # CONTRACT-1: tool_contract.json includes long_context profile
            contract = json.loads((repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json").read_text(encoding="utf-8"))
            plan_tool = next(t for t in contract["tools"] if t["name"] == "plan_experiment")
            prof_enum = plan_tool["input_schema"]["properties"]["stages"]["items"]["properties"]["profile"]["enum"]
            self.assertIn("long_context", prof_enum)

            # SEC-4 & SSE-1: export path containment & SSE keepalive present in route handlers
            exp_routes = (repo_root / "inferbench" / "interfaces" / "control_api" / "routes_experiments.py").read_text(encoding="utf-8")
            out_routes = (repo_root / "inferbench" / "interfaces" / "control_api" / "routes_mirrors.py").read_text(encoding="utf-8")
            self.assertIn(": keepalive\\n\\n", exp_routes)
            self.assertIn("is_relative_to", out_routes)


if __name__ == "__main__":
    unittest.main()
