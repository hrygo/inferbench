"""Unit tests for SHA-256 self-extracting installer packaging and shell syntax."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.packaging.self_extract import build_self_extracting_installer

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_dummy_kit(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        data = b'{"kit": "inferbench-offline-kit"}\n'
        info = tarfile.TarInfo(name="kit_manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


class TestSelfExtractingInstaller(unittest.TestCase):
    def test_verify_only_passes_for_intact_and_fails_on_tampered_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_dummy_kit(root / "inferbench-offline-kit-x86_64.tar.gz")
            run_path = build_self_extracting_installer(kit, root / "inferbench-control.run", mode="control")

            self.assertTrue(os.stat(run_path).st_mode & stat.S_IXUSR)

            header_text = run_path.read_bytes().split(b"__INFERBENCH_PAYLOAD_BELOW__\n", 1)[0]
            syntax = subprocess.run(["bash", "-n"], input=header_text, capture_output=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", errors="replace"))

            ok = subprocess.run(["bash", str(run_path), "--verify-only"], capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("OK: payload SHA-256 verified", ok.stdout)

            tampered = root / "tampered.run"
            raw = bytearray(run_path.read_bytes())
            raw[-1] ^= 0xFF
            tampered.write_bytes(bytes(raw))
            bad = subprocess.run(["bash", str(tampered), "--verify-only"], capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("SHA-256 mismatch", bad.stderr)

    def test_rejects_invalid_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_dummy_kit(root / "kit.tar.gz")
            with self.assertRaises(ValueError):
                build_self_extracting_installer(kit, root / "bad.run", mode="unknown")

    def test_require_bundled_runtime_rejects_incomplete_kit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_dummy_kit(root / "no-runtime.tar.gz")
            with self.assertRaisesRegex(ValueError, "missing bundled runtime/bin/python3"):
                build_self_extracting_installer(
                    kit, root / "bad.run", mode="control", require_bundled_runtime=True
                )

    def test_installer_scripts_syntax_and_python_bin_flag(self) -> None:
        for script_rel in ("deploy/install-control.sh", "deploy/bootstrap-agent.sh"):
            script = _REPO_ROOT / script_rel
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{script_rel}: {res.stderr}")
            text = script.read_text(encoding="utf-8")
            self.assertIn("--python-bin", text)
            self.assertIn("sys.version_info[:2] == (3, 14)", text)


if __name__ == "__main__":
    unittest.main()
