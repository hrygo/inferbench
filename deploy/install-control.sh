#!/usr/bin/env bash
set -euo pipefail
umask 022

# One-click offline installer for the InferBench Control Plane.
# Usage: bash install-control.sh --kit-tar <TAR_GZ> [--port 8800] [--token <TOKEN>]

KIT_TAR=""
CONTROL_PORT="8800"
CLUSTER_TOKEN=""
TOKEN_FILE=""
INSTALL_ROOT="/opt/inferbench"
STATE_DIR=""
ENV_DIR=""
DSH_GROUP=""
INSTALL_USER=""
INSTALL_USER_EXPLICIT="0"
INSTALL_HOME=""
INSTALL_GROUP=""
ROTATE_INSTALL_USER_TOKEN="0"
ADVERTISE_HOST=""
SERVICE_MANAGER="auto"
KEEP_RELEASES="3"
PRINT_ADMIN_TOKEN="0"
ALLOW_NON_ROOT="0"
PYTHON_BIN=""
VERSION="$(date +%Y%m%d_%H%M%S)_$$"
CONTROL_PORT_EXPLICIT="0"
CLUSTER_TOKEN_EXPLICIT="0"
TOKEN_FILE_EXPLICIT="0"
INSTALL_ROOT_EXPLICIT="0"
STATE_DIR_EXPLICIT="0"
ENV_DIR_EXPLICIT="0"
DSH_GROUP_EXPLICIT="0"
ADVERTISE_HOST_EXPLICIT="0"
SERVICE_MANAGER_EXPLICIT="0"
KEEP_RELEASES_EXPLICIT="0"
PYTHON_BIN_EXPLICIT="0"
DEFER_FINALIZE="0"
HANDOFF_FILE=""
FINALIZE_HANDOFF=""
ROLLBACK_HANDOFF=""
FORCE_RESTART_RUNNING="0"
PLATFORM_UPGRADE_ID=""
ROLLBACK_ARMED="0"
BACKUP_COMPLETE="0"
CURRENT_SWITCHED="0"
OLD_CONTROL_PORT=""
OLD_CLUSTER_TOKEN=""
OLD_STATE_DIR=""
OLD_AGENT_KITS_DIR=""
OLD_ADVERTISED_CONTROL_URL=""
OLD_USER_TOKENS_FILE=""
OLD_ADMIN_NAME=""
OLD_VERSION=""
USERS_FILE=""
ADMIN_NAME=""
EXPECTED_VERSION=""
AGENT_ENV_PATH=""
AGENT_UNIT_FILE="/etc/systemd/system/inferbench-agent.service"
RUNTIME_PYTHON=""
RUNTIME_PYTHON_EXEC=""
HAD_ENV_FILE=0
HAD_CLIENT_ENV=0
HAD_UNIT_FILE=0
HAD_BIN_DIR=0
HAD_RUN_DIR=0
HAD_SQLITE_DB=0
HAD_TELEMETRY_DB=0
HAD_USERS_FILE=0
HAD_NODE_TOKENS=0
HAD_AGENT_ENV=0
HAD_AGENT_UNIT_FILE=0
STAGE_DIR=""
BACKUP_DIR=""
REL_DIR=""
FINAL_REL_DIR=""
REQUIRE_AGENT_BANK=0
INSTALLER_SOURCE_DIR=""

usage() {
  cat <<'EOF'
Usage: install-control.sh --kit-tar <TAR_GZ> [options]

Options:
  --port <PORT>                 Control-plane listen port (default: 8800)
  --token <TOKEN>               Cluster token (default: reuse control.env or generate)
  --token-file <PATH>           Read cluster token from a file
  --install-root <DIR>          Versioned install root (default: /opt/inferbench)
  --state-dir <DIR>             SQLite/export state directory
  --env-dir <DIR>               Environment files directory (default: /etc/inferbench)
  --install-user <USER>         Non-root user to receive personal admin token & skills
  --rotate-install-user-token   Rotate existing --install-user token if client.env is missing
  --advertise-host <HOST>       Host/IP written into dsh-client.env and node commands
  --service-manager <MODE>      auto | systemd | process | none (default: auto)
  --dsh-group <GROUP>           Group allowed to read dsh-client.env
  --keep-releases <N>           Number of releases to retain (default: 3)
  --print-admin-token           Print newly generated admin token to stdout (CI fallback)
  --python-bin <PATH>           Use an existing Python 3.14 instead of bundled runtime
  --version <ID>                Release directory identifier
  --allow-non-root              Permit custom non-root install paths
  --force-restart-running       Override fail-closed upgrade readiness gate
  --platform-upgrade-id <ID>    Platform upgrade job ID for self-upgrade gate bypass
  --defer-finalize              Delay Agent-bank seeding until --finalize-handoff
  --handoff-file <PATH>         Persist transaction metadata for All-in-One coordination
  --finalize-handoff <PATH>     Seed Agent packages and prune after Agent verification
  --rollback-handoff <PATH>     Restore a coordinated All-in-One transaction
EOF
}

require_arg() {
  if [[ $# -lt 2 || -z "${2:-}" ]]; then
    echo "ERROR: $1 requires a non-empty value" >&2
    exit 2
  fi
}

absolute_path() {
  case "$1" in
    /*) printf '%s' "$1" ;;
    *) printf '%s/%s' "$PWD" "$1" ;;
  esac
}

# Safe, no-eval allow-listed *.env reader used before the bundled runtime is
# available.  Values are stripped of only one matching quote pair.
env_read_value() {
  local file="$1" wanted="$2" line key value first last
  [[ -n "$file" && -r "$file" && "$wanted" == INFERBENCH_* ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
    key="${BASH_REMATCH[2]}"
    [[ "$key" == "$wanted" ]] || continue
    value="${BASH_REMATCH[3]}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if (( ${#value} >= 2 )); then
      first="${value:0:1}"
      last="${value:${#value}-1:1}"
      if [[ ( "$first" == '"' && "$last" == '"' ) || ( "$first" == "'" && "$last" == "'" ) ]]; then
        value="${value:1:${#value}-2}"
      fi
    fi
    printf '%s' "$value"
    return 0
  done < "$file"
}

print_control_upgrade_plan() {
  local python_bin="${1:-python3}" port="${CONTROL_PORT:-8800}" token=""
  [[ -r "$ENV_FILE" ]] || return 0
  token="$(env_read_value "$ENV_FILE" INFERBENCH_CLUSTER_TOKEN)"
  [[ -n "$token" ]] || return 0
  UPGRADE_PLAN_TOKEN="$token" "$python_bin" - "$port" <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request

port = sys.argv[1]
request = urllib.request.Request(
    f"http://127.0.0.1:{port}/v1/nodes/upgrade-plan",
    headers={"Accept": "application/json", "X-Cluster-Token": os.environ.get("UPGRADE_PLAN_TOKEN", "")},
    method="GET",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=5.0) as response:
        data = json.loads(response.read().decode("utf-8"))
except Exception as exc:
    print(f"WARN: 无法查询升级计划（安装已完成）: {exc}", file=sys.stderr)
    raise SystemExit(0)

summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
nodes = data.get("nodes") if isinstance(data.get("nodes"), list) else []
eligible = [row for row in nodes if isinstance(row, dict) and row.get("classification") == "eligible"]
total = int(summary.get("total") or len(nodes))
eligible_count = int(summary.get("eligible") or len(eligible))
busy_count = int(summary.get("busy") or 0)
print(
    "Upgrade plan: "
    f"control v{data.get('control_version') or 'unknown'} -> target v{data.get('target_version') or 'unknown'}; "
    f"eligible={eligible_count}/{total}, up_to_date={int(summary.get('up_to_date') or 0)}, "
    f"busy={busy_count}"
)
if eligible:
    names = [str(row.get("node_id") or "unknown") for row in eligible[:16]]
    suffix = " ..." if len(eligible) > len(names) else ""
    print("  Eligible nodes: " + ", ".join(names) + suffix)
print("Next HTTP API commands (with admin token in $TOKEN):")
print('  curl -fsS -H "X-Cluster-Token: $TOKEN" http://127.0.0.1:' + str(os.environ.get("INFERBENCH_CONTROL_PORT", "8800")) + '/v1/nodes/upgrade-plan')
print('  curl -fsS -X POST -H "X-Cluster-Token: $TOKEN" -H "X-Actor: human" -H "Idempotency-Key: ota-$(date +%s)" -H "Content-Type: application/json" -d \'{"all_outdated":true,"canary_first":true,"max_concurrency":2}\' http://127.0.0.1:' + str(os.environ.get("INFERBENCH_CONTROL_PORT", "8800")) + '/v1/nodes/upgrade-rollouts')
PY
}

handoff_get() {
  local file="$1" wanted="$2" line key value
  [[ -n "$file" && -r "$file" && "$wanted" =~ ^[A-Z][A-Z0-9_]*$ ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    [[ "$key" == "$wanted" ]] || continue
    value="${line#*=}"
    if (( ${#value} >= 2 )) && [[ "${value:0:1}" == '"' && "${value:${#value}-1:1}" == '"' ]]; then
      value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
    return 0
  done < "$file"
}

preserve_custom_env_keys() {
  local source_file="$1"
  shift
  local known_keys=" $* " line key
  [[ -n "$source_file" && -r "$source_file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?(INFERBENCH_[A-Za-z0-9_]*)= ]] || continue
    key="${BASH_REMATCH[2]}"
    [[ "$known_keys" == *" ${key} "* ]] && continue
    printf '%s\n' "$line"
  done < "$source_file"
}

# >>> agent-kits-seeding
# Seed the control plane's Agent package directory from canonical Agent
# archives discovered next to the installer. Installer archives are never
# copied into the package bank.
kit_arch_from_name() {
  local name
  name="$(printf '%s' "${1##*/}" | tr '[:upper:]' '[:lower:]')"
  case "$name" in
    *aarch64*|*arm64*) printf 'aarch64' ;;
    *x86_64*|*amd64*) printf 'x86_64' ;;
    *) printf 'unknown' ;;
  esac
}

latest_seed_candidate() {
  local directory="$1" prefix="$2" arch="$3" latest="" candidate
  for candidate in "${directory}/${prefix}"*"${arch}"*.tar.gz; do
    [[ -f "$candidate" ]] || continue
    if [[ -z "$latest" || "$candidate" -nt "$latest" ]]; then
      latest="$candidate"
    fi
  done
  if [[ -n "$latest" ]]; then printf '%s' "$latest"; fi
}

seed_agent_package_file() {
  local src="$1" dest_dir="$2" name dest tmp src_sig dest_sig
  [[ -f "$src" && -r "$src" ]] || return 0
  name="$(basename -- "$src")"
  dest="${dest_dir}/${name}"
  if [[ -e "$dest" && "$src" -ef "$dest" ]]; then return 0; fi
  if [[ -f "$dest" ]]; then
    src_sig="$(stat -c '%s:%Y' "$src" 2>/dev/null || true)"
    dest_sig="$(stat -c '%s:%Y' "$dest" 2>/dev/null || true)"
    if [[ -n "$src_sig" && "$src_sig" == "$dest_sig" ]]; then return 0; fi
  fi
  tmp="${dest}.part.$$"
  rm -f "$tmp" 2>/dev/null || true
  if ln "$src" "$tmp" 2>/dev/null; then
    :
  elif cp "$src" "$tmp" 2>/dev/null; then
    chmod 755 "$tmp" 2>/dev/null || true
    touch -r "$src" "$tmp" 2>/dev/null || true
  else
    rm -f "$tmp" 2>/dev/null || true
    echo "WARN: 无法复制 Agent 安装包 ${name} 到 ${dest_dir}（可稍后在 Web UI 上传）" >&2
    return 0
  fi
  if mv -f "$tmp" "$dest" 2>/dev/null; then
    echo "OK: agent installer seeded: ${dest}"
  else
    rm -f "$tmp" 2>/dev/null || true
    echo "WARN: 无法写入 Agent 安装包目录 ${dest_dir}" >&2
  fi
}

seed_agent_kits() {
  local dest_dir="$1" source_dir="$2" arch candidate
  if ! mkdir -p "$dest_dir" 2>/dev/null; then
    echo "WARN: 无法创建 Agent 安装包目录 ${dest_dir}；可稍后在 Web UI 上传安装包" >&2
    return 0
  fi
  [[ -n "$source_dir" && -d "$source_dir" ]] || return 0
  for arch in x86_64 aarch64; do
    candidate="$(latest_seed_candidate "$source_dir" "inferbench-agent-" "$arch")"
    if [[ -n "$candidate" ]]; then
      seed_agent_package_file "$candidate" "$dest_dir"
    fi
  done
}

