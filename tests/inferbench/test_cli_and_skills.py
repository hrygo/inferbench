"""WS-3C unit tests: unified `inferbench` CLI subcommands & DSH tool contract schema validation."""

from __future__ import annotations

import io
import json
import os
import shlex
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.cli.main import main as cli_main


class TestCliAndSkills(unittest.TestCase):
    def test_dsh_tool_contract_and_skill_exist_and_valid(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        contract_path = repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
        skill_path = repo_root / ".agents" / "skills" / "inferbench-operator" / "SKILL.md"
        self.assertTrue(contract_path.is_file())
        self.assertTrue(skill_path.is_file())

        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        tool_names = {t["name"] for t in contract["tools"]}
        self.assertEqual(
            tool_names,
            {
                "health",
                "get_me",
                "list_users",
                "create_user",
                "rotate_user_token",
                "disable_user",
                "enable_user",
                "delete_user",
                "list_nodes",
                "register_node",
                "probe_node_models",
                "collect_preflight",
                "get_bootstrap_command",
                "list_atoms",
                "compose_experiment",
                "list_experiments",
                "plan_experiment",
                "get_experiment",
                "confirm_experiment",
                "abort_experiment",
                "get_run",
                "get_run_environment",
                "get_run_telemetry",
                "get_observability_overview",
                "get_node_observability",
                "get_node_telemetry",
                "probe_node_processes",
                "list_observability_events",
                "start_node_sampler",
                "stop_node_sampler",
                "get_node_topology",
                "refresh_node_topology",
                "get_global_topology",
                "list_topology_changes",
                "refresh_all_topologies",
                "list_services",
                "get_service",
                "create_service",
                "update_service",
                "delete_service",
                "sync_services",
                "rediscover_service",
                "get_job",
                "wait_job",
                "create_export",
                "get_export",
                "download_export",
                "import_snapshot",
                "create_study",
                "aggregate_study",
                "list_studies",
                "get_study",
                "patch_study",
                "validate_study",
                "preflight_study_arm",
                "confirm_study",
                "resume_study",
                "retry_study_arm",
                "skip_study_arm",
                "abort_study",
                "record_study_waiver",
                "list_study_waivers",
                "get_study_scorecard",
                "select_study_winner",
                "assemble_study_finals",
                "start_study_s4",
                "promote_study",
                "rollback_study",
                "get_study_arm_trace",
                "plan_agent_upgrades",
                "create_upgrade_rollout",
                "list_upgrade_rollouts",
                "get_upgrade_rollout",
                "upgrade_rollout_action",
                "get_upgrade_readiness",
                "list_installer_packages",
                "upload_installer_package",
                "start_platform_upgrade",
                "get_platform_upgrade_status",
                "preview_fleet_export",
                "create_fleet_export",
                "get_fleet_export",
                "download_fleet_export",
                "offline_import_auto",
                "import_offline_snapshot",
                "list_offline_snapshots",
                "compare_offline_snapshots",
                "get_offline_snapshot",
                "update_offline_snapshot",
                "delete_offline_snapshot",
                "get_offline_overview",
                "list_offline_nodes",
                "get_offline_node_observability",
                "get_offline_node_telemetry",
                "list_offline_services",
                "get_offline_service",
                "get_offline_service_telemetry",
                "get_offline_global_topology",
                "list_offline_topology_changes",
                "get_offline_node_topology",
                "list_offline_events",
                "list_offline_linked_experiments",
            },
        )
        deploy_tool_names = {t["name"] for t in contract.get("node_deploy_tools", [])}
        self.assertEqual(
            deploy_tool_names,
            {
                "list_agent_packages",
                "upload_agent_package",
                "test_node_ssh",
                "deploy_node_agent",
                "get_node_agent_deploy",
                "cancel_node_agent_deploy",
                "create_enrollment_code",
                "list_enrollment_codes",
                "revoke_enrollment_code",
                "delete_node",
            },
        )
        self.assertEqual(contract.get("cli_wrapper"), "inferbench api <action>")

    def test_new_agent_first_api_subcommands_and_ssh_password_hygiene(self) -> None:
        parser = build_parser()
        # Plain --ssh-password must never exist in CLI argv surface.
        with self.assertRaises(SystemExit):
            parser.parse_args(
                ["api", "ssh-test", "--ssh-host", "127.0.0.1", "--ssh-user", "root", "--ssh-password", "leak"]
            )

        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "inferbench-agent-x86_64.run"
            pkg.write_bytes(b"fake-run")
            pw_file = Path(td) / "ssh.pass"
            pw_file.write_text("s3cr3t\n", encoding="utf-8")

            fake = mock.MagicMock()
            fake.base_url = "http://127.0.0.1:8800"
            fake.list_agent_packages.return_value = {"packages": []}
            fake.upload_agent_package.return_value = {"ok": True}
            fake.test_node_ssh.return_value = {"ok": True, "is_root": True}
            fake.deploy_node_agent.return_value = {"deploy_id": "dep-1", "status": "running"}
            fake.wait_node_agent_deploy.return_value = {"deploy_id": "dep-1", "status": "installed", "agent_verified": True}
            fake.get_node_agent_deploy.return_value = {"deploy_id": "dep-1", "status": "installed"}
            fake.cancel_node_agent_deploy.return_value = {"deploy_id": "dep-1", "status": "cancelled"}
            fake.create_enrollment_code.return_value = {"code_id": "ec-1", "code": "enroll-xxx"}
            fake.list_enrollment_codes.return_value = {"codes": []}
            fake.revoke_enrollment_code.return_value = {"code_id": "ec-1", "revoked": True}
            fake.get_upgrade_readiness.return_value = {"ready": True}
            fake.list_installer_packages.return_value = {"packages": []}
            fake.upload_installer_package.return_value = {"filename": "inferbench-installer-x86_64-1.7.0.tar.gz"}
            fake.start_platform_upgrade.return_value = {"upgrade_id": "plat-1", "status": "running"}
            fake.get_platform_upgrade_status.return_value = {"upgrade_id": "plat-1", "status": "succeeded"}
            fake.delete_node.return_value = {"deleted": True}
            fake.start_node_sampler.return_value = {"running": True}
            fake.stop_node_sampler.return_value = {"running": False}
            fake.get_node_topology.return_value = {"node_id": "n1"}
            fake.refresh_node_topology.return_value = {"node_id": "n1", "refreshed": True}
            fake.get_global_topology.return_value = {"clusters": []}
            fake.list_topology_changes.return_value = {"events": []}
            fake.refresh_all_topologies.return_value = {"refreshed": 1}

            with (
                mock.patch("inferbench.interfaces.cli.control_client.ControlPlaneHttpClient", return_value=fake),
                mock.patch.dict(os.environ, {"INFERBENCH_SSH_PASSWORD": ""}, clear=False),
            ):
                # No password is valid: it means key-based SSH authentication.
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        cli_main(["api", "ssh-test", "--ssh-host", "127.0.0.1", "--ssh-user", "root"]),
                        0,
                    )
                    self.assertEqual(
                        cli_main(["api", "deploy-agent", "--node-id", "n1", "--host-ip", "127.0.0.1", "--ssh-user", "root"]),
                        0,
                    )
                self.assertEqual(fake.test_node_ssh.call_args_list[0].args[0]["ssh_password"], "")
                self.assertEqual(fake.deploy_node_agent.call_args_list[0].args[0]["ssh_password"], "")

                # Explicitly empty password sources still fail closed.
                empty_file = Path(td) / "empty.pass"
                empty_file.write_text("", encoding="utf-8")
                self.assertEqual(
                    cli_main(
                        ["api", "ssh-test", "--ssh-host", "127.0.0.1", "--ssh-user", "root", "--ssh-password-file", str(empty_file)]
                    ),
                    2,
                )

                invocations = [
                    ["api", "agent-packages", "--arch", "x86_64"],
                    ["api", "upload-agent-package", "--file", str(pkg)],
                    ["api", "ssh-test", "--ssh-host", "127.0.0.1", "--ssh-user", "root", "--ssh-password-file", str(pw_file)],
                    [
                        "api",
                        "deploy-agent",
                        "--node-id",
                        "n1",
                        "--host-ip",
                        "127.0.0.1",
                        "--ssh-user",
                        "root",
                        "--target-control-url",
                        "http://192.0.2.50:8800",
                        "--ssh-password-file",
                        str(pw_file),
                        "--wait",
                    ],
                    ["api", "deploy-status", "--deploy-id", "dep-1"],
                    ["api", "deploy-cancel", "--deploy-id", "dep-1"],
                    ["api", "create-enrollment-code", "--ttl-hours", "12", "--max-uses", "3", "--note", "batch"],
                    ["api", "enrollment-codes", "--active-only"],
                    ["api", "revoke-enrollment-code", "--code-id", "ec-1"],
                    ["api", "upgrade-readiness"],
                    ["api", "installer-packages"],
                    ["api", "upload-installer-package", "--file", str(pkg)],
                    ["api", "platform-upgrade", "--package-filename", "inferbench-installer-x86_64-1.7.0.tar.gz"],
                    ["api", "platform-upgrade-status"],
                    ["api", "delete-node", "--node-id", "n1"],
                    ["api", "sampler-start", "--node-id", "n1", "--interval-sec", "2.5", "--metrics-url", "http://127.0.0.1:8000/metrics"],
                    ["api", "sampler-stop", "--node-id", "n1"],
                    ["api", "node-topology", "--node-id", "n1"],
                    ["api", "node-topology-refresh", "--node-id", "n1"],
                    ["api", "topology-global"],
                    ["api", "topology-changes", "--node-id", "n1", "--limit", "10"],
                    ["api", "topology-refresh-all"],
                ]
                for argv in invocations:
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(cli_main(argv), 0, argv)

                with mock.patch("sys.stdin", io.StringIO("stdin-secret\n")), redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        cli_main(["api", "ssh-test", "--ssh-host", "127.0.0.1", "--ssh-user", "root", "--ssh-password-stdin"]),
                        0,
                    )

            fake.upload_agent_package.assert_called_once()
            self.assertEqual(fake.test_node_ssh.call_args_list[0].args[0]["ssh_password"], "")
            self.assertEqual(fake.test_node_ssh.call_args_list[1].args[0]["ssh_password"], "s3cr3t")
            self.assertEqual(fake.test_node_ssh.call_args_list[2].args[0]["ssh_password"], "stdin-secret")
            deploy_payload = fake.deploy_node_agent.call_args.args[0]
            self.assertEqual(deploy_payload["control_url"], "http://192.0.2.50:8800")
            self.assertEqual(deploy_payload["arch"], "x86_64")
            self.assertEqual(fake.deploy_node_agent.call_args_list[0].args[0]["ssh_password"], "")
            self.assertEqual(fake.deploy_node_agent.call_args_list[1].args[0]["ssh_password"], "s3cr3t")
            fake.wait_node_agent_deploy.assert_called_once_with("dep-1", max_wait=90.0)
            fake.start_node_sampler.assert_called_once_with("n1", interval_sec=2.5, metrics_urls=("http://127.0.0.1:8000/metrics",))
            fake.stop_node_sampler.assert_called_once_with("n1")
            fake.list_topology_changes.assert_called_once_with(node_id="n1", limit=10)

    def test_cli_nodes_plan_export_analyze_and_build_kit(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"

            node_json = root / "node.json"
            node_json.write_text(
                json.dumps({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["nodes", "--state-dir", str(state_dir), "--register-json", str(node_json)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["node_id"], "node-4")

            spec_json = root / "plan.json"
            spec_json.write_text(
                json.dumps(
                    {
                        "name": "CLI Plan Test",
                        "stages": [{"stage_name": "s1_ab", "node_id": "node-4", "profile": "ab"}],
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["plan", "--state-dir", str(state_dir), "--spec-json", str(spec_json)])
            self.assertEqual(rc, 0)
            plan_out = json.loads(buf.getvalue())
            exp_id = plan_out["experiment"]["experiment_id"]
            plan_id = plan_out["plan"]["plan_id"]

            # Seed one completed run so PR #156's empty-filter export guard accepts this experiment.
            from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
            from inferbench.domain.models import ExperimentStatus, LoadGenEngine, LoadMode, Run

            repo = SqliteExperimentRepo(state_dir / "inferbench.db")
            repo.create_run(
                Run(
                    run_id="run_cli_test_01",
                    experiment_id=exp_id,
                    plan_id=plan_id,
                    idempotency_key="idem-cli-test-01",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    status=ExperimentStatus.COMPLETED,
                    started_at="2026-12-26T00:00:00+00:00",
                    ended_at="2026-12-26T00:01:00+00:00",
                )
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["export", "--state-dir", str(state_dir), "--experiment-id", exp_id])
            self.assertEqual(rc, 0)
            export_out = json.loads(buf.getvalue())
            archive_path = Path(export_out["archive_path"])
            self.assertTrue(archive_path.is_file())

            out_dir = root / "analysis_out"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "analyze",
                        "--archive",
                        str(archive_path),
                        "--output-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "closed_loop_report.md").is_file())

            kit_out_dir = root / "dist"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "build-kit",
                        "--repo-root",
                        str(repo_root),
                        "--output-dir",
                        str(kit_out_dir),
                        "--arch",
                        "x86_64",
                        "--source-only",
                    ]
                )
            self.assertEqual(rc, 0)
            kit_info = json.loads(buf.getvalue())
            self.assertTrue(Path(kit_info["artifacts"][0]["archive"]).is_file())

    def test_systemd_service_templates_parse_with_cli_and_env_fallbacks(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        control_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-control.service.tmpl").read_text(encoding="utf-8")
        agent_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-agent.service.tmpl").read_text(encoding="utf-8")

        control_rendered = (
            control_tmpl.replace("__INSTALL_ROOT__", "/opt/inferbench")
            .replace("__STATE_DIR__", "/data/inferbench")
            .replace("__CONTROL_PORT__", "8801")
            .replace("__PYTHON_BIN__", "/opt/inferbench/current/runtime/bin/python3")
            .replace("__ENV_FILE__", "/etc/inferbench/control.env")
            .replace("__CLUSTER_TOKEN__", "tok")
        )
        self.assertNotIn("__", control_rendered)
        control_exec = next(line.split("=", 1)[1] for line in control_rendered.splitlines() if line.startswith("ExecStart="))
        control_argv = shlex.split(control_exec)
        control_args = build_parser().parse_args(control_argv[control_argv.index("inferbench.interfaces.cli.main") + 1 :])
        self.assertEqual(control_args.state_dir, "/data/inferbench")
        self.assertEqual(control_args.port, 8801)

        agent_rendered = (
            agent_tmpl.replace("__INSTALL_ROOT__", "/opt/inferbench")
            .replace("__NODE_ID__", "NODE-6")
            .replace("__VENDOR__", "ascend")
            .replace("__AGENT_PORT__", "8811")
            .replace("__CONTROL_URL__", "http://localhost:8800")
            .replace("__WORK_DIR__", "/var/lib/inferbench-agent")
            .replace("__PYTHON_BIN__", "/opt/inferbench/current/runtime/bin/python3")
            .replace("__ENV_FILE__", "/etc/inferbench/agent.env")
            .replace("__CLUSTER_TOKEN__", "tok")
        )
        self.assertNotIn("__", agent_rendered)
        agent_exec = next(line.split("=", 1)[1] for line in agent_rendered.splitlines() if line.startswith("ExecStart="))
        agent_argv = shlex.split(agent_exec)
        agent_args = build_parser().parse_args(agent_argv[agent_argv.index("inferbench.interfaces.cli.main") + 1 :])
        self.assertEqual(agent_args.node_id, "NODE-6")
        self.assertEqual(agent_args.vendor, "ascend")
        self.assertEqual(agent_args.port, 8811)

        with mock.patch.dict(
            os.environ,
            {
                "INFERBENCH_STATE_DIR": "/srv/state",
                "INFERBENCH_CONTROL_PORT": "9800",
                "INFERBENCH_NODE_ID": "NODE-4",
                "INFERBENCH_VENDOR": "ascend",
                "INFERBENCH_AGENT_PORT": "9810",
            },
        ):
            env_ctrl = build_parser().parse_args(["control"])
            self.assertEqual(env_ctrl.state_dir, "/srv/state")
            self.assertEqual(env_ctrl.port, 9800)
            env_agent = build_parser().parse_args(["agent"])
            self.assertEqual(env_agent.node_id, "NODE-4")
            self.assertEqual(env_agent.vendor, "ascend")
            self.assertEqual(env_agent.port, 9810)

        with mock.patch.dict(
            os.environ,
            {"INFERBENCH_WORK_DIR": "/srv/inferbench-agent/work"},
        ):
            env_agent_work = build_parser().parse_args(["agent"])
            self.assertEqual(env_agent_work.work_dir, "/srv/inferbench-agent/work")

        with mock.patch.dict(os.environ, {"INFERBENCH_ALLOW_REMOTE_METRICS_URLS": ""}):
            self.assertFalse(build_parser().parse_args(["agent"]).allow_remote_metrics_urls)
        with mock.patch.dict(os.environ, {"INFERBENCH_ALLOW_REMOTE_METRICS_URLS": "1"}):
            self.assertTrue(build_parser().parse_args(["agent"]).allow_remote_metrics_urls)

        with mock.patch.dict(
            os.environ,
            {"INFERBENCH_STATE_DIR": "", "PROJECT_VAR_DIR": "/tmp/inferbench-runtime"},
        ):
            project_ctrl = build_parser().parse_args(["control"])
            self.assertEqual(project_ctrl.state_dir, "/tmp/inferbench-runtime/inferbench")
            project_kit = build_parser().parse_args(["build-kit", "--source-only"])
            self.assertEqual(project_kit.output_dir, "/tmp/inferbench-runtime/dist")
            project_e2e = build_parser().parse_args(
                ["api", "run-e2e", "--experiment-id", "exp-001"]
            )
            self.assertEqual(project_e2e.output_dir, "/tmp/inferbench-runtime/handback")

        with mock.patch.dict(
            os.environ,
            {
                "INFERBENCH_CONTROL_PORT": "tcp://203.0.113.159:8800",
                "INFERBENCH_AGENT_PORT": "tcp://203.0.113.160:8810",
            },
        ):
            k8s_ctrl = build_parser().parse_args(["control"])
            self.assertEqual(k8s_ctrl.port, 8800)
            k8s_agent = build_parser().parse_args(["agent"])
            self.assertEqual(k8s_agent.port, 8810)


if __name__ == "__main__":
    unittest.main()
