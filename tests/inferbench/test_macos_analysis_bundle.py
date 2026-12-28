"""macOS ARM64 offline-analysis bundle: target pinning, layout, manifest and CLI."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Sequence

from inferbench import __version__
from inferbench.adapters.packaging import MacOSAnalysisBundleBuilder
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.ports.runner import CommandResult

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS_RUNTIME_PYTHON = "3.14.10"


class _RecordingRunner:
    def __init__(self, *, create_runtime: bool = True) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._create_runtime = create_runtime

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Any = None,
    ) -> CommandResult:
        recorded = tuple(str(part) for part in argv)
        self.calls.append(recorded)
        if self._create_runtime and recorded[:3] == ("uv", "python", "install"):
            install_dir = Path(recorded[recorded.index("--install-dir") + 1])
            target = recorded[3]
            runtime_bin = install_dir / target / "bin"
            runtime_bin.mkdir(parents=True, exist_ok=True)
            python_bin = runtime_bin / "python3"
            python_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            python_bin.chmod(0o755)
        return CommandResult(argv=recorded, returncode=0, stdout="", stderr="")


def _stub_runtime(root: Path) -> Path:
    runtime = root / "runtime"
    (runtime / "bin").mkdir(parents=True)
    python_bin = runtime / "bin" / "python3"
    python_bin.write_text(
        "#!/usr/bin/env bash\n"
        "echo \"ARGS:$*\"\n"
        "echo \"PYTHONPATH:$PYTHONPATH\"\n",
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    (runtime / "lib").mkdir()
    (runtime / "lib" / "python3.14.zip").write_bytes(b"runtime-payload")
    return runtime


def _stub_pydeps(root: Path) -> Path:
    pydeps = root / "pydeps"
    (pydeps / "jinja2").mkdir(parents=True)
    (pydeps / "jinja2" / "__init__.py").write_text("", encoding="utf-8")
    (pydeps / "pydantic_core").mkdir()
    (pydeps / "pydantic_core" / "_pydantic_core.cpython-314-darwin.so").write_bytes(b"macho")
    return pydeps


class TestMacOSAnalysisBundleBuilder(unittest.TestCase):
    def test_prepare_runtime_downloads_pinned_arm64_runtime(self) -> None:
        runner = _RecordingRunner()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runtime_root = MacOSAnalysisBundleBuilder(REPO_ROOT).prepare_runtime(
                target_dir=root / "download",
                runner=runner,
            )

            self.assertTrue((runtime_root / "bin" / "python3").is_file())
            self.assertEqual(runtime_root.name, "cpython-3.14.10-macos-aarch64-none")
            argv = list(runner.calls[0])
            self.assertEqual(argv[:3], ["uv", "python", "install"])
            self.assertIn("cpython-3.14.10-macos-aarch64-none", argv)
            self.assertIn("--install-dir", argv)
            self.assertIn("--no-bin", argv)

    def test_prepare_dependencies_uses_apple_silicon_wheel_platform(self) -> None:
        runner = _RecordingRunner(create_runtime=False)
        with tempfile.TemporaryDirectory() as td:
            target = MacOSAnalysisBundleBuilder(REPO_ROOT).prepare_dependencies(
                target_dir=Path(td) / "pydeps",
                python_version="3.14",
                runner=runner,
            )
            self.assertEqual(target, Path(td) / "pydeps")
            argv = list(runner.calls[0])
            self.assertEqual(argv[:3], ["uv", "pip", "install"])
            self.assertEqual(argv[argv.index("--python-platform") + 1], "aarch64-apple-darwin")
            self.assertEqual(argv[argv.index("--python-version") + 1], "3.14")
            self.assertEqual(argv[argv.index("--only-binary") + 1], ":all:")
            self.assertIn("pydantic>=2.10.0", argv)
            self.assertIn("jinja2>=3.1.4", argv)

    def test_build_layout_manifest_and_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runtime = _stub_runtime(root)
            pydeps = _stub_pydeps(root)
            built = MacOSAnalysisBundleBuilder(REPO_ROOT).build(
                output_dir=root / "dist",
                runtime_dir=runtime,
                dependency_dir=pydeps,
            )

            self.assertEqual(built.target, "macos-arm64")
            self.assertEqual(len(built.sha256), 64)
            self.assertRegex(
                built.archive_path.name,
                rf"^inferbench-analysis-macos-arm64-{re.escape(__version__)}-\d{{8}}\.tar\.gz$",
            )
            with tarfile.open(built.archive_path, "r:gz") as archive:
                members = {member.name: member for member in archive.getmembers()}
                names = set(members)
                manifest = json.loads(archive.extractfile("bundle_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
                quickstart = archive.extractfile("ANALYSIS_QUICKSTART.md").read().decode("utf-8")  # type: ignore[union-attr]

            required = {
                "bin/inferbench",
                "runtime/bin/python3",
                "pydeps/jinja2/__init__.py",
                "inferbench/adapters/analysis/warehouse_bundle.py",
                "inferbench/adapters/ledger/publication_bridge.py",
                "inferbench/adapters/storage/migrations/002_benchmark_warehouse.sql",
                "inferbench/interfaces/cli/cmd_evidence.py",
                "deploy/k8s/Dockerfile",
                "deploy/k8s/verify-k8s.sh",
                "deploy/k8s/run-1221-ab-k8s.sh",
                "deploy/k8s/inferbench-local-k8s.yaml",
                "docs/architecture/inference-optimization/intel-question-bank-500.md",
                "docs/architecture/inference-optimization/intel-question-bank-500.csv",
                "docs/architecture/inference-optimization/intel-baseline.md",
                "docs/architecture/inference-optimization/intel-baseline.json",
                "docs/architecture/inference-optimization/intel-baseline-cases.csv",
                "docs/architecture/inference-optimization/specs/1221/baseline_b_eval.json",
                ".agents/AGENTS.md",
                ".agents/skills/inferbench-analysis/SKILL.md",
                ".agents/skills/inferbench-loadgen/SKILL.md",
                ".agents/skills/inferbench-observability/SKILL.md",
                ".agents/skills/inferbench-qa/SKILL.md",
                ".agents/skills/inferbench-topology/SKILL.md",
                "ANALYSIS_QUICKSTART.md",
                "bundle_manifest.json",
                ".dockerignore",
            }
            self.assertFalse(sorted(required - names), sorted(required - names))
            self.assertEqual(members["bin/inferbench"].mode & 0o777, 0o755)
            self.assertEqual(manifest["schema"], "inferbench.analysis-bundle.v1")
            self.assertEqual(manifest["target"], "macos-arm64")
            self.assertEqual(manifest["platform"], "macos")
            self.assertEqual(manifest["arch"], "arm64")
            self.assertEqual(manifest["python_runtime_version"], MACOS_RUNTIME_PYTHON)
            self.assertEqual(manifest["python_platform"], "aarch64-apple-darwin")
            self.assertTrue(manifest["has_bundled_runtime"])
            self.assertTrue(manifest["has_pydeps"])
            self.assertEqual(manifest["launcher"], "bin/inferbench")
            self.assertEqual(manifest["k8s_simulation"], "deploy/k8s/verify-k8s.sh")
            manifest_files = set(manifest["files"])
            self.assertLessEqual(manifest_files, names)
            self.assertTrue(
                {
                    "inferbench/adapters/analysis/warehouse_bundle.py",
                    "deploy/k8s/verify-k8s.sh",
                    ".agents/skills/inferbench-analysis/SKILL.md",
                    "bin/inferbench",
                    "ANALYSIS_QUICKSTART.md",
                    "bundle_manifest.json",
                }
                <= manifest_files
            )
            self.assertNotIn("runtime/bin/python3", manifest_files)
            self.assertEqual(manifest["file_count"], len(names))
            self.assertEqual(built.file_count, len(names))
            payload = {name for name in names if not name.startswith(("runtime/", "pydeps/"))}
            self.assertFalse(any(name.endswith((".run", ".pyc")) for name in payload))
            self.assertFalse(any("__pycache__" in name or ".egg-info" in name for name in payload))
            self.assertNotIn("deploy/install-inferbench.sh", names)
            self.assertNotIn("deploy/systemd/inferbench-control.service.tmpl", names)
            self.assertIn("offline analysis", quickstart.lower())
            self.assertIn("does not install a native macOS control plane", quickstart)
            self.assertIn("deploy/k8s/verify-k8s.sh", quickstart)

    def test_launcher_is_relocatable_and_forwards_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            built = MacOSAnalysisBundleBuilder(REPO_ROOT).build(
                output_dir=root / "dist",
                runtime_dir=_stub_runtime(root),
                dependency_dir=_stub_pydeps(root),
            )
            extracted = root / "moved" / "bundle"
            extracted.mkdir(parents=True)
            with tarfile.open(built.archive_path, "r:gz") as archive:
                archive.extractall(path=extracted, filter="data")
            launcher = extracted / "bin" / "inferbench"
            self.assertTrue(os.access(launcher, os.X_OK))
            proc = subprocess.run(
                [str(launcher), "--version"],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = proc.stdout.splitlines()
            self.assertIn("ARGS:-m inferbench.interfaces.cli.main --version", lines)
            pythonpath = next(line for line in lines if line.startswith("PYTHONPATH:"))
            self.assertIn(str(extracted), pythonpath)
            self.assertIn(f"{extracted}/pydeps", pythonpath)

    def test_build_requires_bundled_runtime_and_dependencies(self) -> None:
        builder = MacOSAnalysisBundleBuilder(REPO_ROOT)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self.assertRaisesRegex(RuntimeError, "runtime/bin/python3"):
                builder.build(output_dir=root / "dist", runtime_dir=None, dependency_dir=root / "pydeps")
            with self.assertRaisesRegex(RuntimeError, "pydeps"):
                builder.build(output_dir=root / "dist", runtime_dir=_stub_runtime(root), dependency_dir=None)

    def test_build_rejects_crlf_or_bom_sources(self) -> None:
        for label, payload in (
            ("bom", b"\xef\xbb\xbfvalue = 1\n"),
            ("crlf", b"value = 1\r\n"),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / "inferbench").mkdir()
                (root / "inferbench" / "bad.py").write_bytes(payload)
                with self.assertRaisesRegex(ValueError, "BOM|CRLF"):
                    MacOSAnalysisBundleBuilder(root).build(
                        output_dir=root / "dist",
                        runtime_dir=_stub_runtime(root),
                        dependency_dir=_stub_pydeps(root),
                    )


class TestMacOSAnalysisBundleCli(unittest.TestCase):
    def test_parser_registers_build_analysis_bundle(self) -> None:
        args = build_parser().parse_args(["build-analysis-bundle"])
        self.assertEqual(args.target, "macos-arm64")
        self.assertEqual(args.python_version, MACOS_RUNTIME_PYTHON)
        self.assertTrue(callable(args.func))

    def test_cli_reuses_prebuilt_dirs_and_prints_artifact_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "dist"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "build-analysis-bundle",
                        "--repo-root",
                        str(REPO_ROOT),
                        "--output-dir",
                        str(out_dir),
                        "--runtime-dir",
                        str(_stub_runtime(root)),
                        "--pydeps-dir",
                        str(_stub_pydeps(root)),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["target"], "macos-arm64")
            self.assertTrue(Path(payload["archive"]).is_file())
            self.assertEqual(len(payload["sha256"]), 64)
            self.assertGreater(payload["file_count"], 100)


if __name__ == "__main__":
    unittest.main()
