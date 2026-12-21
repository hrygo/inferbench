"""Regression tests for the unified offline installer and service controller."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIFIED = _REPO_ROOT / "deploy" / "install-inferbench.sh"
_CONTROL = _REPO_ROOT / "deploy" / "install-control.sh"
_AGENT = _REPO_ROOT / "deploy" / "bootstrap-agent.sh"
_SERVICE = _REPO_ROOT / "deploy" / "inferbench-service.sh"


class TestUnifiedInstallerContract(unittest.TestCase):
    def _run_unified(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(_UNIFIED), *args],
            capture_output=True,
            text=True,
            check=False,
        )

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

    def test_service_controller_has_systemd_and_detached_process_backends(self) -> None:
        text = _SERVICE.read_text(encoding="utf-8")
        self.assertIn("systemctl \"$ACTION\" \"$UNIT\"", text)
        self.assertIn("nohup", text)
        self.assertIn("$PID_FILE", text)
        self.assertIn("journalctl", text)
        self.assertIn("logs", text)


if __name__ == "__main__":
    unittest.main()
