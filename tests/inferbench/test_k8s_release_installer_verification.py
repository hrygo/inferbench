"""Contracts for local Kubernetes acceptance of canonical release installers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from inferbench import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_SCRIPT = REPO_ROOT / "deploy" / "k8s" / "verify-installer-k8s.sh"
INSTALLER_DOCKERFILE = REPO_ROOT / "deploy" / "k8s" / "installer.Dockerfile"


def _stub_kubectl(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"get\" ] && [ \"$2\" = \"nodes\" ]; then printf arm64; exit 0; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    kubectl.chmod(0o755)
    return bin_dir


def _run_verify(tmp_path: Path, **env_extra: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{_stub_kubectl(tmp_path)}:{env['PATH']}"
    env["DOCKER_CONTEXT"] = "test-context"
    env.pop("INFERBENCH_INSTALLER_ARCHIVE", None)
    env.pop("INFERBENCH_RUN_INSTALLER", None)
    env.update(env_extra)
    return subprocess.run(
        ["bash", str(VERIFY_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_installer_k8s_requires_exactly_one_installer_source(tmp_path: Path) -> None:
    missing = _run_verify(tmp_path)
    assert missing.returncode == 2
    assert "INFERBENCH_INSTALLER_ARCHIVE" in missing.stderr

    both = _run_verify(
        tmp_path,
        INFERBENCH_INSTALLER_ARCHIVE=str(tmp_path / "a.tar.gz"),
        INFERBENCH_RUN_INSTALLER=str(tmp_path / "a.run"),
    )
    assert both.returncode == 2
    assert "only one of" in both.stderr


def test_verify_installer_k8s_rejects_noncanonical_canonical_archive(tmp_path: Path) -> None:
    artifact = tmp_path / "inferbench-installer-aarch64-20261223.run"
    artifact.write_bytes(b"not-a-release-installer")

    result = _run_verify(tmp_path, INFERBENCH_INSTALLER_ARCHIVE=str(artifact))

    assert result.returncode == 1
    assert "canonical installer must match" in result.stderr

    unversioned = tmp_path / "inferbench-installer-aarch64-20261223.tar.gz"
    unversioned.write_bytes(b"not-a-versioned-release-installer")
    result = _run_verify(tmp_path, INFERBENCH_INSTALLER_ARCHIVE=str(unversioned))

    assert result.returncode == 1
    assert "canonical installer must match" in result.stderr


def test_verify_installer_k8s_checks_installer_against_sibling_sha256sums(tmp_path: Path) -> None:
    artifact = tmp_path / f"inferbench-installer-aarch64-{__version__}-20261223.tar.gz"
    artifact.write_bytes(b"released-installer-bytes")
    (tmp_path / "SHA256SUMS").write_text(
        f"{'0' * 64}  {artifact.name}\n",
        encoding="utf-8",
    )

    result = _run_verify(tmp_path, INFERBENCH_INSTALLER_ARCHIVE=str(artifact))

    assert result.returncode == 1
    assert "SHA-256 mismatch" in result.stderr


def test_verify_installer_k8s_dockerfile_verifies_sha256_and_extracts_canonical_kit() -> None:
    dockerfile = INSTALLER_DOCKERFILE.read_text(encoding="utf-8")
    assert "ARG INSTALLER_SHA256" in dockerfile
    assert "sha256sum -c -" in dockerfile
    assert "*.tar.gz)" in dockerfile
    assert "tar -xzf" in dockerfile
    assert "/opt/inferbench-installer" in dockerfile


def test_verify_installer_k8s_checks_authenticated_doctor_and_seeded_agent_bank() -> None:
    script = VERIFY_SCRIPT.read_text(encoding="utf-8")
    assert "INFERBENCH_INSTALLER_ARCHIVE" in script
    assert "INFERBENCH_RUN_INSTALLER" in script
    assert "run_control_cli()" in script
    assert ". /etc/inferbench/control.env" in script
    assert "doctor --strict" in script
    assert "kit_manifest.json" in script
    assert "api agent-packages" in script
    assert "pod_sha256" in script
    assert "cp -p \"$INSTALLER_FILE\" \"${BUILD_CONTEXT}/${INSTALLER_BASENAME}\"" in script


def test_verify_installer_k8s_script_has_valid_bash_syntax() -> None:
    result = subprocess.run(["bash", "-n", str(VERIFY_SCRIPT)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
