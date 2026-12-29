#!/usr/bin/env python3
"""Validate CHANGELOG.md structure and extract dated release sections (fail closed)."""

from __future__ import annotations

import argparse
import datetime
import re
from pathlib import Path

_SEMVER_PATTERN = (
    r"\d+\.\d+\.\d+"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
UNRELEASED_HEADING_RE = re.compile(r"^##\s+(?:Unreleased|\[Unreleased\])\s*$")
SECTION_HEADING_RE = re.compile(
    rf"^##\s+(?:\[(?P<v_bracket>{_SEMVER_PATTERN})\]|(?P<v_plain>{_SEMVER_PATTERN}))"
    r"\s+(?:—|-)\s+(?P<date>\d{4}-\d{2}-\d{2})\s*$"
)
ANY_H2_RE = re.compile(r"^##\s+")
SUBSTANTIVE_BULLET_RE = re.compile(r"^[-*]\s+\S")
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
LINK_DEF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")


def _normalize_version(version: str) -> str:
    clean_version = version.strip().removeprefix("v")
    if not clean_version:
        raise ValueError("version must not be empty")
    return clean_version


def _semver_key(version: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Return a SemVer 2.0.0 precedence sort key (final > prerelease; build metadata ignored)."""
    core_and_pre = version.split("+", 1)[0]
    if "-" in core_and_pre:
        core, pre = core_and_pre.split("-", 1)
        is_final = 0
        pre_parts: tuple[tuple[int, int | str], ...] = tuple(
            (0, int(ident)) if (ident.isascii() and ident.isdigit()) else (1, ident)
            for ident in pre.split(".")
        )
    else:
        core = core_and_pre
        is_final = 1
        pre_parts = ()
    major, minor, patch = (int(part) for part in core.split("."))
    return (major, minor, patch, is_final, pre_parts)


def _read_utf8_lf_lines(changelog_path: Path) -> list[str]:
    if not changelog_path.is_file():
        raise ValueError(f"CHANGELOG file not found: {changelog_path}")
    raw = changelog_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"CHANGELOG must not contain a UTF-8 BOM: {changelog_path}")
    if b"\r" in raw:
        raise ValueError(f"CHANGELOG must use LF line endings (found CR): {changelog_path}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"CHANGELOG must be valid UTF-8: {changelog_path}") from exc
    return text.splitlines()


def _parse_changelog(changelog_path: Path) -> tuple[list[tuple[str, str]], dict[str, str]]:
    lines = _read_utf8_lf_lines(changelog_path)

    unreleased_indices: list[int] = []
    h2_sections: list[tuple[int, str, str]] = []
    fence_char: str | None = None
    fence_len = 0

    for idx, line in enumerate(lines):
        if fence_char is not None:
            if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                fence_char = None
                fence_len = 0
            continue
        fence_match = FENCE_OPEN_RE.match(line)
        if fence_match is not None:
            marker = fence_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            continue

        if not ANY_H2_RE.match(line):
            continue
        if UNRELEASED_HEADING_RE.match(line):
            unreleased_indices.append(idx)
            continue
        match = SECTION_HEADING_RE.match(line)
        if match is None:
            raise ValueError(
                f"Invalid H2 heading at line {idx + 1}: {line!r} "
                "(expected '## Unreleased' or '## X.Y.Z — YYYY-MM-DD')"
            )
        version = match.group("v_bracket") or match.group("v_plain")
        assert version is not None
        h2_sections.append((idx, version, match.group("date")))

    if len(unreleased_indices) != 1:
        raise ValueError(
            f"CHANGELOG must contain exactly one '## Unreleased' heading (found {len(unreleased_indices)})"
        )
    unreleased_idx = unreleased_indices[0]
    if h2_sections and unreleased_idx > h2_sections[0][0]:
        raise ValueError("'## Unreleased' must appear before all dated release sections")

    releases: list[tuple[str, str]] = []
    bodies: dict[str, str] = {}
    seen_versions: set[str] = set()
    prev_key: tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None = None
    prev_version: str | None = None

    for pos, (start_idx, version, date_str) in enumerate(h2_sections):
        try:
            datetime.date.fromisoformat(date_str)
        except ValueError as exc:
            raise ValueError(f"Invalid calendar date {date_str!r} for version {version!r}") from exc

        if version in seen_versions:
            raise ValueError(f"Duplicate CHANGELOG section for version {version!r}")
        seen_versions.add(version)

        cur_key = _semver_key(version)
        if prev_key is not None and prev_version is not None and cur_key >= prev_key:
            raise ValueError(
                f"CHANGELOG versions must be in strictly descending SemVer order: "
                f"{version!r} must not follow {prev_version!r}"
            )
        prev_key = cur_key
        prev_version = version

        end_idx = h2_sections[pos + 1][0] if pos + 1 < len(h2_sections) else len(lines)
        raw_body = lines[start_idx + 1 : end_idx]
        while raw_body and not raw_body[0].strip():
            raw_body.pop(0)
        while raw_body and (not raw_body[-1].strip() or LINK_DEF_RE.match(raw_body[-1].strip())):
            raw_body.pop()

        if not any(SUBSTANTIVE_BULLET_RE.match(line.strip()) for line in raw_body):
            raise ValueError(
                f"CHANGELOG section for {version!r} ({date_str}) must contain at least one non-empty bullet entry"
            )

        releases.append((version, date_str))
        bodies[version] = "\n".join(raw_body)

    return releases, bodies


def verify_changelog_structure(changelog_path: Path) -> list[tuple[str, str]]:
    """Validate full ``CHANGELOG.md`` hygiene and structure, returning ``[(version, date), ...]``."""
    releases, _ = _parse_changelog(changelog_path)
    return releases


def verify_changelog_entry(changelog_path: Path, version: str) -> str:
    """Validate full structure and verify that ``version`` exists in ``changelog_path``.

    Returns the matched release date (``YYYY-MM-DD``) on success, or raises ``ValueError``.
    """
    clean_version = _normalize_version(version)
    releases, _ = _parse_changelog(changelog_path)
    for rel_version, rel_date in releases:
        if rel_version == clean_version:
            return rel_date
    raise ValueError(
        f"CHANGELOG.md is missing a dated heading for {clean_version!r} "
        f"(expected format: '## {clean_version} — YYYY-MM-DD')"
    )


def extract_changelog_section(changelog_path: Path, version: str) -> str:
    """Validate full structure and return the body markdown for ``version``."""
    clean_version = _normalize_version(version)
    _, bodies = _parse_changelog(changelog_path)
    if clean_version not in bodies:
        raise ValueError(
            f"CHANGELOG.md is missing a dated heading for {clean_version!r} "
            f"(expected format: '## {clean_version} — YYYY-MM-DD')"
        )
    return bodies[clean_version]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate CHANGELOG.md structure and release entries.")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--version", default=None, help="Release version (with or without leading 'v').")
    parser.add_argument(
        "--extract",
        action="store_true",
        help="Print the validated section body for --version (suitable for release notes).",
    )
    args = parser.parse_args(argv)
    if args.extract and not args.version:
        parser.error("--extract requires --version")
    try:
        if args.extract:
            print(extract_changelog_section(args.changelog, args.version))
            return 0
        if args.version:
            clean_version = _normalize_version(args.version)
            release_date = verify_changelog_entry(args.changelog, clean_version)
            print(f"OK: CHANGELOG.md contains {clean_version} ({release_date})")
            return 0
        releases = verify_changelog_structure(args.changelog)
        latest = f" (latest: {releases[0][0]} — {releases[0][1]})" if releases else ""
        print(f"OK: CHANGELOG.md structure valid ({len(releases)} releases){latest}")
        return 0
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc


if __name__ == "__main__":
    raise SystemExit(main())
