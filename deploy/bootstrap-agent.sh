#!/usr/bin/env bash
set -euo pipefail
umask 022

# Single-line target-node bootstrap & atomic upgrade with health watchdog + full auto-rollback.
# Usage: sudo bash bootstrap-agent.sh --control-url <URL> --enroll-code <CODE> --kit-tar <TAR_GZ> [--node-id <ID>] [--port 8810]

CONTROL_URL=""
CLUSTER_TOKEN=""
ENROLL_CODE=""
TOKEN_FILE=""
TOKEN_STDIN="0"
DELETE_TOKEN_FILE="0"
DRY_RUN="0"
ASSUME_YES="0"
SKIP_PREFLIGHT="${INFERBENCH_SKIP_REMOTE_PREFLIGHT:-0}"
UNINSTALL="0"
PURGE="0"
KIT_TAR=""
NODE_ID=""
HOST_IP=""
VENDOR=""
AGENT_PORT="8810"
INSTALL_ROOT="/opt/inferbench"
WORK_DIR=""
ENV_DIR=""
DSH_GROUP=""
KEEP_RELEASES="3"
MIN_FREE_MIB="2048"
ALLOW_NON_ROOT="0"
IS_CONTROL_HOST="0"
NODE_ROLES=""
PYTHON_BIN=""
VERSION="$(date +%Y%m%d_%H%M%S)_$$"
SERVICE_MANAGER="auto"
EXPECTED_VERSION=""
UPGRADE_REQUESTED="0"
UPGRADE_MODE="0"
CO_LOCATED_WITH_CONTROL="0"
ROLLBACK_ARMED="0"
BACKUP_COMPLETE="0"
CURRENT_SWITCHED="0"
CONTROL_URL_EXPLICIT="0"
CLUSTER_TOKEN_EXPLICIT="0"
ENROLL_CODE_EXPLICIT="0"
TOKEN_FILE_EXPLICIT="0"
INSTALL_ROOT_EXPLICIT="0"
WORK_DIR_EXPLICIT="0"
ENV_DIR_EXPLICIT="0"
NODE_ID_EXPLICIT="0"
HOST_IP_EXPLICIT="0"
VENDOR_EXPLICIT="0"
AGENT_PORT_EXPLICIT="0"
DSH_GROUP_EXPLICIT="0"
KEEP_RELEASES_EXPLICIT="0"
SERVICE_MANAGER_EXPLICIT="0"
IS_CONTROL_HOST_EXPLICIT="0"
NODE_ROLES_EXPLICIT="0"
PYTHON_BIN_EXPLICIT="0"

usage() {
  cat <<'EOF'
Usage: bootstrap-agent.sh --control-url <URL> [--enroll-code <CODE> | --token-stdin | --token-file <PATH> | --token <TOKEN>] --kit-tar <TAR_GZ> [options]

Options:
  --enroll-code <CODE>          24h node enrollment code (exchanged for a per-node agent token)
  --token-stdin                 Read the cluster token from one stdin line (never argv)
  --token-file <PATH>           Read cluster token from a file
  --delete-token-file           Remove --token-file after agent.env is written
  --node-id <ID>                Node identifier (default: short hostname)
  --host-ip <IP>                Advertised node IP (default: detected route IP)
  --vendor <hygon|ascend|nvidia> Hardware vendor profile (default: auto-detect)
  --port <PORT>                 Agent listen port (default: 8810)
  --install-root <DIR>          Versioned install root (default: /opt/inferbench)
  --work-dir <DIR>              Agent job workspace
  --env-dir <DIR>               Environment files directory (default: /etc/inferbench)
  --dsh-group <GROUP>           Group allowed to read dsh-client.env
  --service-manager <MODE>      auto | systemd | process | none (default: auto)
  --keep-releases <N>           Number of releases to retain (default: 3)
  --python-bin <PATH>           Use an existing Python 3.14 instead of bundled runtime
  --version <ID>                Release directory identifier
  --is-control-host             Mark this agent node as co-located with the control plane
  --node-roles <ROLES>          Comma-separated node roles (e.g. control,agent)
  --upgrade                     Upgrade an existing Agent installation and inherit agent.env
  --expected-version <VER>      Expected SemVer reported by /v1/health (default: kit manifest)
  --co-located-with-control     Reuse the release already switched by the local Control Plane
  --allow-non-root              Permit custom non-root install paths
  --dry-run                     Run preflight checks and print installation plan without modifying the host
  -y, --yes                     Skip interactive confirmation prompts
  --skip-preflight              Skip remote control-plane reachability/auth preflight
  --uninstall                   Stop and remove inferbench-agent service and installation links
  --purge                       With --uninstall, also remove agent work-dir and env files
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

# Read one allow-listed key without sourcing or evaluating the file.  This is
# used before the bundled runtime exists and is intentionally strict about
# key names; values are unquoted only for matching "..." or '...' wrappers.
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

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --control-url) require_arg "$1" "${2:-}"; CONTROL_URL="$2"; CONTROL_URL_EXPLICIT="1"; shift 2 ;;
    --mode)
      require_arg "$1" "${2:-}"
      if [[ "$2" != "agent" ]]; then
        echo "ERROR: bootstrap-agent.sh only supports --mode agent" >&2
        exit 2
      fi
      shift 2
      ;;
    --token) require_arg "$1" "${2:-}"; CLUSTER_TOKEN="$2"; CLUSTER_TOKEN_EXPLICIT="1"; shift 2 ;;
    --enroll-code) require_arg "$1" "${2:-}"; ENROLL_CODE="$2"; ENROLL_CODE_EXPLICIT="1"; shift 2 ;;
    --token-file) require_arg "$1" "${2:-}"; TOKEN_FILE="$2"; TOKEN_FILE_EXPLICIT="1"; shift 2 ;;
    --token-stdin) TOKEN_STDIN="1"; shift 1 ;;
    --delete-token-file) DELETE_TOKEN_FILE="1"; shift 1 ;;
    --dry-run) DRY_RUN="1"; shift 1 ;;
    -y|--yes) ASSUME_YES="1"; shift 1 ;;
    --skip-preflight) SKIP_PREFLIGHT="1"; shift 1 ;;
    --uninstall) UNINSTALL="1"; shift 1 ;;
    --purge) PURGE="1"; shift 1 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --node-id) require_arg "$1" "${2:-}"; NODE_ID="$2"; NODE_ID_EXPLICIT="1"; shift 2 ;;
    --host-ip) require_arg "$1" "${2:-}"; HOST_IP="$2"; HOST_IP_EXPLICIT="1"; shift 2 ;;
    --vendor) require_arg "$1" "${2:-}"; VENDOR="$2"; VENDOR_EXPLICIT="1"; shift 2 ;;
    --port) require_arg "$1" "${2:-}"; AGENT_PORT="$2"; AGENT_PORT_EXPLICIT="1"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; INSTALL_ROOT_EXPLICIT="1"; shift 2 ;;
    --work-dir) require_arg "$1" "${2:-}"; WORK_DIR="$2"; WORK_DIR_EXPLICIT="1"; shift 2 ;;
    --env-dir) require_arg "$1" "${2:-}"; ENV_DIR="$2"; ENV_DIR_EXPLICIT="1"; shift 2 ;;
    --dsh-group) require_arg "$1" "${2:-}"; DSH_GROUP="$2"; DSH_GROUP_EXPLICIT="1"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; KEEP_RELEASES_EXPLICIT="1"; shift 2 ;;
    --service-manager) require_arg "$1" "${2:-}"; SERVICE_MANAGER="$2"; SERVICE_MANAGER_EXPLICIT="1"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; PYTHON_BIN_EXPLICIT="1"; shift 2 ;;
    --is-control-host) IS_CONTROL_HOST="1"; IS_CONTROL_HOST_EXPLICIT="1"; shift 1 ;;
    --node-roles) require_arg "$1" "${2:-}"; NODE_ROLES="$2"; NODE_ROLES_EXPLICIT="1"; shift 2 ;;
    --upgrade) UPGRADE_REQUESTED="1"; shift 1 ;;
    --expected-version) require_arg "$1" "${2:-}"; EXPECTED_VERSION="$2"; shift 2 ;;
    --co-located-with-control) CO_LOCATED_WITH_CONTROL="1"; shift 1 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Resolve the install root first so runtime metadata from an existing agent.env
