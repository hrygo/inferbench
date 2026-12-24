"""Executable fixture tests for the release archive delivery verifier."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from inferbench import __version__ as INFERBENCH_VERSION
from inferbench.adapters.packaging.offline_kit_builder import CONTROL_PLANE_REQUIRED_PATHS

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY = REPO_ROOT / ".github" / "scripts" / "verify_cross_arch_agent_delivery.sh"
EXTRA_PAYLOAD = {
    "runtime/bin/python3",
    "pydeps/fastapi/__init__.py",
    "toolchains/_runtime/bin/python3",
    "inferbench/adapters/ledger/publication_bridge.py",
    "inferbench/interfaces/cli/cmd_evidence.py",
    "QUICKSTART.md",
    "kit_manifest.json",
}


def _add(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(payload))


def _manifest_paths() -> set[str]:
    return set(CONTROL_PLANE_REQUIRED_PATHS) | EXTRA_PAYLOAD


def _make_agent(path: Path, arch: str, *, missing: str | None = None) -> dict:
    names = _manifest_paths()
    if missing:
        names.discard(missing)
    manifest = {
        "kit": "inferbench-agent",
        "role": "agent",
        "arch": arch,
        "archive": path.name,
        "installer_script": "deploy/bootstrap-agent.sh",
        "has_bundled_runtime": True,
        "has_pydeps": True,
        "has_tool_runtime": True,
        "has_toolchains": True,
        "self_contained": True,
        "external_tools_ready": True,
        "bundled_external_tools": ["evalscope", "sglang_bench"],
        "files": sorted(names),
    }
    with tarfile.open(path, "w:gz") as archive:
        for name in sorted(names):
            if name == "kit_manifest.json":
                continue
            _add(archive, name, b"fixture\n")
        _add(archive, "kit_manifest.json", json.dumps(manifest).encode())
    return manifest


def _make_installer(
    path: Path,
    host_arch: str,
    opposite_agent: Path,
    *,
    nested_override: bytes | None = None,
    declared_sha: str | None = None,
    include_sums: bool = True,
) -> None:
    opposite_arch = "aarch64" if host_arch == "x86_64" else "x86_64"
    original = opposite_agent.read_bytes()
    nested = nested_override if nested_override is not None else original
    sha = hashlib.sha256(original).hexdigest()
    nested_path = f"agent-packages/{opposite_arch}/{opposite_agent.name}"
    names = _manifest_paths() | {nested_path}
    if include_sums:
        names.add("agent-packages/SHA256SUMS")
    manifest = {
        "kit": "inferbench-installer",
        "role": "all",
        "arch": host_arch,
        "archive": path.name,
        "installer_script": "deploy/install-inferbench.sh",
        "has_bundled_runtime": True,
        "has_pydeps": True,
        "has_tool_runtime": True,
        "has_toolchains": True,
        "self_contained": True,
        "external_tools_ready": True,
        "bundled_external_tools": ["evalscope", "sglang_bench"],
        "files": sorted(names - {nested_path, "agent-packages/SHA256SUMS"}),
        "agent_packages": [
            {"arch": host_arch, "source": "self", "filename": path.name},
            {
                "arch": opposite_arch,
                "source": "embedded",
                "path": nested_path,
                "sha256": declared_sha or sha,
                "size_bytes": len(original),
            },
        ],
    }
    with tarfile.open(path, "w:gz") as archive:
        for name in sorted(names - {nested_path, "agent-packages/SHA256SUMS"}):
            if name == "kit_manifest.json":
                continue
            _add(archive, name, b"fixture\n")
        _add(archive, nested_path, nested)
        if include_sums:
            sums = f"{declared_sha or sha}  {opposite_arch}/{opposite_agent.name}\n".encode()
            _add(archive, "agent-packages/SHA256SUMS", sums)
        _add(archive, "kit_manifest.json", json.dumps(manifest).encode())


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(VERIFY), *(str(arg) for arg in args)],
        cwd=REPO_ROOT,
        env=_env(),
        text=True,
        capture_output=True,
        check=False,
    )


def _pair(tmp_path: Path) -> tuple[Path, Path, Path]:
    x86 = tmp_path / f"inferbench-agent-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    arm = tmp_path / f"inferbench-agent-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    installer = tmp_path / f"inferbench-installer-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(x86, "x86_64")
    _make_agent(arm, "aarch64")
    _make_installer(installer, "x86_64", arm)
    return x86, arm, installer


def test_static_verifier_accepts_canonical_pair_and_reports_real_digests(tmp_path: Path) -> None:
    x86, arm, installer = _pair(tmp_path)
    result = _run("--installer", installer, "--agent", x86, "--agent", arm)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["verified"] is True
    assert report["installer"]["embedded_arch"] == "aarch64"
    assert report["installer"]["embedded_sha256"] == hashlib.sha256(arm.read_bytes()).hexdigest()
    assert set(report["agents"]) == {"x86_64", "aarch64"}


def test_static_verifier_accepts_aarch64_installer_embedding_x86_agent(tmp_path: Path) -> None:
    x86 = tmp_path / f"inferbench-agent-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    arm = tmp_path / f"inferbench-agent-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    installer = tmp_path / f"inferbench-installer-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(x86, "x86_64")
    _make_agent(arm, "aarch64")
    _make_installer(installer, "aarch64", x86)
    result = _run("--installer", installer, "--agent", x86, "--agent", arm)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["installer"]["embedded_arch"] == "x86_64"
    assert report["installer"]["embedded_sha256"] == hashlib.sha256(x86.read_bytes()).hexdigest()


def test_static_verifier_rejects_embedded_byte_mismatch(tmp_path: Path) -> None:
    x86 = tmp_path / f"inferbench-agent-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    arm = tmp_path / f"inferbench-agent-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    installer = tmp_path / f"inferbench-installer-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(x86, "x86_64")
    _make_agent(arm, "aarch64")
    _make_installer(installer, "x86_64", arm, nested_override=arm.read_bytes() + b"tampered")
    result = _run("--installer", installer, "--agent", x86, "--agent", arm)
    assert result.returncode != 0
    assert "nested agent" in result.stderr


def test_static_verifier_rejects_wrong_manifest_arch_and_missing_payload(tmp_path: Path) -> None:
    wrong = tmp_path / f"inferbench-agent-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(wrong, "x86_64")
    result = _run("--agent", wrong)
    assert result.returncode != 0
    assert "manifest arch" in result.stderr

    missing = tmp_path / f"inferbench-agent-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(missing, "x86_64", missing="QUICKSTART.md")
    result = _run("--agent", missing)
    assert result.returncode != 0
    assert "missing full-payload files" in result.stderr


def test_static_verifier_rejects_legacy_names_bad_sha_and_incomplete_pair(tmp_path: Path) -> None:
    x86 = tmp_path / f"inferbench-agent-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    arm = tmp_path / f"inferbench-agent-aarch64-{INFERBENCH_VERSION}-20261223.tar.gz"
    installer = tmp_path / f"inferbench-installer-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    legacy = tmp_path / f"inferbench-control-x86_64-{INFERBENCH_VERSION}-20261223.tar.gz"
    _make_agent(x86, "x86_64")
    _make_agent(arm, "aarch64")
    _make_agent(legacy, "x86_64")
    result = _run("--agent", legacy)
    assert result.returncode != 0
    assert "canonical release agent archive name" in result.stderr

    _make_installer(installer, "x86_64", arm, declared_sha="0" * 64)
    result = _run("--installer", installer, "--agent", x86, "--agent", arm)
    assert result.returncode != 0
    assert "declared embedded sha" in result.stderr

    _make_installer(installer, "x86_64", arm)
    result = _run("--installer", installer, "--agent", arm)
    assert result.returncode != 0
    assert "requires both standalone agents" in result.stderr


def test_static_verifier_rejects_unversioned_and_stale_archive_names(tmp_path: Path) -> None:
    for name in (
        "inferbench-agent-x86_64-20261223.tar.gz",
        "inferbench-agent-x86_64-1.5.0-20261223.tar.gz",
    ):
        stale = tmp_path / name
        _make_agent(stale, "x86_64")
        result = _run("--agent", stale)
        assert result.returncode != 0
        assert "canonical release agent archive name" in result.stderr
