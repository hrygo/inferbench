"""Wave 10 operational-readiness tests: UI/systemd hardening, first-run flow, fleet reconciliation and audit fixes."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.domain.models import (
    Arch,
    LoadGenEngine,
    Node,
    Vendor,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from tests.inferbench.wave10_support import _BlockingLoadGen, _TripTransport


class TestWave10OperationalReadiness(unittest.TestCase):
    def test_web_ui_and_systemd_security_hardening(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted((repo_root / "inferbench" / "interfaces" / "web_ui").glob("app*.js")))
        self.assertIn("X-Cluster-Token", app_js)
        self.assertIn("data-abort", app_js)
        self.assertIn("escapeHtml", app_js)

        ctrl_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-control.service.tmpl").read_text(encoding="utf-8")
        agent_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-agent.service.tmpl").read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=-/etc/inferbench/control.env", ctrl_tmpl)
        self.assertNotIn("__CLUSTER_TOKEN__", ctrl_tmpl)
        self.assertIn("EnvironmentFile=-/etc/inferbench/agent.env", agent_tmpl)
        self.assertNotIn("__CLUSTER_TOKEN__", agent_tmpl)

    def test_out_of_the_box_env_autoload_doctor_bootstrap_and_quickstart(self) -> None:
        import contextlib
        import io
        import json
        import os
        import tarfile

        from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
        from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Auto-load dsh-client.env without manual `source`
            env_file = root / "dsh-client.env"
            ctrl_host = "203.0.113.230"
            env_file.write_text(
                f"INFERBENCH_CONTROL_URL=http://{ctrl_host}:8800\nINFERBENCH_CLUSTER_TOKEN=tok_auto_99\n",
                encoding="utf-8",
            )
            old_url = os.environ.pop("INFERBENCH_CONTROL_URL", None)
            old_tok = os.environ.pop("INFERBENCH_CLUSTER_TOKEN", None)
            try:
                client = ControlPlaneHttpClient(env_file=env_file)
                self.assertEqual(client.base_url, f"http://{ctrl_host}:8800")
                self.assertEqual(client.cluster_token, "tok_auto_99")
            finally:
                if old_url is not None:
                    os.environ["INFERBENCH_CONTROL_URL"] = old_url
                if old_tok is not None:
                    os.environ["INFERBENCH_CLUSTER_TOKEN"] = old_tok

            # 2. `inferbench doctor` offline structured check
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["doctor", "--env-file", str(root / "missing.env")])
            self.assertEqual(rc, 0)
            doc_out = json.loads(buf.getvalue())
            check_names = {c["check"] for c in doc_out["checks"]}
            self.assertTrue({"python_runtime", "core_dependencies", "client_env", "skills_and_contract", "external_toolchains", "control_plane"} <= check_names)

            # 3. One-line self-extracting bootstrap command with node_id & host_ip
            svc = ControlPlaneService(state_dir=root / "state", cluster_token="tok_bs")
            bs = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "kit_tar": "inferbench-offline-kit-x86_64-20261219.tar.gz",
                    "node_id": "node-4",
                    "host_ip": "203.0.113.234",
                    "vendor": "hygon",
                    "port": 8810,
                }
            )
            self.assertIn("tar -xzf inferbench-offline-kit-x86_64-20261219.tar.gz deploy/bootstrap-agent.sh &&", bs["command"])
            self.assertIn("--node-id node-4", bs["command"])
            self.assertIn("--host-ip 203.0.113.234", bs["command"])

            bs_run = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "kit_tar": "inferbench-installer-x86_64-20261219.run",
                    "node_id": "node-4",
                }
            )
            self.assertTrue(bs_run["command"].startswith("sudo bash inferbench-installer-x86_64-20261219.run --mode agent"))
            self.assertNotIn("tar -xzf", bs_run["command"])

            # 4. OfflineKitBuilder bundles QUICKSTART.md & records it in kit_manifest.json
            built = OfflineKitBuilder(repo_root).build(arches=("x86_64",), output_dir=root / "kits")
            with tarfile.open(built[0].archive_path, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("QUICKSTART.md", names)
                qs_member = tar.extractfile("QUICKSTART.md")
                assert qs_member is not None
                quickstart = qs_member.read().decode("utf-8")
                self.assertIn("inferbench doctor", quickstart)
                self.assertIn("inferbench-installer-x86_64", quickstart)
                self.assertIn("--mode all", quickstart)
                self.assertIn("inferbench-service", quickstart)
                mf_member = tar.extractfile("kit_manifest.json")
                assert mf_member is not None
                mf = json.loads(mf_member.read().decode("utf-8"))
                self.assertEqual(mf.get("quickstart"), "QUICKSTART.md")

            # 5. install-control.sh token preservation & health rollback
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            self.assertIn("rollback_control", install_sh)
            self.assertIn("inferbench doctor", install_sh)
            self.assertIn("control.env", install_sh)

    def test_unattended_stale_node_reconciliation_presets_e2e_and_skills_sync(self) -> None:
        import contextlib
        import io
        import json
        from datetime import datetime, timedelta, timezone

        from inferbench.application.fleet import FleetService
        from inferbench.application.presets import PRESET_NAMES, build_preset_spec
        from inferbench.domain.models import NodeStatus
        from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Stale node heartbeat reconciliation (>90s -> OFFLINE)
            repo = SqliteExperimentRepo(root / "fleet.db")
            fleet = FleetService(repo)
            now = datetime.now(timezone.utc)
            stale_ts = (now - timedelta(seconds=180)).isoformat(timespec="seconds")
            fresh_ts = (now - timedelta(seconds=10)).isoformat(timespec="seconds")
            repo.upsert_node(
                Node(
                    node_id="hg-stale",
                    hostname="hg-stale",
                    host_ip="203.0.113.231",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=stale_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            repo.upsert_node(
                Node(
                    node_id="hg-fresh",
                    hostname="hg-fresh",
                    host_ip="203.0.113.232",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=fresh_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            nodes_by_id = {n.node_id: n for n in fleet.reconcile_stale_nodes(stale_after_sec=90, now_utc=now)}
            self.assertEqual(nodes_by_id["hg-stale"].status, NodeStatus.OFFLINE)
            self.assertEqual(nodes_by_id["hg-fresh"].status, NodeStatus.ONLINE)

            # 2. All 5 built-in presets plan cleanly & CLI `init-spec` writes valid JSON
            svc = ControlPlaneService(state_dir=root / "ctrl")
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            for preset in PRESET_NAMES:
                spec = build_preset_spec(preset=preset, node_id="node-4")
                planned = svc.plan_experiment(spec)
                self.assertEqual(planned["experiment"]["status"], "DRAFT")

            spec_out = root / "s1_plan.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["init-spec", "--preset", "s1_acceptance", "--node-id", "node-4", "--output", str(spec_out)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(json.loads(spec_out.read_text(encoding="utf-8"))["stages"]), 3)

            # 3. Unattended run_e2e_unattended loop (preflight -> confirm -> chunked wait + transient 502 retry -> export -> download)
            class _FakeUnattendedClient(ControlPlaneHttpClient):
                def __init__(self) -> None:
                    ctrl_host = "203.0.113.230"
                    self.base_url = f"http://{ctrl_host}:8800"
                    self.cluster_token = "tok"
                    self.actor = "dsh_agent"
                    self.timeout_sec = 30.0
                    self.wait_calls = 0
                    self.export_polls = 0

                def collect_preflight(self, node_id: str) -> dict[str, Any]:
                    return {"node_id": node_id, "archive": f"s0_{node_id}_raw.tar.gz"}

                def confirm_experiment(self, experiment_id: str, *, expected_version: int, idempotency_key: str) -> dict[str, Any]:
                    return {"experiment_id": experiment_id, "job_id": "job_auto_1", "status": "running"}

                def wait_job(self, job_id: str, *, max_wait: float = 90.0) -> dict[str, Any]:
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        return {"job_id": job_id, "status": "running"}
                    if self.wait_calls == 2:
                        raise ControlApiError(502, "transient gateway blip")
                    return {"job_id": job_id, "run_id": "run_auto_1", "status": "completed"}

                def get_run(self, run_id: str) -> dict[str, Any]:
                    return {"run": {"run_id": run_id, "summary": {"overall_verdict": "PASS"}}}

                def create_export(self, payload: dict[str, Any], *, async_mode: bool = False) -> dict[str, Any]:
                    return {"export_id": "exp_pkg_1", "status": "running", "filename": "handback_auto.tar.gz"}

                def get_export(self, export_id: str) -> dict[str, Any]:
                    self.export_polls += 1
                    return {"export_id": export_id, "status": "completed", "filename": "handback_auto.tar.gz"}

                def download_export(self, export_id: str, output_path: Path) -> Path:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"fake-tar-gz")
                    return output_path

            fake = _FakeUnattendedClient()
            res = fake.run_e2e_unattended(
                experiment_id="exp_auto_1",
                expected_version=1,
                idempotency_key="idem_auto_1",
                preflight_nodes=("node-4",),
                output_dir=root / "handback",
                chunk_wait_sec=10.0,
                export_poll_interval_sec=0.05,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["overall_verdict"], "PASS")
            self.assertEqual(fake.wait_calls, 3)
            self.assertTrue(Path(res["bundle_path"]).is_file())
            self.assertIn("analyze --archive", res["offline_analyze_cmd"])
            self.assertNotIn("--ingest-ledger", res["offline_analyze_cmd"])

            # 4. Agent Skills & tool_contract.json closed-loop alignment
            contract = json.loads((repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json").read_text(encoding="utf-8"))
            self.assertEqual(contract.get("client_env_autoload"), "/etc/inferbench/dsh-client.env")
            self.assertTrue(any("run-e2e" in h for h in contract.get("cli_ootb_helpers", [])))
            op_skill = (repo_root / ".agents" / "skills" / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("inferbench doctor", op_skill)
            self.assertIn("inferbench init-spec", op_skill)
            self.assertIn("inferbench api run-e2e", op_skill)

    def test_audit_regressions_job_status_presets_stale_plan_and_quickstart_flags(self) -> None:
        import tarfile
        from datetime import datetime, timedelta, timezone

        from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
        from inferbench.application.presets import build_preset_spec
        from inferbench.domain.models import NodeStatus

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # P0-2: tp_quality_probe & long_context presets survive ControlPlaneService.plan_experiment()
            svc = ControlPlaneService(state_dir=root / "ctrl", transport=_TripTransport(trip_hbm=True))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            tp_plan = svc.plan_experiment(build_preset_spec(preset="tp_quality_probe", node_id="node-4"))
            self.assertEqual(tp_plan["plan"]["stages"][0]["extra_params"]["sub_profile"], "tp_quality_probe")
            lc_plan = svc.plan_experiment(build_preset_spec(preset="long_context", node_id="node-4"))
            self.assertEqual(lc_plan["plan"]["stages"][0]["prompt_tokens"], 32768)

            # P0-1: confirm_experiment_async maps FAILED run to job.status == "failed" & exposes top-level run_id
            svc_fail = ControlPlaneService(state_dir=root / "ctrl_fail", transport=_TripTransport(trip_hbm=True))
            svc_fail.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            svc_fail.orchestrator._telemetry_interval = 0.05
            svc_fail.orchestrator._max_retries = 0
            svc_fail.orchestrator._router = LoadGenRouter({LoadGenEngine.HTTPX: _BlockingLoadGen()})
            p_fail = svc_fail.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            job = svc_fail.confirm_experiment_async(
                p_fail["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem_fail_map",
            )
            waited = svc_fail.wait_job(job["job_id"], max_wait_sec=5.0)
            self.assertEqual(waited["status"], "failed")
            self.assertTrue(waited.get("run_id"))

            # P1-1: plan_experiment reconciles stale (>90s) nodes directly without prior list_nodes()
            stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=180)).isoformat(timespec="seconds")
            svc.repo.upsert_node(
                Node(
                    node_id="hg-dead",
                    hostname="hg-dead",
                    host_ip="203.0.113.239",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=stale_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            with self.assertRaises(ValueError):
                svc.plan_experiment(build_preset_spec(preset="ab", node_id="hg-dead"))

            # P1-2: QUICKSTART.md uses exact CLI flags (--archive, --output-dir, --experiment-id)
            built = OfflineKitBuilder(repo_root).build(arches=("x86_64",), output_dir=root / "kits")
            with tarfile.open(built[0].archive_path, "r:gz") as tar:
                qs_member = tar.extractfile("QUICKSTART.md")
                assert qs_member is not None
                qs = qs_member.read().decode("utf-8")
                self.assertIn("--archive handback.tar.gz --output-dir", qs)
                self.assertIn("--experiment-id <EXP_ID>", qs)
                self.assertIn("inferbench api run-e2e", qs)
                self.assertNotIn("--bundle", qs)
                self.assertNotIn("--experiment-ids", qs)

    def test_web_ui_manual_add_node_and_register_validation(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        web_dir = repo_root / "inferbench" / "interfaces" / "web_ui"
        index_html = (web_dir / "index.html").read_text(encoding="utf-8")
        app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(web_dir.glob("app*.js")))

        self.assertIn('id="btn-open-add-node"', index_html)
        self.assertIn('id="btn-compose-add-node"', index_html)
        self.assertIn('id="add-node-dialog"', index_html)
        self.assertIn('id="add-node-form"', index_html)
        self.assertIn("/v1/nodes/register", app_js)
        self.assertIn("parseListeningPorts", app_js)

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td))
            created = svc.register_node(
                {
                    "node_id": "HG-238",
                    "host_ip": "10.10.20.238",
                    "hostname": None,
                    "agent_port": 8810,
                    "vendor": "hygon",
                    "arch": "x86_64",
                    "card_count": 8,
                    "capabilities": {"listening_ports": [30000, 30001]},
                }
            )
            self.assertEqual(created["node_id"], "HG-238")
            self.assertEqual(created["hostname"], "HG-238")
            self.assertEqual(created["capabilities"]["listening_ports"], [30000, 30001])

            for bad_payload in (
                {"node_id": "   ", "host_ip": "10.10.20.238"},
                {"node_id": "HG-239", "host_ip": ""},
                {"node_id": "HG-239", "host_ip": "10.10.20.239", "agent_port": 70000},
                {"node_id": "HG-239", "host_ip": "10.10.20.239", "card_count": -1},
            ):
                with self.assertRaises(ValueError):
                    svc.register_node(bad_payload)


if __name__ == "__main__":
    unittest.main()
