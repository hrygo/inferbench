#!/usr/bin/env python3
"""Build the standalone pure-text HTTP-first Agent Skills zip bundle (zero wheels/binaries)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def build_release_skills_bundle(
    *,
    repo_root: Path,
    output_dir: Path,
    version: str,
) -> Path:
    repo_root_str = str(repo_root.resolve())
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)

    from inferbench import PROTOCOL_VERSION
    from inferbench.interfaces.control_api.routes_agent import build_skills_bundle_bytes

    skills_root = repo_root / ".agents" / "skills"
    agents_md = repo_root / ".agents" / "AGENTS.md"
    contract = repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
    if not skills_root.is_dir():
        raise FileNotFoundError(f"Skills directory not found: {skills_root}")
    if not agents_md.is_file():
        raise FileNotFoundError(f"Runtime AGENTS.md not found: {agents_md}")
    if not contract.is_file():
        raise FileNotFoundError(f"tool_contract.json not found: {contract}")

    payload = build_skills_bundle_bytes(
        skills_root,
        agents_md_path=agents_md,
        tool_contract_path=contract,
        version=version,
        protocol_version=PROTOCOL_VERSION,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"inferbench-agent-skills-{version}.zip"
    out_path.write_bytes(payload)
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    out_path = build_release_skills_bundle(
        repo_root=args.repo_root,
        output_dir=args.output_dir,
        version=args.version,
    )
    print(f"Built {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
