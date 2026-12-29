#!/usr/bin/env python3
"""Require every release archive to embed the exact Agent Skills and runtime guide snapshot from its tag."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tarfile
import zipfile
from pathlib import Path

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

SKILLS_PREFIX = ".agents/skills/"
MACOS_SKILL_NAMES = frozenset(
    {
        "inferbench-analysis",
        "inferbench-loadgen",
        "inferbench-observability",
        "inferbench-qa",
        "inferbench-topology",
    }
)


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


def _skills_zip_snapshot(
    path: Path,
) -> tuple[dict[str, str], bytes, bytes, dict[str, object]]:
    skills: dict[str, str] = {}
    agents_md = b""
    tool_contract = b""
    manifest: dict[str, object] = {}
    with zipfile.ZipFile(path, "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename
            data = archive.read(info)
            if name == "AGENTS.md":
                agents_md = data
            elif name == "tool_contract.json":
                tool_contract = data
            elif name == "manifest.json":
                manifest = json.loads(data.decode("utf-8"))
            elif name.startswith("inferbench-"):
                skills[f".agents/skills/{name}"] = _sha256(data)
            else:
                raise ValueError(f"Agent Skills zip {path.name} contains unexpected member (must be pure text, no wheels): {name!r}")
    return skills, agents_md, tool_contract, manifest


def verify_release_skills(directory: Path, repo_root: Path) -> list[str]:
    """Verify all Linux archives, macOS scoped bundle, and standalone skills zip match the tag."""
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
        actual_macos, macos_guides = _archive_snapshot(macos[0])
        _assert_snapshot(macos[0], actual_macos, expected_macos)
        _assert_snapshot(macos[0], macos_guides, {".agents/AGENTS.md": expected_runtime_agents_md})
        verified.append(macos[0].name)

    skills_zips = sorted(directory.glob("inferbench-agent-skills-*.zip"))
    if skills_zips:
        if len(skills_zips) != 1:
            raise ValueError(f"Expected at most one Agent Skills zip, found {[p.name for p in skills_zips]}")
        zip_path = skills_zips[0]
        actual_zip_skills, zip_agents_md, zip_contract, zip_manifest = _skills_zip_snapshot(zip_path)
        _assert_snapshot(zip_path, actual_zip_skills, expected)
        if _sha256(zip_agents_md) != expected_runtime_agents_md:
            raise ValueError(f"Agent Skills snapshot mismatch for {zip_path.name}: AGENTS.md differs")
        expected_contract = (repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json").read_bytes()
        if _sha256(zip_contract) != _sha256(expected_contract):
            raise ValueError(f"Agent Skills snapshot mismatch for {zip_path.name}: tool_contract.json differs")
        if zip_manifest.get("includes_tool_contract") is not True or zip_manifest.get("transport") != "http":
            raise ValueError(
                f"Agent Skills manifest invalid for {zip_path.name}: expected transport='http' and includes_tool_contract=true"
            )
        content_sha = str(zip_manifest.get("content_sha256") or "")
        bundle_digest = str(zip_manifest.get("bundle_digest") or "")
        if not _HEX64_RE.fullmatch(content_sha) or not _HEX64_RE.fullmatch(bundle_digest):
            raise ValueError(
                f"Agent Skills manifest invalid for {zip_path.name}: missing or invalid content_sha256/bundle_digest"
            )
        files_sha = zip_manifest.get("files_sha256")
        if not isinstance(files_sha, dict) or not files_sha:
            raise ValueError(f"Agent Skills manifest invalid for {zip_path.name}: missing files_sha256")
        norm_files = {str(k): str(files_sha[k]) for k in sorted(files_sha)}
        recomputed_content = _sha256(
            json.dumps(norm_files, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        )
        if recomputed_content != content_sha:
            raise ValueError(
                f"Agent Skills manifest invalid for {zip_path.name}: content_sha256 mismatch with files_sha256"
            )
        recomputed_bundle = _sha256(
            json.dumps(
                {
                    "version": str(zip_manifest.get("version") or ""),
                    "protocol_version": str(zip_manifest.get("protocol_version") or ""),
                    "content_sha256": content_sha,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        )
        if recomputed_bundle != bundle_digest:
            raise ValueError(
                f"Agent Skills manifest invalid for {zip_path.name}: bundle_digest mismatch"
            )
        verified.append(zip_path.name)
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