# can be inherited even when the caller supplies no path options.
PROVISIONAL_ENV=""
if [[ -n "$ENV_DIR" && -r "${ENV_DIR%/}/agent.env" ]]; then
  PROVISIONAL_ENV="${ENV_DIR%/}/agent.env"
elif [[ "${EUID:-$(id -u)}" -eq 0 && -r /etc/inferbench/agent.env ]]; then
  PROVISIONAL_ENV="/etc/inferbench/agent.env"
elif [[ -r "${INSTALL_ROOT%/}/etc/inferbench/agent.env" ]]; then
  PROVISIONAL_ENV="${INSTALL_ROOT%/}/etc/inferbench/agent.env"
fi
if [[ "$INSTALL_ROOT_EXPLICIT" != "1" && -n "$PROVISIONAL_ENV" ]]; then
  STORED_INSTALL_ROOT="$(env_read_value "$PROVISIONAL_ENV" INFERBENCH_INSTALL_ROOT)"
  if [[ "$STORED_INSTALL_ROOT" == /* ]]; then INSTALL_ROOT="$STORED_INSTALL_ROOT"; fi
fi
INSTALL_ROOT="$(absolute_path "$INSTALL_ROOT")"

if [[ "$ENV_DIR_EXPLICIT" != "1" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then ENV_DIR="/etc/inferbench"; else ENV_DIR="${INSTALL_ROOT}/etc/inferbench"; fi
  PROVISIONAL_ENV="${ENV_DIR}/agent.env"
  STORED_ENV_DIR="$(env_read_value "$PROVISIONAL_ENV" INFERBENCH_ENV_DIR)"
  if [[ "$STORED_ENV_DIR" == /* ]]; then ENV_DIR="$STORED_ENV_DIR"; fi
fi
ENV_DIR="$(absolute_path "$ENV_DIR")"
ENV_FILE="${ENV_DIR}/agent.env"
CLIENT_ENV_FILE="${ENV_DIR}/dsh-client.env"

HAD_EXISTING_AGENT_ENV=0
if [[ -f "$ENV_FILE" ]]; then
  HAD_EXISTING_AGENT_ENV=1
  UPGRADE_MODE=1
fi

if [[ "$CONTROL_URL_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_CONTROL_URL)"
  [[ -n "$STORED_VALUE" ]] && CONTROL_URL="$STORED_VALUE"
fi
if [[ "$CLUSTER_TOKEN_EXPLICIT" != "1" && "$TOKEN_FILE_EXPLICIT" != "1" && "$TOKEN_STDIN" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_CLUSTER_TOKEN)"
  [[ -n "$STORED_VALUE" ]] && CLUSTER_TOKEN="$STORED_VALUE"
fi
if [[ "$NODE_ID_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_NODE_ID)"
  [[ -n "$STORED_VALUE" ]] && NODE_ID="$STORED_VALUE"
fi
if [[ -z "$NODE_ID" ]]; then NODE_ID="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'node')"; fi
if [[ "$AGENT_PORT_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_AGENT_PORT)"
  [[ -n "$STORED_VALUE" ]] && AGENT_PORT="$STORED_VALUE"
fi
if [[ "$VENDOR_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_VENDOR)"
  [[ -n "$STORED_VALUE" ]] && VENDOR="$STORED_VALUE"
fi
if [[ "$HOST_IP_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_HOST_IP)"
  [[ -n "$STORED_VALUE" ]] && HOST_IP="$STORED_VALUE"
fi
if [[ "$WORK_DIR_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_WORK_DIR)"
  [[ -n "$STORED_VALUE" ]] && WORK_DIR="$STORED_VALUE"
fi
if [[ -z "$WORK_DIR" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then WORK_DIR="/var/lib/inferbench-agent"; else WORK_DIR="${INSTALL_ROOT}/agent-state"; fi
fi
WORK_DIR="$(absolute_path "$WORK_DIR")"
if [[ "$IS_CONTROL_HOST_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_IS_CONTROL_HOST)"
  STORED_VALUE="$(printf '%s' "$STORED_VALUE" | tr '[:upper:]' '[:lower:]')"
  case "$STORED_VALUE" in 1|true|yes|on) IS_CONTROL_HOST="1" ;; esac
fi
if [[ "$NODE_ROLES_EXPLICIT" != "1" && "$HAD_EXISTING_AGENT_ENV" -eq 1 ]]; then
  STORED_VALUE="$(env_read_value "$ENV_FILE" INFERBENCH_NODE_ROLES)"
  [[ -n "$STORED_VALUE" ]] && NODE_ROLES="$STORED_VALUE"
fi
if [[ "$DSH_GROUP_EXPLICIT" != "1" && -z "$DSH_GROUP" && -f "$CLIENT_ENV_FILE" ]]; then
  DSH_GROUP="$(stat -c '%G' "$CLIENT_ENV_FILE" 2>/dev/null || stat -f '%Sg' "$CLIENT_ENV_FILE" 2>/dev/null || true)"
fi

RUN_DIR="${INSTALL_ROOT}/run"
if [[ "$SERVICE_MANAGER_EXPLICIT" != "1" && -f "${RUN_DIR}/inferbench-agent.manager" ]]; then
  STORED_MANAGER="$(head -n 1 "${RUN_DIR}/inferbench-agent.manager" 2>/dev/null || true)"
  case "$STORED_MANAGER" in systemd|process|none) SERVICE_MANAGER="$STORED_MANAGER" ;; esac
fi

if [[ "$UNINSTALL" == "1" ]]; then
  if [[ "${EUID:-$(id -u)}" -ne 0 && "$ALLOW_NON_ROOT" != "1" ]]; then
    echo "ERROR: --uninstall must run as root (re-run with sudo, or pass --allow-non-root)" >&2
    exit 1
  fi
  echo "==> [agent] Uninstalling inferbench-agent (install_root=${INSTALL_ROOT})..."
  if [[ -x "${INSTALL_ROOT}/bin/inferbench-service" ]]; then
    "${INSTALL_ROOT}/bin/inferbench-service" agent stop >/dev/null 2>&1 || true
  fi
  if [[ "${EUID:-$(id -u)}" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
    systemctl stop inferbench-agent.service 2>/dev/null || true
    systemctl disable inferbench-agent.service 2>/dev/null || true
    rm -f /etc/systemd/system/inferbench-agent.service
    systemctl daemon-reload 2>/dev/null || true
  fi
  rm -f "${INSTALL_ROOT}/run/inferbench-agent.pid" "${INSTALL_ROOT}/run/inferbench-agent.manager" "${INSTALL_ROOT}/run/inferbench-agent.env-path"
  if [[ ! -f "${ENV_DIR}/control.env" ]]; then
    rm -f "${INSTALL_ROOT}/current" "${INSTALL_ROOT}/bin/inferbench" "${INSTALL_ROOT}/bin/inferbench-service"
    if [[ -L /usr/local/bin/inferbench ]]; then rm -f /usr/local/bin/inferbench 2>/dev/null || true; fi
    if [[ -L /usr/local/bin/inferbench-service ]]; then rm -f /usr/local/bin/inferbench-service 2>/dev/null || true; fi
  fi
  if [[ "$PURGE" == "1" ]]; then
    rm -f "${ENV_DIR}/agent.env"
    rm -rf "$WORK_DIR"
    if [[ ! -f "${ENV_DIR}/control.env" ]]; then
      rm -f "${ENV_DIR}/dsh-client.env"
      rm -rf "${INSTALL_ROOT}/releases"
    fi
    echo "OK: inferbench-agent uninstalled and purged (work_dir=${WORK_DIR}, env=${ENV_DIR}/agent.env)"
  else
    echo "OK: inferbench-agent stopped and uninstalled (config/data preserved; pass --purge to remove)"
  fi
  exit 0
fi

if [[ "$ENROLL_CODE_EXPLICIT" == "1" && ( "$CLUSTER_TOKEN_EXPLICIT" == "1" || "$TOKEN_FILE_EXPLICIT" == "1" || "$TOKEN_STDIN" == "1" ) ]]; then
  echo "ERROR: --enroll-code is mutually exclusive with --token, --token-file, and --token-stdin" >&2
  exit 2
fi
if [[ "$TOKEN_FILE_EXPLICIT" == "1" && "$CLUSTER_TOKEN_EXPLICIT" == "1" ]]; then
  echo "ERROR: --token and --token-file are mutually exclusive" >&2
  exit 2
fi
if [[ "$TOKEN_STDIN" == "1" && "$CLUSTER_TOKEN_EXPLICIT" == "1" ]]; then
  echo "ERROR: --token-stdin is mutually exclusive with --token and --token-file" >&2
  exit 2
fi
if [[ -n "$TOKEN_FILE" ]]; then
  if [[ ! -r "$TOKEN_FILE" ]]; then
    echo "ERROR: token file is not readable: ${TOKEN_FILE}" >&2
    exit 2
  fi
  CLUSTER_TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"
fi
if [[ "$TOKEN_STDIN" == "1" ]]; then
  if [[ -t 0 ]]; then
    IFS= read -rsp 'InferBench 管理员 Token（不回显）: ' CLUSTER_TOKEN || true
    printf '\n' >&2
  else
    IFS= read -r CLUSTER_TOKEN || true
  fi
  CLUSTER_TOKEN="${CLUSTER_TOKEN//[[:space:]]/}"
  if [[ -z "$CLUSTER_TOKEN" ]]; then
    echo "ERROR: --token-stdin requires a token line on stdin" >&2
    exit 2
  fi
fi
if [[ -z "$CLUSTER_TOKEN" && -z "$ENROLL_CODE" && -n "${INFERBENCH_INSTALL_TOKEN:-}" ]]; then
  CLUSTER_TOKEN="$INFERBENCH_INSTALL_TOKEN"
fi
if [[ -z "$CLUSTER_TOKEN" && -z "$ENROLL_CODE" && -n "${INFERBENCH_CLUSTER_TOKEN:-}" ]]; then
  CLUSTER_TOKEN="$INFERBENCH_CLUSTER_TOKEN"
fi
if [[ -z "$HOST_IP" && -n "${INFERBENCH_HOST_IP:-}" ]]; then
  HOST_IP="$INFERBENCH_HOST_IP"
fi
if [[ "$UPGRADE_REQUESTED" == "1" && "$HAD_EXISTING_AGENT_ENV" != "1" ]]; then
  echo "ERROR: --upgrade requires an existing ${ENV_FILE}" >&2
  exit 2
fi
if [[ -z "$CONTROL_URL" ]]; then
  echo "ERROR: --control-url is required for --mode agent" >&2
  exit 2
fi
if [[ -z "$CLUSTER_TOKEN" && -z "$ENROLL_CODE" ]]; then
  echo "ERROR: --enroll-code, --token-stdin, --token, --token-file, or INFERBENCH_INSTALL_TOKEN is required for --mode agent" >&2
  exit 2
fi
if [[ -z "$KIT_TAR" || ! -f "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required and must exist" >&2
  exit 2
fi

if [[ "${EUID:-$(id -u)}" -ne 0 && "$ALLOW_NON_ROOT" != "1" ]]; then
  echo "ERROR: bootstrap-agent.sh must run as root (re-run with sudo, or pass --allow-non-root for custom paths)" >&2
  exit 1
fi

if [[ ! -f "$KIT_TAR" ]]; then
  echo "ERROR: kit archive not found: ${KIT_TAR}" >&2
  exit 2
fi
if ! [[ "$AGENT_PORT" =~ ^[0-9]+$ ]] || (( AGENT_PORT < 1 || AGENT_PORT > 65535 )); then
  echo "ERROR: --port must be an integer in 1..65535, got: ${AGENT_PORT}" >&2
  exit 2
fi
if ! [[ "$VERSION" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "ERROR: --version may contain only letters, digits, ., _, and -" >&2
  exit 2
fi
if ! [[ "$KEEP_RELEASES" =~ ^[0-9]+$ ]] || (( KEEP_RELEASES < 1 )); then
  echo "ERROR: --keep-releases must be a positive integer, got: ${KEEP_RELEASES}" >&2
  exit 2
fi
case "$SERVICE_MANAGER" in
  auto|systemd|process|none) ;;
  *) echo "ERROR: --service-manager must be auto, systemd, process, or none" >&2; exit 2 ;;
esac
if [[ -n "$CLUSTER_TOKEN" ]] && ! [[ "$CLUSTER_TOKEN" =~ ^[A-Za-z0-9._:+/=@~-]+$ ]]; then
  echo "ERROR: cluster token must contain only URL-safe characters (letters, digits, . _ : + / = @ ~ -)" >&2
  exit 2
fi
if [[ -n "$ENROLL_CODE" ]] && ! [[ "$ENROLL_CODE" =~ ^[A-Za-z0-9._:+/=@~-]+$ ]]; then
  echo "ERROR: --enroll-code must contain only URL-safe characters" >&2
  exit 2
fi
case "$CONTROL_URL" in
  http://*|https://*) ;;
  *) echo "ERROR: --control-url must start with http:// or https://" >&2; exit 2 ;;
esac
case "$CONTROL_URL" in
  *[[:space:]]*|*'"'*|*"'"*|*'`'*|*'\\'*|*'$'*|*';'*)
    echo "ERROR: --control-url may not contain whitespace or shell metacharacters" >&2
    exit 2
    ;;
esac
if ! [[ "$NODE_ID" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --node-id may contain only letters, digits, ., _, :, and -" >&2
  exit 2
fi
if [[ -n "$HOST_IP" ]] && ! [[ "$HOST_IP" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --host-ip contains unsupported characters" >&2
  exit 2
fi
if [[ -n "$DSH_GROUP" ]] && ! [[ "$DSH_GROUP" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: --dsh-group contains unsupported characters" >&2
  exit 2
fi

for val in "$CONTROL_URL" "$CLUSTER_TOKEN" "$NODE_ID" "$HOST_IP" "$INSTALL_ROOT" "$WORK_DIR" "$ENV_DIR" "$VERSION"; do
  if [[ "$val" == *$'\n'* || "$val" == *$'\r'* ]]; then
    echo "ERROR: newline characters are not permitted in bootstrap arguments" >&2
    exit 2
  fi
done
for path_value in "$INSTALL_ROOT" "$WORK_DIR" "$ENV_DIR"; do
  case "$path_value" in
    *'$'*|*'`'*|*'"'*|"*'*"|*'\\'*)
      echo "ERROR: install and state paths may not contain quotes, backslashes, dollar signs, or backticks" >&2
      exit 2
      ;;
  esac
done

ARCH="$(uname -m)"
if [[ "$ARCH" == "arm64" ]]; then ARCH="aarch64"; fi
if [[ -z "$VENDOR" ]]; then
  if command -v npu-smi >/dev/null 2>&1 || [[ -x /usr/local/Ascend/driver/tools/npu-smi ]]; then
    VENDOR="ascend"
  elif command -v nvidia-smi >/dev/null 2>&1 || [[ -x /usr/local/nvidia/bin/nvidia-smi ]]; then
    VENDOR="nvidia"
  elif [[ "$ARCH" == "aarch64" ]]; then
    VENDOR="ascend"
  else
    VENDOR="hygon"
  fi
fi
if [[ "$VENDOR" != "hygon" && "$VENDOR" != "ascend" && "$VENDOR" != "nvidia" ]]; then
  echo "ERROR: --vendor must be 'hygon', 'ascend', or 'nvidia', got: ${VENDOR}" >&2
  exit 2
fi

CHECK_PARENT="$INSTALL_ROOT"
while [[ ! -d "$CHECK_PARENT" && "$CHECK_PARENT" != "/" ]]; do
  CHECK_PARENT="$(dirname "$CHECK_PARENT")"
done
if command -v df >/dev/null 2>&1; then
  AVAIL_MIB="$(df -Pm "$CHECK_PARENT" 2>/dev/null | awk 'NR==2 {print $4}')"
  if [[ -n "$AVAIL_MIB" && "$AVAIL_MIB" =~ ^[0-9]+$ ]] && (( AVAIL_MIB < MIN_FREE_MIB )); then
    echo "ERROR: insufficient free disk space under ${CHECK_PARENT}: ${AVAIL_MIB} MiB available, need >= ${MIN_FREE_MIB} MiB" >&2
    exit 1
  fi
fi

verify_control_token() {
  local tok="$1"
  local base="${CONTROL_URL%/}"
  local py_cmd="${PYTHON_BIN:-python3}"
  if [[ ! -x "$py_cmd" ]] && ! command -v "$py_cmd" >/dev/null 2>&1; then
    return 0
  fi
  INFERBENCH_PREFLIGHT_TOKEN="$tok" "$py_cmd" - "${base}/v1/nodes" <<'PY'
import os, sys, urllib.error, urllib.request
req = urllib.request.Request(
    sys.argv[1],
    headers={"Accept": "application/json", "X-Cluster-Token": os.environ["INFERBENCH_PREFLIGHT_TOKEN"]},
    method="GET",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=8.0) as resp:
        sys.exit(0 if resp.status == 200 else 52)
except urllib.error.HTTPError as exc:
    sys.exit(41 if exc.code in {401, 403} else 52)
except Exception:
    sys.exit(52)
PY
}

verify_or_redeem_enroll_code() {
  local mode="$1" # verify | redeem
  local base="${CONTROL_URL%/}"
  local py_cmd="${2:-${PYTHON_BIN:-python3}}"
  if [[ ! -x "$py_cmd" ]] && ! command -v "$py_cmd" >/dev/null 2>&1; then
    py_cmd="python3"
  fi
  if [[ "$mode" == "verify" ]]; then
    if command -v "$py_cmd" >/dev/null 2>&1; then
      INFERBENCH_ENROLL_CODE="$ENROLL_CODE" "$py_cmd" - "${base}/v1/nodes/enrollment-codes/verify" <<'PY'
import json, os, sys, urllib.error, urllib.request
req = urllib.request.Request(
    sys.argv[1],
    data=b"{}",
    headers={
        "Content-Type": "application/json",
        "X-Enrollment-Code": os.environ["INFERBENCH_ENROLL_CODE"],
    },
    method="POST",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=8.0) as resp:
        sys.exit(0 if resp.status == 200 else 1)
except urllib.error.HTTPError as exc:
    if exc.code in {401, 403}:
        sys.stderr.write("ERROR: 节点注册码无效、已过期、已用尽或已作废，请在 Web UI 重新生成。\n")
    else:
        sys.stderr.write(f"ERROR: 无法连接控制面（HTTP {exc.code}），请检查网络与控制面地址。\n")
    sys.exit(1)
except Exception as exc:
    sys.stderr.write(f"ERROR: 无法连接控制面: {exc}\n")
    sys.exit(1)
PY
      return $?
    fi
    return 0
  fi
  local detected_ip="$HOST_IP"
  if [[ -z "$detected_ip" ]]; then
    detected_ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    [[ -n "$detected_ip" ]] || detected_ip="127.0.0.1"
  fi
  local enroll_out=""
  if command -v "$py_cmd" >/dev/null 2>&1; then
    if ! enroll_out="$(INFERBENCH_ENROLL_CODE="$ENROLL_CODE" "$py_cmd" - "${base}/v1/nodes/enroll" "$NODE_ID" "$detected_ip" "$ARCH" "$VENDOR" "$AGENT_PORT" <<'PY'
import json, os, sys, urllib.error, urllib.request
url, node_id, host_ip, arch, vendor, port = sys.argv[1:7]
code = os.environ["INFERBENCH_ENROLL_CODE"]
payload = json.dumps({
    "node_id": node_id,
    "host_ip": host_ip,
    "arch": arch,
    "vendor": vendor,
    "agent_port": int(port),
}).encode("utf-8")
req = urllib.request.Request(
    url,
    data=payload,
    headers={"Content-Type": "application/json", "X-Enrollment-Code": code},
    method="POST",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        tok = str(data.get("agent_token") or "").strip()
        if not tok:
            sys.stderr.write("ERROR: 控制面未返回节点专属 agent_token\n")
            sys.exit(1)
        sys.stdout.write(tok)
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace")
    sys.stderr.write(f"ERROR: 注册码换取节点凭证失败 (HTTP {exc.code}): {body}\n")
    sys.exit(1)
except Exception as exc:
    sys.stderr.write(f"ERROR: 无法连接控制面 {url}: {exc}\n")
    sys.exit(1)
PY
)"; then
      return 1
    fi
  else
    echo "ERROR: --enroll-code requires python3 to exchange the enrollment code with ${CONTROL_URL}" >&2
    return 1
  fi
  CLUSTER_TOKEN="${enroll_out//[[:space:]]/}"
  if [[ -z "$CLUSTER_TOKEN" ]]; then
    echo "ERROR: failed to obtain per-node agent token from ${CONTROL_URL}" >&2
    return 1
  fi
  echo "OK: [agent] 已使用 24h 注册码完成节点注册并换发专属节点 Token"
}

# Preflight remote control-plane checks (skip in static staging mode --service-manager none or --skip-preflight).
if [[ "$SKIP_PREFLIGHT" != "1" && ( "$SERVICE_MANAGER" != "none" || "$DRY_RUN" == "1" || -n "$ENROLL_CODE" ) ]]; then
  if [[ -n "$ENROLL_CODE" ]]; then
    if [[ "$DRY_RUN" == "1" ]]; then
      verify_or_redeem_enroll_code verify || exit 1
    else
      verify_or_redeem_enroll_code verify || exit 1
    fi
  elif [[ "$TOKEN_STDIN" == "1" && -t 0 ]]; then
    for _retry in 1 2 3; do
      rc=0
      verify_control_token "$CLUSTER_TOKEN" || rc=$?
      if [[ "$rc" -eq 0 ]]; then
        break
      elif [[ "$rc" -eq 41 ]]; then
        echo "WARN: 粘贴的 Token 被控制面拒绝（401/403），可能粘错或误填了个人令牌。" >&2
        if (( _retry == 3 )); then
          echo "ERROR: 连续 3 次 Token 校验失败，已中止安装（未改动系统）。" >&2
          exit 1
        fi
        IFS= read -rsp "请重新粘贴 InferBench 管理员 Token（第 $((_retry + 1))/3 次，不回显）: " CLUSTER_TOKEN || true
        printf '\n' >&2
        CLUSTER_TOKEN="${CLUSTER_TOKEN//[[:space:]]/}"
      else
        echo "WARN: 预检未能连接控制面 ${CONTROL_URL}（将按离线模式继续，请安装后确认网络可达）。" >&2
        break
      fi
    done
  fi
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "==> [dry-run] InferBench Agent 安装计划预览（未对本机做任何修改）"
  echo "    node_id       : ${NODE_ID}"
  echo "    control_url   : ${CONTROL_URL}"
  echo "    auth_mode     : $(if [[ -n "$ENROLL_CODE" ]]; then echo '24h enrollment-code -> per-node token'; elif [[ "$TOKEN_STDIN" == "1" ]]; then echo 'token-stdin'; elif [[ -n "$TOKEN_FILE" ]]; then echo "token-file (${TOKEN_FILE})"; else echo 'token'; fi)"
  echo "    arch / vendor : ${ARCH} / ${VENDOR}"
  echo "    agent_port    : ${AGENT_PORT}"
  echo "    install_root  : ${INSTALL_ROOT}"
  echo "    env_dir       : ${ENV_DIR}"
  echo "    work_dir      : ${WORK_DIR}"
  echo "    service_mgr   : ${SERVICE_MANAGER}"
  echo "    kit_tar       : ${KIT_TAR}"
  echo "OK: [dry-run] preflight passed"
  exit 0
fi

# Enrollment code redemption is deferred until after kit extraction, arch/dependency
# verification, and port guard checks so we use the kit's bundled Python 3.14 and
# never burn a single-use code on local pre-install failures.

RELEASES_DIR="${INSTALL_ROOT}/releases"
REL_DIR="${RELEASES_DIR}/${VERSION}"
CUR_LINK="${INSTALL_ROOT}/current"
BIN_DIR="${INSTALL_ROOT}/bin"
RUN_DIR="${INSTALL_ROOT}/run"
ENV_FILE="${ENV_DIR}/agent.env"
CLIENT_ENV_FILE="${ENV_DIR}/dsh-client.env"
UNIT_FILE="/etc/systemd/system/inferbench-agent.service"
PREV_TARGET=""
if [[ -L "$CUR_LINK" ]]; then
  PREV_TARGET="$(readlink -f "$CUR_LINK" || true)"
fi
PREV_MANAGER=""
if [[ -f "${RUN_DIR}/inferbench-agent.manager" ]]; then
  PREV_MANAGER="$(head -n 1 "${RUN_DIR}/inferbench-agent.manager" 2>/dev/null || true)"
elif [[ -f "${RUN_DIR}/inferbench-agent.pid" ]]; then
  PREV_PID="$(head -n 1 "${RUN_DIR}/inferbench-agent.pid" 2>/dev/null || true)"
  if [[ "$PREV_PID" =~ ^[0-9]+$ ]] && kill -0 "$PREV_PID" 2>/dev/null; then PREV_MANAGER="process"; fi
elif [[ -f "$UNIT_FILE" ]] && command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-agent.service 2>/dev/null; then
  PREV_MANAGER="systemd"
fi

BACKUP_DIR="${INSTALL_ROOT}/.upgrade-backup"
STAGE_DIR=""
HAD_ENV_FILE=0
HAD_CLIENT_ENV=0
HAD_UNIT_FILE=0
HAD_BIN=0
HAD_SERVICE_HELPER=0
HAD_MANAGER_FILE=0
HAD_ENV_PATH_FILE=0

cleanup_bootstrap_exit() {
  local rc=$?
  trap - EXIT
  if [[ "$ROLLBACK_ARMED" == "1" && "$CO_LOCATED_WITH_CONTROL" != "1" ]]; then
    rollback || true
  fi
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then rm -rf "$STAGE_DIR"; fi
  exit "$rc"
}
trap cleanup_bootstrap_exit EXIT

capture_agent_backup() {
  local backup_umask
  rm -rf "$BACKUP_DIR"
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  (
    umask 077
    if [[ -f "$ENV_FILE" ]]; then cp -p "$ENV_FILE" "${BACKUP_DIR}/agent.env"; chmod 600 "${BACKUP_DIR}/agent.env"; fi
    if [[ -f "$CLIENT_ENV_FILE" ]]; then cp -p "$CLIENT_ENV_FILE" "${BACKUP_DIR}/dsh-client.env"; chmod 600 "${BACKUP_DIR}/dsh-client.env"; fi
    if [[ -f "$UNIT_FILE" ]]; then cp -p "$UNIT_FILE" "${BACKUP_DIR}/inferbench-agent.service"; chmod 600 "${BACKUP_DIR}/inferbench-agent.service"; fi
    if [[ -f "${BIN_DIR}/inferbench" ]]; then cp -p "${BIN_DIR}/inferbench" "${BACKUP_DIR}/inferbench"; chmod 700 "${BACKUP_DIR}/inferbench"; fi
    if [[ -f "${BIN_DIR}/inferbench-service" ]]; then cp -p "${BIN_DIR}/inferbench-service" "${BACKUP_DIR}/inferbench-service"; chmod 700 "${BACKUP_DIR}/inferbench-service"; fi
    if [[ -f "${RUN_DIR}/inferbench-agent.manager" ]]; then cp -p "${RUN_DIR}/inferbench-agent.manager" "${BACKUP_DIR}/manager"; chmod 600 "${BACKUP_DIR}/manager"; fi
    if [[ -f "${RUN_DIR}/inferbench-agent.env-path" ]]; then cp -p "${RUN_DIR}/inferbench-agent.env-path" "${BACKUP_DIR}/env-path"; chmod 600 "${BACKUP_DIR}/env-path"; fi
  )
  if [[ -f "$ENV_FILE" ]]; then HAD_ENV_FILE=1; fi
  if [[ -f "$CLIENT_ENV_FILE" ]]; then HAD_CLIENT_ENV=1; fi
  if [[ -f "$UNIT_FILE" ]]; then HAD_UNIT_FILE=1; fi
  if [[ -f "${BIN_DIR}/inferbench" ]]; then HAD_BIN=1; fi
  if [[ -f "${BIN_DIR}/inferbench-service" ]]; then HAD_SERVICE_HELPER=1; fi
  if [[ -f "${RUN_DIR}/inferbench-agent.manager" ]]; then HAD_MANAGER_FILE=1; fi
  if [[ -f "${RUN_DIR}/inferbench-agent.env-path" ]]; then HAD_ENV_PATH_FILE=1; fi
  BACKUP_COMPLETE=1
}

rollback() {
  if [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]]; then
    echo "ERROR: co-located Agent update failed; unified installer will coordinate rollback" >&2
    return 1
  fi
  echo "WARN: Health watchdog failed; rolling back release, env, and service..." >&2
  if [[ "$SERVICE_MANAGER" == "process" && -x "${BIN_DIR}/inferbench-service" ]]; then
    "${BIN_DIR}/inferbench-service" agent stop >/dev/null 2>&1 || true
  fi
  if [[ "$SERVICE_MANAGER" == "systemd" ]] || { [[ -f "$UNIT_FILE" ]] && command -v systemctl >/dev/null 2>&1; }; then
    systemctl stop inferbench-agent.service 2>/dev/null || true
  fi
  if [[ "$BACKUP_COMPLETE" -eq 1 ]]; then
    if [[ "$HAD_ENV_FILE" -eq 1 && -f "${BACKUP_DIR}/agent.env" ]]; then
      install -m 600 "${BACKUP_DIR}/agent.env" "$ENV_FILE"
    elif [[ "$HAD_ENV_FILE" -eq 0 ]]; then
      rm -f "$ENV_FILE"
    fi
    if [[ "$HAD_CLIENT_ENV" -eq 1 && -f "${BACKUP_DIR}/dsh-client.env" ]]; then
      cp -p "${BACKUP_DIR}/dsh-client.env" "$CLIENT_ENV_FILE"
      chmod 644 "$CLIENT_ENV_FILE"
    elif [[ "$HAD_CLIENT_ENV" -eq 0 ]]; then
      rm -f "$CLIENT_ENV_FILE"
    fi
    if [[ "$HAD_UNIT_FILE" -eq 1 && -f "${BACKUP_DIR}/inferbench-agent.service" ]]; then
      cp -p "${BACKUP_DIR}/inferbench-agent.service" "$UNIT_FILE"
      chmod 644 "$UNIT_FILE"
    elif [[ "$HAD_UNIT_FILE" -eq 0 ]]; then
      rm -f "$UNIT_FILE"
      if [[ "$SERVICE_MANAGER" == "systemd" ]]; then systemctl disable inferbench-agent.service 2>/dev/null || true; fi
    fi
    if [[ "$HAD_BIN" -eq 1 && -f "${BACKUP_DIR}/inferbench" ]]; then cp -p "${BACKUP_DIR}/inferbench" "${BIN_DIR}/inferbench"; chmod 755 "${BIN_DIR}/inferbench"; else rm -f "${BIN_DIR}/inferbench"; fi
    if [[ "$HAD_SERVICE_HELPER" -eq 1 && -f "${BACKUP_DIR}/inferbench-service" ]]; then cp -p "${BACKUP_DIR}/inferbench-service" "${BIN_DIR}/inferbench-service"; chmod 755 "${BIN_DIR}/inferbench-service"; else rm -f "${BIN_DIR}/inferbench-service"; fi
    if [[ "$HAD_MANAGER_FILE" -eq 1 && -f "${BACKUP_DIR}/manager" ]]; then cp -p "${BACKUP_DIR}/manager" "${RUN_DIR}/inferbench-agent.manager"; else rm -f "${RUN_DIR}/inferbench-agent.manager"; fi
    if [[ "$HAD_ENV_PATH_FILE" -eq 1 && -f "${BACKUP_DIR}/env-path" ]]; then cp -p "${BACKUP_DIR}/env-path" "${RUN_DIR}/inferbench-agent.env-path"; else rm -f "${RUN_DIR}/inferbench-agent.env-path"; fi
  fi
  if [[ "$CURRENT_SWITCHED" -eq 1 ]]; then
    if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
      ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
      mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
      if [[ "$REL_DIR" != "$PREV_TARGET" ]]; then rm -rf "$REL_DIR"; fi
    else
      rm -f "$CUR_LINK"
      rm -rf "$REL_DIR"
    fi
  fi
  RESTORED_MANAGER="$(head -n 1 "${RUN_DIR}/inferbench-agent.manager" 2>/dev/null || true)"
  if [[ "$SERVICE_MANAGER" == "systemd" || "$RESTORED_MANAGER" == "systemd" ]]; then
    systemctl daemon-reload 2>/dev/null || true
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl reset-failed inferbench-agent.service >/dev/null 2>&1 || true
  fi
  if [[ "$HAD_UNIT_FILE" -eq 1 && "$RESTORED_MANAGER" == "systemd" ]]; then
    systemctl enable inferbench-agent.service 2>/dev/null || true
    systemctl restart inferbench-agent.service 2>/dev/null || true
  elif [[ "$HAD_MANAGER_FILE" -eq 1 && "$RESTORED_MANAGER" == "process" && -x "${BIN_DIR}/inferbench-service" ]]; then
    "${BIN_DIR}/inferbench-service" agent start >/dev/null 2>&1 || true
  fi
  ROLLBACK_ARMED=0
  return 1
}

FINAL_REL_DIR="$REL_DIR"
if [[ -e "$FINAL_REL_DIR" || -L "$FINAL_REL_DIR" ]]; then
  FINAL_REL_DIR="${RELEASES_DIR}/${VERSION}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
fi
if [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]]; then
  if [[ ! -L "$CUR_LINK" || ! -d "${CUR_LINK}/" ]]; then
    echo "ERROR: --co-located-with-control requires an installed ${CUR_LINK}" >&2
    exit 1
  fi
  REL_DIR="$(readlink -f "$CUR_LINK")"
  echo "==> InferBench agent installer (node=${NODE_ID}, port=${AGENT_PORT}, arch=${ARCH}, manager=${SERVICE_MANAGER})"
  echo "    install_root=${INSTALL_ROOT} env_dir=${ENV_DIR}"
  echo "==> [agent] Reusing release ${REL_DIR} already switched by the Control Plane"
  echo "OK: [agent] release files reused"
else
  mkdir -p "$RELEASES_DIR" "$WORK_DIR" "$BIN_DIR" "$ENV_DIR" "$RUN_DIR" "${INSTALL_ROOT}/logs"
  STAGE_DIR="$(mktemp -d "${RELEASES_DIR}/.${VERSION}.stage.XXXXXX")"
  REL_DIR="$STAGE_DIR"
  echo "==> InferBench agent installer (node=${NODE_ID}, port=${AGENT_PORT}, arch=${ARCH}, manager=${SERVICE_MANAGER})"
  echo "    install_root=${INSTALL_ROOT} env_dir=${ENV_DIR}"
  echo "==> [agent] Extracting runtime and application files..."
  tar -xzf "$KIT_TAR" -C "$REL_DIR"
  echo "OK: [agent] release files extracted"
fi

echo "==> [agent] Verifying Python runtime, dependencies, and toolchains..."
if [[ -n "$PYTHON_BIN" ]]; then
  if [[ ! -x "$PYTHON_BIN" ]]; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
    echo "ERROR: --python-bin is not executable: ${PYTHON_BIN}" >&2
    exit 1
  fi
  PYTHON_BIN="$(readlink -f "$PYTHON_BIN" 2>/dev/null || printf '%s' "$PYTHON_BIN")"
  if ! "$PYTHON_BIN" -c 'import sys; assert sys.version_info[:2] == (3, 14), sys.version'; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
    echo "ERROR: --python-bin must be Python 3.14: ${PYTHON_BIN}" >&2
    exit 1
  fi
  RUNTIME_PYTHON="$PYTHON_BIN"
  RUNTIME_PYTHON_EXEC="$PYTHON_BIN"
else
  RUNTIME_PYTHON="${REL_DIR}/runtime/bin/python3"
  RUNTIME_PYTHON_EXEC="${CUR_LINK}/runtime/bin/python3"
  if [[ ! -x "$RUNTIME_PYTHON" ]]; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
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
  [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
  echo "ERROR: kit is missing the standalone inferbench package metadata" >&2
  exit 1
fi
if ! "$RUNTIME_PYTHON" -c 'import fastapi, httpx2, inferbench, psutil, pydantic, uvicorn'; then
  [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
  echo "ERROR: kit is missing required Python dependencies" >&2
  exit 1
fi
MANIFEST_VERSION=""
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  KIT_ARCH="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("arch", ""))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$KIT_ARCH" && "$KIT_ARCH" != "$ARCH" ]]; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
    echo "ERROR: kit arch ${KIT_ARCH} does not match host ${ARCH}" >&2
    exit 1
  fi
  KIT_ROLE="$("$RUNTIME_PYTHON" -c 'import json, sys; print(str(json.load(open(sys.argv[1], encoding="utf-8")).get("role", "")).lower())' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$KIT_ROLE" && "$KIT_ROLE" != "agent" && "$KIT_ROLE" != "all" ]]; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
    echo "ERROR: kit role ${KIT_ROLE} cannot install an Agent (expected agent or all)" >&2
    exit 1
  fi
  MANIFEST_VERSION="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("inferbench_version", ""))' "${REL_DIR}/kit_manifest.json")"
  BUNDLED_TOOLS="$("$RUNTIME_PYTHON" -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1], encoding="utf-8")).get("bundled_external_tools", [])))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$BUNDLED_TOOLS" ]]; then
    REQUIRE_ARGS=()
    for tool in $BUNDLED_TOOLS; do
      REQUIRE_ARGS+=(--require "$tool")
    done
    TOOLCHAIN_OUT=""
    if ! TOOLCHAIN_OUT="$("$RUNTIME_PYTHON" -m inferbench.interfaces.cli.main toolchain status "${REQUIRE_ARGS[@]}" 2>&1)"; then
      [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
      if [[ -n "$TOOLCHAIN_OUT" ]]; then
        printf '%s\n' "$TOOLCHAIN_OUT" >&2
      fi
      echo "ERROR: bundled external toolchain self-check failed" >&2
      exit 1
    fi
  fi
fi
if [[ -z "$EXPECTED_VERSION" ]]; then
  EXPECTED_VERSION="$MANIFEST_VERSION"
fi
if [[ -z "$EXPECTED_VERSION" ]]; then
  EXPECTED_VERSION="$("$RUNTIME_PYTHON" -c 'import inferbench; print(inferbench.__version__)')"
fi
if ! "$RUNTIME_PYTHON" -c 'from inferbench.domain.versioning import parse_semver; import sys; parse_semver(sys.argv[1])' "$EXPECTED_VERSION"; then
  [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
  echo "ERROR: invalid expected version: ${EXPECTED_VERSION}" >&2
  exit 2
fi
if [[ -n "$MANIFEST_VERSION" && "$MANIFEST_VERSION" != "$EXPECTED_VERSION" ]]; then
  [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
  echo "ERROR: kit version ${MANIFEST_VERSION} does not match expected ${EXPECTED_VERSION}" >&2
  exit 1
fi
echo "OK: [agent] runtime and dependencies verified (arch=${ARCH})"

systemd_available() {
  [[ "${EUID:-$(id -u)}" -eq 0 ]] \
    && [[ -d /run/systemd/system ]] \
    && command -v systemctl >/dev/null 2>&1 \
    && [[ -f "${REL_DIR}/deploy/systemd/inferbench-agent.service.tmpl" ]]
}
if [[ "$SERVICE_MANAGER" == "auto" ]]; then
  if systemd_available; then SERVICE_MANAGER="systemd"; else SERVICE_MANAGER="process"; fi
elif [[ "$SERVICE_MANAGER" == "systemd" ]] && ! systemd_available; then
  [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
  echo "ERROR: systemd was requested but is not available; use --service-manager process" >&2
  exit 1
fi
if [[ "$SERVICE_MANAGER" == "systemd" ]]; then
  for path_value in "$INSTALL_ROOT" "$WORK_DIR" "$ENV_DIR"; do
    if [[ "$path_value" =~ [[:space:]] ]]; then
      [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
      echo "ERROR: systemd mode requires --install-root, --work-dir, and --env-dir without whitespace" >&2
      exit 2
    fi
  done
fi
echo "==> [agent] Service manager: ${SERVICE_MANAGER}"

if [[ "$SERVICE_MANAGER" != "none" ]]; then
  OWNER_ARGS=()
  PID_FILE="${RUN_DIR}/inferbench-agent.pid"
  [[ -f "$PID_FILE" ]] && OWNER_ARGS+=(--pid-file "$PID_FILE")
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-agent.service 2>/dev/null; then
    SYSTEMD_PID="$(systemctl show -p MainPID --value inferbench-agent.service 2>/dev/null || true)"
    if [[ "$SYSTEMD_PID" =~ ^[0-9]+$ ]] && (( SYSTEMD_PID > 0 )); then OWNER_ARGS+=(--pid "$SYSTEMD_PID"); fi
  fi
  if ! "$RUNTIME_PYTHON" "${REL_DIR}/deploy/release_port_guard.py" \
    --port "$AGENT_PORT" --service agent --install-root "$INSTALL_ROOT" \
    ${OWNER_ARGS[@]+"${OWNER_ARGS[@]}"}; then
    [[ "$CO_LOCATED_WITH_CONTROL" == "1" ]] || rm -rf "$REL_DIR"
    echo "ERROR: port ${AGENT_PORT} is occupied by a process not verified as this installation" >&2
    exit 1
  fi
fi

echo "==> [agent] Publishing release and writing environment files..."
if [[ "$CO_LOCATED_WITH_CONTROL" != "1" ]]; then
  ROLLBACK_ARMED=1
  capture_agent_backup
  chmod 755 "$INSTALL_ROOT" "$RELEASES_DIR" "$BIN_DIR" "$REL_DIR" "$ENV_DIR"
  chmod -R a+rX "$REL_DIR"
  mv -T "$REL_DIR" "$FINAL_REL_DIR"
  REL_DIR="$FINAL_REL_DIR"
  STAGE_DIR=""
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
else
  # Co-located All-in-One installs share the already-published Control Plane
  # current link and wrappers; only the local Agent configuration/service changes.
  if [[ ! -x "${BIN_DIR}/inferbench" ]]; then
    echo "ERROR: Control Plane wrapper is missing: ${BIN_DIR}/inferbench" >&2
    exit 1
  fi
fi

if [[ "$IS_CONTROL_HOST" != "1" && -f "${ENV_DIR}/control.env" ]]; then
  IS_CONTROL_HOST="1"
fi
if [[ "$IS_CONTROL_HOST" == "1" && -z "$NODE_ROLES" ]]; then
  NODE_ROLES="control,agent"
fi

if [[ -n "$ENROLL_CODE" ]]; then
  verify_or_redeem_enroll_code redeem "$RUNTIME_PYTHON" || { rollback || true; exit 1; }
fi

(
  umask 077
  ENV_TMP="${ENV_FILE}.tmp.$$"
  {
    printf 'INFERBENCH_CLUSTER_TOKEN=%s\n' "$CLUSTER_TOKEN"
    printf 'INFERBENCH_NODE_ID="%s"\n' "$NODE_ID"
    printf 'INFERBENCH_VENDOR="%s"\n' "$VENDOR"
    printf 'INFERBENCH_AGENT_PORT=%s\n' "$AGENT_PORT"
    printf 'INFERBENCH_CONTROL_URL="%s"\n' "$CONTROL_URL"
    printf 'INFERBENCH_WORK_DIR="%s"\n' "$WORK_DIR"
    printf 'INFERBENCH_INSTALL_ROOT="%s"\n' "$INSTALL_ROOT"
    printf 'INFERBENCH_ENV_DIR="%s"\n' "$ENV_DIR"
    printf 'INFERBENCH_SERVICE_MANAGER=%s\n' "$SERVICE_MANAGER"
    if [[ -n "$HOST_IP" ]]; then
      printf 'INFERBENCH_HOST_IP="%s"\n' "$HOST_IP"
    fi
    if [[ "$IS_CONTROL_HOST" == "1" ]]; then
      printf 'INFERBENCH_IS_CONTROL_HOST=1\n'
    fi
    if [[ -n "$NODE_ROLES" ]]; then
      printf 'INFERBENCH_NODE_ROLES="%s"\n' "$NODE_ROLES"
    fi
    printf 'INFERBENCH_LISTEN_HOST="0.0.0.0"\n'
    preserve_custom_env_keys "$ENV_FILE" \
      INFERBENCH_CLUSTER_TOKEN INFERBENCH_NODE_ID INFERBENCH_VENDOR \
      INFERBENCH_AGENT_PORT INFERBENCH_CONTROL_URL INFERBENCH_WORK_DIR \
      INFERBENCH_INSTALL_ROOT INFERBENCH_ENV_DIR INFERBENCH_SERVICE_MANAGER \
      INFERBENCH_HOST_IP INFERBENCH_IS_CONTROL_HOST INFERBENCH_NODE_ROLES \
      INFERBENCH_LISTEN_HOST
  } > "$ENV_TMP"
  chmod 600 "$ENV_TMP"
  mv -f "$ENV_TMP" "$ENV_FILE"
) || { rollback || true; exit 1; }
if [[ "$DELETE_TOKEN_FILE" == "1" && -n "$TOKEN_FILE" && -f "$TOKEN_FILE" ]]; then
  rm -f "$TOKEN_FILE" || true
  echo "OK: [agent] 已自动清理临时 Token 文件 ${TOKEN_FILE}"
fi

if [[ ! -f "${ENV_DIR}/control.env" || ! -f "$CLIENT_ENV_FILE" ]]; then
  (
    umask 027
    CLIENT_ENV_TMP="${CLIENT_ENV_FILE}.tmp.$$"
    {
      printf 'PATH=%s:${PATH}\n' "$BIN_DIR"
      printf 'INFERBENCH_BIN=%s\n' "${BIN_DIR}/inferbench"
      printf 'INFERBENCH_CONTROL_URL=%s\n' "$CONTROL_URL"
      printf '# Personal token: set INFERBENCH_TOKEN=<your-token> in your own shell or ~/.config/inferbench/client.env.\n'
      printf 'INFERBENCH_SKILLS_DIR=%s\n' "${CUR_LINK}/.agents/skills"
      printf 'INFERBENCH_ENV_FILE=%s\n' "$CLIENT_ENV_FILE"
    } > "$CLIENT_ENV_TMP"
    if [[ -n "$DSH_GROUP" ]]; then
      chgrp "$DSH_GROUP" "$CLIENT_ENV_TMP" || { rm -f "$CLIENT_ENV_TMP"; exit 1; }
    fi
    chmod 644 "$CLIENT_ENV_TMP"
    mv -f "$CLIENT_ENV_TMP" "$CLIENT_ENV_FILE"
  ) || { rollback || true; exit 1; }
fi

if [[ "$PREV_MANAGER" == "process" && "$SERVICE_MANAGER" != "process" ]]; then
  if [[ -x "${BIN_DIR}/inferbench-service" ]]; then "${BIN_DIR}/inferbench-service" agent stop >/dev/null 2>&1 || true; fi
elif [[ "$PREV_MANAGER" == "systemd" && "$SERVICE_MANAGER" != "systemd" ]]; then
  systemctl stop inferbench-agent.service 2>/dev/null || true
  if [[ "$SERVICE_MANAGER" == "process" || "$SERVICE_MANAGER" == "none" ]]; then
    systemctl disable inferbench-agent.service 2>/dev/null || true
  fi
fi

if [[ "$SERVICE_MANAGER" == "none" ]]; then
  echo "==> [agent] Staging static installation (--service-manager none)..."
else
  echo "==> [agent] Starting agent service (${SERVICE_MANAGER})..."
fi
if [[ "$SERVICE_MANAGER" == "systemd" ]]; then
  "$RUNTIME_PYTHON" - "${CUR_LINK}/deploy/systemd/inferbench-agent.service.tmpl" "$UNIT_FILE" \
    "$INSTALL_ROOT" "$NODE_ID" "$VENDOR" "$AGENT_PORT" "$CONTROL_URL" "$WORK_DIR" "$RUNTIME_PYTHON_EXEC" "$ENV_FILE" <<'PY'
import pathlib, sys
tmpl_path, out_path, install_root, node_id, vendor, agent_port, control_url, work_dir, python_bin, env_file = sys.argv[1:11]
text = pathlib.Path(tmpl_path).read_text(encoding="utf-8")
def systemd_arg(value: str) -> str:
    return f'"{value}"' if any(ch.isspace() for ch in value) else value
for k, v in (
    ("__INSTALL_ROOT__", install_root),
    ("__NODE_ID__", node_id),
    ("__VENDOR__", vendor),
    ("__AGENT_PORT__", agent_port),
    ("__CONTROL_URL__", control_url),
    ("__WORK_DIR__", systemd_arg(work_dir)),
    ("__PYTHON_BIN__", systemd_arg(python_bin)),
):
    text = text.replace(k, v)
text = text.replace("__ENV_FILE__", env_file)
pathlib.Path(out_path).write_text(text, encoding="utf-8")
PY
  printf '%s\n' "systemd" > "${RUN_DIR}/inferbench-agent.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-agent.env-path"
  systemctl reset-failed inferbench-agent.service >/dev/null 2>&1 || true
  if ! systemctl daemon-reload || ! systemctl enable inferbench-agent.service || ! systemctl restart inferbench-agent.service; then
    rollback || true
    exit 1
  fi
elif [[ "$SERVICE_MANAGER" == "process" ]]; then
  if [[ ! -x "${BIN_DIR}/inferbench-service" ]]; then
    rollback || true
    exit 1
  fi
  printf '%s\n' "process" > "${RUN_DIR}/inferbench-agent.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-agent.env-path"
  if ! "${BIN_DIR}/inferbench-service" agent restart; then
    rollback || true
    exit 1
  fi
elif [[ "$SERVICE_MANAGER" == "none" ]]; then
  printf '%s\n' "none" > "${RUN_DIR}/inferbench-agent.manager"
  printf '%s\n' "$ENV_FILE" > "${RUN_DIR}/inferbench-agent.env-path"
fi

if [[ "$SERVICE_MANAGER" != "none" ]]; then
  # 60s health watchdog using bundled Python runtime (zero external curl dependency).
  current_agent_pid() {
    if [[ "$SERVICE_MANAGER" == "systemd" ]]; then
      systemctl show -p MainPID --value inferbench-agent.service 2>/dev/null || true
    else
      head -n 1 "${RUN_DIR}/inferbench-agent.pid" 2>/dev/null || true
    fi
  }
  HEALTH_OK=0
  HEALTH_ENDPOINT="http://127.0.0.1:${AGENT_PORT}/v1/health"
  echo "==> [agent] Waiting up to 60s for agent health at ${HEALTH_ENDPOINT}..."
  for attempt in $(seq 1 30); do
    CURRENT_PID="$(current_agent_pid)"
    if [[ "$CURRENT_PID" =~ ^[0-9]+$ ]] && (( CURRENT_PID > 0 )) \
      && "$RUNTIME_PYTHON" "${REL_DIR}/deploy/release_port_guard.py" \
        --port "$AGENT_PORT" --service agent --install-root "$INSTALL_ROOT" \
        --pid "$CURRENT_PID" --require-owner >/dev/null 2>&1 \
      && INFERBENCH_HEALTH_TOKEN="$CLUSTER_TOKEN" "$RUNTIME_PYTHON" - "$HEALTH_ENDPOINT" "$EXPECTED_VERSION" <<'PY' >/dev/null 2>&1
import json, os, sys, urllib.request
url, expected_version = sys.argv[1:3]
token = os.environ["INFERBENCH_HEALTH_TOKEN"]
req = urllib.request.Request(
    url,
    headers={"X-Cluster-Token": token, "X-Protocol-Version": "1.0"},
    method="GET",
)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(req, timeout=2.0) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    healthy = (
        resp.status == 200
        and data.get("ok") is True
        and str(data.get("agent_version") or "") == expected_version
    )
    sys.exit(0 if healthy else 1)
PY
    then
      HEALTH_OK=1
      echo "OK: [agent] healthy (pid=${CURRENT_PID}, port=${AGENT_PORT})"
      break
    fi
    if (( attempt % 5 == 0 )); then
      echo "    ... still waiting for agent health (attempt ${attempt}/30)"
    fi
    sleep 2
  done
  if [[ "$HEALTH_OK" -ne 1 ]]; then
    if [[ "$SERVICE_MANAGER" == "process" ]]; then
      "${BIN_DIR}/inferbench-service" agent logs 40 >&2 2>/dev/null || true
    fi
    rollback || true
    exit 1
  fi
fi

ROLLBACK_ARMED=0
if [[ "$CO_LOCATED_WITH_CONTROL" != "1" && -d "$BACKUP_DIR" ]]; then
  rm -rf "$BACKUP_DIR"
  BACKUP_COMPLETE=0
fi

# Prune older releases beyond KEEP_RELEASES while preserving current & newly activated release.
if [[ "$CO_LOCATED_WITH_CONTROL" != "1" && -d "${INSTALL_ROOT}/releases" ]]; then
  CUR_REAL="$(readlink -f "$CUR_LINK" || true)"
  mapfile -t ALL_RELEASES < <(ls -1dt "${INSTALL_ROOT}/releases"/* 2>/dev/null || true)
  KEPT=0
  for dir in "${ALL_RELEASES[@]}"; do
    [[ -d "$dir" ]] || continue
    dir_real="$(readlink -f "$dir" || true)"
    if [[ "$dir_real" == "$CUR_REAL" || "$dir_real" == "$REL_DIR" || "$dir_real" == "$PREV_TARGET" ]]; then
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

echo "OK: inferbench-agent (${ARCH}) active on ${NODE_ID}:${AGENT_PORT} -> ${REL_DIR} (manager=${SERVICE_MANAGER}, control=${CONTROL_URL})"
echo "CLI environment: ${CLIENT_ENV_FILE}"
if [[ "$SERVICE_MANAGER" != "none" ]]; then
  echo "Service status: ${BIN_DIR}/inferbench-service agent status"
fi
