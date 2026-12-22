"""Wave 10 zero-friction EGM journey coverage across CLI, API, bootstrap and web UI."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.interfaces.control_api.service import ControlPlaneService


class TestWave10ZeroFrictionJourney(unittest.TestCase):
    def test_egm_journey_zero_friction_all_p0_p1_fixes(self) -> None:
        import contextlib
        import io
        import json
        import os

        from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
        from inferbench.application.presets import build_preset_spec
        from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node_ip = "203.0.113.234"
            loopback = "127.0.0.1"

            # P0-1: plan_experiment auto-resolves target_urls for remote (node.host_ip), local_agent (loopback), & listening_ports
            svc = ControlPlaneService(state_dir=root / "ctrl")
            svc.register_node(
                {
                    "node_id": "node-4",
                    "host_ip": node_ip,
                    "vendor": "hygon",
                    "capabilities": {"listening_ports": [8000, 8001]},
                }
            )
            remote_plan = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4", target_port=8000))
            self.assertEqual(remote_plan["plan"]["stages"][0]["target_urls"], [f"http://{node_ip}:8000"])

            local_plan = svc.plan_experiment(
                build_preset_spec(preset="ab", node_id="node-4", load_mode="local_agent", target_port=8001)
            )
            self.assertEqual(local_plan["plan"]["stages"][0]["target_urls"], [f"http://{loopback}:8001"])

            auto_multi = svc.plan_experiment(
                {"name": "Auto multi-port", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "ab"}]}
            )
            self.assertEqual(
                auto_multi["plan"]["stages"][0]["target_urls"],
                [f"http://{node_ip}:8000", f"http://{node_ip}:8001"],
            )

            # P0-2: long_context is registered & unknown httpx profile is rejected at plan time
            self.assertIn("long_context", BUILTIN_PROFILES)
            with self.assertRaises(ValueError):
                svc.plan_experiment(
                    {"name": "Bad profile", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "no_such_profile"}]}
                )

            # P0-3 & P1-3: install-control.sh supports --dsh-group & doctor detects unreadable env file
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            self.assertIn("--dsh-group", install_sh)
            self.assertIn("SUDO_USER", install_sh)
            locked_env = root / "locked.env"
            locked_env.write_text("INFERBENCH_CONTROL_URL=x\n", encoding="utf-8")
            os.chmod(locked_env, 0o000)
            try:
                old_url = os.environ.pop("INFERBENCH_CONTROL_URL", None)
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = cli_main(["doctor", "--env-file", str(locked_env)])
                    doc_res = json.loads(buf.getvalue())
                    env_chk = next(c for c in doc_res["checks"] if c["check"] == "client_env")
                    if os.geteuid() != 0:
                        self.assertEqual(rc, 1)
                        self.assertEqual(env_chk["status"], "FAIL")
                        self.assertFalse(env_chk["detail"]["env_file_readable"])
                        self.assertIn("chmod 644", env_chk["detail"]["remediation"])
                finally:
                    if old_url is not None:
                        os.environ["INFERBENCH_CONTROL_URL"] = old_url
            finally:
                os.chmod(locked_env, 0o600)

            # P0-4: run_e2e_unattended timeout -> in_progress + resume_cmd, then --resume-job-id finishes without re-confirming
            class _FakeResumeClient(ControlPlaneHttpClient):
                def __init__(self) -> None:
                    self.base_url = f"http://{node_ip}:8800"
                    self.cluster_token = "tok"
                    self.actor = "dsh_agent"
                    self.timeout_sec = 30.0
                    self.confirm_calls = 0
                    self.waits = 0

                def confirm_experiment(self, experiment_id: str, *, expected_version: int, idempotency_key: str) -> dict[str, Any]:
                    self.confirm_calls += 1
                    return {"experiment_id": experiment_id, "job_id": "job_res_1", "status": "running"}

                def get_job(self, job_id: str) -> dict[str, Any]:
                    return {"job_id": job_id, "status": "running"}

                def wait_job(self, job_id: str, *, max_wait: float = 90.0) -> dict[str, Any]:
                    import time

                    self.waits += 1
                    if self.waits == 1:
                        time.sleep(0.6)
                        return {"job_id": job_id, "status": "running"}
                    return {
                        "job_id": job_id,
                        "run_id": "run_res_1",
                        "status": "completed",
                        "run": {"run_id": "run_res_1", "summary": {"overall_verdict": "PASS"}},
                    }

                def create_export(self, payload: dict[str, Any], *, async_mode: bool = False) -> dict[str, Any]:
                    return {"export_id": "exp_res_1", "status": "completed", "filename": "resumed.tar.gz"}

                def download_export(self, export_id: str, output_path: Path) -> Path:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"ok")
                    return output_path

            rc_client = _FakeResumeClient()
            part1 = rc_client.run_e2e_unattended(
                experiment_id="exp_res",
                expected_version=1,
                idempotency_key="idem_res",
                output_dir=root / "hb",
                chunk_wait_sec=1.0,
                total_timeout_sec=0.5,
            )
            self.assertEqual(part1["status"], "in_progress")
            self.assertIn("--resume-job-id job_res_1", part1["resume_cmd"])
            self.assertEqual(rc_client.confirm_calls, 1)

            part2 = rc_client.run_e2e_unattended(
                experiment_id="exp_res",
                resume_job_id="job_res_1",
                output_dir=root / "hb",
                chunk_wait_sec=5.0,
                total_timeout_sec=10.0,
            )
            self.assertEqual(rc_client.confirm_calls, 1)  # never re-confirmed
            self.assertEqual(part2["status"], "completed")
            self.assertEqual(part2["overall_verdict"], "PASS")
            self.assertTrue(Path(part2["bundle_path"]).is_file())

            # P1-1 & P1-2: init-spec --target-url multi-endpoint & Web UI quick-plan/preflight controls
            multi_spec = root / "multi.json"
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "init-spec",
                        "--preset",
                        "ab",
                        "--node-id",
                        "node-4",
                        "--target-url",
                        f"http://{node_ip}:8000",
                        "--target-url",
                        f"http://{node_ip}:8001",
                        "--output",
                        str(multi_spec),
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(
                json.loads(multi_spec.read_text(encoding="utf-8"))["stages"][0]["target_urls"],
                [f"http://{node_ip}:8000", f"http://{node_ip}:8001"],
            )
            idx_html = (repo_root / "inferbench" / "interfaces" / "web_ui" / "index.html").read_text(encoding="utf-8")
            app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted((repo_root / "inferbench" / "interfaces" / "web_ui").glob("app*.js")))
            self.assertIn("btn-quick-plan", idx_html)
            self.assertIn("data-preflight", app_js)


if __name__ == "__main__":
    unittest.main()
