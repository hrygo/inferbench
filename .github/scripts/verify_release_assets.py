#!/usr/bin/env python3
"""Verify the complete, exactly-named release asset set before publication."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


def verify_release_assets(directory: Path, version: str) -> list[str]:
    files = {path.name for path in directory.iterdir() if path.is_file()}
    wheels = sorted(name for name in files if name.endswith(".whl"))
    sdists = sorted(
        name
        for name in files
        if name.endswith(".tar.gz")
        and not name.startswith(
            (
                "inferbench-installer-",
                "inferbench-agent-",
                "inferbench-analysis-macos-arm64-",
            )
        )
    )
    if len(wheels) != 1:
        raise ValueError(f"Expected exactly one wheel, found {wheels}")
    if len(sdists) != 1:
        raise ValueError(f"Expected exactly one sdist, found {sdists}")
    if version not in wheels[0] or version not in sdists[0]:
        raise ValueError(
            f"Expected version {version} in wheel and sdist, found {wheels} and {sdists}"
        )
    remaining = files - {wheels[0], sdists[0]}
    escaped_version = re.escape(version)
    skills_zip = f"inferbench-agent-skills-{version}.zip"
    if skills_zip not in remaining:
        raise ValueError(
            f"Expected release skills bundle {skills_zip}, all files: {sorted(files)}"
        )
    remaining.remove(skills_zip)
    for arch in ("x86_64", "aarch64"):
        for kind in ("installer", "agent"):
            pattern = re.compile(
                rf"inferbench-{kind}-{arch}-{escaped_version}-\d{{8}}\.tar\.gz"
            )
            matches = sorted(name for name in remaining if pattern.fullmatch(name))
            if len(matches) != 1:
                raise ValueError(
                    f"Expected exactly one {kind} archive for {arch}, found {matches}; "
                    f"all files: {sorted(files)}"
                )
            remaining.remove(matches[0])
    macos = sorted(
        name
        for name in remaining
        if re.fullmatch(
            rf"inferbench-analysis-macos-arm64-{escaped_version}-\d{{8}}\.tar\.gz",
            name,
        )
    )
    if len(macos) > 1:
        raise ValueError(
            f"Expected at most one macOS analysis bundle, found {macos}; "
            f"all files: {sorted(files)}"
        )
    remaining.difference_update(macos)
    if remaining:
        raise ValueError(
            f"Unexpected release files: {sorted(remaining)}; all files: {sorted(files)}"
        )
    expected_count = 7 + len(macos)
    if len(files) != expected_count:
        raise ValueError(
            f"Expected {expected_count} release files, found {len(files)}: {sorted(files)}"
        )
    return sorted(files)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    files = verify_release_assets(args.directory, args.version)
    print(f"Verified {len(files)} release files: {', '.join(files)}")


if __name__ == "__main__":
    main()
