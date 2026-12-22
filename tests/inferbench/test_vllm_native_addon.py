"""Synthetic capability & fault matrix tests for vllm_bench native addon (Issue #24)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.external.native_addon import (
    NATIVE_ADDON_MANIFEST_FILENAME,
    NATIVE_ADDON_MANIFEST_SCHEMA,
    VERIFIED_VLLM_ADDON_MATRIX,
    build_native_addon_manifest_file,
    find_verified_addon_manifest,
    probe_native_addon_compatibility,
    validate_native_addon_manifest,
)
from inferbench.adapters.loadgen.external.toolchain import (
    EXTERNAL_TOOL_SPECS,
    PORTABLE_TOOL_ENGINES,
    ExternalToolchain,
)
from inferbench.domain.models import LoadGenEngine
from inferbench.ports.runner import CommandResult


class _FakeRunner:
    def __init__(self, *, vllm_ok: bool = True, driver_out: str = "550.90.07") -> None:
        self.vllm_ok = vllm_ok
        self.driver_out = driver_out
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv, *, cwd=None, env=None, timeout_sec=60.0) -> CommandResult:
        cmd = tuple(argv)
        self.calls.append(cmd)
        if cmd and cmd[0] == "nvidia-smi":
            return CommandResult(argv=cmd, returncode=0, stdout=f"{self.driver_out}\n", stderr="")
        if "bench" in cmd and "--help" in cmd:
            return CommandResult(
                argv=cmd,
                returncode=0 if self.vllm_ok else 1,
                stdout="usage: vllm bench" if self.vllm_ok else "",
                stderr="" if self.vllm_ok else "ImportError: libcudart.so.12 not found",
            )
        if "--version" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="0.35.0\n", stderr="")
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="")


class VllmNativeAddonTests(unittest.TestCase):
    def test_portable_kit_excludes_vllm_bench(self) -> None:
        self.assertNotIn(LoadGenEngine.VLLM_BENCH, PORTABLE_TOOL_ENGINES)
        self.assertEqual(EXTERNAL_TOOL_SPECS[LoadGenEngine.VLLM_BENCH].bundle_kind, "native")
        self.assertEqual(
            set(PORTABLE_TOOL_ENGINES),
            {LoadGenEngine.EVALSCOPE, LoadGenEngine.SGLANG_BENCH},
        )

    def test_verified_matrix_passes_preflight_on_matching_host(self) -> None:
        manifest = find_verified_addon_manifest(arch="x86_64", accelerator="cuda", python_abi="cp313")
        assert manifest is not None
        runner = _FakeRunner(vllm_ok=True)
        report = probe_native_addon_compatibility(
            manifest,
            host_env={"os": "linux", "arch": "x86_64", "python_abi": "cp313"},
            shared_lib_checker=lambda lib: lib in {"libcuda.so.1", "libcudart.so.12"},
            driver_version_probe=lambda acc: "555.42.02" if acc == "cuda" else "",
            runner=runner,
            vllm_argv_prefix=("/opt/vllm/bin/vllm",),
        )
        self.assertTrue(report["compatible"])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["failed_checks"], [])

    def test_fault_matrix_fails_closed_for_each_mismatch(self) -> None:
        cuda_manifest = find_verified_addon_manifest(arch="x86_64", accelerator="cuda", python_abi="cp313")
        assert cuda_manifest is not None

        # 1. OS / Arch / ABI mismatch
        for bad_env, expected_hint in (
            ({"os": "darwin", "arch": "x86_64", "python_abi": "cp313"}, "os mismatch"),
            ({"os": "linux", "arch": "aarch64", "python_abi": "cp313"}, "arch mismatch"),
            ({"os": "linux", "arch": "x86_64", "python_abi": "cp311"}, "python_abi mismatch"),
        ):
            rep = probe_native_addon_compatibility(
                cuda_manifest,
                host_env=bad_env,
                shared_lib_checker=lambda _: True,
                driver_version_probe=lambda _: "560.0.0",
            )
            self.assertFalse(rep["compatible"])
            self.assertTrue(any(expected_hint in msg for msg in rep["failed_checks"]))

        # 2. Missing shared library
        rep_lib = probe_native_addon_compatibility(
            cuda_manifest,
            host_env={"os": "linux", "arch": "x86_64", "python_abi": "cp313"},
            shared_lib_checker=lambda lib: lib == "libcuda.so.1",
            driver_version_probe=lambda _: "560.0.0",
        )
        self.assertFalse(rep_lib["compatible"])
        self.assertTrue(any("libcudart.so.12" in msg for msg in rep_lib["failed_checks"]))

        # 3. Driver version below floor
        rep_drv = probe_native_addon_compatibility(
            cuda_manifest,
            host_env={"os": "linux", "arch": "x86_64", "python_abi": "cp313"},
            shared_lib_checker=lambda _: True,
            driver_version_probe=lambda _: "535.104.05",
        )
        self.assertFalse(rep_drv["compatible"])
        self.assertTrue(any("535.104.05" in msg for msg in rep_drv["failed_checks"]))

        # 4. vllm bench --help failure
        rep_cli = probe_native_addon_compatibility(
            cuda_manifest,
            host_env={"os": "linux", "arch": "x86_64", "python_abi": "cp313"},
            shared_lib_checker=lambda _: True,
            driver_version_probe=lambda _: "560.0.0",
            runner=_FakeRunner(vllm_ok=False),
            vllm_argv_prefix=("/opt/vllm/bin/vllm",),
        )
        self.assertFalse(rep_cli["compatible"])
        self.assertTrue(any("vllm bench --help" in msg for msg in rep_cli["failed_checks"]))

        # 5. Unverified accelerator/arch combo rejected at manifest validation
        unverified = {
            "schema": NATIVE_ADDON_MANIFEST_SCHEMA,
            "engine": "vllm_bench",
            "os": "linux",
            "arch": "aarch64",
            "python_abi": "cp313",
            "accelerator": "rocm",
            "runtime_version": "rocm-6.2",
            "driver_min_version": "6.2.0",
            "required_shared_libs": ["libamdhip64.so"],
            "torch_version": "2.6.0",
            "vllm_version": "0.35.0",
            "verified": True,
        }
        parsed, errs = validate_native_addon_manifest(unverified)
        self.assertIsNone(parsed)
        self.assertTrue(any("unverified native addon combination" in e for e in errs))

    def test_external_toolchain_probe_enforces_native_addon_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py = root / "_runtime" / "bin" / "python3"
            py.parent.mkdir(parents=True)
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            vllm_dir = root / "vllm_bench"
            (vllm_dir / "bin").mkdir(parents=True)
            (vllm_dir / "bin" / "vllm").write_text("#!/bin/sh\n", encoding="utf-8")
            (vllm_dir / "vllm-0.35.0.dist-info").mkdir(parents=True)
            (vllm_dir / "vllm-0.35.0.dist-info" / "METADATA").write_text(
                "Name: vllm\nVersion: 0.35.0\n", encoding="utf-8"
            )
            (vllm_dir / "torch-2.6.0.dist-info").mkdir(parents=True)
            (vllm_dir / "torch-2.6.0.dist-info" / "METADATA").write_text(
                "Name: torch\nVersion: 2.6.0\n", encoding="utf-8"
            )
            manifest = VERIFIED_VLLM_ADDON_MATRIX[0]
            out_file = build_native_addon_manifest_file(manifest, vllm_dir)
            self.assertEqual(out_file.name, NATIVE_ADDON_MANIFEST_FILENAME)
            # Corrupt manifest to trigger fail-closed probe in ExternalToolchain
            bad = json.loads(out_file.read_text(encoding="utf-8"))
            bad["verified"] = False
            out_file.write_text(json.dumps(bad), encoding="utf-8")

            tc = ExternalToolchain(root=root, python_executable=str(py), cache_ttl_sec=0.0)
            avail = tc.availability(LoadGenEngine.VLLM_BENCH, _FakeRunner(vllm_ok=True))
            self.assertFalse(avail.available)
            self.assertIn("verified", avail.detail.lower())

            # Missing native_addon_manifest.json must fail closed
            out_file.unlink()
            tc_missing = ExternalToolchain(root=root, python_executable=str(py), cache_ttl_sec=0.0)
            avail_missing = tc_missing.availability(LoadGenEngine.VLLM_BENCH, _FakeRunner(vllm_ok=True))
            self.assertFalse(avail_missing.available)
            self.assertIn("native_addon_manifest.json", avail_missing.detail)

    def test_validate_rejects_downgraded_driver_floor_and_missing_verified_libs(self) -> None:
        base = VERIFIED_VLLM_ADDON_MATRIX[0].to_dict()

        bad_driver = dict(base, driver_min_version="510.0.0")
        parsed, errs = validate_native_addon_manifest(bad_driver)
        self.assertIsNone(parsed)
        self.assertTrue(any("driver_min_version" in e for e in errs))

        bad_libs = dict(base, required_shared_libs=["libcuda.so.1"])
        parsed_libs, errs_libs = validate_native_addon_manifest(bad_libs)
        self.assertIsNone(parsed_libs)
        self.assertTrue(any("libcudart.so.12" in e for e in errs_libs))

    def test_rocm_driver_probe_anchors_on_driver_version_line(self) -> None:
        from inferbench.adapters.loadgen.external.native_addon import default_driver_version_probe

        class _RocmRunner:
            def run(self, argv, *, timeout_sec=10.0, **kwargs):
                return CommandResult(
                    argv=tuple(argv),
                    returncode=0,
                    stdout="ROCm SMI 2.0.0\nDriver version: 6.2.4\n",
                    stderr="",
                )

        self.assertEqual(default_driver_version_probe("rocm", _RocmRunner()), "6.2.4")

    def test_cli_native_check_handles_corrupt_json_gracefully(self) -> None:
        import argparse
        import io
        from contextlib import redirect_stdout

        from inferbench.interfaces.cli.cmd_native_addon import _cmd_native_addon_check

        with tempfile.TemporaryDirectory() as td:
            bad_file = Path(td) / NATIVE_ADDON_MANIFEST_FILENAME
            bad_file.write_text("{not valid json", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = _cmd_native_addon_check(argparse.Namespace(manifest=str(bad_file)))
            self.assertEqual(rc, 1)
            out = json.loads(buf.getvalue())
            self.assertFalse(out["compatible"])
            self.assertIn("invalid manifest", out["error"])


if __name__ == "__main__":
    unittest.main()
