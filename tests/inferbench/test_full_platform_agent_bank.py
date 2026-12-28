"""Control-plane installation must validate and seed both platform agents."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.packaging.agent_bank_export import (
    export_host_agent_archive,
    normalize_host_arch,
    resolve_embedded_identity,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_INSTALLER = REPO_ROOT / "deploy" / "install-control.sh"
OPPOSITE_ARCH = {"x86_64": "aarch64", "aarch64": "x86_64"}


def _seeding_block() -> str:
    text = CONTROL_INSTALLER.read_text(encoding="utf-8")
    start = text.index("# >>> agent-kits-seeding")
    end = text.index("# <<< agent-kits-seeding") + len("# <<< agent-kits-seeding")
    return text[start:end]


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _agent_archive(arch: str, version: str = __version__) -> bytes:
    manifest = {
        "arch": arch,
        "role": "agent",
        "self_contained": True,
        "inferbench_version": version,
        "protocol_version": PROTOCOL_VERSION,
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        raw = json.dumps(manifest).encode("utf-8")
        info = tarfile.TarInfo("kit_manifest.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    return buffer.getvalue()


def _make_bank(root: Path, arches: tuple[str, ...] = ("aarch64",)) -> Path:
    bank = root / "agent-packages"
    lines = []
    for arch in arches:
        relative = f"{arch}/inferbench-agent-{arch}-{__version__}-20261223.tar.gz"
        payload = _agent_archive(arch)
        _write(bank / relative, payload)
        lines.append(f"{hashlib.sha256(payload).hexdigest()}  {relative}\n")
    _write(bank / "SHA256SUMS", "".join(lines).encode())
    _write(
        root / "kit_manifest.json",
        json.dumps({
            "inferbench_version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "agent_packages": [f"inferbench-agent-{arch}-{__version__}-20261223.tar.gz" for arch in arches],
        }).encode("utf-8"),
    )
    return bank


def _run_seed(tmp_path: Path, local_bytes: bytes = b"x86 local agent") -> subprocess.CompletedProcess[str]:
    local = tmp_path / f"inferbench-agent-x86_64-{__version__}-20261223.tar.gz"
    _write(local, local_bytes)
    dest = tmp_path / "kits"
    script = tmp_path / "seed.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        + _seeding_block()
        + '\nmkdir -p "$3"\nseed_full_platform_agent_bank "$2" "$3"\n'
        + '\nseed_agent_package_file "$1" "$3" >/dev/null\n'
        + '\nverify_platform_agent_coverage "$3" "$4"\n',
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script), str(local), str(tmp_path), str(dest), __version__],
        capture_output=True,
        text=True,
        check=False,
    )


def test_installer_bank_seeds_complete_opposite_arch_and_local_agent(
    tmp_path: Path,
) -> None:
    _make_bank(tmp_path)
    result = _run_seed(tmp_path)
    assert result.returncode == 0, result.stderr
    names = {path.name for path in (tmp_path / "kits").iterdir()}
    assert names == {
        f"inferbench-agent-x86_64-{__version__}-20261223.tar.gz",
        f"inferbench-agent-aarch64-{__version__}-20261223.tar.gz",
    }


def test_tampered_embedded_agent_fails_sha256_validation_before_seeding(tmp_path: Path) -> None:
    _make_bank(tmp_path)
    agent = (
        tmp_path
        / "agent-packages"
        / "aarch64"
        / f"inferbench-agent-aarch64-{__version__}-20261223.tar.gz"
    )
    agent.write_bytes(agent.read_bytes() + b"tamper")
    result = _run_seed(tmp_path)
    assert result.returncode != 0
    assert "SHA-256 mismatch" in result.stderr
    assert not (tmp_path / "kits" / agent.name).exists()


@pytest.mark.parametrize(
    "bad_relative",
    ["../escape.tar.gz", "aarch64/../../escape.tar.gz", "/tmp/escape.tar.gz", "arm/inferbench-agent-arm-20261223.tar.gz"],
)
def test_malformed_or_unsafe_bank_paths_are_rejected(tmp_path: Path, bad_relative: str) -> None:
    _write(
        tmp_path / "agent-packages" / "SHA256SUMS",
        f"{'a' * 64}  {bad_relative}\n".encode(),
    )
    result = _run_seed(tmp_path)
    assert result.returncode != 0
    assert "ERROR" in result.stderr


def test_missing_required_architecture_coverage_fails(tmp_path: Path) -> None:
    _make_bank(tmp_path)
    result = _run_seed(tmp_path)
    assert result.returncode == 0
    # Remove the seeded opposite-arch agent and prove a local-only directory is
    # not mistaken for complete all-platform coverage.
    (tmp_path / "kits" / f"inferbench-agent-aarch64-{__version__}-20261223.tar.gz").unlink()
    script = tmp_path / "verify.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + _seeding_block()
        + '\nverify_platform_agent_coverage "$1" "$2"\n',
        encoding="utf-8",
    )
    verify = subprocess.run(
        ["bash", str(script), str(tmp_path / "kits"), __version__],
        capture_output=True,
        text=True,
    )
    assert verify.returncode != 0
    assert "not all-platform" in verify.stderr


def _make_installer_payload(
    root: Path,
    *,
    host_arch: str,
    version: str = __version__,
    date_tag: str = "20261223",
) -> Path:
    opposite = OPPOSITE_ARCH[host_arch]
    embedded_rel = f"{opposite}/inferbench-agent-{opposite}-{version}-{date_tag}.tar.gz"
    embedded_bytes = _agent_archive(opposite, version=version)
    _write(root / "agent-packages" / embedded_rel, embedded_bytes)
    _write(
        root / "agent-packages" / "SHA256SUMS",
        f"{hashlib.sha256(embedded_bytes).hexdigest()}  {embedded_rel}\n".encode(),
    )
    _write(
        root / "kit_manifest.json",
        json.dumps(
            {
                "kit": "inferbench-installer",
                "role": "all",
                "arch": host_arch,
                "archive": f"inferbench-installer-{host_arch}-{version}-{date_tag}.tar.gz",
                "installer_script": "deploy/install-inferbench.sh",
                "quickstart": "QUICKSTART.md",
                "inferbench_version": version,
                "protocol_version": PROTOCOL_VERSION,
                "self_contained": True,
                "has_bundled_runtime": True,
                "has_pydeps": True,
                "has_tool_runtime": True,
                "has_toolchains": True,
                "files": [
                    "deploy/bootstrap-agent.sh",
                    "inferbench/__init__.py",
                    "AGENTS.md",
                    "QUICKSTART.md",
                ],
                "agent_packages": [
                    {
                        "arch": host_arch,
                        "source": "self",
                        "filename": f"inferbench-installer-{host_arch}-{version}-{date_tag}.tar.gz",
                    },
                    {
                        "arch": opposite,
                        "source": "embedded",
                        "path": f"agent-packages/{embedded_rel}",
                        "sha256": hashlib.sha256(embedded_bytes).hexdigest(),
                    },
                ],
            }
        ).encode("utf-8"),
    )
    for rel, data in (
        ("deploy/bootstrap-agent.sh", b"#!/usr/bin/env bash\nexit 0\n"),
        ("runtime/bin/python3", b"\x7fELFstub"),
        ("pydeps/fastapi/__init__.py", b""),
        ("AGENTS.md", b"# Agents\n"),
        ("QUICKSTART.md", b"# old installer quickstart\n"),
    ):
        _write(root / rel, data)
    # The shell helper imports the export module from the payload root, so carry
    # the real package tree just like an installed installer release does.
    shutil.copytree(
        REPO_ROOT / "inferbench",
        root / "inferbench",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    # Runtime caches created by the running control plane must not leak into the
    # exported standalone Agent archive.
    _write(root / "__pycache__" / "junk.pyc", b"junk")
    _write(root / "inferbench" / "__pycache__" / "cache.pyc", b"junk")
    _write(root / "inferbench" / "stale.pyo", b"junk")
    return root


def test_resolve_embedded_identity_matches_opposite_package_identity() -> None:
    manifest = {
        "inferbench_version": __version__,
        "agent_packages": [
            {"arch": "aarch64", "source": "self"},
            {
                "arch": "x86_64",
                "source": "embedded",
                "path": f"agent-packages/x86_64/inferbench-agent-x86_64-{__version__}-20261225.tar.gz",
            },
        ],
    }
    archive_name, version, date_tag = resolve_embedded_identity(manifest, "aarch64")
    assert archive_name == f"inferbench-agent-aarch64-{__version__}-20261225.tar.gz"
    assert version == __version__
    assert date_tag == "20261225"
    with pytest.raises(ValueError, match="version/date identity|embedded agent"):
        resolve_embedded_identity(
            {
                **manifest,
                "agent_packages": [
                    manifest["agent_packages"][1],
                    {
                        "arch": "x86_64",
                        "source": "embedded",
                        "path": f"agent-packages/x86_64/inferbench-agent-x86_64-{__version__}-20261224.tar.gz",
                    },
                ],
            },
            "aarch64",
        )


def test_export_host_agent_archive_from_installer_payload(tmp_path: Path) -> None:
    host_arch = normalize_host_arch()
    payload = _make_installer_payload(tmp_path / "payload", host_arch=host_arch)
    kits = tmp_path / "kits"

    archive_path, created = export_host_agent_archive(
        payload_root=payload,
        output_dir=kits,
        host_arch=host_arch,
        expected_version=__version__,
    )
    assert created is True
    assert archive_path.name == f"inferbench-agent-{host_arch}-{__version__}-20261223.tar.gz"
    with tarfile.open(archive_path, "r:gz") as archive:
        names = set(archive.getnames())
        manifest_file = archive.extractfile("kit_manifest.json")
        assert manifest_file is not None
        manifest = json.loads(manifest_file.read().decode("utf-8"))
        quickstart = archive.extractfile("QUICKSTART.md")
        assert quickstart is not None
        quickstart_text = quickstart.read().decode("utf-8")

    assert manifest["kit"] == "inferbench-agent"
    assert manifest["role"] == "agent"
    assert manifest["arch"] == host_arch
    assert manifest["archive"] == archive_path.name
    assert manifest["installer_script"] == "deploy/bootstrap-agent.sh"
    assert manifest["inferbench_version"] == __version__
    assert manifest["protocol_version"] == PROTOCOL_VERSION
    assert "agent_packages" not in manifest
    assert set(manifest["files"]) <= names
    assert "deploy/bootstrap-agent.sh" in names
    assert "runtime/bin/python3" in names
    assert "pydeps/fastapi/__init__.py" in names
    assert not any(name.startswith("agent-packages/") for name in names)
    assert not any("__pycache__" in name or name.endswith((".pyc", ".pyo")) for name in names)
    assert "role: `agent`" in quickstart_text

    first_bytes = archive_path.read_bytes()
    again_path, again_created = export_host_agent_archive(
        payload_root=payload,
        output_dir=kits,
        host_arch=host_arch,
        expected_version=__version__,
    )
    assert again_created is False
    assert again_path == archive_path
    assert again_path.read_bytes() == first_bytes

    with pytest.raises(ValueError, match="does not match expected"):
        export_host_agent_archive(
            payload_root=payload,
            output_dir=tmp_path / "other",
            host_arch=host_arch,
            expected_version="9.9.9",
        )


def test_export_host_agent_archive_rejects_non_installer_payload_and_arch_mismatch(tmp_path: Path) -> None:
    host_arch = normalize_host_arch()
    payload = _make_installer_payload(tmp_path / "payload", host_arch=host_arch)
    manifest_path = payload / "kit_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["role"] = "control"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="role must be 'all'"):
        export_host_agent_archive(payload_root=payload, output_dir=tmp_path / "kits", host_arch=host_arch)

    manifest["role"] = "all"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    other_arch = OPPOSITE_ARCH[host_arch]
    with pytest.raises(ValueError, match="arch mismatch"):
        export_host_agent_archive(payload_root=payload, output_dir=tmp_path / "kits", host_arch=other_arch)


def test_export_host_agent_archive_shell_integration_seeds_versioned_coverage(tmp_path: Path) -> None:
    host_arch = normalize_host_arch()
    opposite = OPPOSITE_ARCH[host_arch]
    payload = _make_installer_payload(tmp_path / "payload", host_arch=host_arch)
    kits = tmp_path / "kits"
    script = tmp_path / "export.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + _seeding_block()
        + '\nmkdir -p "$2"\nseed_full_platform_agent_bank "$1" "$2"\n'
        + '\nexport_host_arch_agent_package "$1" "$2" "$3"\n'
        + '\nverify_platform_agent_coverage "$2" "$3"\n',
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "RUNTIME_PYTHON": sys.executable,
        "PYTHONPATH": str(REPO_ROOT),
    }
    result = subprocess.run(
        ["bash", str(script), str(payload), str(kits), __version__],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(path.name for path in kits.iterdir()) == sorted(
        [
            f"inferbench-agent-{host_arch}-{__version__}-20261223.tar.gz",
            f"inferbench-agent-{opposite}-{__version__}-20261223.tar.gz",
        ]
    )


def test_verify_platform_agent_coverage_requires_target_version(tmp_path: Path) -> None:
    script = tmp_path / "verify.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + _seeding_block()
        + '\nverify_platform_agent_coverage "$1" "$2"\n',
        encoding="utf-8",
    )
    kits = tmp_path / "kits"
    kits.mkdir()
    # Only old-version packages: arch coverage alone must not pass target-version gating.
    (kits / "inferbench-agent-x86_64-0.0.1-20260101.tar.gz").write_bytes(b"old")
    (kits / "inferbench-agent-aarch64-0.0.1-20260101.tar.gz").write_bytes(b"old")
    old_only = subprocess.run(
        ["bash", str(script), str(kits), __version__],
        capture_output=True,
        text=True,
        check=False,
    )
    assert old_only.returncode != 0
    assert f"not all-platform for version {__version__}" in old_only.stderr

    (kits / f"inferbench-agent-x86_64-{__version__}-20261223.tar.gz").write_bytes(b"new")
    partial = subprocess.run(
        ["bash", str(script), str(kits), __version__],
        capture_output=True,
        text=True,
        check=False,
    )
    assert partial.returncode != 0
    assert "aarch64=0" in partial.stderr

    (kits / f"inferbench-agent-aarch64-{__version__}-20261223.tar.gz").write_bytes(b"new")
    complete = subprocess.run(
        ["bash", str(script), str(kits), __version__],
        capture_output=True,
        text=True,
        check=False,
    )
    assert complete.returncode == 0, complete.stderr


def test_install_control_validates_bank_before_mutation_and_seeds_after_health() -> None:
    text = CONTROL_INSTALLER.read_text(encoding="utf-8")
    assert 'manifest.get("agent_packages")' in text
    assert 'PAYLOAD_ROOT=' not in text
    # Validation happens before any host mutation (before the static snapshot),
    # while seeding into the live kits directory is deferred until the new control
    # plane has passed its health check.
    assert 'if ! validate_embedded_agent_bank "$REL_DIR"; then' in text
    assert text.index('if ! validate_embedded_agent_bank "$REL_DIR"; then') < text.index(
        'echo "==> [control] Capturing static SQLite'
    )
    assert 'seed_full_platform_agent_bank "$rel_dir" "$agent_kits_dir"' in text
    assert 'export_host_arch_agent_package "$rel_dir" "$agent_kits_dir" "$expected_version"' in text
    assert 'verify_platform_agent_coverage "$agent_kits_dir" "$expected_version"' in text
    export_pos = text.index('export_host_arch_agent_package "$rel_dir" "$agent_kits_dir" "$expected_version"')
    verify_pos = text.index('verify_platform_agent_coverage "$agent_kits_dir" "$expected_version"')
    assert export_pos < verify_pos
    service_start = text.index("Starting control plane service")
    assert text.find(
        'if ! finalize_control_assets "$REL_DIR" "$AGENT_KITS_DIR" "$REQUIRE_AGENT_BANK"; then',
        service_start,
    ) > service_start
