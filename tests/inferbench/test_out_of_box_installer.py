"""Regression tests for the unified offline installer and service controller."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIFIED = _REPO_ROOT / "deploy" / "install-inferbench.sh"
_CONTROL = _REPO_ROOT / "deploy" / "install-control.sh"
_AGENT = _REPO_ROOT / "deploy" / "bootstrap-agent.sh"
_SERVICE = _REPO_ROOT / "deploy" / "inferbench-service.sh"
_PORT_GUARD = _REPO_ROOT / "deploy" / "release_port_guard.py"
_DOCKER_SMOKE = _REPO_ROOT / ".github" / "scripts" / "verify_installer_docker.sh"


def _shell_function(text: str, name: str) -> str:
    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start) + 3
    return text[start:end]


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
        self.assertIn('restore_optional_file("control.env"', control)
        self.assertIn('restore_optional_file("dsh-client.env"', control)
        self.assertIn("os.replace(", control)
        self.assertIn("fsync_dir(", control)
        self.assertNotIn('rm -rf "$BIN_DIR"\n      mkdir -p "$BIN_DIR"', control)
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
        self.assertIn(
            'seed_agent_kits "$agent_kits_dir" "$INSTALLER_SOURCE_DIR"',
            control,
        )
        self.assertNotIn("INSTALLER_SOURCE_PATH", control)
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
            installer_x86 = src / "inferbench-installer-x86_64-20261222_230452.tar.gz"
            installer_arm = src / "inferbench-installer-aarch64-20261222_230452.tar.gz"
            agent_x86 = src / "inferbench-agent-x86_64-20261221_000000.tar.gz"
            agent_x86_new = src / "inferbench-agent-x86_64-20261222_230452.tar.gz"
            agent_arm = src / "inferbench-agent-aarch64-20261222_230452.tar.gz"
            control_arm = src / "inferbench-control-aarch64-20261222_230452.tar.gz"
            for path in (installer_x86, installer_arm, agent_x86, agent_x86_new, agent_arm, control_arm):
                path.write_bytes(path.name.encode("utf-8"))
            os.utime(agent_x86, (1_700_000_000, 1_700_000_000))
            os.utime(agent_x86_new, (1_700_000_100, 1_700_000_100))
            os.utime(agent_arm, (1_700_000_200, 1_700_000_200))
            helper = root / "seed.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + match.group(1)
                + '\nseed_agent_kits "$1" "$2"\n',
                encoding="utf-8",
            )
            for _ in range(2):
                result = subprocess.run(
                    ["bash", str(helper), str(kits), str(src)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in kits.iterdir()),
                sorted([agent_x86_new.name, agent_arm.name]),
            )
            self.assertEqual((kits / agent_x86_new.name).read_bytes(), agent_x86_new.read_bytes())
            self.assertEqual((kits / agent_arm.name).read_bytes(), agent_arm.read_bytes())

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
            installer_x86 = src / "inferbench-installer-x86_64-20261223.tar.gz"
            installer_arm = src / "inferbench-installer-aarch64-20261223.tar.gz"
            agent_x86 = src / "inferbench-agent-x86_64-20261224.tar.gz"
            agent_arm = src / "inferbench-agent-aarch64-20261224.tar.gz"
            control_arm = src / "inferbench-control-aarch64-20261224.tar.gz"
            for path in (installer_x86, installer_arm, agent_x86, agent_arm, control_arm):
                path.write_bytes(path.name.encode("utf-8"))
            helper = root / "seed.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + match.group(1)
                + '\nseed_agent_kits "$1" "$2"\n',
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(helper), str(kits), str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in kits.iterdir()),
                sorted([agent_x86.name, agent_arm.name]),
            )
            self.assertEqual((kits / agent_x86.name).read_bytes(), agent_x86.read_bytes())
            self.assertEqual((kits / agent_arm.name).read_bytes(), agent_arm.read_bytes())

    def test_control_installer_hint_and_unified_installer_use_tar_gz_seed(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        unified = _UNIFIED.read_text(encoding="utf-8")
        self.assertIn('if [[ "$KIT_BASE" == *.run ]]; then', control)
        self.assertIn(
            'INSTALLER_HINT="sudo bash deploy/install-inferbench.sh --kit-tar ./${KIT_BASE} --mode agent"',
            control,
        )
        self.assertNotIn('INFERBENCH_INSTALLER_PATH="${INFERBENCH_INSTALLER_PATH:-$KIT_TAR}"', unified)
        self.assertIn('INFERBENCH_INSTALLER_DIR="${INFERBENCH_INSTALLER_DIR:-$(dirname -- "$KIT_TAR")}"', unified)

    def test_control_snapshot_restore_is_atomic_and_fails_closed_on_missing_source(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        start = control.index("restore_control_snapshot_files() {")
        end = control.index("\nrestore_control_snapshot() {", start)
        restore_fn = control[start:end]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backup = root / "backup"
            state = root / "state"
            env_dir = root / "env"
            bin_dir = root / "bin"
            run_dir = root / "run"
            for directory in (backup / "bin", backup / "run", state, env_dir, bin_dir, run_dir):
                directory.mkdir(parents=True, exist_ok=True)
            (backup / "inferbench.db").write_bytes(b"backup-db")
            (backup / "telemetry.db").write_bytes(b"backup-telemetry")
            (backup / "users.json").write_bytes(b"backup-users")
            (backup / "control.env").write_text("INFERBENCH_CLUSTER_TOKEN=backup\n", encoding="utf-8")
            (backup / "dsh-client.env").write_text("INFERBENCH_CONTROL_URL=http://127.0.0.1:8800\n", encoding="utf-8")
            (backup / "inferbench-control.service").write_text("backup-unit\n", encoding="utf-8")
            (backup / "agent.env").write_text("INFERBENCH_NODE_ID=backup\n", encoding="utf-8")
            (backup / "bin" / "inferbench").write_text("backup-bin\n", encoding="utf-8")
            (backup / "bin" / "inferbench").chmod(0o755)
            (backup / "run" / "state").write_text("backup-run\n", encoding="utf-8")
            (state / "inferbench.db").write_bytes(b"new-db")
            (state / "inferbench.db-wal").write_bytes(b"stale-wal")
            (state / "telemetry.db-shm").write_bytes(b"stale-shm")
            (bin_dir / "inferbench").write_text("new-bin\n", encoding="utf-8")
            (run_dir / "state").write_text("new-run\n", encoding="utf-8")
            users = env_dir / "users.json"
            env_file = env_dir / "control.env"
            client_env = env_dir / "dsh-client.env"
            unit = env_dir / "inferbench-control.service"
            agent_env = env_dir / "agent.env"
            helper = root / "restore.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + restore_fn
                + f'''\nBACKUP_DIR={backup!s}\nSTATE_DIR={state!s}\nENV_DIR={env_dir!s}\n'''
                + f'''USERS_FILE={users!s}\nENV_FILE={env_file!s}\nCLIENT_ENV_FILE={client_env!s}\n'''
                + f'''UNIT_FILE={unit!s}\nBIN_DIR={bin_dir!s}\nRUN_DIR={run_dir!s}\nAGENT_ENV_PATH={agent_env!s}\n'''
                + "HAD_SQLITE_DB=1\nHAD_TELEMETRY_DB=1\nHAD_USERS_FILE=1\nHAD_ENV_FILE=1\n"
                + "HAD_CLIENT_ENV=1\nHAD_UNIT_FILE=1\nHAD_BIN_DIR=1\nHAD_RUN_DIR=1\nHAD_AGENT_ENV=1\n"
                + f'restore_control_snapshot_files "{sys.executable}"\n',
                encoding="utf-8",
            )
            result = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((state / "inferbench.db").read_bytes(), b"backup-db")
            self.assertEqual((state / "telemetry.db").read_bytes(), b"backup-telemetry")
            self.assertEqual(users.read_bytes(), b"backup-users")
            self.assertEqual(env_file.read_text(encoding="utf-8"), "INFERBENCH_CLUSTER_TOKEN=backup\n")
            self.assertFalse((state / "inferbench.db-wal").exists())
            self.assertFalse((state / "telemetry.db-shm").exists())
            self.assertEqual((bin_dir / "inferbench").read_text(encoding="utf-8"), "backup-bin\n")
            self.assertEqual((run_dir / "state").read_text(encoding="utf-8"), "backup-run\n")
            self.assertEqual(stat.S_IMODE((state / "inferbench.db").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(client_env.stat().st_mode), 0o644)

            # A damaged snapshot must fail before replacing the first live file.
            (state / "inferbench.db").write_bytes(b"live-sentinel")
            (backup / "control.env").unlink()
            failed = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("snapshot preflight failed", failed.stderr)
            self.assertEqual((state / "inferbench.db").read_bytes(), b"live-sentinel")

    def test_control_stop_fails_closed_while_old_pid_is_still_alive(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        stop_fn = _shell_function(control, "stop_existing_control")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            run_dir = root / "run"
            bin_dir.mkdir()
            run_dir.mkdir()
            service = bin_dir / "inferbench-service"
            service.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            service.chmod(0o755)
            (run_dir / "inferbench-control.manager").write_text("process\n", encoding="utf-8")
            sleeper = subprocess.Popen(["sleep", "30"])
            pid_file = run_dir / "inferbench-control.pid"
            pid_file.write_text(f"{sleeper.pid}\n", encoding="utf-8")
            helper = root / "stop.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + stop_fn
                + f"\nRUN_DIR={run_dir!s}\nBIN_DIR={bin_dir!s}\nstop_existing_control\n",
                encoding="utf-8",
            )
            try:
                failed = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("still running after stop", failed.stderr)
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)
            passed = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
            self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_control_stop_detects_live_pid_even_when_manager_deletes_pid_file(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        stop_fn = _shell_function(control, "stop_existing_control")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            run_dir = root / "run"
            bin_dir.mkdir()
            run_dir.mkdir()
            pid_file = run_dir / "inferbench-control.pid"
            service = bin_dir / "inferbench-service"
            # Mimic the real process manager: it unlinks its PID file even
            # when the old process is still alive.
            service.write_text(
                "#!/usr/bin/env bash\n" + f"rm -f '{pid_file}'\nexit 0\n",
                encoding="utf-8",
            )
            service.chmod(0o755)
            (run_dir / "inferbench-control.manager").write_text("process\n", encoding="utf-8")
            sleeper = subprocess.Popen(["sleep", "30"])
            pid_file.write_text(f"{sleeper.pid}\n", encoding="utf-8")
            helper = root / "stop.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + stop_fn
                + f"\nRUN_DIR={run_dir!s}\nBIN_DIR={bin_dir!s}\nstop_existing_control\n",
                encoding="utf-8",
            )
            try:
                failed = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("still running after stop", failed.stderr)
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)
            passed = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
            self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_control_stop_treats_zombie_pid_as_stopped(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        stop_fn = _shell_function(control, "stop_existing_control")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            run_dir = root / "run"
            bin_dir.mkdir()
            run_dir.mkdir()
            service = bin_dir / "inferbench-service"
            service.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            service.chmod(0o755)
            (run_dir / "inferbench-control.manager").write_text("process\n", encoding="utf-8")
            # A zombie has already closed its descriptors and SQLite locks.
            zombie = subprocess.Popen(["true"])
            try:
                pid_file = run_dir / "inferbench-control.pid"
                pid_file.write_text(f"{zombie.pid}\n", encoding="utf-8")
                helper = root / "stop.sh"
                helper.write_text(
                    "#!/usr/bin/env bash\nset -euo pipefail\n"
                    + stop_fn
                    + f"\nRUN_DIR={run_dir!s}\nBIN_DIR={bin_dir!s}\nstop_existing_control\n",
                    encoding="utf-8",
                )
                result = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                zombie.wait(timeout=5)

    def test_control_upgrade_plan_keeps_token_out_of_argv(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        helper_source = _shell_function(control, "env_read_value") + "\n" + _shell_function(
            control, "print_control_upgrade_plan"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_file = root / "control.env"
            env_file.write_text(
                "INFERBENCH_CLUSTER_TOKEN='super-secret-plan-token'\n",
                encoding="utf-8",
            )
            argv_log = root / "argv.txt"
            token_log = root / "token.txt"
            wrapper = root / "python-wrapper"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                + f'printf \'%s\\n\' "$@" > "{argv_log}"\n'
                + f'printf \'%s\' "$UPGRADE_PLAN_TOKEN" > "{token_log}"\n'
                + f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            helper = root / "plan.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + helper_source
                + f"\nENV_FILE={env_file!s}\nCONTROL_PORT=9\nprint_control_upgrade_plan '{wrapper}'\n",
                encoding="utf-8",
            )
            result = subprocess.run(["bash", str(helper)], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(token_log.read_text(encoding="utf-8"), "super-secret-plan-token")
            argv = argv_log.read_text(encoding="utf-8")
            self.assertEqual(argv.splitlines(), ["-", "9"])
            self.assertNotIn("super-secret-plan-token", argv)
            self.assertNotIn("super-secret-plan-token", result.stdout)

    def test_installers_isolate_runtime_imports_from_extracted_cwd(self) -> None:
        for script_path in (_CONTROL, _AGENT):
            script = script_path.read_text(encoding="utf-8")
            self.assertGreaterEqual(script.count("export PYTHONSAFEPATH=1"), 2)
        control = _CONTROL.read_text(encoding="utf-8")
        self.assertLess(
            control.index("export PYTHONSAFEPATH=1"),
            control.index("kit is missing the standalone inferbench package metadata"),
        )

    def test_control_upgrade_gate_uses_old_port_and_token(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        gate_fn = _shell_function(control, "control_upgrade_gate")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "run"
            run_dir.mkdir()
            (run_dir / "inferbench-control.pid").write_text("999999\n", encoding="utf-8")
            fakebin = root / "fakebin"
            fakebin.mkdir()
            systemctl = fakebin / "systemctl"
            systemctl.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "is-active" ]]; then exit 0; fi\n'
                "exit 0\n",
                encoding="utf-8",
            )
            systemctl.chmod(0o755)
            argv_log = root / "argv.txt"
            token_log = root / "token.txt"
            wrapper = root / "python-wrapper"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                + f'printf \'%s\\n\' "$@" > "{argv_log}"\n'
                + f'printf \'%s\' "$CONTROL_GATE_TOKEN" > "{token_log}"\n'
                + 'printf \'{"ready": true}\'\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            helper = root / "gate.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + gate_fn
                + f"\nRUN_DIR={run_dir!s}\nRUNTIME_PYTHON={wrapper!s}\n"
                + "CONTROL_PORT=9999\nCLUSTER_TOKEN=new-cluster-token\n"
                + "OLD_CONTROL_PORT=19000\nOLD_CLUSTER_TOKEN=old-cluster-token\n"
                + "FORCE_RESTART_RUNNING=0\ncontrol_upgrade_gate\n",
                encoding="utf-8",
            )
            env = {**os.environ, "PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}
            result = subprocess.run(
                ["bash", str(helper)], env=env, capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = argv_log.read_text(encoding="utf-8")
            self.assertIn("http://127.0.0.1:19000/v1/system/upgrade-readiness", argv)
            self.assertNotIn("9999", argv)
            self.assertEqual(token_log.read_text(encoding="utf-8"), "old-cluster-token")
            for secret in ("old-cluster-token", "new-cluster-token"):
                self.assertNotIn(secret, argv)
                self.assertNotIn(secret, result.stdout)
                self.assertNotIn(secret, result.stderr)

    def test_control_upgrade_gate_fails_closed_unless_forced(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        gate_fn = _shell_function(control, "control_upgrade_gate")

        class _BusyHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                body = json.dumps(
                    {"ready": False, "running_experiments": [{"experiment_id": "exp-1"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), _BusyHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                run_dir = root / "run"
                run_dir.mkdir()
                (run_dir / "inferbench-control.pid").write_text("999999\n", encoding="utf-8")
                fakebin = root / "fakebin"
                fakebin.mkdir()
                systemctl = fakebin / "systemctl"
                systemctl.write_text(
                    "#!/usr/bin/env bash\n"
                    'if [[ "${1:-}" == "is-active" ]]; then exit 0; fi\n'
                    "exit 0\n",
                    encoding="utf-8",
                )
                systemctl.chmod(0o755)
                helper = root / "gate.sh"
                helper.write_text(
                    "#!/usr/bin/env bash\nset -euo pipefail\n"
                    + gate_fn
                    + f"\nRUN_DIR={run_dir!s}\nRUNTIME_PYTHON={sys.executable!s}\n"
                    + f"CONTROL_PORT={port}\nCLUSTER_TOKEN=probe-token\n"
                    + f"OLD_CONTROL_PORT={port}\nOLD_CLUSTER_TOKEN=probe-token\n"
                    + 'FORCE_RESTART_RUNNING="${FORCE_RESTART_RUNNING:-0}"\n'
                    + "control_upgrade_gate\n",
                    encoding="utf-8",
                )
                env = {**os.environ, "PATH": f"{fakebin}:{os.environ.get('PATH', '')}"}
                failed = subprocess.run(
                    ["bash", str(helper)], env=env, capture_output=True, text=True, check=False
                )
                self.assertEqual(failed.returncode, 3, failed.stderr)
                self.assertIn("refuses to upgrade", failed.stderr)
                self.assertIn("running_experiments=1", failed.stderr)
                forced = subprocess.run(
                    ["bash", str(helper)],
                    env={**env, "FORCE_RESTART_RUNNING": "1"},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(forced.returncode, 0, forced.stderr)
                self.assertIn("--force-restart-running", forced.stderr)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_load_handoff_state_rejects_malformed_or_escaped_handoff(self) -> None:
        control = _CONTROL.read_text(encoding="utf-8")
        helper_source = (
            _shell_function(control, "handoff_get")
            + "\n"
            + _shell_function(control, "load_handoff_state")
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helper = root / "handoff.sh"
            helper.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + helper_source
                + '\nload_handoff_state "$1"\nprintf \'%s\' "$BACKUP_DIR"\n',
                encoding="utf-8",
            )
            escaped = root / "escaped.txt"
            escaped.write_text(
                "SCHEMA=1\n"
                "BACKUP_DIR=/tmp/attacker/pre-upgrade-1.6.0-20260101T000000Z\n"
                f"INSTALL_ROOT={root / 'install'}\n"
                f"STATE_DIR={root / 'state'}\n"
                f"CUR_LINK={root / 'install' / 'current'}\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(helper), str(escaped)], capture_output=True, text=True, check=False
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("refusing backup path outside", result.stderr)

            missing_state = root / "missing-state.txt"
            missing_state.write_text(
                "SCHEMA=1\n"
                "BACKUP_DIR=/backups/pre-upgrade-1.6.0-20260101T000000Z\n"
                f"INSTALL_ROOT={root / 'install'}\n"
                "STATE_DIR=\n"
                f"CUR_LINK={root / 'install' / 'current'}\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(helper), str(missing_state)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("malformed handoff file", result.stderr)

            state_dir = root / "state"
            valid = root / "valid.txt"
            backup = state_dir / "backups" / "pre-upgrade-1.6.0-20260101T000000Z"
            valid.write_text(
                "SCHEMA=1\n"
                f"BACKUP_DIR={backup}\n"
                f"INSTALL_ROOT={root / 'install'}\n"
                f"STATE_DIR={state_dir}\n"
                f"CUR_LINK={root / 'install' / 'current'}\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(helper), str(valid)], capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, str(backup))

if __name__ == "__main__":
    unittest.main()
