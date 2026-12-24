"""SemVer 2.0.0 parsing and precedence helpers used across upgrade flows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_SEMVER_RE = re.compile(
    r"^[vV]?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


@total_ordering
@dataclass(frozen=True)
class SemVer:
    """A SemVer 2.0.0 version; build metadata does not affect precedence."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        core_a = (self.major, self.minor, self.patch)
        core_b = (other.major, other.minor, other.patch)
        if core_a != core_b:
            return core_a < core_b
        if not self.prerelease and not other.prerelease:
            return False
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        for left, right in zip(self.prerelease, other.prerelease, strict=False):
            if left == right:
                continue
            left_num = left.isdigit()
            right_num = right.isdigit()
            if left_num and right_num:
                return int(left) < int(right)
            if left_num != right_num:
                return left_num
            return left < right
        return len(self.prerelease) < len(other.prerelease)


def parse_semver(raw: str | None) -> SemVer:
    """Parse a SemVer 2.0.0 string, accepting an optional leading ``v``."""

    value = str(raw or "").strip()
    match = _SEMVER_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"Invalid SemVer 2.0.0 version: {raw!r}")
    prerelease = tuple(str(match.group("prerelease") or "").split(".")) if match.group("prerelease") else ()
    return SemVer(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        prerelease=prerelease,
    )


def compare_versions(left: str | None, right: str | None) -> int:
    """Return -1, 0, or 1 using SemVer 2.0.0 precedence."""

    a = parse_semver(left)
    b = parse_semver(right)
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def is_downgrade(target_version: str, current_version: str) -> bool:
    return compare_versions(target_version, current_version) < 0
