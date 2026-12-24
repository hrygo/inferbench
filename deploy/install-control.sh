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

# >>> agent-kits-seeding
# Seed the control plane's agent package directory from the installer
# directory so role archive installs work without a manual Web UI upload.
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
  for candidate in "${directory}/${prefix}"*"${arch}"*.run \
    "${directory}/${prefix}"*"${arch}"*.tar.gz; do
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
  local dest_dir="$1" source_dir="$2" installer_path="${3:-}" arch candidate
  if ! mkdir -p "$dest_dir" 2>/dev/null; then
    echo "WARN: 无法创建 Agent 安装包目录 ${dest_dir}；可稍后在 Web UI 上传安装包" >&2
    return 0
  fi
  if [[ -n "$installer_path" && -f "$installer_path" ]]; then
    seed_agent_package_file "$installer_path" "$dest_dir"
  fi
  [[ -n "$source_dir" && -d "$source_dir" ]] || return 0
  for arch in x86_64 aarch64; do
    candidate="$(latest_seed_candidate "$source_dir" "inferbench-installer-" "$arch")"
    if [[ -z "$candidate" ]]; then
      candidate="$(latest_seed_candidate "$source_dir" "inferbench-agent-" "$arch")"
    fi
    if [[ -n "$candidate" ]]; then
      seed_agent_package_file "$candidate" "$dest_dir"
    fi
  done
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
    if [[ ! "$name" =~ ^inferbench-agent-${arch}-[0-9]+\.[0-9]+\.[0-9]+-[0-9]{8}\.tar\.gz$ ]]; then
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

verify_platform_agent_coverage() {
  local dest_dir="$1" path name arch found_x86=0 found_aarch64=0
  for path in "${dest_dir}"/*; do
    [[ -f "$path" && ! -L "$path" ]] || continue
    name="${path##*/}"
    case "$name" in
      *.tar.gz|*.run) ;;
      *) continue ;;
    esac
    arch="$(kit_arch_from_name "$name")"
    if [[ "$arch" == "x86_64" ]]; then found_x86=1; fi
    if [[ "$arch" == "aarch64" ]]; then found_aarch64=1; fi
  done
  if (( found_x86 == 0 || found_aarch64 == 0 )); then
    echo "ERROR: agent package bank is not all-platform (x86_64=${found_x86}, aarch64=${found_aarch64}) in ${dest_dir}" >&2
    return 1
  fi
}
# <<< agent-kits-seeding

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --port) require_arg "$1" "${2:-}"; CONTROL_PORT="$2"; shift 2 ;;
    --token) require_arg "$1" "${2:-}"; CLUSTER_TOKEN="$2"; shift 2 ;;
    --token-file) require_arg "$1" "${2:-}"; TOKEN_FILE="$2"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; shift 2 ;;
    --state-dir) require_arg "$1" "${2:-}"; STATE_DIR="$2"; shift 2 ;;
    --env-dir) require_arg "$1" "${2:-}"; ENV_DIR="$2"; shift 2 ;;
    --install-user) require_arg "$1" "${2:-}"; INSTALL_USER="$2"; INSTALL_USER_EXPLICIT="1"; shift 2 ;;
    --rotate-install-user-token) ROTATE_INSTALL_USER_TOKEN="1"; shift 1 ;;
    --dsh-group) require_arg "$1" "${2:-}"; DSH_GROUP="$2"; shift 2 ;;
    --advertise-host) require_arg "$1" "${2:-}"; ADVERTISE_HOST="$2"; shift 2 ;;
    --service-manager) require_arg "$1" "${2:-}"; SERVICE_MANAGER="$2"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; shift 2 ;;
    --print-admin-token) PRINT_ADMIN_TOKEN="1"; shift 1 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required" >&2
  exit 2
fi
if [[ ! -f "$KIT_TAR" ]]; then
  echo "ERROR: kit archive not found: ${KIT_TAR}" >&2
  exit 2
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

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  if [[ "$ALLOW_NON_ROOT" != "1" ]]; then
    echo "ERROR: install-control.sh must run as root (or pass --allow-non-root with writable custom paths)" >&2
    exit 1
  fi
  [[ -n "$STATE_DIR" ]] || STATE_DIR="${INSTALL_ROOT}/state"
  [[ -n "$ENV_DIR" ]] || ENV_DIR="${INSTALL_ROOT}/etc/inferbench"