audit_embedded_agent_manifest() {
  local archive_path="$1" expected_arch="$2" kit_root="$3"
  local py="${RUNTIME_PYTHON:-python3}"
  if ! command -v "$py" >/dev/null 2>&1; then
    echo "ERROR: python runtime is required to inspect embedded agent manifests" >&2
    return 1
  fi
  "$py" - "$archive_path" "$expected_arch" "${kit_root}/kit_manifest.json" <<'PY'
import json, pathlib, sys, tarfile
archive_path, expected_arch, root_manifest = sys.argv[1:4]
expected_version = ""
expected_protocol = ""
root_path = pathlib.Path(root_manifest)
if root_path.is_file():
    try:
        root = json.loads(root_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        root = {}
    expected_version = str(root.get("inferbench_version") or "")
    expected_protocol = str(root.get("protocol_version") or "")
try:
    with tarfile.open(archive_path, "r:gz") as archive:
        member = archive.extractfile("kit_manifest.json")
        if member is None:
            raise SystemExit("missing kit_manifest.json")
        manifest = json.loads(member.read().decode("utf-8"))
except (OSError, tarfile.TarError, KeyError, ValueError, UnicodeDecodeError) as exc:
    raise SystemExit(f"invalid agent archive manifest: {exc}")
if not isinstance(manifest, dict):
    raise SystemExit("kit_manifest.json is not an object")
if str(manifest.get("arch") or "") != expected_arch:
    raise SystemExit(f"arch mismatch: {manifest.get('arch')!r} != {expected_arch!r}")
if str(manifest.get("role") or "") != "agent":
    raise SystemExit(f"unexpected agent role: {manifest.get('role')!r}")
if manifest.get("self_contained") is not True:
    raise SystemExit("agent package is not self_contained")
version = str(manifest.get("inferbench_version") or "")
protocol = str(manifest.get("protocol_version") or "")
if not version or not protocol:
    raise SystemExit("agent manifest is missing version metadata")
if expected_version and version != expected_version:
    raise SystemExit(f"inferbench_version mismatch: {version!r} != {expected_version!r}")
if expected_protocol and protocol != expected_protocol:
    raise SystemExit(f"protocol_version mismatch: {protocol!r} != {expected_protocol!r}")
PY
}

validate_embedded_agent_bank() {
  local root="$1"
  local bank="${root}/agent-packages"
  local sums="${bank}/SHA256SUMS"
  local line="" sum rel name arch path actual seen=" "
  AGENT_BANK_ENTRIES=()
  AGENT_BANK_SHA256S=()
  if [[ ! -d "$bank" || -L "$bank" ]]; then
    echo "ERROR: installer is missing the embedded all-platform agent bank ${bank}" >&2
    return 1
  fi
  if [[ ! -f "$sums" || -L "$sums" ]]; then
    echo "ERROR: embedded agent bank is missing SHA256SUMS" >&2
    return 1
  fi
  if ! command -v sha256sum >/dev/null 2>&1; then
    echo "ERROR: sha256sum is required to verify the embedded agent bank" >&2
    return 1
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -n "$line" ]] || continue
    if [[ ! "$line" =~ ^([0-9a-f]{64})\ \ ([A-Za-z0-9._/-]+)$ ]]; then
      echo "ERROR: malformed embedded agent SHA256SUMS line: ${line}" >&2
      return 1
    fi
    sum="${BASH_REMATCH[1]}"
    rel="${BASH_REMATCH[2]}"
    if [[ "$rel" == /* || "/$rel/" == *"/../"* || "/$rel/" == *"/./"* || "$rel" == *"//"* ]]; then
      echo "ERROR: unsafe embedded agent path: ${rel}" >&2
      return 1
    fi
    if [[ ! "$rel" =~ ^(x86_64|aarch64)/[A-Za-z0-9._-]+$ ]]; then
      echo "ERROR: unexpected embedded agent archive path: ${rel}" >&2
      return 1
    fi
    arch="${rel%%/*}"
    name="${rel#*/}"
    if [[ ! "$name" =~ ^inferbench-agent-${arch}-[A-Za-z0-9][A-Za-z0-9._-]*-[0-9]{8}\.tar\.gz$ ]]; then
      echo "ERROR: unexpected embedded agent archive name: ${rel}" >&2
      return 1
    fi
    path="${bank}/${rel}"
    if [[ ! -f "$path" || -L "$path" ]]; then
      echo "ERROR: embedded agent archive missing or not a regular file: ${rel}" >&2
      return 1
    fi
    actual="$(sha256sum "$path" | awk '{print $1}')"
    if [[ "$actual" != "$sum" ]]; then
      echo "ERROR: embedded agent SHA-256 mismatch: ${rel}" >&2
      return 1
    fi
    if ! audit_embedded_agent_manifest "$path" "$arch" "$root"; then
      echo "ERROR: embedded agent kit_manifest.json is missing or inconsistent: ${rel}" >&2
      return 1
    fi
    if [[ "$seen" == *" ${arch} "* ]]; then
      echo "ERROR: duplicate embedded agent architecture: ${arch}" >&2
      return 1
    fi
    seen="${seen}${arch} "
    AGENT_BANK_ENTRIES+=("$rel")
    AGENT_BANK_SHA256S+=("$sum")
  done < "$sums"
  if (( ${#AGENT_BANK_ENTRIES[@]} == 0 )); then
    echo "ERROR: embedded agent bank contains no packages" >&2
    return 1
  fi
}

seed_full_platform_agent_bank() {
  local root="$1" dest_dir="$2" rel src dest expected actual idx
  if ! validate_embedded_agent_bank "$root"; then return 1; fi
  if ! mkdir -p "$dest_dir" 2>/dev/null; then
    echo "ERROR: cannot create agent package directory ${dest_dir}" >&2
    return 1
  fi
  for idx in "${!AGENT_BANK_ENTRIES[@]}"; do
    rel="${AGENT_BANK_ENTRIES[$idx]}"
    expected="${AGENT_BANK_SHA256S[$idx]}"
    src="${root}/agent-packages/${rel}"
    seed_agent_package_file "$src" "$dest_dir"
    dest="${dest_dir}/${rel##*/}"
    if [[ ! -f "$dest" || -L "$dest" ]]; then
      echo "ERROR: failed to seed embedded agent package: ${rel}" >&2
      return 1
    fi
    actual="$(sha256sum "$dest" | awk '{print $1}')"
    if [[ "$actual" != "$expected" ]]; then
      echo "ERROR: seeded agent package failed SHA-256 verification: ${rel}" >&2
      return 1
    fi
  done
}

export_host_arch_agent_package() {
  local root="$1" dest_dir="$2" expected_version="${3:-}"
  local py="${RUNTIME_PYTHON:-python3}"
  if ! command -v "$py" >/dev/null 2>&1; then
    echo "ERROR: python runtime is required to export the host-architecture agent package" >&2
    return 1
  fi
  if ! mkdir -p "$dest_dir" 2>/dev/null; then
    echo "ERROR: cannot create agent package directory ${dest_dir}" >&2
    return 1
  fi
  if ! PYTHONPATH="${root}:${root}/pydeps${PYTHONPATH:+:${PYTHONPATH}}" PYTHONSAFEPATH=1 \
      "$py" -m inferbench.adapters.packaging.agent_bank_export \
      --payload-root "$root" --output-dir "$dest_dir" --expected-version "$expected_version"; then
    echo "ERROR: failed to export the host-architecture agent package from the installer payload" >&2
    return 1
  fi
}

verify_platform_agent_coverage() {
  local dest_dir="$1" expected_version="${2:-}"
  local path name arch suffix prefix="" found_x86=0 found_aarch64=0
  for path in "${dest_dir}"/*; do
    [[ -f "$path" && ! -L "$path" ]] || continue
    name="${path##*/}"
    case "$name" in
      inferbench-agent-*.tar.gz) ;;
      *) continue ;;
    esac
    arch="$(kit_arch_from_name "$name")"
    [[ "$arch" == "x86_64" || "$arch" == "aarch64" ]] || continue
    if [[ -n "$expected_version" ]]; then
      prefix="inferbench-agent-${arch}-${expected_version}-"
      suffix="${name#"$prefix"}"
      if [[ "$suffix" == "$name" || ! "$suffix" =~ ^[0-9]{8}\.tar\.gz$ ]]; then
        continue
      fi
    fi
    if [[ "$arch" == "x86_64" ]]; then found_x86=1; fi
    if [[ "$arch" == "aarch64" ]]; then found_aarch64=1; fi
  done
  if (( found_x86 == 0 || found_aarch64 == 0 )); then
    if [[ -n "$expected_version" ]]; then
      echo "ERROR: agent package bank is not all-platform for version ${expected_version} (x86_64=${found_x86}, aarch64=${found_aarch64}) in ${dest_dir}" >&2
    else
      echo "ERROR: agent package bank is not all-platform (x86_64=${found_x86}, aarch64=${found_aarch64}) in ${dest_dir}" >&2
    fi
    return 1
  fi
}
# <<< agent-kits-seeding

