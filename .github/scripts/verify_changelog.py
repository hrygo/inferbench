#!/usr/bin/env python3
"""Fail closed if CHANGELOG.md is missing a dated, non-empty section for a version."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

SECTION_HEADING_RE = re.compile(
    r"^##\s+\[?(?P<version>\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\]?\s+(?:—|-)\s+(?P<date>\d{4}-\d{2}-\d{2})\s*$"
)
ANY_H2_RE = re.compile(r"^##\s+")


def verify_changelog_entry(changelog_path: Path, version: str) -> str:
    """Validate that ``changelog_path`` contains a dated, non-empty section for ``version``.

    Returns the matched release date (``YYYY-MM-DD``) on success, or raises ``ValueError``.
    """
    clean_version = version.strip().lstrip("v")
    if not clean_version:
        raise ValueError("version must not be empty")
    if not changelog_path.is_file():
        raise ValueError(f"CHANGELOG file not found: {changelog_path}")

    lines = changelog_path.read_text(encoding="utf-8").splitlines()
    start_idx: int | None = None
    matched_date: str | None = None
    for idx, line in enumerate(lines):
        match = SECTION_HEADING_RE.match(line)
        if match and match.group("version") == clean_version:
            start_idx = idx
            matched_date = match.group("date")
            break

    if start_idx is None or matched_date is None:
        raise ValueError(
            f"CHANGELOG.md is missing a dated heading for {clean_version!r} "
            f"(expected format: '## {clean_version} — YYYY-MM-DD')"
        )

    body_lines: list[str] = []
    for line in lines[start_idx + 1 :]:
        if ANY_H2_RE.match(line):
            break
        if line.strip():
            body_lines.append(line.strip())

    has_entry = any(line.startswith(("-", "*")) for line in body_lines)
    if not body_lines or not has_entry:
        raise ValueError(
            f"CHANGELOG.md section for {clean_version!r} ({matched_date}) must contain at least one bullet entry"
        )

    return matched_date


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify CHANGELOG.md contains a dated section for a release version.")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--version", required=True, help="Release version (with or without leading 'v').")
    args = parser.parse_args(argv)
    try:
        release_date = verify_changelog_entry(args.changelog, args.version)
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    print(f"OK: CHANGELOG.md contains {args.version.lstrip('v')} ({release_date})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