else
  [[ -n "$STATE_DIR" ]] || STATE_DIR="/var/lib/inferbench"
  [[ -n "$ENV_DIR" ]] || ENV_DIR="/etc/inferbench"
fi
INSTALL_ROOT="$(absolute_path "$INSTALL_ROOT")"
STATE_DIR="$(absolute_path "$STATE_DIR")"
ENV_DIR="$(absolute_path "$ENV_DIR")"
AGENT_KITS_DIR="${INFERBENCH_AGENT_PACKAGES_DIR:-}"
if [[ -n "$AGENT_KITS_DIR" ]]; then AGENT_KITS_DIR="${AGENT_KITS_DIR%%:*}"; fi
if [[ -z "$AGENT_KITS_DIR" ]]; then
  AGENT_KITS_DIR="${INSTALL_ROOT}/kits"
else
  AGENT_KITS_DIR="$(absolute_path "$AGENT_KITS_DIR")"
fi

if [[ -n "$TOKEN_FILE" ]]; then
  if [[ -n "$CLUSTER_TOKEN" ]]; then
    echo "ERROR: --token and --token-file are mutually exclusive" >&2
    exit 2
  fi
  if [[ ! -r "$TOKEN_FILE" ]]; then
    echo "ERROR: token file is not readable: ${TOKEN_FILE}" >&2
    exit 2
  fi
  CLUSTER_TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"
fi
if [[ -z "$CLUSTER_TOKEN" && -n "${INFERBENCH_INSTALL_TOKEN:-}" ]]; then
  CLUSTER_TOKEN="$INFERBENCH_INSTALL_TOKEN"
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
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then rm -rf "$STAGE_DIR"; fi
  if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then rm -rf "$BACKUP_DIR"; fi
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

# Canonical installers carry the opposite-architecture agent bank.  Validate it
# before making any host/service changes and seed both architectures so remote
# heterogeneous nodes can be deployed without network access or manual upload.
REQUIRE_AGENT_BANK="${INFERBENCH_REQUIRE_AGENT_BANK:-0}"
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  MANIFEST_AGENT_BANK="$("$RUNTIME_PYTHON" -c 'import json, sys; manifest = json.load(open(sys.argv[1], encoding="utf-8")); print("1" if manifest.get("agent_packages") else "0")' "${REL_DIR}/kit_manifest.json")"
  if [[ "$MANIFEST_AGENT_BANK" == "1" ]]; then REQUIRE_AGENT_BANK=1; fi
fi
if [[ "$REQUIRE_AGENT_BANK" == "1" ]]; then
  if ! seed_full_platform_agent_bank "$REL_DIR" "$AGENT_KITS_DIR"; then
    echo "ERROR: installer agent bank validation failed" >&2
    exit 1
  fi
fi
INSTALLER_SOURCE_DIR="${INFERBENCH_INSTALLER_DIR:-}"
if [[ -z "$INSTALLER_SOURCE_DIR" ]]; then
  INSTALLER_SOURCE_DIR="$(dirname -- "$KIT_TAR")"
fi
seed_agent_kits "$AGENT_KITS_DIR" "$INSTALLER_SOURCE_DIR" "${INFERBENCH_INSTALLER_PATH:-}"
if [[ -z "${INFERBENCH_INSTALLER_PATH:-}" ]]; then
  case "$(basename -- "$KIT_TAR")" in
    inferbench-offline-kit-*.tar.gz|inferbench-installer-*.tar.gz) seed_agent_package_file "$KIT_TAR" "$AGENT_KITS_DIR" ;;
  esac
fi
if [[ "$REQUIRE_AGENT_BANK" == "1" ]] && ! verify_platform_agent_coverage "$AGENT_KITS_DIR"; then
  echo "ERROR: installer did not seed complete x86_64 and aarch64 agent packages" >&2
  exit 1
fi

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

echo "==> [control] Publishing release and writing environment files..."
mkdir -p "$INSTALL_ROOT/releases" "$BIN_DIR" "$ENV_DIR" "$RUN_DIR" "${INSTALL_ROOT}/logs"
BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-control-backup.XXXXXX")"
HAD_ENV_FILE=0
HAD_CLIENT_ENV=0
HAD_UNIT_FILE=0
HAD_BIN=0
HAD_SERVICE_HELPER=0
HAD_MANAGER_FILE=0
HAD_ENV_PATH_FILE=0

