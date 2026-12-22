"""Unit tests for SHA-256 self-extracting installer packaging and shell syntax."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from inferbench.adapters.packaging import OfflineKitBuilder
from inferbench.adapters.packaging.self_extract import build_self_extracting_installer
from inferbench.interfaces.cli.main import main as cli_main

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_dummy_kit(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        data = b'{"kit": "inferbench-offline-kit"}\n'
        info = tarfile.TarInfo(name="kit_manifest.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


def _add_tar_file(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


def _make_bundled_kit(
    path: Path,
    script: str,
    *,
    runtime_mode: int = 0o755,
    script_name: str = "deploy/install-control.sh",
) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        _add_tar_file(tar, "kit_manifest.json", b'{"has_bundled_runtime": true}\n')
        _add_tar_file(tar, "runtime/bin/python3", b"#!/bin/sh\n", runtime_mode)
        _add_tar_file(tar, "pydeps/.keep", b"")
        _add_tar_file(tar, script_name, script.encode("utf-8"), 0o755)
    return path


def _prepare_fake_runtime(self, *, arch: str, target_dir: Path, **kwargs: object) -> Path:
    (target_dir / "bin").mkdir(parents=True, exist_ok=True)
    python = target_dir / "bin" / "python3"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    return target_dir


def _prepare_fake_dependencies(self, *, arch: str, target_dir: Path, **kwargs: object) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "placeholder.py").write_text("", encoding="utf-8")
    return target_dir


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
            self.assertIn("Preparing embedded offline payload", ok.stdout)
            self.assertIn("Verifying embedded payload SHA-256", ok.stdout)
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

    def test_require_bundled_runtime_rejects_non_executable_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_bundled_kit(
                root / "no-exec.tar.gz", "#!/usr/bin/env bash\n", runtime_mode=0o644
            )
            with self.assertRaisesRegex(ValueError, "not executable"):
                build_self_extracting_installer(
                    kit, root / "bad.run", mode="control", require_bundled_runtime=True
                )

    def test_require_bundled_runtime_rejects_missing_mode_installer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_bundled_kit(root / "missing-agent.tar.gz", "#!/bin/sh\n")
            with self.assertRaisesRegex(ValueError, "missing embedded installer deploy/bootstrap-agent.sh"):
                build_self_extracting_installer(
                    kit, root / "bad.run", mode="agent", require_bundled_runtime=True
                )

    def test_rejects_invalid_expected_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_dummy_kit(root / "kit.tar.gz")
            with self.assertRaisesRegex(ValueError, "Invalid SHA-256"):
                build_self_extracting_installer(
                    kit, root / "bad.run", expected_sha256="g" * 64
                )

    def test_run_executes_staged_installer_with_args_and_cleans_staging_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "printf '%s\\n' \"$@\" > \"$RECORD_FILE\"\n"
                "test \"$1\" = --kit-tar\n"
                "test -f \"$2\"\n"
            )
            kit = _make_bundled_kit(root / "kit.tar.gz", script)
            run_path = build_self_extracting_installer(
                kit,
                root / "inferbench-control.run",
                mode="control",
                require_bundled_runtime=True,
            )
            staging_root = root / "tmp"
            staging_root.mkdir()
            record = root / "args.txt"
            env = {**os.environ, "TMPDIR": str(staging_root), "RECORD_FILE": str(record)}
            result = subprocess.run(
                ["bash", str(run_path), "--port", "8800"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = record.read_text(encoding="utf-8").splitlines()
            self.assertEqual(recorded[0], "--kit-tar")
            self.assertTrue(recorded[1].startswith(str(staging_root)))
            self.assertTrue(recorded[1].endswith(".tar.gz"))
            self.assertEqual(recorded[2:], ["--port", "8800"])
            self.assertIn("Verifying embedded payload SHA-256", result.stdout)
            self.assertIn("OK: payload SHA-256 verified", result.stdout)
            self.assertIn("Extracting embedded installer", result.stdout)
            self.assertIn("Running embedded installer", result.stdout)
            self.assertEqual(list(staging_root.glob("inferbench-sfx.*")), [])

    def test_run_exports_original_installer_location_for_kit_seeding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "printf '%s\\n%s\\n' \"${INFERBENCH_INSTALLER_DIR:-}\" \"${INFERBENCH_INSTALLER_PATH:-}\" > \"$RECORD_FILE\"\n"
            )
            kit = _make_bundled_kit(
                root / "kit.tar.gz", script, script_name="deploy/install-inferbench.sh"
            )
            run_path = build_self_extracting_installer(
                kit,
                root / "inferbench-installer-x86_64-20261222.run",
                mode="all",
                require_bundled_runtime=True,
            )
            record = root / "env.txt"
            result = subprocess.run(
                ["bash", str(run_path)],
                env={**os.environ, "RECORD_FILE": str(record)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = record.read_text(encoding="utf-8").splitlines()
            self.assertEqual(recorded[0], str(root.resolve()))
            self.assertEqual(recorded[1], str(run_path.resolve()))

    def test_run_failure_propagates_and_cleans_staging_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit = _make_bundled_kit(
                root / "kit.tar.gz", "#!/usr/bin/env bash\nexit 7\n"
            )
            run_path = build_self_extracting_installer(
                kit, root / "inferbench-control.run", mode="control", require_bundled_runtime=True
            )
            staging_root = root / "tmp"
            staging_root.mkdir()
            env = {**os.environ, "TMPDIR": str(staging_root)}
            result = subprocess.run(
                ["bash", str(run_path)], env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 7)
            self.assertIn("Running embedded installer", result.stdout)
            self.assertEqual(list(staging_root.glob("inferbench-sfx.*")), [])

    def test_all_mode_invokes_unified_installer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = "#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$RECORD_FILE\"\n"
            kit = _make_bundled_kit(
                root / "kit.tar.gz",
                script,
                script_name="deploy/install-inferbench.sh",
            )
            run_path = build_self_extracting_installer(
                kit,
                root / "inferbench-installer.run",
                mode="all",
                require_bundled_runtime=True,
            )
            record = root / "args.txt"
            result = subprocess.run(
                ["bash", str(run_path), "--mode", "all"],
                env={**os.environ, "RECORD_FILE": str(record)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(record.read_text(encoding="utf-8").splitlines()[2:], ["--mode", "all"])

    def test_tampered_payload_never_runs_installer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = "#!/usr/bin/env bash\ntouch \"$SENTINEL\"\n"
            kit = _make_bundled_kit(root / "kit.tar.gz", script)
            run_path = build_self_extracting_installer(
                kit, root / "installer.run", mode="control"
            )
            raw = bytearray(run_path.read_bytes())
            raw[-1] ^= 0xFF
            tampered = root / "tampered.run"
            tampered.write_bytes(bytes(raw))
            sentinel = root / "sentinel"
            staging_root = root / "tmp"
            staging_root.mkdir()
            env = {
                **os.environ,
                "TMPDIR": str(staging_root),
                "SENTINEL": str(sentinel),
            }
            result = subprocess.run(
                ["bash", str(tampered)], env=env, capture_output=True, text=True
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SHA-256 mismatch", result.stderr)
            self.assertFalse(sentinel.exists())
            self.assertEqual(list(staging_root.glob("inferbench-sfx.*")), [])

    def test_installer_scripts_syntax_and_python_bin_flag(self) -> None:
        for script_rel in (
            "deploy/install-inferbench.sh",
            "deploy/install-control.sh",
            "deploy/bootstrap-agent.sh",
            "deploy/inferbench-service.sh",
        ):
            script = _REPO_ROOT / script_rel
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{script_rel}: {res.stderr}")
        for script_rel in ("deploy/install-control.sh", "deploy/bootstrap-agent.sh"):
            text = (_REPO_ROOT / script_rel).read_text(encoding="utf-8")
            self.assertIn("--python-bin", text)
            self.assertIn("sys.version_info[:2] == (3, 14)", text)

        unified_help = subprocess.run(
            ["bash", str(_REPO_ROOT / "deploy" / "install-inferbench.sh"), "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(unified_help.returncode, 0, unified_help.stderr)
        for token in ("--mode all", "--mode control", "--mode agent", "--service-manager"):
            self.assertIn(token, unified_help.stdout)


class TestEmitRunBuildKit(unittest.TestCase):
    def test_parser_exposes_emit_run(self) -> None:
        from inferbench.interfaces.cli.main import build_parser

        args = build_parser().parse_args(["build-kit", "--emit-run"])
        self.assertTrue(args.emit_run)
        self.assertTrue(args.self_contained)
        self.assertFalse(build_parser().parse_args(["build-kit"]).emit_run)

    def test_emit_run_rejects_source_only_before_building(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "dist"
            with self.assertRaisesRegex(RuntimeError, "self-contained"):
                cli_main(
                    [
                        "build-kit",
                        "--repo-root", str(_REPO_ROOT),
                        "--output-dir", str(out_dir),
                        "--arch", "x86_64",
                        "--source-only",
                        "--emit-run",
                    ]
                )
            self.assertEqual(list(out_dir.glob("*.run")), [])

    def test_emit_run_generates_primary_and_role_verified_installers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "dist"
            buf = io.StringIO()
            with (
                mock.patch.object(OfflineKitBuilder, "prepare_runtime", _prepare_fake_runtime),
                mock.patch.object(OfflineKitBuilder, "prepare_dependencies", _prepare_fake_dependencies),
                redirect_stdout(buf),
            ):
                rc = cli_main(
                    [
                        "build-kit",
                        "--repo-root", str(_REPO_ROOT),
                        "--output-dir", str(out_dir),
                        "--arch", "x86_64",
                        "--external-tools", "none",
                        "--emit-run",
                    ]
                )
            self.assertEqual(rc, 0)
            artifact = json.loads(buf.getvalue())["artifacts"][0]
            archive = Path(artifact["archive"])
            suffix = archive.name.removeprefix("inferbench-offline-kit-").removesuffix(".tar.gz")
            installers = [Path(p) for p in artifact["self_extracting_installers"]]
            self.assertEqual(
                [p.name for p in installers],
                [
                    f"inferbench-installer-{suffix}.run",
                    f"inferbench-control-{suffix}.run",
                    f"inferbench-agent-{suffix}.run",
                ],
            )
            self.assertEqual(artifact["primary_installer"], str(installers[0]))
            for installer in installers:
                self.assertTrue(installer.is_file())
                self.assertTrue(os.stat(installer).st_mode & stat.S_IXUSR)
                check = subprocess.run(
                    ["bash", str(installer), "--verify-only"], capture_output=True, text=True
                )
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("OK: payload SHA-256 verified", check.stdout)


if __name__ == "__main__":
    unittest.main()
