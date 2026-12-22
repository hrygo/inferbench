#!/usr/bin/env python3
"""Attach verified release assets without overwriting published content.

The release workflow regenerates artifacts from a release tag. If a run is
retried after a partial upload, byte-identical assets are skipped and only the
missing ones are uploaded. Existing assets with different content make the
command fail instead of being silently replaced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _run_gh_json(*args: str) -> Any:
    completed = subprocess.run(
        ["gh", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout or "{}")


def _release_assets(repo: str, tag: str) -> dict[str, dict[str, Any]]:
    release = _run_gh_json("api", f"repos/{repo}/releases/tags/{tag}")
    return {str(asset["name"]): asset for asset in release.get("assets", [])}


def _verify_remote_assets(
    files: list[Path], remote: dict[str, dict[str, Any]]
) -> None:
    problems: list[str] = []
    for path in files:
        asset = remote.get(path.name)
        if asset is None:
            problems.append(f"{path.name}: missing from release")
            continue
        expected_digest = _sha256(path)
        actual_digest = str(asset.get("digest") or "")
        if actual_digest != expected_digest:
            problems.append(
                f"{path.name}: digest mismatch (local={expected_digest}, remote={actual_digest or 'unavailable'})"
            )
        expected_size = path.stat().st_size
        actual_size = int(asset.get("size") or 0)
        if actual_size != expected_size:
            problems.append(
                f"{path.name}: size mismatch (local={expected_size}, remote={actual_size})"
            )
    if problems:
        raise RuntimeError("Release asset verification failed:\n- " + "\n- ".join(problems))


def publish(repo: str, tag: str, directory: Path) -> None:
    files = sorted(path for path in directory.iterdir() if path.is_file())
    if not files:
        raise RuntimeError(f"No release assets found under {directory}")

    remote = _release_assets(repo, tag)
    missing: list[Path] = []
    for path in files:
        existing = remote.get(path.name)
        if existing is None:
            missing.append(path)
            continue
        remote_digest = str(existing.get("digest") or "")
        local_digest = _sha256(path)
        if remote_digest != local_digest:
            raise RuntimeError(
                f"Refusing to overwrite release asset {path.name}: "
                f"local={local_digest}, remote={remote_digest or 'unavailable'}"
            )
        print(f"skip existing identical asset: {path.name}")

    if missing:
        subprocess.run(
            [
                "gh",
                "release",
                "upload",
                tag,
                *(str(path) for path in missing),
                "--repo",
                repo,
            ],
            check=True,
        )

    _verify_remote_assets(files, _release_assets(repo, tag))
    print(f"verified {len(files)} release assets for {tag}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub repository in OWNER/REPO form")
    parser.add_argument("--tag", required=True, help="Published GitHub Release tag")
    parser.add_argument("--directory", type=Path, required=True, help="Directory containing release assets")
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        parser.error(f"asset directory does not exist: {args.directory}")
    try:
        publish(args.repo, args.tag, args.directory)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