if [[ -f "$ENV_FILE" ]]; then cp -p "$ENV_FILE" "${BACKUP_DIR}/control.env"; HAD_ENV_FILE=1; fi
if [[ -f "$CLIENT_ENV_FILE" ]]; then cp -p "$CLIENT_ENV_FILE" "${BACKUP_DIR}/dsh-client.env"; HAD_CLIENT_ENV=1; fi
if [[ -f "$UNIT_FILE" ]]; then cp -p "$UNIT_FILE" "${BACKUP_DIR}/inferbench-control.service"; HAD_UNIT_FILE=1; fi
if [[ -f "${BIN_DIR}/inferbench" ]]; then cp -p "${BIN_DIR}/inferbench" "${BACKUP_DIR}/inferbench"; HAD_BIN=1; fi
if [[ -f "${BIN_DIR}/inferbench-service" ]]; then cp -p "${BIN_DIR}/inferbench-service" "${BACKUP_DIR}/inferbench-service"; HAD_SERVICE_HELPER=1; fi
if [[ -f "${RUN_DIR}/inferbench-control.manager" ]]; then cp -p "${RUN_DIR}/inferbench-control.manager" "${BACKUP_DIR}/manager"; HAD_MANAGER_FILE=1; fi
if [[ -f "${RUN_DIR}/inferbench-control.env-path" ]]; then cp -p "${RUN_DIR}/inferbench-control.env-path" "${BACKUP_DIR}/env-path"; HAD_ENV_PATH_FILE=1; fi

rollback_control() {
  echo "WARN: Control plane health check failed; rolling back release, environment, and service..." >&2
  if [[ "$SERVICE_MANAGER" == "process" ]]; then
    if [[ -x "${BIN_DIR}/inferbench-service" ]]; then "${BIN_DIR}/inferbench-service" control stop >/dev/null 2>&1 || true; fi
  elif [[ "$SERVICE_MANAGER" == "systemd" ]]; then
    systemctl stop inferbench-control.service 2>/dev/null || true
  fi
  if [[ "$HAD_ENV_FILE" -eq 1 ]]; then cp -p "${BACKUP_DIR}/control.env" "$ENV_FILE"; else rm -f "$ENV_FILE"; fi
  if [[ "$HAD_CLIENT_ENV" -eq 1 ]]; then cp -p "${BACKUP_DIR}/dsh-client.env" "$CLIENT_ENV_FILE"; else rm -f "$CLIENT_ENV_FILE"; fi
  if [[ "$HAD_UNIT_FILE" -eq 1 ]]; then
    cp -p "${BACKUP_DIR}/inferbench-control.service" "$UNIT_FILE"
  else
    rm -f "$UNIT_FILE"
    if [[ "$SERVICE_MANAGER" == "systemd" ]]; then systemctl disable inferbench-control.service 2>/dev/null || true; fi
  fi
  if [[ "$HAD_BIN" -eq 1 ]]; then cp -p "${BACKUP_DIR}/inferbench" "${BIN_DIR}/inferbench"; else rm -f "${BIN_DIR}/inferbench"; fi
  if [[ "$HAD_SERVICE_HELPER" -eq 1 ]]; then cp -p "${BACKUP_DIR}/inferbench-service" "${BIN_DIR}/inferbench-service"; else rm -f "${BIN_DIR}/inferbench-service"; fi
  if [[ "$HAD_MANAGER_FILE" -eq 1 ]]; then cp -p "${BACKUP_DIR}/manager" "${RUN_DIR}/inferbench-control.manager"; else rm -f "${RUN_DIR}/inferbench-control.manager"; fi
  if [[ "$HAD_ENV_PATH_FILE" -eq 1 ]]; then cp -p "${BACKUP_DIR}/env-path" "${RUN_DIR}/inferbench-control.env-path"; else rm -f "${RUN_DIR}/inferbench-control.env-path"; fi
  if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
    ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
    mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
    if [[ "$REL_DIR" != "$PREV_TARGET" ]]; then rm -rf "$REL_DIR"; fi
  else
    rm -f "$CUR_LINK"
    rm -rf "$REL_DIR"
  fi
  RESTORED_MANAGER="$(head -n 1 "${RUN_DIR}/inferbench-control.manager" 2>/dev/null || true)"
  if [[ "$SERVICE_MANAGER" == "systemd" || "$RESTORED_MANAGER" == "systemd" ]]; then
    systemctl daemon-reload 2>/dev/null || true
  fi
  if [[ "$HAD_UNIT_FILE" -eq 1 && "$RESTORED_MANAGER" == "systemd" ]]; then
    systemctl enable inferbench-control.service 2>/dev/null || true
    systemctl restart inferbench-control.service 2>/dev/null || true
  elif [[ "$HAD_MANAGER_FILE" -eq 1 && "$RESTORED_MANAGER" == "process" ]]; then
    "${BIN_DIR}/inferbench-service" control start >/dev/null 2>&1 || true
  fi
  exit 1
}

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

