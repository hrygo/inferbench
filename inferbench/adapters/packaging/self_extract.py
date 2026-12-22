"""Pure-stdlib generator for SHA-256-verified self-extracting Linux `.run` installers.

Allows legacy hosts (e.g., Python 3.7 / CentOS 7) to install InferBench in a single command
without touching system Python: the POSIX shell header verifies the embedded SHA-256 digest
and extracts the offline kit before invoking the unified `install-inferbench.sh` or either
legacy role installer against the bundled Python 3.14 runtime or an explicit `--python-bin`.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

_VALID_MODES: dict[str, str] = {
    "all": "deploy/install-inferbench.sh",
    "control": "deploy/install-control.sh",
    "agent": "deploy/bootstrap-agent.sh",
}

_HEADER_TEMPLATE = """#!/usr/bin/env bash
set -euo pipefail

# InferBench self-extracting installer (mode={mode})
# Payload SHA-256: {sha256}
# Usage: sudo bash "$0" [installer flags, e.g. --mode all --control-port 8800]
#        bash "$0" --verify-only

EXPECTED_SHA256="{sha256}"
INSTALLER_REL="{installer_rel}"
KIT_NAME="{kit_name}"
VERIFY_ONLY=0
PASS_ARGS=()

for arg in "$@"; do
  if [[ "$arg" == "--verify-only" ]]; then
    VERIFY_ONLY=1
  else
    PASS_ARGS+=("$arg")
  fi
done

PAYLOAD_LINE="$(awk '/^__INFERBENCH_PAYLOAD_BELOW__$/ {{print NR + 1; exit 0}}' "$0")"
if [[ -z "$PAYLOAD_LINE" ]]; then
  echo "ERROR: corrupted installer (payload marker missing)" >&2
  exit 1
fi

STAGING_DIR="$(mktemp -d "${{TMPDIR:-/tmp}}/inferbench-sfx.XXXXXX")"
trap 'rm -rf "$STAGING_DIR"' EXIT
PAYLOAD_TAR="${{STAGING_DIR}}/${{KIT_NAME}}"
echo "==> Preparing embedded offline payload (${{KIT_NAME}})..."
tail -n +"$PAYLOAD_LINE" "$0" > "$PAYLOAD_TAR"

compute_sha256() {{
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{{print $1}}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{{print $1}}'
  else
    echo "ERROR: neither sha256sum nor shasum is available to verify payload" >&2
    return 1
  fi
}}

echo "==> Verifying embedded payload SHA-256..."
ACTUAL_SHA256="$(compute_sha256 "$PAYLOAD_TAR")"
if [[ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]]; then
  echo "ERROR: SHA-256 mismatch (expected=${{EXPECTED_SHA256}}, actual=${{ACTUAL_SHA256}})" >&2
  exit 1
fi
echo "OK: payload SHA-256 verified (${{ACTUAL_SHA256}})"

if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  exit 0
fi

echo "==> Extracting embedded installer..."
tar -xzf "$PAYLOAD_TAR" -C "$STAGING_DIR" "$INSTALLER_REL"
echo "OK: embedded installer extracted"
# Export the original installer location so the control-plane installer can
# seed sibling architecture installers into the agent package (kits) directory.
INSTALLER_DIR="$(cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P || true)"
if [[ -n "$INSTALLER_DIR" ]]; then
  export INFERBENCH_INSTALLER_DIR="$INSTALLER_DIR"
  export INFERBENCH_INSTALLER_PATH="${{INSTALLER_DIR}}/$(basename -- "$0")"
fi
# Run the installer as a child, not via exec, so the EXIT trap removes the
# staged payload after both success and failure.
echo "==> Running embedded installer..."
INSTALL_STATUS=0
bash "${{STAGING_DIR}}/${{INSTALLER_REL}}" --kit-tar "$PAYLOAD_TAR" "${{PASS_ARGS[@]+"${{PASS_ARGS[@]}}"}}" || INSTALL_STATUS=$?
exit "$INSTALL_STATUS"
__INFERBENCH_PAYLOAD_BELOW__
"""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_bundled_runtime(kit_tar: Path, installer_rel: str | None = None) -> None:
    import json
    import tarfile

    with tarfile.open(kit_tar, "r:gz") as tar:
        names = set(tar.getnames())
        if "runtime/bin/python3" not in names:
            raise ValueError(
                f"Offline kit {kit_tar.name} is missing bundled runtime/bin/python3"
            )
        runtime = tar.getmember("runtime/bin/python3")
        if not (runtime.isfile() or runtime.issym()):
            raise ValueError(
                f"Offline kit {kit_tar.name} has an invalid bundled runtime/bin/python3 entry"
            )
        if (runtime.mode & 0o111) == 0:
            raise ValueError(
                f"Offline kit {kit_tar.name} bundled runtime/bin/python3 is not executable"
            )
        if installer_rel is not None:
            if installer_rel not in names:
                raise ValueError(
                    f"Offline kit {kit_tar.name} is missing embedded installer {installer_rel}"
                )
            installer = tar.getmember(installer_rel)
            if not installer.isfile() or (installer.mode & 0o111) == 0:
                raise ValueError(
                    f"Offline kit {kit_tar.name} has an invalid embedded installer {installer_rel}"
                )
        if "kit_manifest.json" in names:
            member = tar.getmember("kit_manifest.json")
            extracted = tar.extractfile(member)
            if extracted is not None:
                manifest = json.loads(extracted.read().decode("utf-8"))
                if manifest.get("has_bundled_runtime") is not True:
                    raise ValueError(
                        f"Offline kit {kit_tar.name} manifest reports has_bundled_runtime=false"
                    )


def build_self_extracting_installer(
    kit_tar: Path,
    output_path: Path,
    *,
    mode: str = "control",
    expected_sha256: str | None = None,
    require_bundled_runtime: bool = False,
) -> Path:
    """Wrap an offline kit `.tar.gz` into an executable SHA-256-verified `.run` installer."""
    if mode not in _VALID_MODES:
        raise ValueError(f"Unsupported installer mode: {mode!r}; expected one of {sorted(_VALID_MODES)}")
    src = Path(kit_tar)
    if not src.is_file():
        raise FileNotFoundError(f"Offline kit archive not found: {src}")
    if require_bundled_runtime:
        _assert_bundled_runtime(src, _VALID_MODES[mode])
    if expected_sha256 is None:
        sha = _sha256_file(src)
    else:
        sha = expected_sha256.strip().lower()
        if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise ValueError(f"Invalid SHA-256 hex digest: {expected_sha256!r}")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    header = _HEADER_TEMPLATE.format(
        mode=mode,
        sha256=sha,
        installer_rel=_VALID_MODES[mode],
        kit_name=src.name,
    ).encode("utf-8")

    with out.open("wb") as dst:
        dst.write(header)
        with src.open("rb") as payload:
            for chunk in iter(lambda: payload.read(1024 * 1024), b""):
                dst.write(chunk)

    current_mode = os.stat(out).st_mode
    os.chmod(out, current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return out
