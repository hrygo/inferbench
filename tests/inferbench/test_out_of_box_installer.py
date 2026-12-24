"""Regression tests for the unified offline installer and service controller."""

from __future__ import annotations

import importlib.util
import io
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIFIED = _REPO_ROOT / "deploy" / "install-inferbench.sh"
_CONTROL = _REPO_ROOT / "deploy" / "install-control.sh"
_AGENT = _REPO_ROOT / "deploy" / "bootstrap-agent.sh"
_SERVICE = _REPO_ROOT / "deploy" / "inferbench-service.sh"
_PORT_GUARD = _REPO_ROOT / "deploy" / "release_port_guard.py"
_DOCKER_SMOKE = _REPO_ROOT / ".github" / "scripts" / "verify_installer_docker.sh"


def _load_port_guard():
    spec = importlib.util.spec_from_file_location("inferbench_release_port_guard_test", _PORT_GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestUnifiedInstallerContract(unittest.TestCase):
    def _run_unified(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(_UNIFIED), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_token_stdin_accepts_piped_token_without_argv_or_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td) / "placeholder.tar.gz"
            kit.write_bytes(b"not-a-real-kit")
            agent = subprocess.run(
                [
                    "bash",
                    str(_AGENT),
                    "--allow-non-root",
                    "--control-url",
                    "http://127.0.0.1:8800",
                    "--kit-tar",
                    str(kit),
                    "--port",
                    "99999",
                    "--token-stdin",
                ],
                input="admin-token\n",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(agent.returncode, 2)
            self.assertIn("--port must be an integer", agent.stderr)
            self.assertNotIn("admin-token", agent.stderr)

            unified = subprocess.run(
                [
                    "bash",
                    str(_UNIFIED),
                    "--allow-non-root",
                    "--kit-tar",
                    str(kit),
                    "--mode",
                    "agent",
                    "--control-url",
                    "http://127.0.0.1:8800",
                    "--agent-port",
                    "99999",
                    "--token-stdin",
                ],
                input="admin-token\n",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(unified.returncode, 2)
            self.assertIn("--agent-port must be an integer", unified.stderr)
            self.assertNotIn("admin-token", unified.stderr)

            conflict = subprocess.run(
                ["bash", str(_AGENT), "--allow-non-root", "--token", "x", "--token-stdin"],
                input="admin-token\n",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(conflict.returncode, 2)
            self.assertIn("mutually exclusive", conflict.stderr)

            empty = subprocess.run(
                ["bash", str(_AGENT), "--allow-non-root", "--token-stdin"],
                input="   \n",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(empty.returncode, 2)
            self.assertIn("--token-stdin requires a token line on stdin", empty.stderr)

    def test_agent_mode_requires_control_url_and_token_before_extracting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td) / "placeholder.tar.gz"
            kit.write_bytes(b"not-a-real-kit")

            missing_url = self._run_unified("--kit-tar", str(kit), "--mode", "agent")
            self.assertEqual(missing_url.returncode, 2)
            self.assertIn("--control-url is required", missing_url.stderr)

            missing_token = self._run_unified(
                "--kit-tar",
                str(kit),
                "--mode",
                "agent",
                "--control-url",
                "http://127.0.0.1:8800",
            )
            self.assertEqual(missing_token.returncode, 2)
            self.assertIn("--token", missing_token.stderr)

    def test_all_mode_rejects_port_collision_before_extracting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td) / "placeholder.tar.gz"
            kit.write_bytes(b"not-a-real-kit")
            result = self._run_unified(
                "--kit-tar",
                str(kit),
                "--mode",
                "all",
                "--control-port",
                "9900",
                "--agent-port",
                "9900",
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("must differ", result.stderr)

    def test_unified_installer_verifies_registration_and_supports_process_mode(self) -> None:
        text = _UNIFIED.read_text(encoding="utf-8")
        self.assertIn("--mode all", text)
        self.assertIn("/v1/nodes", text)
        self.assertIn("wait_for_node", text)
        self.assertIn("--service-manager", text)
        self.assertIn("control_plane", text)

    def test_unified_installer_reports_progress_around_extract_and_delegate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = root / "kit.tar.gz"
            child = b"#!/usr/bin/env bash\necho FAKE_CONTROL_CHILD\n"
            with tarfile.open(kit, "w:gz") as tar:
                for name in (
                    "deploy/install-control.sh",
                    "deploy/bootstrap-agent.sh",
                    "deploy/inferbench-service.sh",
                    "deploy/release_port_guard.py",
                ):
                    info = tarfile.TarInfo(name=name)
                    info.size = len(child)
                    info.mode = 0o755
                    tar.addfile(info, io.BytesIO(child))
            result = self._run_unified(
                "--kit-tar",
                str(kit),
                "--mode",
                "control",
                "--install-root",
                str(root / "install"),
                "--env-dir",
                str(root / "env"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("InferBench installer (mode=control", result.stdout)
            self.assertIn("Extracting installer support files", result.stdout)
            self.assertIn("OK: installer support files extracted", result.stdout)
            self.assertIn("Installing control plane", result.stdout)
            self.assertIn("FAKE_CONTROL_CHILD", result.stdout)
            self.assertLess(
                result.stdout.index("Extracting installer support files"),
                result.stdout.index("FAKE_CONTROL_CHILD"),
            )

    def test_role_installers_report_extract_validation_start_and_health_wait(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        agent = _AGENT.read_text(encoding="utf-8")
        for text, role, service in (
            (control, "control", "control plane"),
            (agent, "agent", "agent"),
        ):
            self.assertIn(f"==> [{role}] Extracting runtime and application files", text)
            self.assertIn(f"OK: [{role}] release files extracted", text)
            self.assertIn("Verifying Python runtime, dependencies, and toolchains", text)
            self.assertIn(f"OK: [{role}] runtime and dependencies verified", text)
            self.assertIn("Waiting up to 60s", text)
            self.assertIn(f"still waiting for {service} health", text)
            # Bash's `_` special variable is overwritten by command arguments, so
            # arithmetic progress checks must use a dedicated loop variable.
            self.assertIn("for attempt in $(seq 1 30); do", text)
            self.assertNotIn("(( _ %", text)

    def test_role_installers_have_process_fallback_and_full_rollback_state(self) -> None:
        for path in (_CONTROL, _AGENT):
            text = path.read_text(encoding="utf-8")
            self.assertIn("process", text)
            self.assertIn("/run/systemd/system", text)
            self.assertIn("inferbench-service", text)
            self.assertIn("RESTORED_MANAGER", text)
            self.assertNotIn("systemctl enable --now", text)
        self.assertIn('printf \'%s\\n\' "systemd" > "${RUN_DIR}/inferbench-control.manager"', _CONTROL.read_text(encoding="utf-8"))
        self.assertIn('printf \'%s\\n\' "systemd" > "${RUN_DIR}/inferbench-agent.manager"', _AGENT.read_text(encoding="utf-8"))

    def test_agent_unit_path_includes_hygon_driver_directories(self) -> None:
        unit = (
            _REPO_ROOT / "deploy" / "systemd" / "inferbench-agent.service.tmpl"
        ).read_text(encoding="utf-8")
        path_line = next(line for line in unit.splitlines() if line.startswith("Environment=PATH="))
        self.assertTrue(path_line.startswith("Environment=PATH=/usr/local/hyhal/bin:"))
        for directory in ("/opt/hyhal/bin", "/opt/dtk/bin"):
            self.assertIn(directory, path_line)

    def test_atomic_release_publish_and_rollback_preserve_previous_install(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        agent = _AGENT.read_text(encoding="utf-8")
        for text in (control, agent):
            self.assertIn('mktemp -d "${RELEASES_DIR}/.${VERSION}.stage.XXXXXX"', text)
            self.assertIn('mv -T "$REL_DIR" "$FINAL_REL_DIR"', text)
            self.assertIn('if [[ "$REL_DIR" != "$PREV_TARGET" ]]; then rm -rf "$REL_DIR"; fi', text)
            self.assertIn('RUNTIME_PYTHON="$RUNTIME_PYTHON_EXEC"', text)
            self.assertIn("release_port_guard.py", text)
            self.assertIn("--require-owner", text)
        self.assertIn('cp -p "${BACKUP_DIR}/control.env" "$ENV_FILE"', control)
        self.assertIn('cp -p "${BACKUP_DIR}/dsh-client.env" "$CLIENT_ENV_FILE"', control)
        self.assertIn('chgrp "$DSH_GROUP"', control)
        self.assertNotIn('chgrp "$DSH_GROUP" "${CLIENT_ENV_FILE}.tmp.$$" 2>/dev/null || true', control)

    def test_unified_installer_handles_mode_order_baseline_and_port_guard(self) -> None:
        text = _UNIFIED.read_text(encoding="utf-8")
        self.assertIn('PORT_ALIAS="$2"', text)
        self.assertIn('if [[ "$MODE" == "agent" ]]; then AGENT_PORT="$PORT_ALIAS"', text)
        self.assertIn("deploy/release_port_guard.py", text)
        self.assertIn("capture_node_observation", text)
        self.assertIn("baseline_seen", text)
        self.assertIn("first_live_seen", text)
        self.assertIn("--token-file", text)
        self.assertIn('doctor --token-file "$TOKEN_SOURCE"', text)

    def test_bootstrap_accepts_unified_mode_flag_only_for_agent(self) -> None:
        text = _AGENT.read_text(encoding="utf-8")
        self.assertIn("--mode)", text)
        self.assertIn('bootstrap-agent.sh only supports --mode agent', text)
        self.assertIn("--token-file", text)

    def test_bootstrap_agent_writes_client_env_with_group_and_rollback(self) -> None:
        agent = _AGENT.read_text(encoding="utf-8")
        unified = _UNIFIED.read_text(encoding="utf-8")
        for token in (
            "CLIENT_ENV_FILE=\"${ENV_DIR}/dsh-client.env\"",
            "HAD_CLIENT_ENV=0",
            'cp -p "${BACKUP_DIR}/dsh-client.env" "$CLIENT_ENV_FILE"',
            'rm -f "$CLIENT_ENV_FILE"',
            "INFERBENCH_SKILLS_DIR=",
            "INFERBENCH_ENV_FILE=",
            'chmod 644 "$CLIENT_ENV_TMP"',
            'chgrp "$DSH_GROUP" "$CLIENT_ENV_TMP"',
            "--dsh-group) require_arg",
        ):
            self.assertIn(token, agent)
        self.assertIn('args+=(--dsh-group "$DSH_GROUP")', unified)

    def test_client_env_never_contains_admin_cluster_token(self) -> None:
        for path in (_CONTROL, _AGENT):
            text = path.read_text(encoding="utf-8")
            start = text.find("printf 'PATH=%s:${PATH}\\n' \"$BIN_DIR\"")
            self.assertNotEqual(start, -1, path)
            end = text.find("} >", start)
            self.assertNotEqual(end, -1, path)
            block = text[start:end]
            self.assertIn("INFERBENCH_CONTROL_URL=", block)
            self.assertIn("INFERBENCH_SKILLS_DIR=", block)
            self.assertNotIn("INFERBENCH_CLUSTER_TOKEN", block)

    def test_docker_smoke_uses_service_env_not_shared_client_env_for_admin(self) -> None:
        smoke = _DOCKER_SMOKE.read_text(encoding="utf-8")
        self.assertNotIn("/etc/inferbench/dsh-client.env", smoke)
        self.assertIn("/etc/inferbench/control.env", smoke)
        self.assertIn("/etc/inferbench/agent.env", smoke)
        self.assertIn("set -a; . /etc/inferbench/control.env; set +a", smoke)

    def test_port_guard_requires_owned_socket_module_and_install_root(self) -> None:
        guard = _load_port_guard()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            release = root / "releases" / "v1"
            release.mkdir(parents=True)
            current = root / "current"
            current.symlink_to(release)
            argv = ["/opt/runtime/bin/python3", "-m", "inferbench.interfaces.cli.main", "control"]
            env = {
                "PYTHONPATH": f"{current}:{current / 'pydeps'}",
                "INFERBENCH_CONTROL_PORT": "8800",
            }
            with (
                mock.patch.object(guard, "_pid_owns_socket", return_value=True),
                mock.patch.object(guard, "_cmdline", return_value=argv),
                mock.patch.object(guard, "_parse_proc_env", return_value=env),
            ):
                self.assertTrue(
                    guard._verify_managed_pid(
                        1234,
                        port=8800,
                        service="control",
                        install_root=str(root),
                        inodes={"101"},
                    )
                )
                self.assertFalse(
                    guard._verify_managed_pid(
                        1234,
                        port=8801,
                        service="control",
                        install_root=str(root),
                        inodes={"101"},
                    )
                )
                self.assertFalse(
                    guard._verify_managed_pid(
                        1234,
                        port=8800,
                        service="agent",
                        install_root=str(root),
                        inodes={"101"},
                    )
                )
            with (
                mock.patch.object(guard, "_pid_owns_socket", return_value=True),
                mock.patch.object(guard, "_cmdline", return_value=argv),
                mock.patch.object(
                    guard,
                    "_parse_proc_env",
                    return_value={"PYTHONPATH": str(root / "other")},
                ),
            ):
                self.assertFalse(
                    guard._verify_managed_pid(
                        1234,
                        port=8800,
                        service="control",
                        install_root=str(root),
                        inodes={"101"},
                    )
                )

    def test_port_guard_fails_closed_without_listener_and_accepts_verified_owner(self) -> None:
        guard = _load_port_guard()
        with mock.patch.object(guard, "_listener_inodes", return_value=set()):
            self.assertEqual(
                guard.main(
                    [
                        "--port",
                        "8800",
                        "--service",
                        "control",
                        "--install-root",
                        "/tmp/inferbench",
                        "--require-owner",
                    ]
                ),
                1,
            )
        with (
            mock.patch.object(guard, "_listener_inodes", return_value={"101"}),
            mock.patch.object(guard, "_verify_managed_pid", return_value=True) as verify,
        ):
            self.assertEqual(
                guard.main(
                    [
                        "--port",
                        "8800",
                        "--service",
                        "control",
                        "--install-root",
                        "/tmp/inferbench",
                        "--pid",
                        "1234",
                        "--require-owner",
                    ]
                ),
                0,
            )
            verify.assert_called_once()

    def test_service_controller_has_systemd_and_detached_process_backends(self) -> None:
        text = _SERVICE.read_text(encoding="utf-8")
        self.assertIn("systemctl \"$ACTION\" \"$UNIT\"", text)
        self.assertIn("nohup", text)
        self.assertIn("$PID_FILE", text)
        self.assertIn("journalctl", text)
        self.assertIn("logs", text)
        self.assertIn('cd "${INSTALL_ROOT}/current"', text)

    def test_service_controller_does_not_report_zombie_process_as_running(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            run_dir = root / "run"
            bin_dir.mkdir()
            run_dir.mkdir()
            service = bin_dir / "inferbench-service"
            shutil.copyfile(_SERVICE, service)
            service.chmod(service.stat().st_mode | stat.S_IXUSR)
            (run_dir / "inferbench-control.manager").write_text("process\n", encoding="utf-8")
            (run_dir / "inferbench-control.env-path").write_text("/dev/null\n", encoding="utf-8")

            child = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
            try:
                (run_dir / "inferbench-control.pid").write_text(f"{child.pid}\n", encoding="utf-8")
                proc = subprocess.run(
                    [str(service), "control", "status"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 3, proc.stderr)
                self.assertIn("stopped", proc.stdout)
            finally:
                child.wait(timeout=5)

    def test_control_installer_seeds_agent_kits_and_persists_env(self) -> None:
        import os
        import re

        control = _CONTROL.read_text(encoding="utf-8")
        self.assertIn(
            'printf \'INFERBENCH_AGENT_PACKAGES_DIR="%s"\\n\' "$AGENT_KITS_DIR"',
            control,
        )
        self.assertIn('AGENT_KITS_DIR="${INSTALL_ROOT}/kits"', control)
        self.assertIn('seed_agent_kits "$AGENT_KITS_DIR"', control)
        match = re.search(
            r"^# >>> agent-kits-seeding\n(.*?)^# <<< agent-kits-seeding\n",
            control,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match)
        assert match is not None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            kits = root / "kits"
            src.mkdir()
            x86 = src / "inferbench-installer-x86_64-20261222_230452.run"
            arm_old = src / "inferbench-installer-aarch64-20261221_000000.run"
            arm = src / "inferbench-installer-aarch64-20261222_230452.run"
            agent_arm = src / "inferbench-agent-aarch64-20261222_230452.run"
            control_arm = src / "inferbench-control-aarch64-20261222_230452.run"
            for path in (x86, arm_old, arm, agent_arm, control_arm):
                path.write_bytes(path.name.encode("utf-8"))
            os.utime(arm_old, (1_700_000_000, 1_700_000_000))
            os.utime(arm, (1_700_000_100, 1_700_000_100))
            os.utime(agent_arm, (1_700_000_200, 1_700_000_200))
            helper = root / "seed.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + match.group(1)
                + '\nseed_agent_kits "$1" "$2" "$3"\n',
                encoding="utf-8",
            )
            for _ in range(2):
                result = subprocess.run(
                    ["bash", str(helper), str(kits), str(src), str(x86)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in kits.iterdir()),
                sorted([x86.name, arm.name]),
            )
            self.assertEqual((kits / x86.name).read_bytes(), x86.read_bytes())
            self.assertEqual((kits / arm.name).read_bytes(), arm.read_bytes())

    def test_control_installer_seeds_role_tar_gz_archives(self) -> None:
        import re

        control = _CONTROL.read_text(encoding="utf-8")
        match = re.search(
            r"^# >>> agent-kits-seeding\n(.*?)^# <<< agent-kits-seeding\n",
            control,
            re.MULTILINE | re.DOTALL,
        )
        assert match is not None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            kits = root / "kits"
            src.mkdir()
            x86 = src / "inferbench-installer-x86_64-20261223.tar.gz"
            arm = src / "inferbench-installer-aarch64-20261223.tar.gz"
            agent_arm = src / "inferbench-agent-aarch64-20261224.tar.gz"
            control_arm = src / "inferbench-control-aarch64-20261224.tar.gz"
            for path in (x86, arm, agent_arm, control_arm):
                path.write_bytes(path.name.encode("utf-8"))
            helper = root / "seed.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + match.group(1)
                + '\nseed_agent_kits "$1" "$2" "$3"\n',
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(helper), str(kits), str(src), ""],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in kits.iterdir()),
                sorted([x86.name, arm.name]),
            )
            self.assertEqual((kits / x86.name).read_bytes(), x86.read_bytes())
            self.assertEqual((kits / arm.name).read_bytes(), arm.read_bytes())

    def test_control_installer_hint_and_unified_installer_use_tar_gz_seed(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        unified = _UNIFIED.read_text(encoding="utf-8")
        self.assertIn('if [[ "$KIT_BASE" == *.run ]]; then', control)
        self.assertIn(
            'INSTALLER_HINT="sudo bash deploy/install-inferbench.sh --kit-tar ./${KIT_BASE} --mode agent"',
            control,
        )
        self.assertIn('INFERBENCH_INSTALLER_PATH="${INFERBENCH_INSTALLER_PATH:-$KIT_TAR}"', unified)
        self.assertIn('INFERBENCH_INSTALLER_DIR="${INFERBENCH_INSTALLER_DIR:-$(dirname -- "$KIT_TAR")}"', unified)

    def test_installers_isolate_runtime_imports_from_extracted_cwd(self) -> None:
        for script_path in (_CONTROL, _AGENT):
            script = script_path.read_text(encoding="utf-8")
            self.assertGreaterEqual(script.count("export PYTHONSAFEPATH=1"), 2)
        control = _CONTROL.read_text(encoding="utf-8")
        self.assertLess(
            control.index("export PYTHONSAFEPATH=1"),
            control.index("kit is missing the standalone inferbench package metadata"),
        )

if __name__ == "__main__":
    unittest.main()