if [[ -z "$ADVERTISE_HOST" ]]; then
  ADVERTISE_HOST="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)"
  [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="localhost"
fi
URL_HOST="$ADVERTISE_HOST"
if [[ "$URL_HOST" == *:* && "$URL_HOST" != \[* ]]; then URL_HOST="[${URL_HOST}]"; fi
CONTROL_URL="http://${URL_HOST}:${CONTROL_PORT}"

USERS_FILE="${ENV_DIR}/users.json"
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
  rollback_control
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
}.items():
    text = text.replace(key, value)
text = text.replace("/etc/inferbench/control.env", env_file)
pathlib.Path(out).write_text(text, encoding="utf-8")
PY
  printf '%s\n' "systemd" > "${RUN_DIR}/inferbench-control.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-control.env-path"
  if ! systemctl daemon-reload || ! systemctl enable inferbench-control.service || ! systemctl restart inferbench-control.service; then
    rollback_control
  fi
elif [[ "$EFFECTIVE_MANAGER" == "process" ]]; then
  if [[ ! -x "${BIN_DIR}/inferbench-service" ]]; then
    rollback_control
  fi
  printf '%s\n' "process" > "${RUN_DIR}/inferbench-control.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-control.env-path"
  if ! "${BIN_DIR}/inferbench-service" control restart; then
    rollback_control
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
      && "$RUNTIME_PYTHON" - "$HEALTH_ENDPOINT" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=2.0) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    sys.exit(0 if resp.status == 200 and (data.get("ok") or data.get("status") in {"ok", "healthy"}) else 1)
PY
    then
      HEALTH_OK=1
      echo "OK: [control] control plane healthy (pid=${CURRENT_PID}, port=${CONTROL_PORT})"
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
    rollback_control
  fi
fi

# Seed current-arch kit into ${INSTALL_ROOT}/kits/ so Web UI / SSH deploy can locate it out of the box.
mkdir -p "${INSTALL_ROOT}/kits"
if [[ -f "$KIT_TAR" ]]; then
  cp -f "$KIT_TAR" "${INSTALL_ROOT}/kits/$(basename "$KIT_TAR")" 2>/dev/null || true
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
  if [[ -f "${CUR_LINK}/AGENTS.md" ]]; then
    if [[ -e "${skills_dir}/AGENTS.md" && ! -L "${skills_dir}/AGENTS.md" ]]; then
      rm -rf "${skills_dir}/AGENTS.md"
    fi
    ln -sfn "${CUR_LINK}/AGENTS.md" "${skills_dir}/AGENTS.md"
    if [[ -n "$parent_agents_dir" ]]; then
      if [[ -e "${parent_agents_dir}/AGENTS.md" && ! -L "${parent_agents_dir}/AGENTS.md" ]]; then
        rm -rf "${parent_agents_dir}/AGENTS.md"
      fi
      ln -sfn "${CUR_LINK}/AGENTS.md" "${parent_agents_dir}/AGENTS.md"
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

# Prune older releases beyond KEEP_RELEASES while preserving current & newly activated release.
if [[ -d "${INSTALL_ROOT}/releases" && "$KEEP_RELEASES" =~ ^[0-9]+$ ]] && (( KEEP_RELEASES >= 1 )); then
  CUR_REAL="$(readlink -f "$CUR_LINK" || true)"
  mapfile -t ALL_RELEASES < <(ls -1dt "${INSTALL_ROOT}/releases"/* 2>/dev/null || true)
  KEPT=0
  for dir in "${ALL_RELEASES[@]}"; do
    [[ -d "$dir" ]] || continue
    dir_real="$(readlink -f "$dir" || true)"
    if [[ "$dir_real" == "$CUR_REAL" || "$dir_real" == "$REL_DIR" ]]; then
      KEPT=$((KEPT + 1))
      continue
    fi
    if (( KEPT < KEEP_RELEASES )); then
      KEPT=$((KEPT + 1))
      continue
    fi
    rm -rf "$dir" 2>/dev/null || true
  done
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
