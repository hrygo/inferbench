"""Single source of truth for distributable archive profile metadata."""

from __future__ import annotations

from dataclasses import dataclass

LINUX_RELEASE_ARCHS: tuple[str, ...] = ("x86_64", "aarch64")


@dataclass(frozen=True)
class ArtifactProfile:
    name: str
    prefix: str
    kit: str
    role: str | None = None
    installer_script: str | None = None


ARTIFACT_PROFILES: dict[str, ArtifactProfile] = {
    "offline-kit": ArtifactProfile(
        name="offline-kit",
        prefix="inferbench-offline-kit",
        kit="inferbench-offline-kit",
    ),
    "installer": ArtifactProfile(
        name="installer",
        prefix="inferbench-installer",
        kit="inferbench-installer",
        role="all",
        installer_script="deploy/install-inferbench.sh",
    ),
    "control": ArtifactProfile(
        name="control",
        prefix="inferbench-control",
        kit="inferbench-control",
        role="control",
        installer_script="deploy/install-control.sh",
    ),
    "agent": ArtifactProfile(
        name="agent",
        prefix="inferbench-agent",
        kit="inferbench-agent",
        role="agent",
        installer_script="deploy/bootstrap-agent.sh",
    ),
}

ROLE_ARCHIVE_SPECS: dict[str, tuple[str, str]] = {
    profile.role: (profile.prefix, profile.installer_script)
    for profile in ARTIFACT_PROFILES.values()
    if profile.role is not None and profile.installer_script is not None
}


def profile_for_role(role: str) -> ArtifactProfile:
    """Return the profile that owns a legacy role key (all/control/agent)."""

    for profile in ARTIFACT_PROFILES.values():
        if profile.role == role:
            return profile
    raise ValueError(f"Unsupported role archive: {role!r}; expected one of {sorted(ROLE_ARCHIVE_SPECS)}")


__all__ = [
    "ARTIFACT_PROFILES",
    "LINUX_RELEASE_ARCHS",
    "ROLE_ARCHIVE_SPECS",
    "ArtifactProfile",
    "profile_for_role",
]
