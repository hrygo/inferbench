"""WS-2D unit tests: OfflineKitBuilder dual-arch packaging, LF/BOM audit & self-check extraction."""

from __future__ import annotations

import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.external.toolchain import EXTERNAL_TOOL_SPECS
from inferbench.adapters.packaging import OfflineKitBuilder
from inferbench.domain import LoadGenEngine


def _write_tool_stub(toolchains: Path, engine: str, version: str) -> None:
    tool_dir = toolchains / engine
    distribution = {"evalscope": "evalscope", "sglang_bench": "sglang", "vllm_bench": "vllm"}[engine]
    _write_metadata(tool_dir, distribution, version)
    for requirement in EXTERNAL_TOOL_SPECS[LoadGenEngine(engine)].bundle_requirements:
        dependency = requirement.split("==", 1)[0].split(">=", 1)[0].strip()
        _write_metadata(tool_dir, dependency, "1.0.0")
    if engine == "sglang_bench":
        module = tool_dir / "sglang" / "benchmark" / "server_traffic.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("", encoding="utf-8")
    elif engine == "evalscope":
        module = tool_dir / "evalscope" / "perf" / "main.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text("", encoding="utf-8")
    else:
        executable = tool_dir / "bin" / "vllm"
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text("", encoding="utf-8")


def _write_metadata(tool_dir: Path, distribution: str, version: str) -> None:
    metadata_dir = tool_dir / f"{distribution}-{version}.dist-info"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    (metadata_dir / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n",
        encoding="utf-8",
    )


