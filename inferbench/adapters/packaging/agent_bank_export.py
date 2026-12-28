"""Derive a host-architecture standalone Agent archive from an installer payload.

The canonical unified installer only embeds the opposite-architecture Agent
archive to keep release downloads small.  During Control installation we
materialize the host-architecture Agent archive on site from the installer's
own complete payload, reusing the opposite embedded package's version/date so
both seeded packages share one consistent release identity.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import re
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inferbench.adapters.packaging.artifact_profiles import ARTIFACT_PROFILES
from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder

AGENT_PACKAGE_PATTERN = re.compile(r"^inferbench-agent-(x86_64|aarch64)-(.+)-(\d{8})\.tar\.gz$")
_SKIP_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})
_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})
_ROLE_QUICKSTART_SKIP_NAMES = frozenset({"kit_manifest.json", "QUICKSTART.md"})
_REQUIRED_PAYLOAD_FILES = (
    "deploy/bootstrap-agent.sh",
    "inferbench/__init__.py",
    "runtime/bin/python3",
)


def normalize_host_arch(machine: str | None = None) -> str:
    value = (platform.machine() if machine is None else machine).strip().lower()
    if value in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    if value in {"aarch64", "arm64"}:
        return "aarch64"
    raise ValueError(f"unsupported host architecture: {value or '<empty>'}")


def parse_agent_package_name(name: str) -> tuple[str, str, str] | None:
    match = AGENT_PACKAGE_PATTERN.fullmatch(name)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def resolve_embedded_identity(manifest: Mapping[str, Any], host_arch: str) -> tuple[str, str, str]:
    """Return ``(archive_name, version, date_tag)`` for the derived host Agent archive."""

    version = str(manifest.get("inferbench_version") or "").strip()
    packages = manifest.get("agent_packages")
    if not version or not isinstance(packages, list):
        raise ValueError("installer manifest is missing inferbench_version or agent_packages")
    embedded_names: list[str] = []
    for raw in packages:
        if not isinstance(raw, Mapping) or str(raw.get("source") or "") != "embedded":
            continue
        path = str(raw.get("path") or "")
        name = path.rsplit("/", 1)[-1]
        if name:
            embedded_names.append(name)
    candidates: list[tuple[str, str]] = []
    for name in embedded_names:
        parsed = parse_agent_package_name(name)
        if parsed is None:
            raise ValueError(f"embedded agent package name is not canonical: {name!r}")
        arch, package_version, date_tag = parsed
        if arch == host_arch:
            continue
        if package_version != version:
            raise ValueError(
                f"embedded agent version mismatch: {package_version!r} != {version!r}"
            )
        candidates.append((package_version, date_tag))
    if not candidates:
        raise ValueError("installer manifest does not declare an opposite-architecture embedded agent")
    identities = set(candidates)
    if len(identities) != 1:
        raise ValueError("embedded agent packages disagree on version/date identity")
    package_version, date_tag = next(iter(identities))
    archive_name = f"inferbench-agent-{host_arch}-{package_version}-{date_tag}.tar.gz"
    return archive_name, package_version, date_tag


def _iter_payload_members(root: Path) -> list[tuple[Path, str]]:
    members: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            rel_parts = (*rel_dir.parts, name)
            if name in _SKIP_DIR_NAMES or rel_parts[0] == "agent-packages":
                continue
            child = current / name
            if child.is_symlink():
                members.append((child, "/".join(rel_parts)))
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if not rel_dir.parts and name in _ROLE_QUICKSTART_SKIP_NAMES:
                continue
            if Path(name).suffix.lower() in _SKIP_SUFFIXES:
                continue
            child = current / name
            if not (child.is_file() or child.is_symlink()):
                continue
            members.append((child, "/".join((*rel_dir.parts, name))))
    members.sort(key=lambda item: item[1])
    return members


def _verify_agent_archive(path: Path, *, host_arch: str, version: str, archive_name: str) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    agent_profile = ARTIFACT_PROFILES["agent"]
    try:
        with tarfile.open(path, "r:gz") as archive:
            names = set(archive.getnames())
            member = archive.extractfile("kit_manifest.json")
            if member is None:
                return False
            manifest = json.loads(member.read().decode("utf-8"))
    except (OSError, tarfile.TarError, KeyError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(manifest, dict):
        return False
    expected_fields = {
        "kit": agent_profile.kit,
        "role": "agent",
        "arch": host_arch,
        "archive": archive_name,
        "installer_script": agent_profile.installer_script,
        "inferbench_version": version,
        "quickstart": "QUICKSTART.md",
    }
    for key, value in expected_fields.items():
        if manifest.get(key) != value:
            return False
    for flag in ("self_contained", "has_bundled_runtime", "has_pydeps"):
        if manifest.get(flag) is not True:
            return False
    if not str(manifest.get("protocol_version") or ""):
        return False
    if "agent_packages" in manifest:
        return False
    if any(name.startswith("agent-packages/") for name in names):
        return False
    if "QUICKSTART.md" not in names or "kit_manifest.json" not in names:
        return False
    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, list) or not set(manifest_files) <= names:
        return False
    return all(required in names for required in _REQUIRED_PAYLOAD_FILES)


def export_host_agent_archive(
    *,
    payload_root: Path,
    output_dir: Path,
    host_arch: str | None = None,
    expected_version: str | None = None,
) -> tuple[Path, bool]:
    """Export the host-arch Agent archive; return ``(path, created)``."""

    root = Path(payload_root).resolve()
    manifest_path = root / "kit_manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"payload root is missing kit_manifest.json: {root}")
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read installer kit_manifest.json: {exc}") from exc
    if not isinstance(raw_manifest, dict):
        raise ValueError("installer kit_manifest.json must be an object")
    arch = normalize_host_arch(host_arch) if host_arch else normalize_host_arch()
    if str(raw_manifest.get("kit") or "") != ARTIFACT_PROFILES["installer"].kit:
        raise ValueError("payload is not a canonical unified installer archive")
    if str(raw_manifest.get("role") or "") != "all":
        raise ValueError("payload manifest role must be 'all'")
    if str(raw_manifest.get("arch") or "") != arch:
        raise ValueError(
            f"payload arch mismatch: expected {arch!r}, got {raw_manifest.get('arch')!r}"
        )
    for flag in ("self_contained", "has_bundled_runtime", "has_pydeps"):
        if raw_manifest.get(flag) is not True:
            raise ValueError(f"installer payload is missing complete runtime flag: {flag}")
    if not str(raw_manifest.get("protocol_version") or ""):
        raise ValueError("installer manifest is missing protocol_version")
    if not (root / "pydeps").is_dir():
        raise ValueError(f"installer payload is missing pydeps directory: {root / 'pydeps'}")

    archive_name, version, _date_tag = resolve_embedded_identity(raw_manifest, arch)
    if expected_version and version != expected_version:
        raise ValueError(
            f"installer manifest version {version!r} does not match expected {expected_version!r}"
        )

    members = _iter_payload_members(root)
    present = {rel for _, rel in members}
    missing = sorted(required for required in _REQUIRED_PAYLOAD_FILES if required not in present)
    if missing:
        raise ValueError(f"installer payload is missing required Agent files: {missing}")
    original_files = [
        str(rel)
        for rel in raw_manifest.get("files") or []
        if str(rel) in present or str(rel) == "QUICKSTART.md"
    ]
    file_list: list[str] = []
    for rel in (*original_files, "QUICKSTART.md"):
        if rel not in file_list:
            file_list.append(rel)

    dest_dir = Path(output_dir)
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"cannot create agent package directory {dest_dir}: {exc}") from exc
    dest = dest_dir / archive_name
    if _verify_agent_archive(dest, host_arch=arch, version=version, archive_name=archive_name):
        return dest, False

    agent_profile = ARTIFACT_PROFILES["agent"]
    quickstart_md = OfflineKitBuilder.render_role_quickstart(
        arch=arch,
        archive_filename=archive_name,
        role="agent",
    )
    manifest: dict[str, Any] = dict(raw_manifest)
    manifest.update(
        {
            "kit": agent_profile.kit,
            "role": "agent",
            "archive": archive_name,
            "installer_script": agent_profile.installer_script or "deploy/bootstrap-agent.sh",
            "quickstart": "QUICKSTART.md",
            "files": file_list,
            "file_count": len(members) + 2,
        }
    )
    manifest.pop("agent_packages", None)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    quickstart_bytes = quickstart_md.encode("utf-8")

    with tempfile.NamedTemporaryFile(
        dir=dest_dir,
        prefix=f".{archive_name}.part.",
        delete=False,
    ) as handle:
        tmp = Path(handle.name)
    try:
        with tarfile.open(tmp, "w:gz") as archive:
            for path, rel in members:
                archive.add(path, arcname=rel, recursive=False)
            qs_info = tarfile.TarInfo(name="QUICKSTART.md")
            qs_info.size = len(quickstart_bytes)
            qs_info.mode = 0o644
            archive.addfile(qs_info, io.BytesIO(quickstart_bytes))
            manifest_info = tarfile.TarInfo(name="kit_manifest.json")
            manifest_info.size = len(manifest_bytes)
            manifest_info.mode = 0o644
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
        os.chmod(tmp, 0o644)
        if not _verify_agent_archive(tmp, host_arch=arch, version=version, archive_name=archive_name):
            raise ValueError(f"exported host Agent archive failed self-verification: {dest}")
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest, True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--host-arch", default="")
    parser.add_argument("--expected-version", default="")
    args = parser.parse_args(argv)
    try:
        path, created = export_host_agent_archive(
            payload_root=Path(args.payload_root),
            output_dir=Path(args.output_dir),
            host_arch=args.host_arch or None,
            expected_version=args.expected_version or None,
        )
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    verb = "exported" if created else "reused"
    print(f"OK: host agent package {verb}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "export_host_agent_archive",
    "normalize_host_arch",
    "parse_agent_package_name",
    "resolve_embedded_identity",
]
