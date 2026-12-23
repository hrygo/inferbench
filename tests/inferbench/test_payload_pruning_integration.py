"""Integration guards: P1 policy applies only to bundled Linux/macOS payloads."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

from inferbench.adapters.packaging import MacOSAnalysisBundleBuilder, OfflineKitBuilder

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, text: str = "payload\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fixture_runtime(runtime: Path) -> None:
    _write(runtime / "bin" / "python3")
    _write(runtime / "lib" / "python3.14" / "os.py", "# keep stdlib\n")
    _write(runtime / "lib" / "python3.14" / "ensurepip" / "__init__.py", "")
    _write(runtime / "lib" / "python3.14" / "site-packages" / "pip" / "__main__.py", "")
    _write(runtime / "lib" / "python3.14" / "site-packages" / "pip-26.3.dist-info" / "METADATA", "")
    _write(runtime / "lib" / "python3.14" / "idlelib" / "idle.py", "")
    _write(runtime / "lib" / "tcl9.0" / "init.tcl", "")
    _write(runtime / "lib" / "libtcl9.0.dylib", "binary")
    _write(runtime / "include" / "python3.14" / "Python.h", "# keep header\n")


def test_linux_kit_filters_bundled_runtime_and_dependency_tests(tmp_path: Path) -> None:
    root = tmp_path / "inputs"
    runtime = root / "runtime"
    _fixture_runtime(runtime)
    pydeps = root / "pydeps"
    _write(pydeps / "demo" / "core.py", "# keep prod\n")
    _write(pydeps / "demo" / "tests" / "test_core.py", "")
    tool_runtime = root / "tool-runtime"
    _write(tool_runtime / "lib" / "python3.13" / "ensurepip" / "__init__.py", "")
    _write(tool_runtime / "lib" / "python3.13" / "os.py", "# keep\n")
    toolchains = root / "toolchains"
    _write(toolchains / "evalscope" / "evalscope" / "benchmarks" / "demo.py", "# keep\n")
    _write(toolchains / "evalscope" / "numpy" / "tests" / "test_core.py", "")
    _write(toolchains / "evalscope" / "numpy" / "testing" / "_private" / "utils.py", "# keep\n")

    kit = OfflineKitBuilder(REPO_ROOT).build(
        arches=("x86_64",),
        output_dir=tmp_path / "dist",
        runtime_dirs={"x86_64": runtime},
        dependency_dirs={"x86_64": pydeps},
        tool_runtime_dirs={"x86_64": tool_runtime},
        toolchain_dirs={"x86_64": toolchains},
        external_tools=("evalscope",),
    )[0]

    with tarfile.open(kit.archive_path, "r:gz") as archive:
        names = set(archive.getnames())
        member_file_count = sum(1 for member in archive.getmembers() if member.isfile())
        manifest = json.loads(archive.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
    pruned = {
        "runtime/lib/python3.14/ensurepip/__init__.py",
        "runtime/lib/python3.14/site-packages/pip/__main__.py",
        "runtime/lib/python3.14/site-packages/pip-26.3.dist-info/METADATA",
        "runtime/lib/python3.14/idlelib/idle.py",
        "runtime/lib/tcl9.0/init.tcl",
        "runtime/lib/libtcl9.0.dylib",
        "pydeps/demo/tests/test_core.py",
        "toolchains/_runtime/lib/python3.13/ensurepip/__init__.py",
        "toolchains/evalscope/numpy/tests/test_core.py",
    }
    assert not pruned & names
    assert {
        "runtime/lib/python3.14/os.py",
        "runtime/include/python3.14/Python.h",
        "pydeps/demo/core.py",
        "toolchains/_runtime/lib/python3.13/os.py",
        "toolchains/evalscope/evalscope/benchmarks/demo.py",
        "toolchains/evalscope/numpy/testing/_private/utils.py",
    } <= names
    # ``files`` is the existing first-party allowlist audit index; bundled
    # runtime/deps/toolchains are counted by file_count but not enumerated.
    assert set(manifest["files"]) <= names
    assert manifest["file_count"] == member_file_count - 1
    assert kit.file_count == manifest["file_count"] + 1


def test_macos_bundle_filters_bundled_payload_and_keeps_headers(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _fixture_runtime(runtime)
    pydeps = tmp_path / "pydeps"
    _write(pydeps / "demo" / "core.py", "# keep prod\n")
    _write(pydeps / "demo" / "tests" / "test_core.py", "")

    built = MacOSAnalysisBundleBuilder(REPO_ROOT).build(
        output_dir=tmp_path / "dist", runtime_dir=runtime, dependency_dir=pydeps
    )
    with tarfile.open(built.archive_path, "r:gz") as archive:
        names = set(archive.getnames())
    assert "runtime/lib/python3.14/ensurepip/__init__.py" not in names
    assert "runtime/lib/python3.14/site-packages/pip/__main__.py" not in names
    assert "runtime/lib/python3.14/idlelib/idle.py" not in names
    assert "pydeps/demo/tests/test_core.py" not in names
    assert "runtime/lib/python3.14/os.py" in names
    assert "runtime/include/python3.14/Python.h" in names
    assert "pydeps/demo/core.py" in names
    assert built.file_count == len(names)
