"""Artifact profile and embedded cross-architecture agent contracts."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from inferbench import __version__
from inferbench.adapters.packaging import OfflineKitBuilder
from inferbench.adapters.packaging.artifact_profiles import ARTIFACT_PROFILES, ArtifactProfile
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.cli.main import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _inputs(tmp_path: Path) -> tuple[Path, Path]:
    runtime = tmp_path / "runtime"
    _write(runtime / "bin" / "python3", "#!/bin/sh\n")
    _write(runtime / "lib" / "python3.14" / "os.py")
    pydeps = tmp_path / "pydeps"
    _write(pydeps / "fastapi" / "__init__.py")
    return runtime, pydeps


def test_artifact_profiles_are_single_source_of_role_contract() -> None:
    assert ARTIFACT_PROFILES["offline-kit"] == ArtifactProfile(
        name="offline-kit",
        prefix="inferbench-offline-kit",
        kit="inferbench-offline-kit",
        role=None,
        installer_script=None,
    )
    assert ARTIFACT_PROFILES["installer"] == ArtifactProfile(
        name="installer",
        prefix="inferbench-installer",
        kit="inferbench-installer",
        role="all",
        installer_script="deploy/install-inferbench.sh",
    )
    from inferbench.adapters.packaging.offline_kit_builder import ROLE_ARCHIVE_SPECS

    assert ROLE_ARCHIVE_SPECS == {
        "all": ("inferbench-installer", "deploy/install-inferbench.sh"),
        "control": ("inferbench-control", "deploy/install-control.sh"),
        "agent": ("inferbench-agent", "deploy/bootstrap-agent.sh"),
    }


def _build_agents(tmp_path: Path) -> tuple[OfflineKitBuilder, dict[str, object], dict[str, Path]]:
    runtime, pydeps = _inputs(tmp_path)
    builder = OfflineKitBuilder(REPO_ROOT)
    kwargs = {
        "runtime_dirs": {"x86_64": runtime, "aarch64": runtime},
        "dependency_dirs": {"x86_64": pydeps, "aarch64": pydeps},
        "external_tools": (),
        "self_contained_required": True,
    }
    agents = builder.build(
        arches=("x86_64", "aarch64"), profile="agent", output_dir=tmp_path / "agents", **kwargs
    )
    by_arch = {agent.arch: agent for agent in agents}
    return builder, by_arch, kwargs  # type: ignore[return-value]


def test_agent_profile_builds_only_canonical_full_agent_archive(tmp_path: Path) -> None:
    _builder, agents, _kwargs = _build_agents(tmp_path)
    assert set(agents) == {"x86_64", "aarch64"}
    for arch, built in agents.items():
        assert built.archive_path.name.startswith(f"inferbench-agent-{arch}-")
        assert re.fullmatch(
            rf"inferbench-agent-{arch}-{re.escape(__version__)}-\d{{8}}\.tar\.gz",
            built.archive_path.name,
        )
        assert built.profile == "agent"
        assert not built.embedded_agents
        with tarfile.open(built.archive_path, "r:gz") as archive:
            manifest = json.loads(archive.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
            names = set(archive.getnames())
            quickstart = archive.extractfile("QUICKSTART.md").read().decode("utf-8")  # type: ignore[union-attr]
        assert manifest["kit"] == "inferbench-agent"
        assert manifest["role"] == "agent"
        assert manifest["arch"] == arch
        assert manifest["installer_script"] == "deploy/bootstrap-agent.sh"
        assert manifest["archive"] == built.archive_path.name
        assert "deploy/bootstrap-agent.sh" in names
        assert "--kit-tar" in quickstart
        assert ".run" not in quickstart


def test_installer_embeds_exact_opposite_arch_agent_and_bank_checksum(tmp_path: Path) -> None:
    builder, agents, kwargs = _build_agents(tmp_path)
    arm_agent = agents["aarch64"]
    assert isinstance(arm_agent.archive_path, Path)
    installer = builder.build(
        arches=("x86_64",),
        profile="installer",
        embedded_agent_archives={"aarch64": arm_agent.archive_path},
        output_dir=tmp_path / "release",
        **kwargs,
    )[0]

    assert installer.profile == "installer"
    assert installer.archive_path.name.startswith("inferbench-installer-x86_64-")
    assert re.fullmatch(
        rf"inferbench-installer-x86_64-{re.escape(__version__)}-\d{{8}}\.tar\.gz",
        installer.archive_path.name,
    )
    assert list((tmp_path / "release").glob("*.tar.gz")) == [installer.archive_path]
    embedded_path = f"agent-packages/aarch64/{arm_agent.archive_path.name}"
    with tarfile.open(installer.archive_path, "r:gz") as archive:
        manifest = json.loads(archive.extractfile("kit_manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
        nested = archive.extractfile(embedded_path).read()  # type: ignore[union-attr]
        sums = archive.extractfile("agent-packages/SHA256SUMS").read().decode("utf-8")  # type: ignore[union-attr]
        names = set(archive.getnames())
    assert nested == arm_agent.archive_path.read_bytes()
    assert hashlib.sha256(nested).hexdigest() == arm_agent.sha256
    assert sums == f"{arm_agent.sha256}  aarch64/{arm_agent.archive_path.name}\n"
    assert manifest["kit"] == "inferbench-installer"
    assert manifest["role"] == "all"
    assert manifest["installer_script"] == "deploy/install-inferbench.sh"
    assert manifest["agent_packages"] == [
        {
            "arch": "x86_64",
            "source": "self",
            "filename": installer.archive_path.name,
        },
        {
            "arch": "aarch64",
            "source": "embedded",
            "path": embedded_path,
            "sha256": arm_agent.sha256,
            "size_bytes": arm_agent.archive_path.stat().st_size,
        },
    ]
    assert installer.embedded_agents == tuple(manifest["agent_packages"][1:])
    assert "agent-packages/SHA256SUMS" in names


def test_arm_installer_accepts_only_x86_64_opposite_agent(tmp_path: Path) -> None:
    builder, agents, kwargs = _build_agents(tmp_path)
    x86_agent = agents["x86_64"]
    assert isinstance(x86_agent.archive_path, Path)
    installer = builder.build(
        arches=("aarch64",),
        profile="installer",
        embedded_agent_archives={"x86_64": x86_agent.archive_path},
        output_dir=tmp_path / "release",
        **kwargs,
    )[0]
    with tarfile.open(installer.archive_path, "r:gz") as archive:
        names = set(archive.getnames())
    assert f"agent-packages/x86_64/{x86_agent.archive_path.name}" in names
    assert not any(name.startswith("agent-packages/aarch64/") for name in names)


@pytest.mark.parametrize("bad_mapping_kind", ["missing", "same_arch"])
def test_installer_rejects_incomplete_or_wrong_arch_mapping(tmp_path: Path, bad_mapping_kind: str) -> None:
    builder, agents, kwargs = _build_agents(tmp_path)
    mapping: dict[str, Path] = {}
    if bad_mapping_kind == "same_arch":
        mapping = {"x86_64": agents["x86_64"].archive_path}  # type: ignore[union-attr]
    out = tmp_path / f"release-{bad_mapping_kind}"
    with pytest.raises(ValueError, match="opposite|aarch64"):
        builder.build(
            arches=("x86_64",),
            profile="installer",
            embedded_agent_archives=mapping,
            output_dir=out,
            **kwargs,
        )
    assert not list(out.glob("*.tar.gz"))


def test_installer_rejects_archive_that_is_not_matching_complete_agent(tmp_path: Path) -> None:
    builder, agents, kwargs = _build_agents(tmp_path)
    wrong = tmp_path / "wrong-agent" / agents["x86_64"].archive_path.name.replace("x86_64", "aarch64")  # type: ignore[union-attr]
    wrong.parent.mkdir(parents=True)
    shutil.copyfile(agents["x86_64"].archive_path, wrong)
    out = tmp_path / "release-wrong"
    with pytest.raises(ValueError, match="arch"):
        builder.build(
            arches=("x86_64",),
            profile="installer",
            embedded_agent_archives={"aarch64": wrong},
            output_dir=out,
            **kwargs,
        )
    assert not list(out.glob("*.tar.gz"))


def test_cli_exposes_artifact_profile_defaults_and_embedded_flag() -> None:
    default = build_parser().parse_args(["build-kit"])
    assert default.artifact_profile == "offline-kit"
    assert default.embedded_agent_archive == []
    parsed = build_parser().parse_args(
        [
            "build-kit",
            "--artifact-profile",
            "installer",
            "--embedded-agent-archive",
            "aarch64=/tmp/arm-agent.tar.gz",
        ]
    )
    assert parsed.artifact_profile == "installer"
    assert parsed.embedded_agent_archive == ["aarch64=/tmp/arm-agent.tar.gz"]


def test_build_kit_cli_installer_accepts_opposite_agent_and_reports_it(tmp_path: Path) -> None:
    _builder, agents, kwargs = _build_agents(tmp_path)
    runtime, pydeps = _inputs(tmp_path)
    out = tmp_path / "release-cli"
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        rc = cli_main(
            [
                "build-kit",
                "--repo-root", str(REPO_ROOT),
                "--output-dir", str(out),
                "--arch", "x86_64",
                "--external-tools", "none",
                "--runtime-dir", f"x86_64={runtime}",
                "--pydeps-dir", f"x86_64={pydeps}",
                "--artifact-profile", "installer",
                "--embedded-agent-archive", f"aarch64={agents['aarch64'].archive_path}",
            ]
        )
    assert rc == 0
    artifact = json.loads(buffer.getvalue())["artifacts"][0]
    assert artifact["profile"] == "installer"
    assert artifact["archive"].endswith(".tar.gz")
    assert Path(artifact["archive"]).name.startswith("inferbench-installer-x86_64-")
    assert artifact["embedded_agents"][0]["arch"] == "aarch64"
    assert len(list(out.glob("*.tar.gz"))) == 1


@pytest.mark.parametrize("extra", [
    ["--artifact-profile", "installer"],
    ["--artifact-profile", "installer", "--emit-role-archives"],
    ["--artifact-profile", "agent", "--emit-run"],
])
def test_build_kit_cli_rejects_installer_without_agent_or_mixed_legacy_flags(
    tmp_path: Path, extra: list[str]
) -> None:
    runtime, pydeps = _inputs(tmp_path)
    out = tmp_path / "release-bad-cli"
    with pytest.raises(ValueError):
        cli_main(
            [
                "build-kit",
                "--repo-root", str(REPO_ROOT),
                "--output-dir", str(out),
                "--arch", "x86_64",
                "--external-tools", "none",
                "--runtime-dir", f"x86_64={runtime}",
                "--pydeps-dir", f"x86_64={pydeps}",
                *extra,
            ]
        )
    assert not list(out.glob("*.tar.gz"))


def test_build_kit_cli_rejects_duplicate_embedded_arch_before_building(tmp_path: Path) -> None:
    _builder, agents, _kwargs = _build_agents(tmp_path)
    runtime, pydeps = _inputs(tmp_path)
    out = tmp_path / "release-duplicate"
    arm = agents["aarch64"].archive_path
    with pytest.raises(ValueError, match="Duplicate embedded agent architecture"):
        cli_main(
            [
                "build-kit",
                "--repo-root", str(REPO_ROOT),
                "--output-dir", str(out),
                "--arch", "x86_64",
                "--external-tools", "none",
                "--runtime-dir", f"x86_64={runtime}",
                "--pydeps-dir", f"x86_64={pydeps}",
                "--artifact-profile", "installer",
                "--embedded-agent-archive", f"aarch64={arm}",
                "--embedded-agent-archive", f"aarch64={arm}",
            ]
        )
    assert not list(out.glob("*.tar.gz"))
