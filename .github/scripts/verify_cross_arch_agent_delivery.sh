#!/usr/bin/env bash
set -euo pipefail

# Verify canonical InferBench release archive profiles without recompressing or
# extracting payloads to disk:
#   * full self-contained agent archives (x86_64 and aarch64);
#   * a unified installer embedding the exact opposite-architecture agent bytes;
#   * manifest, SHA256SUMS, and all-platform full-payload requirements.
#
# Usage:
#   verify_cross_arch_agent_delivery.sh --agent <inferbench-agent-ARCH-VERSION-DATE.tar.gz> [...]
#   verify_cross_arch_agent_delivery.sh --installer <installer.tar.gz> \
#       --agent <both standalone agent archives> [...]

INSTALLER=""
declare -a AGENT_PATHS=()

usage() {
  sed -n '4,17p' "$0" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --installer) require="${2:-}"; [[ -n "$require" && -f "$require" ]] || { echo "ERROR: --installer requires an archive" >&2; exit 2; }; INSTALLER="$require"; shift 2 ;;
    --agent) require="${2:-}"; [[ -n "$require" && -f "$require" ]] || { echo "ERROR: --agent requires an archive" >&2; exit 2; }; AGENT_PATHS+=("$require"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$INSTALLER" && ${#AGENT_PATHS[@]} -eq 0 ]]; then
  echo "ERROR: pass --agent and/or --installer" >&2
  exit 2
fi

ARGS=()
if [[ -n "$INSTALLER" ]]; then ARGS+=(--installer "$INSTALLER"); fi
for path in "${AGENT_PATHS[@]}"; do ARGS+=(--agent "$path"); done

PYTHONPATH="${GITHUB_WORKSPACE:-$PWD}${PYTHONPATH:+:$PYTHONPATH}" python - "${ARGS[@]}" <<'PY'
from __future__ import annotations

import argparse
import hashlib
import json
import re
import tarfile
from pathlib import Path

from inferbench import __version__
from inferbench.adapters.packaging.offline_kit_builder import CONTROL_PLANE_REQUIRED_PATHS

SUPPORTED_ARCHES = ("x86_64", "aarch64")
escaped_version = re.escape(__version__)
AGENT_NAME = re.compile(
    rf"^inferbench-agent-(x86_64|aarch64)-{escaped_version}-\d{{8}}\.tar\.gz$"
)
INSTALLER_NAME = re.compile(
    rf"^inferbench-installer-(x86_64|aarch64)-{escaped_version}-\d{{8}}\.tar\.gz$"
)
REQUIRED_PAYLOAD = set(CONTROL_PLANE_REQUIRED_PATHS) | {
    "runtime/bin/python3",
    "pydeps/fastapi/__init__.py",
    "toolchains/_runtime/bin/python3",
    "inferbench/adapters/ledger/publication_bridge.py",
    "inferbench/interfaces/cli/cmd_evidence.py",
    "QUICKSTART.md",
    "kit_manifest.json",
}


def fail(message: str) -> None:
    raise AssertionError(message)


def inspect_tar(path: Path) -> tuple[dict[str, tarfile.TarInfo], dict]:
    with tarfile.open(path, "r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}
        for name in members:
            if name.startswith("/") or ".." in Path(name).parts:
                fail(f"unsafe archive path in {path.name}: {name!r}")
        manifest_file = archive.extractfile("kit_manifest.json")
        if manifest_file is None:
            fail(f"missing kit_manifest.json in {path.name}")
        manifest = json.loads(manifest_file.read().decode("utf-8"))
    if not isinstance(manifest, dict):
        fail(f"manifest must be an object in {path.name}")
    missing = sorted(name for name in REQUIRED_PAYLOAD if name not in members and name != "kit_manifest.json")
    if missing:
        fail(f"{path.name} is missing full-payload files: {missing}")
    if any(name.endswith(".run") for name in members):
        fail(f"{path.name} must not carry .run assets")
    if len(manifest.get("files", [])) != len(set(manifest.get("files", []))):
        fail(f"duplicate manifest files in {path.name}")
    if not set(manifest.get("files", [])) <= set(members):
        fail(f"manifest files not present in {path.name}")
    return members, manifest


def check_full_runtime(manifest: dict, path: Path) -> None:
    for key in ("has_bundled_runtime", "has_pydeps", "has_tool_runtime", "has_toolchains", "self_contained"):
        if manifest.get(key) is not True:
            fail(f"{path.name} manifest {key} must be true")
    if manifest.get("external_tools_ready") is not True:
        fail(f"{path.name} manifest external_tools_ready must be true")
    if not {"evalscope", "sglang_bench"} <= set(manifest.get("bundled_external_tools", [])):
        fail(f"{path.name} is missing portable bundled tools")


def check_agent(path: Path) -> tuple[str, dict]:
    match = AGENT_NAME.fullmatch(path.name)
    if match is None:
        fail(f"not a canonical release agent archive name: {path.name}")
    arch = match.group(1)
    members, manifest = inspect_tar(path)
    expected = {
        "kit": "inferbench-agent",
        "role": "agent",
        "arch": arch,
        "archive": path.name,
        "installer_script": "deploy/bootstrap-agent.sh",
    }
    for key, value in expected.items():
        if manifest.get(key) != value:
            fail(f"{path.name} manifest {key}={manifest.get(key)!r}, expected {value!r}")
    check_full_runtime(manifest, path)
    if "agent-packages/SHA256SUMS" in members:
        fail(f"standalone agent unexpectedly embeds an agent bank: {path.name}")
    return arch, manifest


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


parser = argparse.ArgumentParser()
parser.add_argument("--installer")
parser.add_argument("--agent", action="append", default=[])
args = parser.parse_args()

agents: dict[str, Path] = {}
for raw in args.agent:
    path = Path(raw).resolve()
    arch, _manifest = check_agent(path)
    if arch in agents:
        fail(f"duplicate standalone agent architecture: {arch}")
    agents[arch] = path

if args.installer:
    installer = Path(args.installer).resolve()
    match = INSTALLER_NAME.fullmatch(installer.name)
    if match is None:
        fail(f"not a canonical release installer archive name: {installer.name}")
    host_arch = match.group(1)
    opposite_arch = "aarch64" if host_arch == "x86_64" else "x86_64"
    if set(agents) != set(SUPPORTED_ARCHES):
        fail(f"installer verification requires both standalone agents, got {sorted(agents)}")
    members, manifest = inspect_tar(installer)
    expected = {
        "kit": "inferbench-installer",
        "role": "all",
        "arch": host_arch,
        "archive": installer.name,
        "installer_script": "deploy/install-inferbench.sh",
    }
    for key, value in expected.items():
        if manifest.get(key) != value:
            fail(f"{installer.name} manifest {key}={manifest.get(key)!r}, expected {value!r}")
    check_full_runtime(manifest, installer)
    packages = manifest.get("agent_packages")
    if not isinstance(packages, list) or len(packages) != 2:
        fail(f"{installer.name} manifest must list self and one embedded opposite agent")
    self_entries = [item for item in packages if item.get("source") == "self"]
    embedded_entries = [item for item in packages if item.get("source") == "embedded"]
    if len(self_entries) != 1 or self_entries[0].get("arch") != host_arch or self_entries[0].get("filename") != installer.name:
        fail(f"{installer.name} self agent declaration is invalid")
    if len(embedded_entries) != 1 or embedded_entries[0].get("arch") != opposite_arch:
        fail(f"{installer.name} must declare exactly one {opposite_arch} embedded agent")
    embedded = embedded_entries[0]
    opposite_path = agents[opposite_arch]
    expected_path = f"agent-packages/{opposite_arch}/{opposite_path.name}"
    if embedded.get("path") != expected_path:
        fail(f"{installer.name} embedded path {embedded.get('path')!r} != {expected_path!r}")
    if expected_path not in members:
        fail(f"{installer.name} is missing nested agent {expected_path}")
    opposite_sha = file_sha256(opposite_path)
    if embedded.get("sha256") != opposite_sha:
        fail(f"{installer.name} declared embedded sha does not match standalone {opposite_path.name}")
    if embedded.get("size_bytes") != opposite_path.stat().st_size:
        fail(f"{installer.name} declared embedded size does not match standalone {opposite_path.name}")
    sums_path = "agent-packages/SHA256SUMS"
    if sums_path not in members:
        fail(f"{installer.name} is missing {sums_path}")
    expected_sums = f"{opposite_sha}  {opposite_arch}/{opposite_path.name}\n"
    with tarfile.open(installer, "r:gz") as archive:
        sums_file = archive.extractfile(sums_path)
        if sums_file is None or sums_file.read().decode("utf-8") != expected_sums:
            fail(f"{installer.name} agent-packages/SHA256SUMS mismatch")
        nested = archive.extractfile(expected_path)
        if nested is None:
            fail(f"{installer.name} nested agent is not a regular member")
        digest = hashlib.sha256()
        size = 0
        with opposite_path.open("rb") as expected_stream:
            while chunk := nested.read(1024 * 1024):
                if expected_stream.read(len(chunk)) != chunk:
                    fail(f"{installer.name} nested agent bytes differ from standalone upload (byte stream)")
                digest.update(chunk)
                size += len(chunk)
            if expected_stream.read(1):
                fail(f"{installer.name} nested agent is truncated")
        if digest.hexdigest() != opposite_sha or size != opposite_path.stat().st_size:
            fail(f"{installer.name} nested agent SHA-256/size differs from standalone agent")
    print(json.dumps({
        "verified": True,
        "agents": {arch: {"path": str(path), "sha256": file_sha256(path)} for arch, path in sorted(agents.items())},
        "installer": {
            "path": str(installer),
            "sha256": file_sha256(installer),
            "embedded_arch": opposite_arch,
            "embedded_sha256": opposite_sha,
        },
    }, ensure_ascii=False))
else:
    print(json.dumps({
        "verified": True,
        "agents": {arch: {"path": str(path), "sha256": file_sha256(path)} for arch, path in sorted(agents.items())},
        "installer": None,
    }, ensure_ascii=False))
PY