class TestOfflineKitBuilder(unittest.TestCase):
    def test_build_excludes_source_build_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            package = root / "inferbench"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname = \"inferbench\"\n", encoding="utf-8")
            egg_info = package / "inferbench.egg-info"
            egg_info.mkdir()
            (egg_info / "PKG-INFO").write_text("build residue", encoding="utf-8")
            cache = package / "__pycache__"
            cache.mkdir()
            (cache / "module.pyc").write_bytes(b"cache")

            kit = OfflineKitBuilder(root).build(arches=("x86_64",), output_dir=Path(td) / "dist")[0]

            with tarfile.open(kit.archive_path, "r:gz") as tar:
                names = set(tar.getnames())
            self.assertIn("pyproject.toml", names)
            self.assertFalse(any(".egg-info" in name or "__pycache__" in name for name in names))

    def test_build_dual_arch_kits_and_verify_manifest(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        builder = OfflineKitBuilder(repo_root)
        with tempfile.TemporaryDirectory() as td:
            kits = builder.build(arches=("x86_64", "aarch64"), output_dir=Path(td))
            self.assertEqual(len(kits), 2)
            for k in kits:
                self.assertTrue(k.archive_path.is_file())
                self.assertEqual(len(k.sha256), 64)
                with tarfile.open(k.archive_path, "r:gz") as tar:
                    names = set(tar.getnames())
                    self.assertIn("kit_manifest.json", names)
                    self.assertIn("pyproject.toml", names)
                    self.assertNotIn("inferbench/pyproject.toml", names)
                    self.assertIn("deploy/install-inferbench.sh", names)
                    self.assertIn("deploy/bootstrap-agent.sh", names)
                    self.assertIn("deploy/install-control.sh", names)
                    self.assertIn("deploy/inferbench-service.sh", names)
                    manifest = json.loads(tar.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
                    self.assertEqual(manifest["arch"], k.arch)
                    self.assertEqual(manifest["python_target"], "3.14+")

    def test_self_contained_kit_has_runtime_deps_and_all_toolchains(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        builder = OfflineKitBuilder(repo_root)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runtime = root / "runtime"
            (runtime / "bin").mkdir(parents=True)
            (runtime / "bin" / "python3").write_text("", encoding="utf-8")
            pydeps = root / "pydeps"
            pydeps.mkdir()
            (pydeps / "fastapi.py").write_text("", encoding="utf-8")
            tool_runtime = root / "tool-runtime"
            (tool_runtime / "bin").mkdir(parents=True)
            (tool_runtime / "bin" / "python3").write_text("", encoding="utf-8")
            toolchains = root / "toolchains"
            _write_tool_stub(toolchains, "evalscope", "1.16.0")
            _write_tool_stub(toolchains, "sglang_bench", "1.0.1")
            _write_tool_stub(toolchains, "vllm_bench", "0.35.0")

            kits = builder.build(
                arches=("x86_64",),
                output_dir=root / "dist",
                runtime_dirs={"x86_64": runtime},
                dependency_dirs={"x86_64": pydeps},
                tool_runtime_dirs={"x86_64": tool_runtime},
                toolchain_dirs={"x86_64": toolchains},
                external_tools=("evalscope", "sglang_bench", "vllm_bench"),
                self_contained_required=True,
            )
            kit = kits[0]
            self.assertTrue(kit.self_contained)
            self.assertEqual(set(kit.external_tools), {"evalscope", "sglang_bench", "vllm_bench"})
            with tarfile.open(kit.archive_path, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("runtime/bin/python3", names)
                self.assertIn("pydeps/fastapi.py", names)
                self.assertIn("toolchains/_runtime/bin/python3", names)
                self.assertIn("toolchains/evalscope/evalscope/perf/main.py", names)
                self.assertIn("toolchains/sglang_bench/sglang/benchmark/server_traffic.py", names)
                self.assertIn("toolchains/vllm_bench/bin/vllm", names)
                manifest = json.loads(tar.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
            self.assertTrue(manifest["self_contained"])
            self.assertTrue(manifest["external_tools_ready"])
            self.assertEqual(manifest["bundled_external_tools"], ["evalscope", "sglang_bench", "vllm_bench"])

    def test_complete_kit_gate_rejects_missing_runtime(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        builder = OfflineKitBuilder(repo_root)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(RuntimeError, "core runtime"):
                builder.build(
                    arches=("x86_64",),
                    output_dir=Path(td),
                    self_contained_required=True,
                )

    def test_complete_kit_gate_rejects_incomplete_toolchain(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        builder = OfflineKitBuilder(repo_root)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runtime = root / "runtime"
            (runtime / "bin").mkdir(parents=True)
            (runtime / "bin" / "python3").write_text("", encoding="utf-8")
            pydeps = root / "pydeps"
            pydeps.mkdir()
            tool_runtime = root / "tool-runtime"
            (tool_runtime / "bin").mkdir(parents=True)
            (tool_runtime / "bin" / "python3").write_text("", encoding="utf-8")
            toolchains = root / "toolchains"
            (toolchains / "evalscope").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "missing Python module evalscope.perf.main"):
                builder.build(
                    arches=("x86_64",),
                    output_dir=root / "dist",
                    runtime_dirs={"x86_64": runtime},
                    dependency_dirs={"x86_64": pydeps},
                    tool_runtime_dirs={"x86_64": tool_runtime},
                    toolchain_dirs={"x86_64": toolchains},
                    external_tools=("evalscope",),
                    self_contained_required=True,
                )


class _PrepareRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, argv, *, timeout_sec=5.0, cwd=None, env=None, max_output_bytes=1_048_576):
        from inferbench.ports.runner import CommandResult

        self.commands.append(list(argv))
        target = Path(argv[argv.index("--target") + 1])
        requirements = [arg for arg in argv if "==" in arg]
        if "--no-deps" in argv:
            engine, _, version = requirements[0].partition("==")
            engine = {"sglang": "sglang_bench", "vllm": "vllm_bench"}.get(engine, engine)
            _write_tool_stub(target.parent, engine, version)
        else:
            target.mkdir(parents=True, exist_ok=True)
            main = next(
                (
                    req
                    for req in requirements
                    if req.startswith(("evalscope==", "sglang==", "vllm=="))
                ),
                None,
            )
            if main is not None:
                engine_name, _, version = main.partition("==")
                engine = {"sglang": "sglang_bench", "vllm": "vllm_bench"}.get(
                    engine_name, engine_name
                )
                _write_tool_stub(target.parent, engine, version)
            for requirement in requirements:
                dependency, _, version = requirement.partition("==")
                if dependency in {"evalscope", "sglang", "vllm"}:
                    continue
                _write_metadata(target, dependency, version or "1.0.0")
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")


def test_prepare_toolchains_builds_portable_clients_without_gpu_stack(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    builder = OfflineKitBuilder(repo_root)
    runner = _PrepareRunner()
    out = builder.prepare_toolchains(
        arch="aarch64",
        target_dir=tmp_path / "toolchains",
        runner=runner,
    )
    manifest = json.loads((out / "toolchain_manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["tools"]) == {"evalscope", "sglang_bench"}
    assert manifest["tools"]["evalscope"]["bundle_kind"] == "portable"
    assert len(runner.commands) == 4
    assert "--no-deps" in runner.commands[0]
    assert "evalscope==1.16.0" in runner.commands[0]
    assert "modelscope==1.34.0" in runner.commands[1]
    assert "aarch64-manylinux_2_34" in runner.commands[2]
    assert "--no-deps" in runner.commands[2]
    assert "sglang==1.0.1" in runner.commands[2]
    assert "transformers==5.19.0" in runner.commands[3]
    assert not any("torch" in command for command in runner.commands)


def test_prepare_toolchains_allows_native_vllm_when_explicit(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    builder = OfflineKitBuilder(repo_root)
    runner = _PrepareRunner()
    out = builder.prepare_toolchains(
        arch="x86_64",
        target_dir=tmp_path / "toolchains",
        runner=runner,
        engines=(LoadGenEngine.VLLM_BENCH,),
    )
    manifest = json.loads((out / "toolchain_manifest.json").read_text(encoding="utf-8"))
    assert manifest["tools"]["vllm_bench"]["bundle_kind"] == "native"
    assert len(runner.commands) == 1
    assert "--no-deps" not in runner.commands[0]
    assert "vllm==0.35.0" in runner.commands[0]


if __name__ == "__main__":
    unittest.main()


def test_build_role_archives_include_self_description_and_control_assets(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    builder = OfflineKitBuilder(repo_root)
    kit = builder.build(arches=("x86_64",), output_dir=tmp_path / "dist")[0]

    for role, expected_prefix, expected_installer in (
        ("all", "inferbench-installer", "deploy/install-inferbench.sh"),
        ("control", "inferbench-control", "deploy/install-control.sh"),
        ("agent", "inferbench-agent", "deploy/bootstrap-agent.sh"),
    ):
        role_tar = tmp_path / "dist" / f"{expected_prefix}-x86_64-20261222.tar.gz"
        built = builder.build_role_archive(
            kit.archive_path,
            role_tar,
            role=role,
            verify_control_plane=(role in {"all", "control"}),
        )
        assert built.archive_path.is_file()
        assert len(built.sha256) == 64
        with tarfile.open(built.archive_path, "r:gz") as tar:
            names = set(tar.getnames())
            assert "README.md" in names
            assert "LICENSE" in names
            assert "QUICKSTART.md" in names
            assert "kit_manifest.json" in names
            assert expected_installer in names
            manifest = json.loads(tar.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
            quickstart = tar.extractfile("QUICKSTART.md").read().decode("utf-8")  # type: ignore[union-attr]
        assert manifest["role"] == role
        assert manifest["kit"] == expected_prefix
        assert manifest["installer_script"] == expected_installer
        assert built.archive_path.name in quickstart
        assert expected_installer in quickstart
        assert ".run" not in quickstart
        assert "--kit-tar" in quickstart
        assert all(not name.endswith(".run") for name in names)
        if role == "control":
            assert "008_mirror_batches_and_instance_metrics.sql" in quickstart
            assert "inferbench/interfaces/web_ui/app-offline.js" in names
            assert "inferbench/adapters/storage/migrations/008_mirror_batches_and_instance_metrics.sql" in names
            assert "inferbench doctor --strict" in quickstart