prune_control_releases() {
  local install_root="$1" cur_link="$2" current_rel="$3" prev_target="$4" keep="$5"
  [[ "$keep" =~ ^[0-9]+$ ]] && (( keep >= 1 )) || return 0
  [[ -d "$install_root/releases" ]] || return 0
  local cur_real="" dir dir_real kept=0
  cur_real="$(readlink -f "$cur_link" 2>/dev/null || true)"
  mapfile -t all_releases < <(ls -1dt "$install_root/releases"/* 2>/dev/null || true)
  for dir in "${all_releases[@]}"; do
    [[ -d "$dir" ]] || continue
    dir_real="$(readlink -f "$dir" 2>/dev/null || true)"
    if [[ "$dir_real" == "$cur_real" || "$dir_real" == "$current_rel" || ( -n "$prev_target" && "$dir_real" == "$prev_target" ) ]]; then
      kept=$((kept + 1))
      continue
    fi
    if (( kept < keep )); then
      kept=$((kept + 1))
      continue
    fi
    rm -rf "$dir" 2>/dev/null || true
  done
}

finalize_control_assets() {
  local rel_dir="$1" agent_kits_dir="$2" require_bank="$3"
  local expected_version="${EXPECTED_VERSION:-}"
  local py="${RUNTIME_PYTHON:-python3}"
  if [[ -z "$expected_version" && -f "${rel_dir}/kit_manifest.json" ]] && command -v "$py" >/dev/null 2>&1; then
    expected_version="$("$py" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("inferbench_version") or "")' "${rel_dir}/kit_manifest.json" 2>/dev/null || true)"
  fi
  if [[ "$require_bank" == "1" && -z "$expected_version" ]]; then
    echo "ERROR: cannot determine target version for all-platform agent package verification" >&2
    return 1
  fi
  if [[ "$require_bank" == "1" ]]; then
    seed_full_platform_agent_bank "$rel_dir" "$agent_kits_dir" || return 1
  fi
  seed_agent_kits "$agent_kits_dir" "$INSTALLER_SOURCE_DIR"
  if [[ "$require_bank" == "1" ]]; then
    export_host_arch_agent_package "$rel_dir" "$agent_kits_dir" "$expected_version" || return 1
  fi
  if [[ "$require_bank" == "1" ]] && ! verify_platform_agent_coverage "$agent_kits_dir" "$expected_version"; then
    echo "ERROR: installer did not seed complete x86_64 and aarch64 agent packages for version ${expected_version:-unknown}" >&2
    return 1
  fi
  prune_control_releases "$INSTALL_ROOT" "$CUR_LINK" "$rel_dir" "$PREV_TARGET" "$KEEP_RELEASES"
  prune_control_backups
}

prune_control_backups() {
  local backups_dir="${STATE_DIR}/backups" kept=0 dir
  [[ -d "$backups_dir" ]] || return 0
  local -a all_backups=()
  mapfile -t all_backups < <(ls -1dt "$backups_dir"/pre-upgrade-* 2>/dev/null || true)
  for dir in "${all_backups[@]}"; do
    [[ -d "$dir" ]] || continue
    kept=$((kept + 1))
    if (( kept > 3 )); then rm -rf "$dir" 2>/dev/null || true; fi
  done
}

control_write_handoff() {
  local out="$1" tmp
  [[ -n "$out" ]] || return 0
  mkdir -p "$(dirname "$out")"
  tmp="$out.tmp.$$"
  (
    umask 077
    {
      printf 'SCHEMA=1\n'
      printf 'BACKUP_DIR=%s\n' "$BACKUP_DIR"
      printf 'INSTALL_ROOT=%s\n' "$INSTALL_ROOT"
      printf 'STATE_DIR=%s\n' "$STATE_DIR"
      printf 'ENV_DIR=%s\n' "$ENV_DIR"
      printf 'ENV_FILE=%s\n' "$ENV_FILE"
      printf 'CLIENT_ENV_FILE=%s\n' "$CLIENT_ENV_FILE"
      printf 'USERS_FILE=%s\n' "${USERS_FILE:-}"
      printf 'BIN_DIR=%s\n' "$BIN_DIR"
      printf 'RUN_DIR=%s\n' "$RUN_DIR"
      printf 'UNIT_FILE=%s\n' "$UNIT_FILE"
      printf 'AGENT_KITS_DIR=%s\n' "$AGENT_KITS_DIR"
      printf 'CUR_LINK=%s\n' "$CUR_LINK"
      printf 'PREV_TARGET=%s\n' "$PREV_TARGET"
      printf 'NEW_REL_DIR=%s\n' "$REL_DIR"
      printf 'PREV_MANAGER=%s\n' "$PREV_MANAGER"
      printf 'EFFECTIVE_MANAGER=%s\n' "$EFFECTIVE_MANAGER"
      printf 'KEEP_RELEASES=%s\n' "$KEEP_RELEASES"
      printf 'REQUIRE_AGENT_BANK=%s\n' "$REQUIRE_AGENT_BANK"
      printf 'KIT_TAR=%s\n' "$KIT_TAR"
      printf 'INSTALLER_DIR=%s\n' "${INFERBENCH_INSTALLER_DIR:-}"
      printf 'HAD_ENV_FILE=%s\n' "$HAD_ENV_FILE"
      printf 'HAD_CLIENT_ENV=%s\n' "$HAD_CLIENT_ENV"
      printf 'HAD_UNIT_FILE=%s\n' "$HAD_UNIT_FILE"
      printf 'HAD_BIN_DIR=%s\n' "$HAD_BIN_DIR"
      printf 'HAD_RUN_DIR=%s\n' "$HAD_RUN_DIR"
      printf 'HAD_SQLITE_DB=%s\n' "$HAD_SQLITE_DB"
      printf 'HAD_TELEMETRY_DB=%s\n' "$HAD_TELEMETRY_DB"
      printf 'HAD_USERS_FILE=%s\n' "$HAD_USERS_FILE"
      printf 'HAD_NODE_TOKENS=%s\n' "$HAD_NODE_TOKENS"
      printf 'HAD_AGENT_ENV=%s\n' "$HAD_AGENT_ENV"
      printf 'HAD_AGENT_UNIT_FILE=%s\n' "$HAD_AGENT_UNIT_FILE"
      printf 'AGENT_ENV_PATH=%s\n' "${AGENT_ENV_PATH:-}"
      printf 'AGENT_UNIT_FILE=%s\n' "${AGENT_UNIT_FILE:-/etc/systemd/system/inferbench-agent.service}"
      printf 'CONTROL_PORT=%s\n' "$CONTROL_PORT"
      printf 'OLD_VERSION=%s\n' "${OLD_VERSION:-}"
    } > "$tmp"
  )
  chmod 600 "$tmp"
  mv -f "$tmp" "$out"
}

load_handoff_state() {
  local file="$1"
  [[ -f "$file" && -r "$file" ]] || { echo "ERROR: handoff file not found: $file" >&2; return 1; }
  BACKUP_DIR="$(handoff_get "$file" BACKUP_DIR)"
  INSTALL_ROOT="$(handoff_get "$file" INSTALL_ROOT)"
  STATE_DIR="$(handoff_get "$file" STATE_DIR)"
  ENV_DIR="$(handoff_get "$file" ENV_DIR)"
  ENV_FILE="$(handoff_get "$file" ENV_FILE)"
  CLIENT_ENV_FILE="$(handoff_get "$file" CLIENT_ENV_FILE)"
  USERS_FILE="$(handoff_get "$file" USERS_FILE)"
  BIN_DIR="$(handoff_get "$file" BIN_DIR)"
  RUN_DIR="$(handoff_get "$file" RUN_DIR)"
  UNIT_FILE="$(handoff_get "$file" UNIT_FILE)"
  AGENT_KITS_DIR="$(handoff_get "$file" AGENT_KITS_DIR)"
  CUR_LINK="$(handoff_get "$file" CUR_LINK)"
  PREV_TARGET="$(handoff_get "$file" PREV_TARGET)"
  REL_DIR="$(handoff_get "$file" NEW_REL_DIR)"
  PREV_MANAGER="$(handoff_get "$file" PREV_MANAGER)"
  EFFECTIVE_MANAGER="$(handoff_get "$file" EFFECTIVE_MANAGER)"
  KEEP_RELEASES="$(handoff_get "$file" KEEP_RELEASES)"
  REQUIRE_AGENT_BANK="$(handoff_get "$file" REQUIRE_AGENT_BANK)"
  KIT_TAR="$(handoff_get "$file" KIT_TAR)"
  INFERBENCH_INSTALLER_DIR="$(handoff_get "$file" INSTALLER_DIR)"
  INSTALLER_SOURCE_DIR="${INFERBENCH_INSTALLER_DIR:-$(dirname -- "$KIT_TAR")}"
  HAD_ENV_FILE="$(handoff_get "$file" HAD_ENV_FILE)"
  HAD_CLIENT_ENV="$(handoff_get "$file" HAD_CLIENT_ENV)"
  HAD_UNIT_FILE="$(handoff_get "$file" HAD_UNIT_FILE)"
  HAD_BIN_DIR="$(handoff_get "$file" HAD_BIN_DIR)"
  HAD_RUN_DIR="$(handoff_get "$file" HAD_RUN_DIR)"
  HAD_SQLITE_DB="$(handoff_get "$file" HAD_SQLITE_DB)"
  HAD_TELEMETRY_DB="$(handoff_get "$file" HAD_TELEMETRY_DB)"
  HAD_USERS_FILE="$(handoff_get "$file" HAD_USERS_FILE)"
  HAD_NODE_TOKENS="$(handoff_get "$file" HAD_NODE_TOKENS)"
  HAD_AGENT_ENV="$(handoff_get "$file" HAD_AGENT_ENV)"
  HAD_AGENT_UNIT_FILE="$(handoff_get "$file" HAD_AGENT_UNIT_FILE)"
  AGENT_ENV_PATH="$(handoff_get "$file" AGENT_ENV_PATH)"
  AGENT_UNIT_FILE="$(handoff_get "$file" AGENT_UNIT_FILE)"
  [[ -n "$AGENT_UNIT_FILE" ]] || AGENT_UNIT_FILE="/etc/systemd/system/inferbench-agent.service"
  CONTROL_PORT="$(handoff_get "$file" CONTROL_PORT)"
  OLD_VERSION="$(handoff_get "$file" OLD_VERSION)"
  [[ -n "$BACKUP_DIR" && -n "$INSTALL_ROOT" && -n "$STATE_DIR" && -n "$CUR_LINK" ]] || {
    echo "ERROR: malformed handoff file: $file" >&2
    return 1
  }
  case "$BACKUP_DIR" in
    "$STATE_DIR/backups/pre-upgrade-"*) ;;
    *) echo "ERROR: refusing backup path outside $STATE_DIR/backups: $BACKUP_DIR" >&2; return 1 ;;
  esac
}

write_backup_manifest() {
  local backup_dir="$1" python_bin="$2"
  "$python_bin" - "$backup_dir" <<'PY'
import hashlib, json, os, pathlib, sys
root = pathlib.Path(sys.argv[1])
entries = {}
for path in sorted(root.rglob("*")):
    if not path.is_file() or path.name == "BACKUP_MANIFEST.json":
        continue
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    entries[path.relative_to(root).as_posix()] = digest.hexdigest()
out = root / "BACKUP_MANIFEST.json"
tmp = root / ".BACKUP_MANIFEST.json.tmp"
tmp.write_text(json.dumps(entries, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
os.replace(tmp, out)
PY
}

verify_backup_manifest() {
  local backup_dir="$1" python_bin="$2"
  "$python_bin" - "$backup_dir" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
manifest = root / "BACKUP_MANIFEST.json"
if not manifest.is_file() or manifest.is_symlink():
    raise SystemExit("backup manifest is missing")
try:
    entries = json.loads(manifest.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"backup manifest is invalid: {exc}") from exc
if not isinstance(entries, dict):
    raise SystemExit("backup manifest is invalid")
for rel, expected in entries.items():
    rel_path = pathlib.PurePosixPath(str(rel))
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise SystemExit(f"unsafe backup manifest path: {rel}")
    path = (root / rel_path).resolve()
    if root not in path.parents or not path.is_file() or path.is_symlink():
        raise SystemExit(f"backup file missing: {rel}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != str(expected):
        raise SystemExit(f"backup checksum mismatch: {rel}")
PY
}

restart_restored_controls() {
  local stop_agent="${1:-0}" agent_manager=""
  RESTORED_MANAGER="$(head -n 1 "$RUN_DIR/inferbench-control.manager" 2>/dev/null || true)"
  [[ -n "$RESTORED_MANAGER" ]] || RESTORED_MANAGER="$PREV_MANAGER"
  if [[ "$RESTORED_MANAGER" == "systemd" || "$EFFECTIVE_MANAGER" == "systemd" ]]; then
    systemctl daemon-reload 2>/dev/null || true
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl reset-failed inferbench-control.service >/dev/null 2>&1 || true
    systemctl reset-failed inferbench-agent.service >/dev/null 2>&1 || true
  fi
  if [[ "$RESTORED_MANAGER" == "systemd" && -f "$UNIT_FILE" ]]; then
    systemctl enable inferbench-control.service 2>/dev/null || true
    systemctl restart inferbench-control.service 2>/dev/null || true
  elif [[ "$RESTORED_MANAGER" == "process" && -x "$BIN_DIR/inferbench-service" ]]; then
    "$BIN_DIR/inferbench-service" control start >/dev/null 2>&1 || true
  fi
  if [[ "$stop_agent" == "1" && "$HAD_AGENT_ENV" -eq 1 && -f "$RUN_DIR/inferbench-agent.manager" ]]; then
    agent_manager="$(head -n 1 "$RUN_DIR/inferbench-agent.manager" 2>/dev/null || true)"
    if [[ "$agent_manager" == "systemd" ]]; then
      systemctl daemon-reload 2>/dev/null || true
      systemctl reset-failed inferbench-agent.service >/dev/null 2>&1 || true
      systemctl enable inferbench-agent.service 2>/dev/null || true
      systemctl restart inferbench-agent.service 2>/dev/null || true
    elif [[ "$agent_manager" == "process" && -x "$BIN_DIR/inferbench-service" ]]; then
      "$BIN_DIR/inferbench-service" agent start >/dev/null 2>&1 || true
    fi
  fi
}

stop_control_and_agent_for_rollback() {
  local stop_agent="$1"
  if [[ "$stop_agent" == "1" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
      systemctl stop inferbench-agent.service >/dev/null 2>&1 || true
    fi
    if [[ -x "$BIN_DIR/inferbench-service" && -f "$RUN_DIR/inferbench-agent.manager" ]]; then
      "$BIN_DIR/inferbench-service" agent stop >/dev/null 2>&1 || true
    fi
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl stop inferbench-control.service >/dev/null 2>&1 || true
  fi
  if [[ -x "$BIN_DIR/inferbench-service" && -f "$RUN_DIR/inferbench-control.manager" ]]; then
    "$BIN_DIR/inferbench-service" control stop >/dev/null 2>&1 || true
  fi
}

restore_control_snapshot_files() {
  local python_bin="$1"
  "$python_bin" - \
    "$BACKUP_DIR" "$STATE_DIR" "$ENV_DIR" "$USERS_FILE" "$ENV_FILE" \
    "$CLIENT_ENV_FILE" "$UNIT_FILE" "$BIN_DIR" "$RUN_DIR" "${AGENT_ENV_PATH:-}" \
    "${AGENT_UNIT_FILE:-/etc/systemd/system/inferbench-agent.service}" "$HAD_SQLITE_DB" "$HAD_TELEMETRY_DB" "$HAD_USERS_FILE" \
    "${HAD_NODE_TOKENS:-0}" "$HAD_ENV_FILE" "$HAD_CLIENT_ENV" "$HAD_UNIT_FILE" \
    "$HAD_BIN_DIR" "$HAD_RUN_DIR" "${HAD_AGENT_ENV:-0}" "${HAD_AGENT_UNIT_FILE:-0}" <<'PY'
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

(
    backup_dir, state_dir, env_dir, users_file, env_file, client_env_file,
    unit_file, bin_dir, run_dir, agent_env_path, agent_unit_file,
    had_sqlite_db, had_telemetry_db, had_users_file, had_node_tokens,
    had_env_file, had_client_env, had_unit_file, had_bin_dir,
    had_run_dir, had_agent_env, had_agent_unit_file,
) = sys.argv[1:23]

backup = Path(backup_dir)


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unlink_if_present(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    if path.parent.exists():
        fsync_dir(path.parent)


def replace_file(src: Path, dst: Path, mode: int) -> None:
    if not src.is_file() or src.is_symlink():
        raise RuntimeError(f"snapshot file missing or invalid: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.restore.", dir=dst.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out, length=1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        src_stat = src.stat()
        try:
            os.chown(tmp, src_stat.st_uid, src_stat.st_gid)
        except PermissionError:
            pass
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    finally:
        if tmp.exists():
            tmp.unlink()


def restore_optional_file(rel: str, dst_value: str, mode: int, had: str) -> None:
    dst = Path(dst_value) if dst_value else None
    if had == "1":
        if dst is None:
            raise RuntimeError(f"restore target path is empty for {rel}")
        replace_file(backup / rel, dst, mode)
    elif dst is not None:
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            unlink_if_present(dst)


def replace_directory(src: Path, dst: Path) -> None:
    if not src.is_dir() or src.is_symlink():
        raise RuntimeError(f"snapshot directory missing or invalid: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dst.name}.restore.", dir=dst.parent))
    staging.rmdir()
    old = dst.parent / f".{dst.name}.old-{os.getpid()}"
    try:
        shutil.copytree(src, staging, symlinks=True, copy_function=shutil.copy2)
        for src_path in [src, *src.rglob("*")]:
            if src_path.is_symlink():
                continue
            rel = src_path.relative_to(src)
            dst_path = staging if rel == Path(".") else staging / rel
            src_stat = src_path.stat()
            try:
                os.chown(dst_path, src_stat.st_uid, src_stat.st_gid)
            except PermissionError:
                pass
            os.chmod(dst_path, stat.S_IMODE(src_stat.st_mode))
        if old.exists() or old.is_symlink():
            if old.is_dir() and not old.is_symlink():
                shutil.rmtree(old)
            else:
                old.unlink()
        moved_old = False
        if dst.exists() or dst.is_symlink():
            os.replace(dst, old)
            moved_old = True
        try:
            os.replace(staging, dst)
        except Exception:
            if moved_old and (old.exists() or old.is_symlink()):
                os.replace(old, dst)
            raise
        fsync_dir(dst.parent)
        if moved_old and old.exists():
            shutil.rmtree(old)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if old.exists() and dst.exists():
            shutil.rmtree(old, ignore_errors=True)


# Validate every required source before touching any live file.  A damaged or
# incomplete snapshot therefore fails closed instead of leaving a half-restore.
for source_rel, target_value, had in (
    ("inferbench.db", state_dir + "/inferbench.db", had_sqlite_db),
    ("telemetry.db", state_dir + "/telemetry.db", had_telemetry_db),
    ("users.json", users_file, had_users_file),
    ("node_tokens.json", state_dir + "/node_tokens.json", had_node_tokens),
    ("control.env", env_file, had_env_file),
    ("dsh-client.env", client_env_file, had_client_env),
    ("inferbench-control.service", unit_file, had_unit_file),
    ("agent.env", agent_env_path, had_agent_env),
    ("inferbench-agent.service", agent_unit_file, had_agent_unit_file),
):
    if had == "1":
        source = backup / source_rel
        if not target_value or not source.is_file() or source.is_symlink():
            raise SystemExit(f"snapshot preflight failed for {source_rel}")
for source_rel, target_value, had in (
    ("bin", bin_dir, had_bin_dir),
    ("run", run_dir, had_run_dir),
):
    if had == "1":
        source = backup / source_rel
        if not target_value or not source.is_dir() or source.is_symlink():
            raise SystemExit(f"snapshot preflight failed for {source_rel}")

restore_optional_file("inferbench.db", state_dir + "/inferbench.db", 0o600, had_sqlite_db)
restore_optional_file("telemetry.db", state_dir + "/telemetry.db", 0o600, had_telemetry_db)
for suffix in ("-wal", "-shm"):
    unlink_if_present(Path(state_dir + "/inferbench.db" + suffix))
    unlink_if_present(Path(state_dir + "/telemetry.db" + suffix))
restore_optional_file("users.json", users_file, 0o600, had_users_file)
restore_optional_file("node_tokens.json", state_dir + "/node_tokens.json", 0o600, had_node_tokens)
restore_optional_file("control.env", env_file, 0o600, had_env_file)
restore_optional_file("dsh-client.env", client_env_file, 0o644, had_client_env)
restore_optional_file("inferbench-control.service", unit_file, 0o644, had_unit_file)
restore_optional_file("agent.env", agent_env_path, 0o600, had_agent_env)
restore_optional_file("inferbench-agent.service", agent_unit_file, 0o644, had_agent_unit_file)

if had_bin_dir == "1":
    replace_directory(backup / "bin", Path(bin_dir))
elif bin_dir and Path(bin_dir).exists():
    shutil.rmtree(bin_dir)
if had_run_dir == "1":
    replace_directory(backup / "run", Path(run_dir))
elif run_dir and Path(run_dir).exists():
    shutil.rmtree(run_dir)
PY
}

restore_control_snapshot() {
  local stop_agent="$1" python_bin="${RUNTIME_PYTHON:-}"
  if [[ -z "$python_bin" || ! -x "$python_bin" ]]; then
    python_bin="${PYTHON_BIN:-python3}"
  fi
  if [[ "$BACKUP_COMPLETE" -eq 1 ]]; then
    if [[ ! -d "$BACKUP_DIR" ]]; then
      echo "ERROR: control backup directory is missing: $BACKUP_DIR" >&2
      return 1
    fi
    if ! verify_backup_manifest "$BACKUP_DIR" "$python_bin"; then
      echo "ERROR: control backup integrity verification failed" >&2
      return 1
    fi
  fi
  stop_control_and_agent_for_rollback "$stop_agent"
  if [[ "$BACKUP_COMPLETE" -eq 1 ]]; then
    mkdir -p "$STATE_DIR" "$ENV_DIR" "$INSTALL_ROOT"
    if ! restore_control_snapshot_files "$python_bin"; then
      echo "ERROR: atomic control snapshot restore failed" >&2
      return 1
    fi
    if [[ "$HAD_UNIT_FILE" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
      systemctl disable inferbench-control.service >/dev/null 2>&1 || true
    fi
    if [[ "${HAD_AGENT_ENV:-0}" -eq 0 || "${HAD_AGENT_UNIT_FILE:-0}" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
      systemctl stop inferbench-agent.service >/dev/null 2>&1 || true
      systemctl disable inferbench-agent.service >/dev/null 2>&1 || true
    fi
    if [[ "$CURRENT_SWITCHED" -eq 1 ]]; then
      if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
        ln -sfn "$PREV_TARGET" "$CUR_LINK.rollback"
        mv -Tf "$CUR_LINK.rollback" "$CUR_LINK"
        if [[ "$REL_DIR" != "$PREV_TARGET" ]]; then rm -rf "$REL_DIR"; fi
      else
        rm -f "$CUR_LINK"
        [[ -n "$REL_DIR" ]] && rm -rf "$REL_DIR"
      fi
    fi
  fi
  restart_restored_controls "$stop_agent"
  ROLLBACK_ARMED=0
  return 0
}

run_handoff_finalize() {
  local handoff="$1"
  load_handoff_state "$handoff" || return 1
  if [[ -z "$RUNTIME_PYTHON" || ! -x "$RUNTIME_PYTHON" ]]; then
    if [[ -x "$REL_DIR/runtime/bin/python3" ]]; then
      RUNTIME_PYTHON="$REL_DIR/runtime/bin/python3"
    elif [[ -n "$PREV_TARGET" && -x "$PREV_TARGET/runtime/bin/python3" ]]; then
      RUNTIME_PYTHON="$PREV_TARGET/runtime/bin/python3"
    elif [[ -n "$PYTHON_BIN" && -x "$PYTHON_BIN" ]]; then
      RUNTIME_PYTHON="$PYTHON_BIN"
    else
      RUNTIME_PYTHON="python3"
    fi
  fi
  PYTHONPATH="$REL_DIR:$REL_DIR/pydeps${PYTHONPATH:+:$PYTHONPATH}" PYTHONSAFEPATH=1 \
    "$RUNTIME_PYTHON" -c 'import inferbench' >/dev/null 2>&1 || {
      echo "ERROR: deferred release is not importable: $REL_DIR" >&2
      return 1
    }
  finalize_control_assets "$REL_DIR" "$AGENT_KITS_DIR" "$REQUIRE_AGENT_BANK" || return 1
  rm -f "$handoff"
  echo "OK: deferred control-plane finalize completed"
  print_control_upgrade_plan "$RUNTIME_PYTHON" || true
}

run_handoff_rollback() {
  local handoff="$1"
  load_handoff_state "$handoff" || return 1
  BACKUP_COMPLETE=1
  CURRENT_SWITCHED=1
  RUNTIME_PYTHON=""
  if [[ -x "$REL_DIR/runtime/bin/python3" ]]; then
    RUNTIME_PYTHON="$REL_DIR/runtime/bin/python3"
  elif [[ -n "$PREV_TARGET" && -x "$PREV_TARGET/runtime/bin/python3" ]]; then
    RUNTIME_PYTHON="$PREV_TARGET/runtime/bin/python3"
  elif [[ -n "$PYTHON_BIN" && -x "$PYTHON_BIN" ]]; then
    RUNTIME_PYTHON="$PYTHON_BIN"
  fi
  if ! restore_control_snapshot 1; then
    echo "ERROR: coordinated rollback failed; handoff retained at $handoff" >&2
    return 1
  fi
  rm -f "$handoff"
  echo "OK: coordinated control-plane rollback completed"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --port) require_arg "$1" "${2:-}"; CONTROL_PORT="$2"; CONTROL_PORT_EXPLICIT="1"; shift 2 ;;
    --token) require_arg "$1" "${2:-}"; CLUSTER_TOKEN="$2"; CLUSTER_TOKEN_EXPLICIT="1"; shift 2 ;;
    --token-file) require_arg "$1" "${2:-}"; TOKEN_FILE="$2"; TOKEN_FILE_EXPLICIT="1"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; INSTALL_ROOT_EXPLICIT="1"; shift 2 ;;
    --state-dir) require_arg "$1" "${2:-}"; STATE_DIR="$2"; STATE_DIR_EXPLICIT="1"; shift 2 ;;
    --env-dir) require_arg "$1" "${2:-}"; ENV_DIR="$2"; ENV_DIR_EXPLICIT="1"; shift 2 ;;
    --install-user) require_arg "$1" "${2:-}"; INSTALL_USER="$2"; INSTALL_USER_EXPLICIT="1"; shift 2 ;;
    --rotate-install-user-token) ROTATE_INSTALL_USER_TOKEN="1"; shift 1 ;;
    --dsh-group) require_arg "$1" "${2:-}"; DSH_GROUP="$2"; DSH_GROUP_EXPLICIT="1"; shift 2 ;;
    --advertise-host) require_arg "$1" "${2:-}"; ADVERTISE_HOST="$2"; ADVERTISE_HOST_EXPLICIT="1"; shift 2 ;;
    --service-manager) require_arg "$1" "${2:-}"; SERVICE_MANAGER="$2"; SERVICE_MANAGER_EXPLICIT="1"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; KEEP_RELEASES_EXPLICIT="1"; shift 2 ;;
    --print-admin-token) PRINT_ADMIN_TOKEN="1"; shift 1 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; PYTHON_BIN_EXPLICIT="1"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    --force-restart-running) FORCE_RESTART_RUNNING="1"; shift 1 ;;
    --platform-upgrade-id) require_arg "$1" "${2:-}"; PLATFORM_UPGRADE_ID="$2"; shift 2 ;;
    --defer-finalize) DEFER_FINALIZE="1"; shift 1 ;;
    --handoff-file) require_arg "$1" "${2:-}"; HANDOFF_FILE="$2"; shift 2 ;;
    --finalize-handoff) require_arg "$1" "${2:-}"; FINALIZE_HANDOFF="$2"; shift 2 ;;
    --rollback-handoff) require_arg "$1" "${2:-}"; ROLLBACK_HANDOFF="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Coordinated All-in-One transaction entry points do not take a kit archive;
# they operate entirely on the persisted handoff state.
if [[ -n "$FINALIZE_HANDOFF" ]]; then
  run_handoff_finalize "$FINALIZE_HANDOFF" || exit $?
  exit 0
fi
if [[ -n "$ROLLBACK_HANDOFF" ]]; then
  run_handoff_rollback "$ROLLBACK_HANDOFF" || exit $?
  exit 0
fi

if [[ -z "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required" >&2
  exit 2
fi
if [[ ! -f "$KIT_TAR" ]]; then
  echo "ERROR: kit archive not found: ${KIT_TAR}" >&2
  exit 2
fi
# Resolve paths and inherit existing configuration before validation.  Explicit
# CLI flags always win over control.env and runtime metadata.
INSTALL_ROOT="$(absolute_path "$INSTALL_ROOT")"
if [[ -z "$ENV_DIR" && -n "${INFERBENCH_ENV_DIR:-}" ]]; then
  ENV_DIR="${INFERBENCH_ENV_DIR}"
  ENV_DIR_EXPLICIT="1"
fi
if [[ -z "$ENV_DIR" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    ENV_DIR="/etc/inferbench"
  else
    ENV_DIR="${INSTALL_ROOT}/etc/inferbench"
  fi
fi
ENV_DIR="$(absolute_path "$ENV_DIR")"
ENV_FILE="${ENV_DIR}/control.env"
CLIENT_ENV_FILE="${ENV_DIR}/dsh-client.env"
HAD_EXISTING_CONTROL_ENV=0
if [[ -f "$ENV_FILE" ]]; then HAD_EXISTING_CONTROL_ENV=1; fi

# Capture the pre-upgrade gate coordinates before CLI overrides are applied so
# the readiness probe always reaches the old process with the old token.
OLD_CLUSTER_TOKEN="$(env_read_value "$ENV_FILE" INFERBENCH_CLUSTER_TOKEN)"
OLD_CONTROL_PORT="$(env_read_value "$ENV_FILE" INFERBENCH_CONTROL_PORT)"
OLD_STATE_DIR="$(env_read_value "$ENV_FILE" INFERBENCH_STATE_DIR)"
OLD_AGENT_KITS_DIR="$(env_read_value "$ENV_FILE" INFERBENCH_AGENT_PACKAGES_DIR)"
OLD_ADVERTISED_CONTROL_URL="$(env_read_value "$ENV_FILE" INFERBENCH_ADVERTISED_CONTROL_URL)"
OLD_USER_TOKENS_FILE="$(env_read_value "$ENV_FILE" INFERBENCH_USER_TOKENS_FILE)"
OLD_ADMIN_NAME="$(env_read_value "$ENV_FILE" INFERBENCH_ADMIN_NAME)"

if [[ "$INSTALL_ROOT_EXPLICIT" != "1" ]]; then
  STORED_INSTALL_ROOT="$(env_read_value "$ENV_FILE" INFERBENCH_INSTALL_ROOT)"
  if [[ "$STORED_INSTALL_ROOT" == /* ]]; then INSTALL_ROOT="$STORED_INSTALL_ROOT"; fi
fi
INSTALL_ROOT="$(absolute_path "$INSTALL_ROOT")"
if [[ "$STATE_DIR_EXPLICIT" != "1" && "$OLD_STATE_DIR" == /* ]]; then
  STATE_DIR="$OLD_STATE_DIR"
fi
if [[ "$CONTROL_PORT_EXPLICIT" != "1" && "$OLD_CONTROL_PORT" =~ ^[0-9]+$ ]]; then
  CONTROL_PORT="$OLD_CONTROL_PORT"
fi
if [[ "$CLUSTER_TOKEN_EXPLICIT" != "1" && "$TOKEN_FILE_EXPLICIT" != "1" ]]; then
  if [[ -n "${INFERBENCH_INSTALL_TOKEN:-}" ]]; then
    CLUSTER_TOKEN="$INFERBENCH_INSTALL_TOKEN"
  elif [[ -n "$OLD_CLUSTER_TOKEN" ]]; then
    CLUSTER_TOKEN="$OLD_CLUSTER_TOKEN"
  fi
fi
if [[ "$SERVICE_MANAGER_EXPLICIT" != "1" && -f "${INSTALL_ROOT}/run/inferbench-control.manager" ]]; then
  STORED_MANAGER="$(head -n 1 "${INSTALL_ROOT}/run/inferbench-control.manager" 2>/dev/null || true)"
  case "$STORED_MANAGER" in
    auto|systemd|process|none) SERVICE_MANAGER="$STORED_MANAGER" ;;
  esac
fi
if [[ "$DSH_GROUP_EXPLICIT" != "1" && -z "$DSH_GROUP" && -f "$CLIENT_ENV_FILE" ]]; then
  DSH_GROUP="$(stat -c '%G' "$CLIENT_ENV_FILE" 2>/dev/null || stat -f '%Sg' "$CLIENT_ENV_FILE" 2>/dev/null || true)"
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  if [[ "$ALLOW_NON_ROOT" != "1" ]]; then
    echo "ERROR: install-control.sh must run as root (or pass --allow-non-root with writable custom paths)" >&2
    exit 1
  fi
  if [[ -z "$STATE_DIR" ]]; then STATE_DIR="${INSTALL_ROOT}/state"; fi
else
  if [[ -z "$STATE_DIR" ]]; then STATE_DIR="/var/lib/inferbench"; fi
fi
STATE_DIR="$(absolute_path "$STATE_DIR")"

if [[ -n "${INFERBENCH_AGENT_PACKAGES_DIR:-}" ]]; then
  AGENT_KITS_DIR="${INFERBENCH_AGENT_PACKAGES_DIR%%:*}"
elif [[ -n "$OLD_AGENT_KITS_DIR" ]]; then
  AGENT_KITS_DIR="${OLD_AGENT_KITS_DIR%%:*}"
else
  AGENT_KITS_DIR=""
fi
if [[ -z "$AGENT_KITS_DIR" ]]; then
  AGENT_KITS_DIR="${INSTALL_ROOT}/kits"
else
  AGENT_KITS_DIR="$(absolute_path "$AGENT_KITS_DIR")"
fi

if [[ -n "$TOKEN_FILE" ]]; then
  if [[ "$CLUSTER_TOKEN_EXPLICIT" == "1" ]]; then
    echo "ERROR: --token and --token-file are mutually exclusive" >&2
    exit 2
  fi
  if [[ ! -r "$TOKEN_FILE" ]]; then
    echo "ERROR: token file is not readable: ${TOKEN_FILE}" >&2
    exit 2
  fi
  CLUSTER_TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"
fi

if ! [[ "$CONTROL_PORT" =~ ^[0-9]+$ ]] || (( CONTROL_PORT < 1 || CONTROL_PORT > 65535 )); then
  echo "ERROR: --port must be an integer in 1..65535, got: ${CONTROL_PORT}" >&2
  exit 2
fi
if ! [[ "$VERSION" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "ERROR: --version may contain only letters, digits, ., _, and -" >&2
  exit 2
fi
if [[ -n "$ADVERTISE_HOST" ]] && ! [[ "$ADVERTISE_HOST" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --advertise-host contains unsupported characters" >&2
  exit 2
fi
if [[ -n "$DSH_GROUP" ]] && ! [[ "$DSH_GROUP" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --dsh-group contains unsupported characters" >&2
  exit 2
fi
case "$SERVICE_MANAGER" in
  auto|systemd|process|none) ;;
  *) echo "ERROR: --service-manager must be auto, systemd, process, or none" >&2; exit 2 ;;
esac
if ! [[ "$KEEP_RELEASES" =~ ^[0-9]+$ ]] || (( KEEP_RELEASES < 1 )); then
  echo "ERROR: --keep-releases must be a positive integer, got: ${KEEP_RELEASES}" >&2
  exit 2
fi
if [[ -n "$PLATFORM_UPGRADE_ID" ]] && ! [[ "$PLATFORM_UPGRADE_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
  echo "ERROR: --platform-upgrade-id must match [A-Za-z0-9_-]{1,64}, got: ${PLATFORM_UPGRADE_ID}" >&2
  exit 2
fi

for val in "$INSTALL_ROOT" "$STATE_DIR" "$ENV_DIR" "$AGENT_KITS_DIR" "$VERSION" "$ADVERTISE_HOST" "$DSH_GROUP"; do
  if [[ "$val" == *$'\n'* || "$val" == *$'\r'* ]]; then
    echo "ERROR: newline characters are not permitted in installer arguments" >&2
    exit 2
  fi
done
for path_value in "$INSTALL_ROOT" "$STATE_DIR" "$ENV_DIR" "$AGENT_KITS_DIR"; do
  case "$path_value" in
    *'$'*|*'`'*|*'"'*|"*'*"|*'\\'*)
      echo "ERROR: install, state, env, and kits paths may not contain quotes, backslashes, dollar signs, or backticks" >&2
      exit 2
      ;;
  esac
done

if [[ -n "$INSTALL_USER" ]] && ! [[ "$INSTALL_USER" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "ERROR: --install-user contains unsupported characters: ${INSTALL_USER}" >&2
  exit 2
fi
if [[ -z "$INSTALL_USER" && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
  INSTALL_USER="${SUDO_USER}"
fi
if [[ -n "$INSTALL_USER" && "$INSTALL_USER" != "root" ]]; then
  INSTALL_HOME="$(getent passwd "$INSTALL_USER" 2>/dev/null | cut -d: -f6 || true)"
  INSTALL_GROUP="$(id -gn "$INSTALL_USER" 2>/dev/null || true)"
  if [[ -z "$INSTALL_HOME" || ! -d "$INSTALL_HOME" || -z "$INSTALL_GROUP" ]]; then
    if [[ "$INSTALL_USER_EXPLICIT" -eq 1 ]]; then
      echo "ERROR: --install-user '${INSTALL_USER}' does not exist or has no home directory" >&2
      exit 2
    fi
    INSTALL_HOME=""
    INSTALL_GROUP=""
  fi
fi

if [[ -z "$DSH_GROUP" ]]; then
  if [[ -n "$INSTALL_GROUP" ]]; then
    DSH_GROUP="$INSTALL_GROUP"
  elif [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    DSH_GROUP="$(id -gn "${SUDO_USER}" 2>/dev/null || true)"
  elif [[ "${EUID:-$(id -u)}" -eq 0 ]] && getent group dsh >/dev/null 2>&1; then
    DSH_GROUP="dsh"
  fi
fi
if [[ -n "$DSH_GROUP" ]] && ! getent group "$DSH_GROUP" >/dev/null 2>&1; then
  echo "ERROR: --dsh-group does not exist: ${DSH_GROUP}" >&2
  exit 2
fi

ENV_FILE="${ENV_DIR}/control.env"
CLIENT_ENV_FILE="${ENV_DIR}/dsh-client.env"
RELEASES_DIR="${INSTALL_ROOT}/releases"
REL_DIR="${RELEASES_DIR}/${VERSION}"
CUR_LINK="${INSTALL_ROOT}/current"
BIN_DIR="${INSTALL_ROOT}/bin"
RUN_DIR="${INSTALL_ROOT}/run"
UNIT_FILE="/etc/systemd/system/inferbench-control.service"
PREV_TARGET=""
if [[ -L "$CUR_LINK" ]]; then
  PREV_TARGET="$(readlink -f "$CUR_LINK" || true)"
fi
PREV_MANAGER=""
if [[ -f "${RUN_DIR}/inferbench-control.manager" ]]; then
  PREV_MANAGER="$(head -n 1 "${RUN_DIR}/inferbench-control.manager" 2>/dev/null || true)"
elif [[ -f "${RUN_DIR}/inferbench-control.pid" ]]; then
  PREV_PID="$(head -n 1 "${RUN_DIR}/inferbench-control.pid" 2>/dev/null || true)"
  if [[ "$PREV_PID" =~ ^[0-9]+$ ]] && kill -0 "$PREV_PID" 2>/dev/null; then PREV_MANAGER="process"; fi
elif [[ -f "$UNIT_FILE" ]] && command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-control.service 2>/dev/null; then
  PREV_MANAGER="systemd"
fi

echo "==> InferBench control plane installer (port=${CONTROL_PORT}, manager=${SERVICE_MANAGER})"
echo "    install_root=${INSTALL_ROOT} env_dir=${ENV_DIR} state_dir=${STATE_DIR}"
echo "==> [control] Preparing release ${VERSION} under ${RELEASES_DIR}..."
mkdir -p "$RELEASES_DIR" "$STATE_DIR"
FINAL_REL_DIR="$REL_DIR"
if [[ -e "$FINAL_REL_DIR" || -L "$FINAL_REL_DIR" ]]; then
  FINAL_REL_DIR="${RELEASES_DIR}/${VERSION}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
fi
STAGE_DIR="$(mktemp -d "${RELEASES_DIR}/.${VERSION}.stage.XXXXXX")"
REL_DIR="$STAGE_DIR"
BACKUP_DIR=""
cleanup_control_install() {
  local rc=$?
  trap - EXIT
  if [[ "$ROLLBACK_ARMED" == "1" ]] && declare -F rollback_control >/dev/null 2>&1; then
    rollback_control || true
  fi
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then rm -rf "$STAGE_DIR"; fi
  exit "$rc"
}
trap cleanup_control_install EXIT
echo "==> [control] Extracting runtime and application files..."
tar -xzf "$KIT_TAR" -C "$REL_DIR"
echo "OK: [control] release files extracted"

echo "==> [control] Verifying Python runtime, dependencies, and toolchains..."
if [[ -n "$PYTHON_BIN" ]]; then
  if [[ ! -x "$PYTHON_BIN" ]]; then
    rm -rf "$REL_DIR"
    echo "ERROR: --python-bin is not executable: ${PYTHON_BIN}" >&2
    exit 1
  fi
  PYTHON_BIN="$(readlink -f "$PYTHON_BIN" 2>/dev/null || printf '%s' "$PYTHON_BIN")"
  if ! "$PYTHON_BIN" -c 'import sys; assert sys.version_info[:2] == (3, 14), sys.version'; then
    rm -rf "$REL_DIR"
    echo "ERROR: --python-bin must be Python 3.14: ${PYTHON_BIN}" >&2
    exit 1
  fi
  RUNTIME_PYTHON="$PYTHON_BIN"
  RUNTIME_PYTHON_EXEC="$PYTHON_BIN"
else
  RUNTIME_PYTHON="${REL_DIR}/runtime/bin/python3"
  RUNTIME_PYTHON_EXEC="${CUR_LINK}/runtime/bin/python3"
  if [[ ! -x "$RUNTIME_PYTHON" ]]; then
    rm -rf "$REL_DIR"
    echo "ERROR: self-contained kit is missing runtime/bin/python3 (or pass --python-bin /path/to/python3.14)" >&2
    exit 1
  fi
fi
export PYTHONPATH="${REL_DIR}:${REL_DIR}/pydeps${PYTHONPATH:+:${PYTHONPATH}}"
# Do not let a source checkout used as cwd shadow the installed release package.
export PYTHONSAFEPATH=1
export INFERBENCH_TOOLCHAIN_ROOT="${REL_DIR}/toolchains"
if [[ -x "${REL_DIR}/toolchains/_runtime/bin/python3" ]]; then
  export INFERBENCH_TOOLCHAIN_PYTHON="${REL_DIR}/toolchains/_runtime/bin/python3"
fi
if ! "$RUNTIME_PYTHON" -c 'import pathlib, sys, inferbench; rel = pathlib.Path(sys.argv[1]).resolve(); pkg = pathlib.Path(inferbench.__file__).resolve(); assert rel in pkg.parents and (rel / "pyproject.toml").is_file()' "$REL_DIR"; then
  rm -rf "$REL_DIR"
  echo "ERROR: kit is missing the standalone inferbench package metadata" >&2
  exit 1
fi
if ! "$RUNTIME_PYTHON" -c 'import fastapi, httpx2, inferbench, pydantic, uvicorn'; then
  rm -rf "$REL_DIR"
  echo "ERROR: kit is missing required Python dependencies" >&2
  exit 1
fi

HOST_ARCH="$(uname -m)"
if [[ "$HOST_ARCH" == "arm64" ]]; then HOST_ARCH="aarch64"; fi
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  KIT_ARCH="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("arch", ""))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$KIT_ARCH" && "$KIT_ARCH" != "$HOST_ARCH" ]]; then
    rm -rf "$REL_DIR"
    echo "ERROR: kit arch ${KIT_ARCH} does not match host ${HOST_ARCH}" >&2
    exit 1
  fi
  BUNDLED_TOOLS="$("$RUNTIME_PYTHON" -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1], encoding="utf-8")).get("bundled_external_tools", [])))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$BUNDLED_TOOLS" ]]; then
    REQUIRE_ARGS=()
    for tool in $BUNDLED_TOOLS; do
      REQUIRE_ARGS+=(--require "$tool")
    done
    TOOLCHAIN_OUT=""
    if ! TOOLCHAIN_OUT="$("$RUNTIME_PYTHON" -m inferbench.interfaces.cli.main toolchain status "${REQUIRE_ARGS[@]}" 2>&1)"; then
      rm -rf "$REL_DIR"
      if [[ -n "$TOOLCHAIN_OUT" ]]; then
        printf '%s\n' "$TOOLCHAIN_OUT" >&2
      fi
      echo "ERROR: bundled external toolchain self-check failed" >&2
      exit 1
    fi
  fi
fi

echo "OK: [control] runtime and dependencies verified (arch=${HOST_ARCH})"

# Canonical installers carry the opposite-architecture agent bank.  Validate the
# embedded payload before making any host/service changes; seeding into the live
# agent package directory is deferred until the new control plane is healthy.
REQUIRE_AGENT_BANK="${INFERBENCH_REQUIRE_AGENT_BANK:-0}"
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  MANIFEST_AGENT_BANK="$("$RUNTIME_PYTHON" -c 'import json, sys; manifest = json.load(open(sys.argv[1], encoding="utf-8")); print("1" if manifest.get("agent_packages") else "0")' "${REL_DIR}/kit_manifest.json")"
  if [[ "$MANIFEST_AGENT_BANK" == "1" ]]; then REQUIRE_AGENT_BANK=1; fi
fi
if [[ "$REQUIRE_AGENT_BANK" == "1" ]]; then
  if ! validate_embedded_agent_bank "$REL_DIR"; then
    echo "ERROR: installer agent bank validation failed" >&2
    exit 1
  fi
fi
INSTALLER_SOURCE_DIR="${INFERBENCH_INSTALLER_DIR:-}"
if [[ -z "$INSTALLER_SOURCE_DIR" ]]; then
  INSTALLER_SOURCE_DIR="$(dirname -- "$KIT_TAR")"
fi
USERS_FILE="${OLD_USER_TOKENS_FILE:-${ENV_DIR}/users.json}"
ADMIN_NAME="${OLD_ADMIN_NAME:-}"

if [[ -z "$CLUSTER_TOKEN" && -f "$ENV_FILE" ]]; then
  CLUSTER_TOKEN="$("$RUNTIME_PYTHON" - "$ENV_FILE" <<'PY'
import shlex, sys
for raw in open(sys.argv[1], encoding="utf-8", errors="replace").read().splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    if line.startswith("export "):
        line = line[7:].strip()
    key, _, value = line.partition("=")
    if key.strip() != "INFERBENCH_CLUSTER_TOKEN":
        continue
    try:
        parts = shlex.split(value)
        print(parts[0] if parts else "", end="")
    except ValueError:
        print(value.strip().strip("'\""), end="")
    break
PY
)"
fi
if [[ -z "$CLUSTER_TOKEN" ]]; then
  CLUSTER_TOKEN="$("$RUNTIME_PYTHON" -c 'import secrets; print(secrets.token_hex(24))')"
fi
if ! [[ "$CLUSTER_TOKEN" =~ ^[A-Za-z0-9._:+/=@~-]+$ ]]; then
  rm -rf "$REL_DIR"
  echo "ERROR: cluster token must contain only URL-safe characters (letters, digits, . _ : + / = @ ~ -)" >&2
  exit 2
fi

systemd_available() {
  [[ "${EUID:-$(id -u)}" -eq 0 ]] \
    && [[ -d /run/systemd/system ]] \
    && command -v systemctl >/dev/null 2>&1 \
    && [[ -f "${REL_DIR}/deploy/systemd/inferbench-control.service.tmpl" ]]
}

if [[ "$SERVICE_MANAGER" == "auto" ]]; then
  if systemd_available; then SERVICE_MANAGER="systemd"; else SERVICE_MANAGER="process"; fi
elif [[ "$SERVICE_MANAGER" == "systemd" ]] && ! systemd_available; then
  rm -rf "$REL_DIR"
  echo "ERROR: systemd was requested but is not available; use --service-manager process" >&2
  exit 1
fi
if [[ "$SERVICE_MANAGER" == "systemd" ]]; then
  for path_value in "$INSTALL_ROOT" "$STATE_DIR" "$ENV_DIR"; do
    if [[ "$path_value" =~ [[:space:]] ]]; then
      rm -rf "$REL_DIR"
      echo "ERROR: systemd mode requires --install-root, --state-dir, and --env-dir without whitespace" >&2
      exit 2
    fi
  done
fi
echo "==> [control] Service manager: ${SERVICE_MANAGER}"

if [[ "$SERVICE_MANAGER" != "none" ]]; then
  OWNER_ARGS=()
  PID_FILE="${RUN_DIR}/inferbench-control.pid"
  [[ -f "$PID_FILE" ]] && OWNER_ARGS+=(--pid-file "$PID_FILE")
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-control.service 2>/dev/null; then
    SYSTEMD_PID="$(systemctl show -p MainPID --value inferbench-control.service 2>/dev/null || true)"
    if [[ "$SYSTEMD_PID" =~ ^[0-9]+$ ]] && (( SYSTEMD_PID > 0 )); then OWNER_ARGS+=(--pid "$SYSTEMD_PID"); fi
  fi
  if ! "$RUNTIME_PYTHON" "${REL_DIR}/deploy/release_port_guard.py" \
    --port "$CONTROL_PORT" --service control --install-root "$INSTALL_ROOT" \
    ${OWNER_ARGS[@]+"${OWNER_ARGS[@]}"}; then
    rm -rf "$REL_DIR"
    echo "ERROR: control port ${CONTROL_PORT} is occupied by a process not verified as this installation" >&2
    exit 1
  fi
fi

echo "==> [control] Checking disk headroom and in-flight work before upgrading..."
EXPECTED_VERSION="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("inferbench_version", ""))' "${REL_DIR}/kit_manifest.json" 2>/dev/null || true)"
if [[ -z "$EXPECTED_VERSION" ]]; then
  EXPECTED_VERSION="$("$RUNTIME_PYTHON" -c 'import inferbench; print(inferbench.__version__)')"
fi

control_disk_preflight() {
  "$RUNTIME_PYTHON" - "$INSTALL_ROOT" "$STATE_DIR" "$KIT_TAR" <<'PY'
import math, os, sys
install_root, state_dir, kit_path = sys.argv[1:4]
try:
    kit_bytes = os.path.getsize(kit_path)
except OSError:
    kit_bytes = 512 * 1024 * 1024

def existing_ancestor(path: str) -> str:
    probe = os.path.abspath(path)
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return probe or "/"

def free_bytes(path: str) -> int:
    st = os.statvfs(existing_ancestor(path))
    return st.f_bavail * st.f_frsize

def device(path: str) -> int:
    return os.stat(existing_ancestor(path)).st_dev

kit_mib = kit_bytes / (1024.0 * 1024.0)
db_bytes = 0
for name in ("inferbench.db", "telemetry.db"):
    try:
        db_bytes += os.path.getsize(os.path.join(state_dir, name))
    except OSError:
        pass
state_required_mib = max(1024.0, 1024.0 + 2.0 * db_bytes / (1024.0 * 1024.0))
if device(install_root) == device(state_dir):
    required_mib = max(2048.0, 3.5 * kit_mib, state_required_mib)
    available_mib = free_bytes(install_root) / (1024.0 * 1024.0)
    if available_mib < required_mib:
        raise SystemExit(
            f"ERROR: insufficient free disk space under {install_root}: "
            f"{available_mib:.0f} MiB available, need >= {math.ceil(required_mib)} MiB"
        )
else:
    root_required_mib = max(2048.0, 2.5 * kit_mib)
    state_need_mib = max(1024.0, 1.5 * kit_mib, state_required_mib)
    for label, path, required in (
        ("install root", install_root, root_required_mib),
        ("state dir", state_dir, state_need_mib),
    ):
        available_mib = free_bytes(path) / (1024.0 * 1024.0)
        if available_mib < required:
            raise SystemExit(
                f"ERROR: insufficient free disk space under {label} {path}: "
                f"{available_mib:.0f} MiB available, need >= {math.ceil(required)} MiB"
            )
PY
}

control_upgrade_gate() {
  local old_alive=0 old_pid="" gate_port="${OLD_CONTROL_PORT:-$CONTROL_PORT}" gate_token="${OLD_CLUSTER_TOKEN:-$CLUSTER_TOKEN}"
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-control.service 2>/dev/null; then
    old_alive=1
  fi
  if [[ -f "${RUN_DIR}/inferbench-control.pid" ]]; then
    old_pid="$(head -n 1 "${RUN_DIR}/inferbench-control.pid" 2>/dev/null || true)"
    if [[ "$old_pid" =~ ^[0-9]+$ ]] && kill -0 "$old_pid" 2>/dev/null; then
      local old_state=""
      if [[ -r "/proc/${old_pid}/stat" ]]; then
        old_state="$(awk '{print $3}' "/proc/${old_pid}/stat" 2>/dev/null || true)"
      elif command -v ps >/dev/null 2>&1; then
        old_state="$(ps -o stat= -p "$old_pid" 2>/dev/null | tr -d '[:space:]' || true)"
      fi
      [[ "$old_state" == Z* ]] || old_alive=1
    fi
  fi
  if [[ "$old_alive" -ne 1 ]]; then
    echo "OK: [control] no running control plane detected; readiness gate skipped"
    return 0
  fi
  local gate_out="" gate_rc=0
  export CONTROL_GATE_UPGRADE_ID="${PLATFORM_UPGRADE_ID:-}"
  gate_out="$(CONTROL_GATE_TOKEN="$gate_token" "$RUNTIME_PYTHON" - "http://127.0.0.1:${gate_port}/v1/system/upgrade-readiness" <<'PY'
import json, os, sys, urllib.error, urllib.request
token = os.environ.get("CONTROL_GATE_TOKEN", "")
self_upgrade_id = os.environ.get("CONTROL_GATE_UPGRADE_ID", "").strip()
request = urllib.request.Request(
    sys.argv[1],
    headers={"Accept": "application/json", "X-Cluster-Token": token},
    method="GET",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=5.0) as resp:
        if resp.status != 200:
            print(f"HTTP {resp.status}")
            raise SystemExit(2)
        data = json.loads(resp.read().decode("utf-8"))
except Exception as exc:
    print(f"probe failed: {exc}")
    raise SystemExit(2)
if data.get("ready") is True:
    raise SystemExit(0)
parts = []
for key in ("running_experiments", "active_rollouts", "active_deployments", "active_exports", "active_studies"):
    items = data.get(key) or []
    if items:
        parts.append(f"{key}={len(items)}")
if data.get("incomplete_study_rollbacks"):
    parts.append("incomplete_study_rollbacks=1")
for key, val in data.items():
    if key in {
        "ready",
        "platform_upgrade_active",
        "active_platform_upgrade_id",
        "running_experiments",
        "active_rollouts",
        "active_deployments",
        "active_exports",
        "active_studies",
        "incomplete_study_rollbacks",
    }:
        continue
    if isinstance(val, (list, tuple, set)) and val:
        parts.append(f"{key}={len(val)}")
    elif isinstance(val, bool) and val and ("block" in key or "incomplete" in key or "active" in key):
        parts.append(f"{key}=1")
if (
    not parts
    and self_upgrade_id
    and data.get("platform_upgrade_active") is True
    and str(data.get("active_platform_upgrade_id") or "").strip() == self_upgrade_id
):
    raise SystemExit(0)
if data.get("platform_upgrade_active") is True:
    parts.append("platform_upgrade_active=1")
print("in-flight work: " + (", ".join(parts) or "reported not ready"))
raise SystemExit(1)
PY
)" || gate_rc=$?
  if [[ "$gate_rc" -eq 0 ]]; then
    echo "OK: [control] upgrade readiness gate passed"
    return 0
  fi
  if [[ "$FORCE_RESTART_RUNNING" == "1" ]]; then
    echo "WARN: upgrade readiness gate failed (${gate_out}); continuing because --force-restart-running was supplied" >&2
    return 0
  fi
  if [[ "$gate_rc" -eq 1 ]]; then
    echo "ERROR: control plane still has in-flight work and refuses to upgrade: ${gate_out}" >&2
  else
    echo "ERROR: unable to verify control-plane upgrade readiness; failing closed: ${gate_out}" >&2
  fi
  echo "       Wait for in-flight work to finish, or re-run with --force-restart-running." >&2
  exit 3
}

control_disk_preflight || { echo "ERROR: control-plane disk space preflight failed" >&2; exit 1; }
control_upgrade_gate

stop_existing_control() {
  local manager="" pid_file="${RUN_DIR}/inferbench-control.pid" old_pid="" new_pid=""
  if [[ -f "${RUN_DIR}/inferbench-control.manager" ]]; then
    IFS= read -r manager < "${RUN_DIR}/inferbench-control.manager" || manager=""
  fi
  # Capture the live PID before stopping.  The process manager removes its PID
  # file even when the process refuses to exit, so a post-stop file read alone
  # cannot prove the old control plane is gone and its SQLite handles closed.
  if [[ -f "$pid_file" ]]; then
    IFS= read -r old_pid < "$pid_file" || old_pid=""
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl stop inferbench-control.service >/dev/null 2>&1 || true
  fi
  if [[ -x "${BIN_DIR}/inferbench-service" && -f "${RUN_DIR}/inferbench-control.manager" ]]; then
    "${BIN_DIR}/inferbench-service" control stop >/dev/null 2>&1 || true
  fi
  # Never snapshot a database that may still receive writes.  Verify the
  # service/manager actually stopped before returning control to the caller.
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-control.service 2>/dev/null; then
    echo "ERROR: inferbench-control.service is still active after stop (manager=${manager:-unknown})" >&2
    return 1
  fi
  if [[ -f "$pid_file" ]]; then
    IFS= read -r new_pid < "$pid_file" || new_pid=""
  fi
  # A zombie has already released every file descriptor and lock, so treat
  # state Z as stopped; any other live state fails closed.
  local check_pid state
  for check_pid in "$old_pid" "$new_pid"; do
    [[ "$check_pid" =~ ^[0-9]+$ ]] || continue
    kill -0 "$check_pid" 2>/dev/null || continue
    state=""
    if [[ -r "/proc/${check_pid}/stat" ]]; then
      state="$(awk '{print $3}' "/proc/${check_pid}/stat" 2>/dev/null || true)"
    elif command -v ps >/dev/null 2>&1; then
      state="$(ps -o stat= -p "$check_pid" 2>/dev/null | tr -d '[:space:]' || true)"
    fi
    if [[ "$state" != Z* ]]; then
      echo "ERROR: control-plane process pid=${check_pid} is still running after stop" >&2
      return 1
    fi
  done
  return 0
}

backup_sqlite_db() {
  local src="$1" dst="$2"
  ( umask 077
    "$RUNTIME_PYTHON" - "$src" "$dst" <<'PY'
import os, sqlite3, sys
src, dst = sys.argv[1:3]
if os.path.exists(dst):
    os.unlink(dst)
source = sqlite3.connect(src)
target = sqlite3.connect(dst)
try:
    source.backup(target)
finally:
    target.close()
    source.close()
os.chmod(dst, 0o600)
PY
  )
}

capture_control_backup() {
  BACKUP_COMPLETE=0
  CURRENT_SWITCHED=0
  HAD_ENV_FILE=0
  HAD_CLIENT_ENV=0
  HAD_UNIT_FILE=0
  HAD_BIN_DIR=0
  HAD_RUN_DIR=0
  HAD_SQLITE_DB=0
  HAD_TELEMETRY_DB=0
  HAD_USERS_FILE=0
  HAD_NODE_TOKENS=0
  HAD_AGENT_ENV=0
  HAD_AGENT_UNIT_FILE=0
  AGENT_ENV_PATH="${ENV_DIR}/agent.env"
  mkdir -p "${STATE_DIR}/backups"
  chmod 700 "${STATE_DIR}/backups"
  (
    umask 077
    mkdir -p "$BACKUP_DIR"
    chmod 700 "$BACKUP_DIR"
    if [[ -f "$STATE_DIR/inferbench.db" ]]; then
      backup_sqlite_db "$STATE_DIR/inferbench.db" "$BACKUP_DIR/inferbench.db"
    fi
    if [[ -f "$STATE_DIR/telemetry.db" ]]; then
      backup_sqlite_db "$STATE_DIR/telemetry.db" "$BACKUP_DIR/telemetry.db"
    fi
    if [[ -f "$USERS_FILE" ]]; then cp -p "$USERS_FILE" "$BACKUP_DIR/users.json"; fi
    if [[ -f "$STATE_DIR/node_tokens.json" ]]; then cp -p "$STATE_DIR/node_tokens.json" "$BACKUP_DIR/node_tokens.json"; fi
    if [[ -f "$ENV_FILE" ]]; then cp -p "$ENV_FILE" "$BACKUP_DIR/control.env"; fi
    if [[ -f "$CLIENT_ENV_FILE" ]]; then cp -p "$CLIENT_ENV_FILE" "$BACKUP_DIR/dsh-client.env"; fi
    if [[ -f "$UNIT_FILE" ]]; then cp -p "$UNIT_FILE" "$BACKUP_DIR/inferbench-control.service"; fi
    if [[ -d "$BIN_DIR" ]]; then cp -a "$BIN_DIR" "$BACKUP_DIR/bin"; fi
    if [[ -d "$RUN_DIR" ]]; then cp -a "$RUN_DIR" "$BACKUP_DIR/run"; fi
    if [[ -f "$AGENT_ENV_PATH" ]]; then cp -p "$AGENT_ENV_PATH" "$BACKUP_DIR/agent.env"; fi
    if [[ -f "$AGENT_UNIT_FILE" ]]; then cp -p "$AGENT_UNIT_FILE" "$BACKUP_DIR/inferbench-agent.service"; fi
  )
  chmod -R go-rwx "$BACKUP_DIR" 2>/dev/null || true
  if [[ -f "$STATE_DIR/inferbench.db" ]]; then HAD_SQLITE_DB=1; fi
  if [[ -f "$STATE_DIR/telemetry.db" ]]; then HAD_TELEMETRY_DB=1; fi
  if [[ -f "$USERS_FILE" ]]; then HAD_USERS_FILE=1; fi
  if [[ -f "$STATE_DIR/node_tokens.json" ]]; then HAD_NODE_TOKENS=1; fi
  if [[ -f "$ENV_FILE" ]]; then HAD_ENV_FILE=1; fi
  if [[ -f "$CLIENT_ENV_FILE" ]]; then HAD_CLIENT_ENV=1; fi
  if [[ -f "$UNIT_FILE" ]]; then HAD_UNIT_FILE=1; fi
  if [[ -d "$BIN_DIR" ]]; then HAD_BIN_DIR=1; fi
  if [[ -d "$RUN_DIR" ]]; then HAD_RUN_DIR=1; fi
  if [[ -f "$AGENT_ENV_PATH" ]]; then HAD_AGENT_ENV=1; fi
  if [[ -f "$AGENT_UNIT_FILE" ]]; then HAD_AGENT_UNIT_FILE=1; fi
  if ! write_backup_manifest "$BACKUP_DIR" "$RUNTIME_PYTHON"; then
    echo "ERROR: failed to write control backup manifest" >&2
    return 1
  fi
  if ! verify_backup_manifest "$BACKUP_DIR" "$RUNTIME_PYTHON"; then
    echo "ERROR: control backup integrity verification failed" >&2
    return 1
  fi
  BACKUP_COMPLETE=1
}

rollback_control() {
  ROLLBACK_ARMED=0
  echo "WARN: Control plane installation did not complete; restoring previous state..." >&2
  if [[ "$BACKUP_COMPLETE" -eq 1 ]]; then
    if restore_control_snapshot 0; then
      echo "OK: control-plane rollback completed" >&2
      return 0
    fi
    echo "ERROR: control rollback failed; backup retained at ${BACKUP_DIR}" >&2
    return 1
  fi
  # Steps 2/3 interrupted before the release was published: only restart the
  # original service; no live files or current link were modified.
  stop_control_and_agent_for_rollback 0
  if [[ "$CURRENT_SWITCHED" -eq 1 && -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
    ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
    mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
  fi
  restart_restored_controls 0
  return 0
}

echo "==> [control] Stopping the existing control plane before taking a static snapshot..."
ROLLBACK_ARMED=1
if ! stop_existing_control; then
  echo "ERROR: unable to stop the running control plane; refusing to snapshot live data" >&2
  exit 1
fi
RETIRED_TS="$(date -u +%Y%m%dT%H%M%SZ)"
OLD_VERSION="unknown"
if [[ -n "$PREV_TARGET" && -f "${PREV_TARGET}/kit_manifest.json" ]]; then
  OLD_VERSION="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("inferbench_version") or "unknown")' "${PREV_TARGET}/kit_manifest.json" 2>/dev/null || echo unknown)"
fi
BACKUP_DIR="${STATE_DIR}/backups/pre-upgrade-${OLD_VERSION}-${RETIRED_TS}"
if [[ -e "$BACKUP_DIR" ]]; then BACKUP_DIR="${BACKUP_DIR}-$$"; fi
echo "==> [control] Capturing static SQLite, configuration, users, bin and run snapshot under ${BACKUP_DIR}..."
if ! capture_control_backup; then
  echo "ERROR: control-plane backup failed; aborting before any release switch" >&2
  rollback_control || true
  exit 1
fi

echo "==> [control] Publishing release and writing environment files..."
mkdir -p "$INSTALL_ROOT/releases" "$BIN_DIR" "$ENV_DIR" "$RUN_DIR" "${INSTALL_ROOT}/logs"
chmod 755 "$INSTALL_ROOT" "$RELEASES_DIR" "$BIN_DIR" "$REL_DIR" "$ENV_DIR"
chmod -R a+rX "$REL_DIR"
mv -T "$REL_DIR" "$FINAL_REL_DIR"
REL_DIR="$FINAL_REL_DIR"
STAGE_DIR=""
# Refresh runtime paths after the staging directory moves. The provisioning
# step below needs the bundled inferbench package visible to this interpreter.
export PYTHONPATH="${REL_DIR}:${REL_DIR}/pydeps${PYTHONPATH:+:${PYTHONPATH}}"
# Do not let a source checkout used as cwd shadow the installed release package.
export PYTHONSAFEPATH=1
export INFERBENCH_TOOLCHAIN_ROOT="${REL_DIR}/toolchains"
if [[ -x "${REL_DIR}/toolchains/_runtime/bin/python3" ]]; then
  export INFERBENCH_TOOLCHAIN_PYTHON="${REL_DIR}/toolchains/_runtime/bin/python3"
fi
ln -sfn "$REL_DIR" "${CUR_LINK}.next"
mv -Tf "${CUR_LINK}.next" "$CUR_LINK"
CURRENT_SWITCHED=1
if [[ -z "$PYTHON_BIN" ]]; then
  # The staged runtime moved with the release; keep using the stable current link.
  RUNTIME_PYTHON="$RUNTIME_PYTHON_EXEC"
fi

cat > "${BIN_DIR}/inferbench" <<EOF
#!/usr/bin/env bash
set -euo pipefail
CUR_DIR="${CUR_LINK}"
export PYTHONPATH="\${CUR_DIR}:\${CUR_DIR}/pydeps\${PYTHONPATH:+:\${PYTHONPATH}}"
export PYTHONSAFEPATH=1
export INFERBENCH_TOOLCHAIN_ROOT="\${CUR_DIR}/toolchains"
if [[ -x "\${CUR_DIR}/toolchains/_runtime/bin/python3" ]]; then
  export INFERBENCH_TOOLCHAIN_PYTHON="\${CUR_DIR}/toolchains/_runtime/bin/python3"
fi
if [[ -z "\${INFERBENCH_SYSTEM_ENV_FILE:-}" ]]; then
  export INFERBENCH_SYSTEM_ENV_FILE="${CLIENT_ENV_FILE}"
fi
exec "${RUNTIME_PYTHON_EXEC}" -m inferbench.interfaces.cli.main "\$@"
EOF
chmod 755 "${BIN_DIR}/inferbench"
if [[ -d /usr/local/bin && -w /usr/local/bin ]]; then
  ln -sfn "${BIN_DIR}/inferbench" /usr/local/bin/inferbench
fi

if [[ -f "${REL_DIR}/deploy/inferbench-service.sh" ]]; then
  install -m 755 "${REL_DIR}/deploy/inferbench-service.sh" "${BIN_DIR}/inferbench-service"
  if [[ -d /usr/local/bin && -w /usr/local/bin ]]; then
    ln -sfn "${BIN_DIR}/inferbench-service" /usr/local/bin/inferbench-service
  fi
fi

if [[ "$PREV_MANAGER" == "process" && "$SERVICE_MANAGER" != "process" ]]; then
  if [[ -x "${BIN_DIR}/inferbench-service" ]]; then "${BIN_DIR}/inferbench-service" control stop >/dev/null 2>&1 || true; fi
elif [[ "$PREV_MANAGER" == "systemd" && "$SERVICE_MANAGER" != "systemd" ]]; then
  systemctl stop inferbench-control.service 2>/dev/null || true
  if [[ "$SERVICE_MANAGER" == "process" || "$SERVICE_MANAGER" == "none" ]]; then
    systemctl disable inferbench-control.service 2>/dev/null || true
  fi
fi

CONTROL_SCHEME="http"
CONTROL_URL_PATH=""
OLD_URL_AUTHORITY=""
OLD_URL_HOST=""
if [[ "$OLD_ADVERTISED_CONTROL_URL" =~ ^(https?)://([^/]+)(/.*)?$ ]]; then
  CONTROL_SCHEME="${BASH_REMATCH[1]}"
  OLD_URL_AUTHORITY="${BASH_REMATCH[2]}"
  CONTROL_URL_PATH="${BASH_REMATCH[3]:-}"
  OLD_URL_HOST="$OLD_URL_AUTHORITY"
  if [[ "$OLD_URL_HOST" == \[* ]]; then
    OLD_URL_HOST="${OLD_URL_HOST#[}"
    OLD_URL_HOST="${OLD_URL_HOST%%]*}"
  elif [[ "$OLD_URL_HOST" == *:* ]]; then
    OLD_URL_HOST="${OLD_URL_HOST%%:*}"
  fi
fi
if [[ -z "$ADVERTISE_HOST" ]]; then
  if [[ "$ADVERTISE_HOST_EXPLICIT" != "1" && -n "$OLD_URL_HOST" ]]; then
    ADVERTISE_HOST="$OLD_URL_HOST"
  else
    ADVERTISE_HOST="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)"
    [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="localhost"
  fi
fi
if [[ -n "$ADVERTISE_HOST" ]] && ! [[ "$ADVERTISE_HOST" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --advertise-host contains unsupported characters" >&2
  exit 2
fi
URL_HOST="$ADVERTISE_HOST"
if [[ "$URL_HOST" == *:* && "$URL_HOST" != \[* ]]; then URL_HOST="[${URL_HOST}]"; fi
if [[ -n "$OLD_ADVERTISED_CONTROL_URL" && "$ADVERTISE_HOST_EXPLICIT" != "1" && "$CONTROL_PORT_EXPLICIT" != "1" ]]; then
  CONTROL_URL="$OLD_ADVERTISED_CONTROL_URL"
else
  CONTROL_URL="${CONTROL_SCHEME}://${URL_HOST}:${CONTROL_PORT}${CONTROL_URL_PATH}"
fi

USERS_FILE="${USERS_FILE:-${ENV_DIR}/users.json}"
ADMIN_LABEL="${INSTALL_USER:-initial-admin}"
NEED_USER_CLIENT_ENV="0"
if [[ -n "$INSTALL_USER" && "$INSTALL_USER" != "root" && -n "$INSTALL_HOME" && ! -f "${INSTALL_HOME}/.config/inferbench/client.env" ]]; then
  NEED_USER_CLIENT_ENV="1"
fi
NEW_ADMIN_TOKEN=""
PROVISION_STATUS="unchanged"
if [[ ! -f "$USERS_FILE" || "$NEED_USER_CLIENT_ENV" -eq 1 ]]; then
  PROVISION_OUT="$("$RUNTIME_PYTHON" - "$USERS_FILE" "$ADMIN_LABEL" "$NEED_USER_CLIENT_ENV" "$ROTATE_INSTALL_USER_TOKEN" <<'PY'
import json, os, pathlib, secrets, sys
from inferbench.interfaces.control_api.auth import UserRecord, _hash_token, _utc_now_iso, load_user_records

path = pathlib.Path(sys.argv[1])
name = sys.argv[2]
need_client_env = sys.argv[3] == "1"
rotate = sys.argv[4] == "1"

def _new_admin(label: str, tok: str, note: str) -> UserRecord:
    return UserRecord(
        user_id=f"usr_{secrets.token_hex(6)}",
        name=label,
        role="admin",
        status="active",
        token_hash=_hash_token(tok),
        created_at=_utc_now_iso(),
        last_used_at="",
        note=note,
    )

def _write_atomic(records: list[UserRecord]) -> None:
    payload = [rec.to_storage_dict() for rec in records]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

if not path.is_file():
    tok = "ib_" + secrets.token_urlsafe(24)
    _write_atomic([_new_admin(name, tok, "Initial install admin")])
    print(f"created\t{tok}")
    sys.exit(0)

if not need_client_env:
    print("unchanged\t")
    sys.exit(0)

records = load_user_records(path)
existing = next((rec for rec in records if rec.name.casefold() == name.casefold()), None)
if existing is None:
    tok = "ib_" + secrets.token_urlsafe(24)
    records.append(_new_admin(name, tok, "Install-user upgrade admin"))
    _write_atomic(records)
    print(f"appended\t{tok}")
elif rotate:
    tok = "ib_" + secrets.token_urlsafe(24)
    existing.role = "admin"
    existing.status = "active"
    existing.token = ""
    existing.token_hash = _hash_token(tok)
    _write_atomic(records)
    print(f"rotated\t{tok}")
else:
    print("exists_no_client_env\t")
PY
)"
  IFS=$'\t' read -r PROVISION_STATUS NEW_ADMIN_TOKEN <<< "$PROVISION_OUT"
fi

{
  printf 'INFERBENCH_CLUSTER_TOKEN=%s\n' "$CLUSTER_TOKEN"
  printf 'INFERBENCH_STATE_DIR="%s"\n' "${STATE_DIR//\"/\\\"}"
  printf 'INFERBENCH_CONTROL_PORT=%s\n' "$CONTROL_PORT"
  printf 'INFERBENCH_AGENT_PACKAGES_DIR="%s"\n' "$AGENT_KITS_DIR"
  printf 'INFERBENCH_ADVERTISED_CONTROL_URL="%s"\n' "$CONTROL_URL"
  printf 'INFERBENCH_USER_TOKENS_FILE="%s"\n' "${USERS_FILE//\"/\\\"}"
  printf 'INFERBENCH_INSTALL_ROOT="%s"\n' "${INSTALL_ROOT//\"/\\\"}"
  printf 'INFERBENCH_ENV_DIR="%s"\n' "${ENV_DIR//\"/\\\"}"
  printf 'INFERBENCH_SERVICE_MANAGER=%s\n' "$SERVICE_MANAGER"
  if [[ -n "$ADMIN_NAME" ]]; then
    printf 'INFERBENCH_ADMIN_NAME="%s"\n' "${ADMIN_NAME//\"/\\\"}"
  fi
  preserve_custom_env_keys "$ENV_FILE" \
    INFERBENCH_CLUSTER_TOKEN INFERBENCH_STATE_DIR INFERBENCH_CONTROL_PORT \
    INFERBENCH_AGENT_PACKAGES_DIR INFERBENCH_ADVERTISED_CONTROL_URL \
    INFERBENCH_USER_TOKENS_FILE INFERBENCH_INSTALL_ROOT INFERBENCH_ENV_DIR \
    INFERBENCH_SERVICE_MANAGER INFERBENCH_ADMIN_NAME
} > "${ENV_FILE}.tmp.$$"
chmod 600 "${ENV_FILE}.tmp.$$"
mv -f "${ENV_FILE}.tmp.$$" "$ENV_FILE"

{
  printf 'PATH=%s:${PATH}\n' "$BIN_DIR"
  printf 'INFERBENCH_BIN=%s\n' "${BIN_DIR}/inferbench"
  printf 'INFERBENCH_CONTROL_URL=%s\n' "$CONTROL_URL"
  printf '# Personal token: set INFERBENCH_TOKEN=<your-token> in your own shell or ~/.config/inferbench/client.env.\n'
  printf 'INFERBENCH_SKILLS_DIR=%s\n' "${CUR_LINK}/.agents/skills"
} > "${CLIENT_ENV_FILE}.tmp.$$"
if [[ -n "$DSH_GROUP" ]] && ! chgrp "$DSH_GROUP" "${CLIENT_ENV_FILE}.tmp.$$"; then
  rm -f "${CLIENT_ENV_FILE}.tmp.$$"
  rollback_control || true
  exit 1
fi
chmod 644 "${CLIENT_ENV_FILE}.tmp.$$"
mv -f "${CLIENT_ENV_FILE}.tmp.$$" "$CLIENT_ENV_FILE"

EFFECTIVE_MANAGER="$SERVICE_MANAGER"
if [[ "$EFFECTIVE_MANAGER" == "none" ]]; then
  echo "==> [control] Staging static installation (--service-manager none)..."
else
  echo "==> [control] Starting control plane service (${EFFECTIVE_MANAGER})..."
fi
if [[ "$EFFECTIVE_MANAGER" == "systemd" ]]; then
  "$RUNTIME_PYTHON" - "${CUR_LINK}/deploy/systemd/inferbench-control.service.tmpl" "$UNIT_FILE" \
    "$INSTALL_ROOT" "$STATE_DIR" "$CONTROL_PORT" "$RUNTIME_PYTHON_EXEC" "$ENV_FILE" <<'PY'
import pathlib, sys
tmpl, out, install_root, state_dir, port, python_bin, env_file = sys.argv[1:8]
text = pathlib.Path(tmpl).read_text(encoding="utf-8")
def systemd_arg(value: str) -> str:
    return f'"{value}"' if any(ch.isspace() for ch in value) else value
for key, value in {
    "__INSTALL_ROOT__": install_root,
    "__STATE_DIR__": systemd_arg(state_dir),
    "__CONTROL_PORT__": port,
    "__PYTHON_BIN__": systemd_arg(python_bin),
    "__ENV_FILE__": systemd_arg(env_file),
}.items():
    text = text.replace(key, value)
text = text.replace("/etc/inferbench/control.env", env_file)
pathlib.Path(out).write_text(text, encoding="utf-8")
PY
  printf '%s\n' "systemd" > "${RUN_DIR}/inferbench-control.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-control.env-path"
  systemctl reset-failed inferbench-control.service >/dev/null 2>&1 || true
  if ! systemctl daemon-reload || ! systemctl enable inferbench-control.service || ! systemctl restart inferbench-control.service; then
    rollback_control || true
    exit 1
  fi
elif [[ "$EFFECTIVE_MANAGER" == "process" ]]; then
  if [[ ! -x "${BIN_DIR}/inferbench-service" ]]; then
    rollback_control || true
    exit 1
  fi
  printf '%s\n' "process" > "${RUN_DIR}/inferbench-control.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-control.env-path"
  if ! "${BIN_DIR}/inferbench-service" control restart; then
    rollback_control || true
    exit 1
  fi
elif [[ "$EFFECTIVE_MANAGER" == "none" ]]; then
  printf '%s\n' "none" > "${RUN_DIR}/inferbench-control.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-control.env-path"
fi

if [[ "$EFFECTIVE_MANAGER" != "none" ]]; then
  current_control_pid() {
    if [[ "$EFFECTIVE_MANAGER" == "systemd" ]]; then
      systemctl show -p MainPID --value inferbench-control.service 2>/dev/null || true
    else
      head -n 1 "${RUN_DIR}/inferbench-control.pid" 2>/dev/null || true
    fi
  }
  HEALTH_OK=0
  HEALTH_ENDPOINT="http://127.0.0.1:${CONTROL_PORT}/v1/health"
  echo "==> [control] Waiting up to 60s for control plane health at ${HEALTH_ENDPOINT}..."
  for attempt in $(seq 1 30); do
    CURRENT_PID="$(current_control_pid)"
    if [[ "$CURRENT_PID" =~ ^[0-9]+$ ]] && (( CURRENT_PID > 0 )) \
      && "$RUNTIME_PYTHON" "${REL_DIR}/deploy/release_port_guard.py" \
        --port "$CONTROL_PORT" --service control --install-root "$INSTALL_ROOT" \
        --pid "$CURRENT_PID" --require-owner >/dev/null 2>&1 \
      && "$RUNTIME_PYTHON" - "$HEALTH_ENDPOINT" "$EXPECTED_VERSION" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=2.0) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    healthy = (
        resp.status == 200
        and data.get("status") == "ok"
        and str(data.get("version") or "") == sys.argv[2]
    )
    sys.exit(0 if healthy else 1)
PY
    then
      HEALTH_OK=1
      echo "OK: [control] control plane healthy (pid=${CURRENT_PID}, port=${CONTROL_PORT}, version=${EXPECTED_VERSION})"
      break
    fi
    if (( attempt % 5 == 0 )); then
      echo "    ... still waiting for control plane health (attempt ${attempt}/30)"
    fi
    sleep 2
  done
  if [[ "$HEALTH_OK" -ne 1 ]]; then
    if [[ "$EFFECTIVE_MANAGER" == "process" ]]; then
      "${BIN_DIR}/inferbench-service" control logs 40 >&2 2>/dev/null || true
    fi
    rollback_control || true
    exit 1
  fi
fi

# The new control plane is healthy and version-verified: disarm automatic rollback.
ROLLBACK_ARMED=0
if [[ "$DEFER_FINALIZE" == "1" ]]; then
  if [[ -z "$HANDOFF_FILE" ]]; then
    echo "ERROR: --defer-finalize requires --handoff-file <PATH>" >&2
    exit 2
  fi
  control_write_handoff "$HANDOFF_FILE" || { echo "ERROR: failed to persist handoff file ${HANDOFF_FILE}" >&2; exit 1; }
  echo "OK: [control] deferred finalize handshake written to ${HANDOFF_FILE}"
fi

is_root_owned() {
  local target="$1" uid=""
  uid="$(stat -c '%u' "$target" 2>/dev/null || stat -f '%u' "$target" 2>/dev/null || echo "")"
  [[ "$uid" == "0" ]]
}

ensure_user_owned_dir() {
  local dir="$1" owner="$2" existed=0
  [[ -d "$dir" ]] && existed=1
  mkdir -p "$dir"
  if [[ -n "$owner" ]]; then
    if [[ "$existed" -eq 0 ]] || is_root_owned "$dir"; then
      chown "$owner" "$dir" 2>/dev/null || true
      chmod u+rwx "$dir" 2>/dev/null || true
    fi
  fi
}

ensure_user_owned_file() {
  local file="$1" owner="$2" mode="${3:-}"
  [[ -e "$file" && -n "$owner" ]] || return 0
  if is_root_owned "$file"; then
    chown "$owner" "$file" 2>/dev/null || true
    if [[ -n "$mode" ]]; then
      chmod "$mode" "$file" 2>/dev/null || true
    fi
  fi
}

link_skills_bundle() {
  local skills_dir="$1" owner="${2:-}" parent_agents_dir="${3:-}" skill_dir target_link
  ensure_user_owned_dir "$skills_dir" "$owner"
  for skill_dir in "${CUR_LINK}/.agents/skills"/inferbench-*; do
    [[ -d "$skill_dir" ]] || continue
    target_link="${skills_dir}/$(basename "$skill_dir")"
    if [[ -e "$target_link" && ! -L "$target_link" ]]; then
      rm -rf "$target_link"
    fi
    ln -sfn "$skill_dir" "$target_link"
  done
  if [[ -f "${CUR_LINK}/.agents/AGENTS.md" ]]; then
    if [[ -e "${skills_dir}/AGENTS.md" && ! -L "${skills_dir}/AGENTS.md" ]]; then
      rm -rf "${skills_dir}/AGENTS.md"
    fi
    ln -sfn "${CUR_LINK}/.agents/AGENTS.md" "${skills_dir}/AGENTS.md"
    if [[ -n "$parent_agents_dir" ]]; then
      if [[ -e "${parent_agents_dir}/AGENTS.md" && ! -L "${parent_agents_dir}/AGENTS.md" ]]; then
        rm -rf "${parent_agents_dir}/AGENTS.md"
      fi
      ln -sfn "${CUR_LINK}/.agents/AGENTS.md" "${parent_agents_dir}/AGENTS.md"
    fi
  fi
  if [[ -n "$owner" ]]; then
    chown -h "$owner" "${skills_dir}"/inferbench-* "${skills_dir}/AGENTS.md" 2>/dev/null || true
    if [[ -n "$parent_agents_dir" ]]; then
      chown -h "$owner" "${parent_agents_dir}/AGENTS.md" 2>/dev/null || true
    fi
  fi
}

if [[ -n "$INSTALL_USER" && "$INSTALL_USER" != "root" && -n "$INSTALL_HOME" && -d "$INSTALL_HOME" ]]; then
  INSTALL_OWNER="${INSTALL_USER}:${INSTALL_GROUP}"
  ensure_user_owned_dir "${INSTALL_HOME}/.agents" "$INSTALL_OWNER"
  link_skills_bundle "${INSTALL_HOME}/.agents/skills" "$INSTALL_OWNER" "${INSTALL_HOME}/.agents"
  USER_CFG_DIR="${INSTALL_HOME}/.config/inferbench"
  USER_CLIENT_ENV="${USER_CFG_DIR}/client.env"
  if [[ -n "$NEW_ADMIN_TOKEN" ]]; then
    ensure_user_owned_dir "${INSTALL_HOME}/.config" "$INSTALL_OWNER"
    ensure_user_owned_dir "$USER_CFG_DIR" "$INSTALL_OWNER"
    {
      printf 'INFERBENCH_CONTROL_URL=%s\n' "$CONTROL_URL"
      printf 'INFERBENCH_TOKEN=%s\n' "$NEW_ADMIN_TOKEN"
      printf 'INFERBENCH_SKILLS_DIR=%s\n' "${CUR_LINK}/.agents/skills"
    } > "${USER_CLIENT_ENV}.tmp.$$"
    chmod 600 "${USER_CLIENT_ENV}.tmp.$$"
    chown "$INSTALL_OWNER" "${USER_CLIENT_ENV}.tmp.$$" 2>/dev/null || true
    mv -f "${USER_CLIENT_ENV}.tmp.$$" "$USER_CLIENT_ENV"
  elif [[ -f "$USER_CLIENT_ENV" ]]; then
    ensure_user_owned_dir "${INSTALL_HOME}/.config" "$INSTALL_OWNER"
    ensure_user_owned_dir "$USER_CFG_DIR" "$INSTALL_OWNER"
    ensure_user_owned_file "$USER_CLIENT_ENV" "$INSTALL_OWNER" 600
  elif [[ "$PROVISION_STATUS" == "exists_no_client_env" ]]; then
    echo "WARN: user '${ADMIN_LABEL}' already exists in ${USERS_FILE} but ${USER_CLIENT_ENV} is missing; run 'inferbench setup' with your token or re-run with --rotate-install-user-token" >&2
  fi
fi

if [[ -n "$NEW_ADMIN_TOKEN" ]]; then
  if [[ "$PRINT_ADMIN_TOKEN" -eq 1 ]]; then
    printf 'INFERBENCH_ADMIN_TOKEN=%s\n' "$NEW_ADMIN_TOKEN"
  elif [[ -t 0 ]] && { printf '' > /dev/tty; } 2>/dev/null; then
    printf '\n=== Admin Personal Token (%s, shown once) ===\n' "$PROVISION_STATUS" > /dev/tty
    printf 'User  : %s\n' "$ADMIN_LABEL" > /dev/tty
    printf 'Token : %s\n' "$NEW_ADMIN_TOKEN" > /dev/tty
    printf 'Saved : %s\n' "${INSTALL_HOME:-~}/.config/inferbench/client.env (0600)" > /dev/tty
    printf 'Press Enter to continue...' > /dev/tty
    read -r _ < /dev/tty || true
  fi
fi

if [[ -n "${DSH_SKILLS_TARGET:-}" ]]; then
  link_skills_bundle "$DSH_SKILLS_TARGET"
fi

# Seed the versioned agent bank and prune old releases only after full acceptance.
if [[ "$DEFER_FINALIZE" != "1" ]]; then
  if ! finalize_control_assets "$REL_DIR" "$AGENT_KITS_DIR" "$REQUIRE_AGENT_BANK"; then
    echo "ERROR: control plane is healthy but Agent package finalize failed" >&2
    exit 1
  fi
fi

KIT_BASE="$(basename "$KIT_TAR")"
if [[ "$KIT_BASE" == *.run ]]; then
  INSTALLER_HINT="sudo ./${KIT_BASE} --mode agent"
else
  INSTALLER_HINT="sudo bash deploy/install-inferbench.sh --kit-tar ./${KIT_BASE} --mode agent"
fi

echo "OK: inferbench-control installed at ${CUR_LINK} (bin=${BIN_DIR}/inferbench, port=${CONTROL_PORT}, state=${STATE_DIR}, manager=${EFFECTIVE_MANAGER}, env=${CLIENT_ENV_FILE})"
echo "Next steps:"
echo "  1. Readiness check : ${BIN_DIR}/inferbench doctor"
echo "  2. Web UI          : ${CONTROL_URL}/"
echo "  3. Join a node     : ${INSTALLER_HINT} --control-url ${CONTROL_URL} --token-file <TOKEN_FILE> --node-id <NODE_ID>"
if [[ "$EFFECTIVE_MANAGER" != "none" ]]; then
  echo "  4. Service status  : ${BIN_DIR}/inferbench-service control status"
fi
if [[ "$DEFER_FINALIZE" != "1" ]]; then
  print_control_upgrade_plan "$RUNTIME_PYTHON" || true
fi
