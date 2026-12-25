#!/usr/bin/env python3
"""Require every release archive to embed the exact Agent Skills and runtime guide snapshot from its tag."""

from __future__ import annotations

import argparse
import hashlib
import tarfile
from pathlib import Path

SKILLS_PREFIX = ".agents/skills/"
MACOS_SKILL_NAMES = frozenset({"inferbench-analysis", "inferbench-qa"})


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_skills_snapshot(repo_root: Path) -> dict[str, str]:
    skills_root = repo_root / ".agents" / "skills"
    if not skills_root.is_dir():
        raise ValueError(f"Agent Skills source directory is missing: {skills_root}")
    snapshot = {
        path.relative_to(repo_root).as_posix(): _sha256(path.read_bytes())
        for path in sorted(skills_root.rglob("*"))
        if path.is_file()
    }
    if not snapshot:
        raise ValueError(f"Agent Skills source directory is empty: {skills_root}")
    return snapshot


def _archive_snapshot(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    skills: dict[str, str] = {}
    guides: dict[str, str] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            is_skill = member.name.startswith(SKILLS_PREFIX)
            is_guide = member.name in {"AGENTS.md", ".agents/AGENTS.md"}
            if not is_skill and not is_guide:
                continue
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"Agent Skills snapshot mismatch for {path.name}: non-file member {member.name!r}")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError(f"Agent Skills snapshot mismatch for {path.name}: cannot read {member.name!r}")
            digest = _sha256(stream.read())
            if is_skill:
                skills[member.name] = digest
            else:
                guides[member.name] = digest
    return skills, guides


def _assert_snapshot(archive: Path, actual: dict[str, str], expected: dict[str, str]) -> None:
    if actual == expected:
        return
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    changed = sorted(key for key in actual.keys() & expected.keys() if actual[key] != expected[key])
    raise ValueError(
        f"Agent Skills snapshot mismatch for {archive.name}: "
        f"missing={missing} extra={extra} changed={changed}"
    )


def verify_release_skills(directory: Path, repo_root: Path) -> list[str]:
    """Verify all Linux archives have every tag skill byte and macOS has its scoped subset."""
    expected = _source_skills_snapshot(repo_root)
    agents = sorted(directory.glob("inferbench-agent-*.tar.gz"))
    installers = sorted(directory.glob("inferbench-installer-*.tar.gz"))
    if len(agents) != 2:
        raise ValueError(f"Expected exactly two Agent archives, found {[p.name for p in agents]}")
    if len(installers) != 2:
        raise ValueError(f"Expected exactly two installer archives, found {[p.name for p in installers]}")

    expected_agents_md = _sha256((repo_root / "AGENTS.md").read_bytes())
    expected_runtime_agents_md = _sha256((repo_root / ".agents" / "AGENTS.md").read_bytes())
    expected_guides = {
        "AGENTS.md": expected_agents_md,
        ".agents/AGENTS.md": expected_runtime_agents_md,
    }
    verified: list[str] = []
    for archive in [*agents, *installers]:
        actual, guides = _archive_snapshot(archive)
        _assert_snapshot(archive, actual, expected)
        _assert_snapshot(archive, guides, expected_guides)
        verified.append(archive.name)

    macos = sorted(directory.glob("inferbench-analysis-macos-arm64-*.tar.gz"))
    if len(macos) > 1:
        raise ValueError(f"Expected at most one macOS analysis archive, found {[p.name for p in macos]}")
    if macos:
        expected_macos = {
            name: digest
            for name, digest in expected.items()
            if name.split("/")[2] in MACOS_SKILL_NAMES
        }
        actual_macos, _ = _archive_snapshot(macos[0])
        _assert_snapshot(macos[0], actual_macos, expected_macos)
        verified.append(macos[0].name)
    return sorted(verified)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args()
    verified = verify_release_skills(args.directory, args.repo_root)
    print(f"Verified tag Agent Skills snapshot in {len(verified)} release archives: {', '.join(verified)}")


if __name__ == "__main__":
    main()
