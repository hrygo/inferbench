"""Control-plane installation must validate and seed both platform agents."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from inferbench import PROTOCOL_VERSION, __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_INSTALLER = REPO_ROOT / "deploy" / "install-control.sh"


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
        + '\nverify_platform_agent_coverage "$3"\n',
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script), str(local), str(tmp_path), str(dest)],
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
        + '\nverify_platform_agent_coverage "$1"\n',
        encoding="utf-8",
    )
    verify = subprocess.run(["bash", str(script), str(tmp_path / "kits")], capture_output=True, text=True)
    assert verify.returncode != 0
    assert "not all-platform" in verify.stderr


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
    assert 'verify_platform_agent_coverage "$agent_kits_dir"' in text
    service_start = text.index("Starting control plane service")
    assert text.find(
        'if ! finalize_control_assets "$REL_DIR" "$AGENT_KITS_DIR" "$REQUIRE_AGENT_BANK"; then',
        service_start,
    ) > service_start
