#!/usr/bin/env bash
set -euo pipefail
umask 022

# Unified one-click installer orchestrator for control plane, compute node, or both.
# Usage: sudo bash install-inferbench.sh --kit-tar <TAR_GZ> [--mode all|control|agent]

KIT_TAR=""
MODE="all"
INSTALL_ROOT="/opt/inferbench"
ENV_DIR=""
CONTROL_PORT="8800"
AGENT_PORT="8810"
PORT_ALIAS=""
CONTROL_URL=""
ADVERTISE_HOST=""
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
STATE_DIR=""
WORK_DIR=""
NODE_ID=""
HOST_IP=""
VENDOR=""
DSH_GROUP=""
INSTALL_USER=""
ROTATE_INSTALL_USER_TOKEN="0"
PRINT_ADMIN_TOKEN="0"
PYTHON_BIN=""
SERVICE_MANAGER="auto"
KEEP_RELEASES="3"
VERSION="$(date +%Y%m%d_%H%M%S)_$$"
ALLOW_NON_ROOT="0"
MODE_EXPLICIT="0"
INSTALL_ROOT_EXPLICIT="0"
ENV_DIR_EXPLICIT="0"
CONTROL_PORT_EXPLICIT="0"
AGENT_PORT_EXPLICIT="0"
CONTROL_URL_EXPLICIT="0"
ADVERTISE_HOST_EXPLICIT="0"
CLUSTER_TOKEN_EXPLICIT="0"
ENROLL_CODE_EXPLICIT="0"
TOKEN_FILE_EXPLICIT="0"
STATE_DIR_EXPLICIT="0"
WORK_DIR_EXPLICIT="0"
NODE_ID_EXPLICIT="0"
HOST_IP_EXPLICIT="0"
VENDOR_EXPLICIT="0"
DSH_GROUP_EXPLICIT="0"
INSTALL_USER_EXPLICIT="0"
PYTHON_BIN_EXPLICIT="0"
SERVICE_MANAGER_EXPLICIT="0"
KEEP_RELEASES_EXPLICIT="0"
TOKEN_INHERITED_FROM_AGENT_ENV="0"
HANDOFF_ACTIVE="0"
HANDOFF_FILE=""
SCRATCH_DIR=""
PLATFORM_UPGRADE_ID=""

usage() {
  cat <<'EOF'
Usage: install-inferbench.sh --kit-tar <TAR_GZ> [options]

Modes:
  --mode all       Install + start control plane and a local agent, then verify registration (default)
  --mode control   Install + start the control plane only
  --mode agent     Install + start an agent and join it to an existing control plane

Shared options:
  --install-root <DIR>          Versioned install root (default: /opt/inferbench)
  --env-dir <DIR>               Environment files directory (default: /etc/inferbench)
  --service-manager <MODE>      auto | systemd | process | none (default: auto)
  --enroll-code <CODE>          24h node enrollment code for --mode agent
  --token <TOKEN>               Cluster token (control generates one when omitted)
  --token-file <PATH>           Read the cluster token from a file
  --token-stdin                 Read the cluster token from one stdin line (never argv)
  --delete-token-file           Remove --token-file after agent.env is written
  --dry-run                     Preview installation plan without modifying the host
  -y, --yes                     Skip interactive confirmation prompts
  --skip-preflight              Skip remote control-plane preflight checks
  --uninstall                   Uninstall agent service (--mode agent)
  --purge                       With --uninstall, also remove data and env files
  --python-bin <PATH>           Use an existing Python 3.14 instead of bundled runtime
  --version <ID>                Release identifier prefix
  --platform-upgrade-id <ID>    Internal platform upgrade correlation ID
  --allow-non-root              Permit custom non-root install paths

Control options (all/control):
  --control-port <PORT>         Control listen port (default: 8800)
  --state-dir <DIR>             Control state directory
  --advertise-host <HOST>       Host/IP written into the control URL
  --dsh-group <GROUP>           Group allowed to read dsh-client.env
  --install-user <USER>         Non-root user to receive personal admin token & skills
  --rotate-install-user-token   Rotate existing --install-user token if client.env is missing
  --print-admin-token           Print newly generated admin token to stdout (CI fallback)

Agent options (all/agent):
  --control-url <URL>           Existing control URL (required for --mode agent)
  --agent-port <PORT>           Agent listen port (default: 8810)
  --node-id <ID>                Node identifier (default: short hostname)
  --host-ip <IP>                Advertised node IP
  --vendor <hygon|ascend|nvidia> Hardware vendor profile
  --work-dir <DIR>              Agent job workspace
  --keep-releases <N>           Number of old agent releases to retain (default: 3)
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

# Safe no-eval allow-listed *.env reader; a single matching quote pair is stripped.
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

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --mode) require_arg "$1" "${2:-}"; MODE="$2"; MODE_EXPLICIT="1"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; INSTALL_ROOT_EXPLICIT="1"; shift 2 ;;
    --env-dir) require_arg "$1" "${2:-}"; ENV_DIR="$2"; ENV_DIR_EXPLICIT="1"; shift 2 ;;
    --control-port) require_arg "$1" "${2:-}"; CONTROL_PORT="$2"; CONTROL_PORT_EXPLICIT="1"; shift 2 ;;
    --agent-port) require_arg "$1" "${2:-}"; AGENT_PORT="$2"; AGENT_PORT_EXPLICIT="1"; shift 2 ;;
    --port)
      require_arg "$1" "${2:-}"
      PORT_ALIAS="$2"
      shift 2
      ;;
    --control-url) require_arg "$1" "${2:-}"; CONTROL_URL="$2"; CONTROL_URL_EXPLICIT="1"; shift 2 ;;
    --advertise-host) require_arg "$1" "${2:-}"; ADVERTISE_HOST="$2"; ADVERTISE_HOST_EXPLICIT="1"; shift 2 ;;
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
    --state-dir) require_arg "$1" "${2:-}"; STATE_DIR="$2"; STATE_DIR_EXPLICIT="1"; shift 2 ;;
    --work-dir) require_arg "$1" "${2:-}"; WORK_DIR="$2"; WORK_DIR_EXPLICIT="1"; shift 2 ;;
    --node-id) require_arg "$1" "${2:-}"; NODE_ID="$2"; NODE_ID_EXPLICIT="1"; shift 2 ;;
    --host-ip) require_arg "$1" "${2:-}"; HOST_IP="$2"; HOST_IP_EXPLICIT="1"; shift 2 ;;
    --vendor) require_arg "$1" "${2:-}"; VENDOR="$2"; VENDOR_EXPLICIT="1"; shift 2 ;;
    --dsh-group) require_arg "$1" "${2:-}"; DSH_GROUP="$2"; DSH_GROUP_EXPLICIT="1"; shift 2 ;;
    --install-user) require_arg "$1" "${2:-}"; INSTALL_USER="$2"; INSTALL_USER_EXPLICIT="1"; shift 2 ;;
    --rotate-install-user-token) ROTATE_INSTALL_USER_TOKEN="1"; shift 1 ;;
    --print-admin-token) PRINT_ADMIN_TOKEN="1"; shift 1 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; PYTHON_BIN_EXPLICIT="1"; shift 2 ;;
    --service-manager) require_arg "$1" "${2:-}"; SERVICE_MANAGER="$2"; SERVICE_MANAGER_EXPLICIT="1"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; KEEP_RELEASES_EXPLICIT="1"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --platform-upgrade-id) require_arg "$1" "${2:-}"; PLATFORM_UPGRADE_ID="$2"; shift 2 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

# --- Resolve paths first so existing *.env runtime metadata can be inherited ---
if [[ -z "$INSTALL_ROOT" ]]; then INSTALL_ROOT="/opt/inferbench"; fi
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
CONTROL_ENV_FILE="${ENV_DIR}/control.env"
AGENT_ENV_FILE="${ENV_DIR}/agent.env"
CLIENT_ENV_FILE="${ENV_DIR}/dsh-client.env"
if [[ "$INSTALL_ROOT_EXPLICIT" != "1" && -r "$CONTROL_ENV_FILE" ]]; then
  PROBE_ROOT="$(env_read_value "$CONTROL_ENV_FILE" INFERBENCH_INSTALL_ROOT)"
  if [[ "$PROBE_ROOT" == /* ]]; then INSTALL_ROOT="$(absolute_path "$PROBE_ROOT")"; fi
fi

HAD_CONTROL_ENV="0"
if [[ -f "$CONTROL_ENV_FILE" ]]; then HAD_CONTROL_ENV="1"; fi
HAD_AGENT_ENV="0"
if [[ -f "$AGENT_ENV_FILE" ]]; then HAD_AGENT_ENV="1"; fi

if [[ "$MODE_EXPLICIT" != "1" ]]; then MODE=""; fi
if [[ "$MODE" == "join" ]]; then MODE="agent"; fi
if [[ -z "$MODE" ]]; then
  if [[ "$HAD_CONTROL_ENV" == "1" && "$HAD_AGENT_ENV" == "1" ]]; then
    MODE="all"
  elif [[ "$HAD_CONTROL_ENV" == "1" ]]; then
    MODE="control"
  elif [[ "$HAD_AGENT_ENV" == "1" ]]; then
    MODE="agent"
  else
    MODE="all"
  fi
fi
case "$MODE" in
  all|control|agent) ;;
  *) echo "ERROR: --mode must be all, control, or agent" >&2; exit 2 ;;
esac

# Inherit runtime configuration only for values the user did not specify.
if [[ "$SERVICE_MANAGER_EXPLICIT" != "1" ]]; then
  STORED_MANAGER=""
  for manager_file in "${INSTALL_ROOT}/run/inferbench-control.manager" "${INSTALL_ROOT}/run/inferbench-agent.manager"; do
    if [[ -f "$manager_file" ]]; then
      STORED_MANAGER="$(head -n 1 "$manager_file" 2>/dev/null || true)"
      break
    fi
  done
  if [[ -z "$STORED_MANAGER" ]]; then
    STORED_MANAGER="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_SERVICE_MANAGER)"
  fi
  case "$STORED_MANAGER" in
    auto|systemd|process|none) SERVICE_MANAGER="$STORED_MANAGER" ;;
  esac
fi
if [[ "$CONTROL_PORT_EXPLICIT" != "1" ]]; then
  STORED_PORT="$(env_read_value "$CONTROL_ENV_FILE" INFERBENCH_CONTROL_PORT)"
  if [[ "$STORED_PORT" =~ ^[0-9]+$ ]]; then CONTROL_PORT="$STORED_PORT"; fi
fi
if [[ "$AGENT_PORT_EXPLICIT" != "1" ]]; then
  STORED_PORT="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_AGENT_PORT)"
  if [[ "$STORED_PORT" =~ ^[0-9]+$ ]]; then AGENT_PORT="$STORED_PORT"; fi
fi
if [[ -n "$PORT_ALIAS" ]]; then
  if [[ "$MODE" == "agent" ]]; then AGENT_PORT="$PORT_ALIAS"; AGENT_PORT_EXPLICIT="1"; else CONTROL_PORT="$PORT_ALIAS"; CONTROL_PORT_EXPLICIT="1"; fi
fi
if [[ "$CONTROL_URL_EXPLICIT" != "1" ]]; then
  STORED_URL="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_CONTROL_URL)"
  if [[ -n "$STORED_URL" ]]; then CONTROL_URL="$STORED_URL"; fi
fi
if [[ "$MODE" == "agent" && "$CLUSTER_TOKEN_EXPLICIT" != "1" && "$TOKEN_FILE_EXPLICIT" != "1" && "$TOKEN_STDIN" != "1" && -z "$ENROLL_CODE" && -z "$TOKEN_FILE" ]]; then
  STORED_TOKEN="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_CLUSTER_TOKEN)"
  if [[ -n "$STORED_TOKEN" ]]; then
    CLUSTER_TOKEN="$STORED_TOKEN"
    TOKEN_INHERITED_FROM_AGENT_ENV="1"
  fi
fi
if [[ "$NODE_ID_EXPLICIT" != "1" && "$HAD_AGENT_ENV" == "1" ]]; then
  STORED_VALUE="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_NODE_ID)"
  if [[ -n "$STORED_VALUE" ]]; then NODE_ID="$STORED_VALUE"; fi
fi
if [[ "$HOST_IP_EXPLICIT" != "1" && "$HAD_AGENT_ENV" == "1" ]]; then
  STORED_VALUE="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_HOST_IP)"
  if [[ -n "$STORED_VALUE" ]]; then HOST_IP="$STORED_VALUE"; fi
fi
if [[ "$VENDOR_EXPLICIT" != "1" && "$HAD_AGENT_ENV" == "1" ]]; then
  STORED_VALUE="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_VENDOR)"
  if [[ -n "$STORED_VALUE" ]]; then VENDOR="$STORED_VALUE"; fi
fi
if [[ "$WORK_DIR_EXPLICIT" != "1" && "$HAD_AGENT_ENV" == "1" ]]; then
  STORED_VALUE="$(env_read_value "$AGENT_ENV_FILE" INFERBENCH_WORK_DIR)"
  if [[ -n "$STORED_VALUE" ]]; then WORK_DIR="$STORED_VALUE"; fi
fi
if [[ "$DSH_GROUP_EXPLICIT" != "1" && -z "$DSH_GROUP" && -f "$CLIENT_ENV_FILE" ]]; then
  DSH_GROUP="$(stat -c '%G' "$CLIENT_ENV_FILE" 2>/dev/null || stat -f '%Sg' "$CLIENT_ENV_FILE" 2>/dev/null || true)"
fi
if [[ -z "$STATE_DIR" && "$HAD_CONTROL_ENV" == "1" ]]; then
  STORED_STATE_DIR="$(env_read_value "$CONTROL_ENV_FILE" INFERBENCH_STATE_DIR)"
  if [[ "$STORED_STATE_DIR" == /* ]]; then STATE_DIR="$STORED_STATE_DIR"; fi
fi

if [[ -z "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required" >&2
  exit 2
fi
if [[ ! -f "$KIT_TAR" ]]; then
  echo "ERROR: kit archive not found: ${KIT_TAR}" >&2
  exit 2
fi
case "$SERVICE_MANAGER" in
  auto|systemd|process|none) ;;
  *) echo "ERROR: --service-manager must be auto, systemd, process, or none" >&2; exit 2 ;;
esac
if [[ -z "$NODE_ID" ]]; then
  NODE_ID="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'node')"
fi
if [[ -z "$STATE_DIR" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then STATE_DIR="/var/lib/inferbench"; else STATE_DIR="${INSTALL_ROOT}/state"; fi
fi
STATE_DIR="$(absolute_path "$STATE_DIR")"
if [[ -n "$WORK_DIR" ]]; then WORK_DIR="$(absolute_path "$WORK_DIR")"; fi
if [[ -n "$PYTHON_BIN" ]] && [[ -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(readlink -f "$PYTHON_BIN" 2>/dev/null || printf '%s' "$PYTHON_BIN")"
fi

# Precedence: explicit CLI > existing environment/runtime metadata > defaults.
if [[ -n "$ENROLL_CODE" ]]; then
  if [[ -n "$CLUSTER_TOKEN" || -n "$TOKEN_FILE" || "$TOKEN_STDIN" == "1" ]]; then
    echo "ERROR: --enroll-code is mutually exclusive with --token, --token-file, and --token-stdin" >&2
    exit 2
  fi
fi
if [[ "$TOKEN_STDIN" == "1" ]]; then
  if [[ -n "$CLUSTER_TOKEN" || -n "$TOKEN_FILE" ]]; then
    echo "ERROR: --token-stdin is mutually exclusive with --token and --token-file" >&2
    exit 2
  fi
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
if [[ -n "$TOKEN_FILE" && -n "$CLUSTER_TOKEN" ]]; then
  echo "ERROR: --token and --token-file are mutually exclusive" >&2
  exit 2
fi
if [[ -z "$CLUSTER_TOKEN" && -n "$TOKEN_FILE" && ! -r "$TOKEN_FILE" ]]; then
  echo "ERROR: token file is not readable: ${TOKEN_FILE}" >&2
  exit 2
fi
if [[ -z "$CLUSTER_TOKEN" && -z "$TOKEN_FILE" && -z "$ENROLL_CODE" && -n "${INFERBENCH_INSTALL_TOKEN:-}" ]]; then
  CLUSTER_TOKEN="$INFERBENCH_INSTALL_TOKEN"
fi
if [[ "$MODE" == "agent" && "$UNINSTALL" != "1" ]]; then
  if [[ -z "$CONTROL_URL" ]]; then
    echo "ERROR: --control-url is required for --mode agent" >&2
    exit 2
  fi
  if [[ -z "$CLUSTER_TOKEN" && -z "$TOKEN_FILE" && -z "$ENROLL_CODE" ]]; then
    echo "ERROR: --enroll-code, --token-stdin, --token, --token-file, or INFERBENCH_INSTALL_TOKEN is required for --mode agent" >&2
    exit 2
  fi
fi
if [[ "$MODE" == "all" && "$CONTROL_PORT" == "$AGENT_PORT" ]]; then
  echo "ERROR: --control-port and --agent-port must differ in --mode all" >&2
  exit 2
fi
if [[ "$MODE" != "agent" ]] && { ! [[ "$CONTROL_PORT" =~ ^[0-9]+$ ]] || (( CONTROL_PORT < 1 || CONTROL_PORT > 65535 )); }; then
  echo "ERROR: --control-port must be an integer in 1..65535" >&2
  exit 2
fi
if [[ "$MODE" != "control" ]] && { ! [[ "$AGENT_PORT" =~ ^[0-9]+$ ]] || (( AGENT_PORT < 1 || AGENT_PORT > 65535 )); }; then
  echo "ERROR: --agent-port must be an integer in 1..65535" >&2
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
if ! [[ "$VERSION" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "ERROR: --version may contain only letters, digits, ., _, and -" >&2
  exit 2
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  ALLOW_NON_ROOT="1"
  if [[ "$INSTALL_ROOT" == "/opt/inferbench" ]]; then
    echo "ERROR: non-root installs require --install-root <writable-dir>" >&2
    exit 1
  fi
fi

echo "==> InferBench installer (mode=${MODE}, manager=${SERVICE_MANAGER})"
echo "    install_root=${INSTALL_ROOT} env_dir=${ENV_DIR}"
SCRATCH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-installer.XXXXXX")"
chmod 700 "$SCRATCH_DIR"
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [[ "$HANDOFF_ACTIVE" == "1" && -n "$HANDOFF_FILE" && -f "$HANDOFF_FILE" ]]; then
    echo "WARN: All-in-One installation did not complete; rolling back control plane and local agent..." >&2
    if bash "${SCRATCH_DIR}/deploy/install-control.sh" --rollback-handoff "$HANDOFF_FILE"; then
      echo "OK: coordinated rollback completed" >&2
    else
      echo "ERROR: coordinated rollback failed; handoff retained at ${HANDOFF_FILE}" >&2
    fi
    HANDOFF_ACTIVE="0"
  fi
  if [[ -n "$SCRATCH_DIR" && -d "$SCRATCH_DIR" ]]; then rm -rf "$SCRATCH_DIR"; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
echo "==> Extracting installer support files..."
tar -xzf "$KIT_TAR" -C "$SCRATCH_DIR" \
  deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh \
  deploy/release_port_guard.py
echo "OK: installer support files extracted"

RUNTIME_PYTHON="$PYTHON_BIN"
if [[ -z "$RUNTIME_PYTHON" ]]; then
  RUNTIME_PYTHON="${INSTALL_ROOT}/current/runtime/bin/python3"
fi

# In all-in-one mode, fail before the control installer mutates anything if the
# agent port belongs to an unrelated process. The guard verifies socket owner,
# process command line, and this installation root rather than trusting a PID file.
if [[ "$MODE" == "all" && "$SERVICE_MANAGER" != "none" ]]; then
  if [[ -x "$RUNTIME_PYTHON" ]]; then
    OWNER_ARGS=()
    PID_FILE="${INSTALL_ROOT}/run/inferbench-agent.pid"
    [[ -f "$PID_FILE" ]] && OWNER_ARGS+=(--pid-file "$PID_FILE")
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet inferbench-agent.service 2>/dev/null; then
      SYSTEMD_PID="$(systemctl show -p MainPID --value inferbench-agent.service 2>/dev/null || true)"
      if [[ "$SYSTEMD_PID" =~ ^[0-9]+$ ]] && (( SYSTEMD_PID > 0 )); then OWNER_ARGS+=(--pid "$SYSTEMD_PID"); fi
    fi
    if ! "$RUNTIME_PYTHON" "${SCRATCH_DIR}/deploy/release_port_guard.py" \
      --port "$AGENT_PORT" --service agent --install-root "$INSTALL_ROOT" \
      ${OWNER_ARGS[@]+"${OWNER_ARGS[@]}"}; then
      echo "ERROR: agent port ${AGENT_PORT} is occupied by a process not verified as this installation" >&2
      exit 1
    fi
  elif (exec 3<>"/dev/tcp/127.0.0.1/${AGENT_PORT}") 2>/dev/null; then
    echo "ERROR: agent port ${AGENT_PORT} is in use and no existing runtime is available to verify its owner" >&2
    exit 1
  fi
fi

CHILD_FLAGS=()
if [[ "$ALLOW_NON_ROOT" -eq 1 ]]; then CHILD_FLAGS+=(--allow-non-root); fi

TOKEN_SOURCE="$TOKEN_FILE"
VERIFY_TOKEN_SOURCE="$TOKEN_FILE"
if [[ -n "$CLUSTER_TOKEN" ]]; then
  TOKEN_SOURCE="${SCRATCH_DIR}/install.token"
  VERIFY_TOKEN_SOURCE="$TOKEN_SOURCE"
  (
    umask 077
    printf '%s' "$CLUSTER_TOKEN" > "$TOKEN_SOURCE"
  )
elif [[ "$DELETE_TOKEN_FILE" == "1" && -n "$TOKEN_FILE" && -r "$TOKEN_FILE" ]]; then
  VERIFY_TOKEN_SOURCE="${SCRATCH_DIR}/verify.token"
  (
    umask 077
    cp "$TOKEN_FILE" "$VERIFY_TOKEN_SOURCE"
  )
fi

wait_for_node() {
  local url="$1"
  local node_id="$2"
  local token_path="$3"
  local python_bin="$4"
  local baseline_json="${5:-}"
  "$python_bin" - "$url" "$node_id" "$token_path" "$baseline_json" <<'PY'
import json, pathlib, sys, time, urllib.request
base, node_id, token_path, baseline_raw = sys.argv[1:5]
token = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
headers = {"Accept": "application/json", "X-Cluster-Token": token}
last_error = "node not present yet"
baseline = {}
try:
    parsed_baseline = json.loads(baseline_raw) if baseline_raw else {}
    if isinstance(parsed_baseline, dict):
        baseline = parsed_baseline
except ValueError:
    baseline = {}
baseline_seen = str(baseline.get("last_seen_at") or "")
first_live_seen = ""
for attempt in range(1, 46):
    try:
        req = urllib.request.Request(base.rstrip("/") + "/v1/nodes", headers=headers, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        nodes = payload if isinstance(payload, list) else payload.get("nodes", [])
        node = next((item for item in nodes if isinstance(item, dict) and str(item.get("node_id")) == node_id), None)
        if node is not None:
            status = str(node.get("status") or "").lower()
            seen = str(node.get("last_seen_at") or "")
            same_observation = bool(baseline_seen and seen and baseline_seen == seen)
            if status == "online" and seen:
                if baseline_seen and not same_observation:
                    print(node_id)
                    sys.exit(0)
                if not baseline_seen:
                    if first_live_seen and seen != first_live_seen:
                        print(node_id)
                        sys.exit(0)
                    if not first_live_seen:
                        first_live_seen = seen
            last_error = f"node {node_id} status={status or 'missing'} last_seen_at={seen or 'missing'}"
        else:
            last_error = f"node {node_id} not present ({len(nodes)} registered)"
    except Exception as exc:
        last_error = str(exc)
    time.sleep(1)
    if attempt % 5 == 0:
        print(f"... still waiting for node {node_id} registration: {last_error}", file=sys.stderr, flush=True)
print(f"ERROR: agent registration was not observed: {last_error}", file=sys.stderr)
sys.exit(1)
PY
}

capture_node_observation() {
  local url="$1"
  local node_id="$2"
  local token_path="$3"
  local python_bin="$4"
  "$python_bin" - "$url" "$node_id" "$token_path" <<'PY'
import json, pathlib, sys, urllib.request
base, node_id, token_path = sys.argv[1:4]
token = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
req = urllib.request.Request(
    base.rstrip("/") + "/v1/nodes",
    headers={"Accept": "application/json", "X-Cluster-Token": token},
    method="GET",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=5.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    nodes = payload if isinstance(payload, list) else payload.get("nodes", [])
    node = next((item for item in nodes if isinstance(item, dict) and str(item.get("node_id")) == node_id), None)
    print(json.dumps({
        "status": node.get("status") if node else None,
        "last_seen_at": node.get("last_seen_at") if node else None,
    }))
except Exception as exc:
    print(f"cannot read node baseline: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}

show_association() {
  local url="$1"
  local node_id="$2"
  local token_path="$3"
  local python_bin="$4"
  "$python_bin" - "$url" "$node_id" "$token_path" <<'PY'
import json, pathlib, sys, urllib.request
base, node_id, token_path = sys.argv[1:4]
token = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
headers = {"Accept": "application/json", "X-Cluster-Token": token}
request = urllib.request.Request(base.rstrip("/") + "/v1/nodes", headers=headers, method="GET")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(request, timeout=5.0) as resp:
    payload = json.loads(resp.read().decode("utf-8"))
nodes = payload if isinstance(payload, list) else payload.get("nodes", [])
node = next((item for item in nodes if str(item.get("node_id")) == node_id), None)
print(json.dumps({"node_id": node_id, "registered": node is not None, "status": node.get("status") if node else None, "registered_nodes": len(nodes)}))
PY
}

install_control() {
  local control_version="$1"
  shift
  local args=(--kit-tar "$KIT_TAR" --version "$control_version")
  [[ "$INSTALL_ROOT_EXPLICIT" == "1" ]] && args+=(--install-root "$INSTALL_ROOT")
  [[ "$ENV_DIR_EXPLICIT" == "1" ]] && args+=(--env-dir "$ENV_DIR")
  [[ "$CONTROL_PORT_EXPLICIT" == "1" ]] && args+=(--port "$CONTROL_PORT")
  [[ "$SERVICE_MANAGER_EXPLICIT" == "1" ]] && args+=(--service-manager "$SERVICE_MANAGER")
  [[ "$KEEP_RELEASES_EXPLICIT" == "1" ]] && args+=(--keep-releases "$KEEP_RELEASES")
  [[ "$STATE_DIR_EXPLICIT" == "1" && -n "$STATE_DIR" ]] && args+=(--state-dir "$STATE_DIR")
  [[ "$ADVERTISE_HOST_EXPLICIT" == "1" && -n "$ADVERTISE_HOST" ]] && args+=(--advertise-host "$ADVERTISE_HOST")
  [[ "$DSH_GROUP_EXPLICIT" == "1" && -n "$DSH_GROUP" ]] && args+=(--dsh-group "$DSH_GROUP")
  [[ "$INSTALL_USER_EXPLICIT" == "1" && -n "$INSTALL_USER" ]] && args+=(--install-user "$INSTALL_USER")
  [[ "$ROTATE_INSTALL_USER_TOKEN" == "1" ]] && args+=(--rotate-install-user-token)
  [[ "$PRINT_ADMIN_TOKEN" == "1" ]] && args+=(--print-admin-token)
  [[ "$PYTHON_BIN_EXPLICIT" == "1" && -n "$PYTHON_BIN" ]] && args+=(--python-bin "$PYTHON_BIN")
  [[ -n "$PLATFORM_UPGRADE_ID" ]] && args+=(--platform-upgrade-id "$PLATFORM_UPGRADE_ID")
  if [[ "$CLUSTER_TOKEN_EXPLICIT" == "1" || "$TOKEN_FILE_EXPLICIT" == "1" || "$TOKEN_STDIN" == "1" || -n "${INFERBENCH_INSTALL_TOKEN:-}" ]]; then
    [[ -n "$TOKEN_SOURCE" ]] && args+=(--token-file "$TOKEN_SOURCE")
  fi
  if [[ $# -gt 0 ]]; then args+=("$@"); fi
  args+=(${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"})
  INFERBENCH_INSTALLER_DIR="${INFERBENCH_INSTALLER_DIR:-$(dirname -- "$KIT_TAR")}" \
    bash "${SCRATCH_DIR}/deploy/install-control.sh" "${args[@]}"
}

install_agent() {
  local agent_version="$1"
  local target_control_url="$2"
  local token_path="$3"
  local control_host_flag="${4:-}"
  local node_roles_val="${5:-}"
  local co_located="${6:-0}"
  local args=(--kit-tar "$KIT_TAR" --version "$agent_version" --control-url "$target_control_url")
  [[ "$INSTALL_ROOT_EXPLICIT" == "1" ]] && args+=(--install-root "$INSTALL_ROOT")
  [[ "$ENV_DIR_EXPLICIT" == "1" ]] && args+=(--env-dir "$ENV_DIR")
  [[ "$AGENT_PORT_EXPLICIT" == "1" ]] && args+=(--port "$AGENT_PORT")
  [[ "$SERVICE_MANAGER_EXPLICIT" == "1" ]] && args+=(--service-manager "$SERVICE_MANAGER")
  [[ "$KEEP_RELEASES_EXPLICIT" == "1" ]] && args+=(--keep-releases "$KEEP_RELEASES")
  [[ "$NODE_ID_EXPLICIT" == "1" && -n "$NODE_ID" ]] && args+=(--node-id "$NODE_ID")
  [[ "$HOST_IP_EXPLICIT" == "1" && -n "$HOST_IP" ]] && args+=(--host-ip "$HOST_IP")
  [[ "$VENDOR_EXPLICIT" == "1" && -n "$VENDOR" ]] && args+=(--vendor "$VENDOR")
  [[ "$WORK_DIR_EXPLICIT" == "1" && -n "$WORK_DIR" ]] && args+=(--work-dir "$WORK_DIR")
  [[ "$DSH_GROUP_EXPLICIT" == "1" && -n "$DSH_GROUP" ]] && args+=(--dsh-group "$DSH_GROUP")
  [[ "$PYTHON_BIN_EXPLICIT" == "1" && -n "$PYTHON_BIN" ]] && args+=(--python-bin "$PYTHON_BIN")
  if [[ -n "$ENROLL_CODE" ]]; then
    args+=(--enroll-code "$ENROLL_CODE")
  else
    args+=(--token-file "$token_path")
  fi
  [[ "$DELETE_TOKEN_FILE" == "1" ]] && args+=(--delete-token-file)
  [[ "$DRY_RUN" == "1" ]] && args+=(--dry-run)
  [[ "$ASSUME_YES" == "1" ]] && args+=(--yes)
  [[ "$SKIP_PREFLIGHT" == "1" ]] && args+=(--skip-preflight)
  [[ "$co_located" == "1" ]] && args+=(--co-located-with-control)
  [[ "$control_host_flag" == "--is-control-host" ]] && args+=(--is-control-host)
  [[ -n "$node_roles_val" ]] && args+=(--node-roles "$node_roles_val")
  args+=(${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"})
  bash "${SCRATCH_DIR}/deploy/bootstrap-agent.sh" "${args[@]}"
}

read_control_token() {
  local target="$1"
  if [[ -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" - "$target" <<'PY'
import shlex, sys
for raw in open(sys.argv[1], encoding="utf-8", errors="replace").read().splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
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
  else
    "${INSTALL_ROOT}/current/runtime/bin/python3" - "$target" <<'PY'
import shlex, sys
for raw in open(sys.argv[1], encoding="utf-8", errors="replace").read().splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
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
  fi
}

CONTROL_LOCAL_URL="http://127.0.0.1:${CONTROL_PORT}"
BASE_UI_URL=""
if [[ -n "$ADVERTISE_HOST" ]]; then
  URL_HOST="$ADVERTISE_HOST"
  if [[ "$URL_HOST" == *:* && "$URL_HOST" != \[* ]]; then URL_HOST="[${URL_HOST}]"; fi
  BASE_UI_URL="http://${URL_HOST}:${CONTROL_PORT}"
fi

if [[ "$MODE" == "control" ]]; then
  echo "==> Installing control plane..."
  finish_rc=0
  install_control "${VERSION}-control" || finish_rc=$?
  exit "$finish_rc"
fi

if [[ "$MODE" == "agent" ]]; then
  if [[ "$UNINSTALL" == "1" ]]; then
    un_args=(--uninstall)
    [[ "$INSTALL_ROOT_EXPLICIT" == "1" ]] && un_args+=(--install-root "$INSTALL_ROOT")
    [[ "$ENV_DIR_EXPLICIT" == "1" ]] && un_args+=(--env-dir "$ENV_DIR")
    [[ "$WORK_DIR_EXPLICIT" == "1" && -n "$WORK_DIR" ]] && un_args+=(--work-dir "$WORK_DIR")
    [[ "$PURGE" == "1" ]] && un_args+=(--purge)
    un_args+=(${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"})
    bash "${SCRATCH_DIR}/deploy/bootstrap-agent.sh" "${un_args[@]}"
    exit 0
  fi
  if [[ -z "$TOKEN_SOURCE" && -z "$ENROLL_CODE" ]]; then
    echo "ERROR: cluster token or --enroll-code is required" >&2
    exit 2
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    install_agent "${VERSION}-agent" "$CONTROL_URL" "$TOKEN_SOURCE"
    exit 0
  fi
  CAN_VERIFY_REGISTRATION="1"
  if [[ "$TOKEN_INHERITED_FROM_AGENT_ENV" == "1" && "$CLUSTER_TOKEN" == ibnode_* ]]; then
    CAN_VERIFY_REGISTRATION="0"
  fi
  NODE_BASELINE=""
  if [[ "$SERVICE_MANAGER" != "none" && -z "$ENROLL_CODE" && "$CAN_VERIFY_REGISTRATION" == "1" ]]; then
    if [[ -x "$RUNTIME_PYTHON" ]] && ! NODE_BASELINE="$(capture_node_observation "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON")"; then
      echo "ERROR: unable to capture existing node state before agent installation" >&2
      exit 1
    fi
  fi
  echo "==> Installing agent node and waiting for registration..."
  install_agent "${VERSION}-agent" "$CONTROL_URL" "$TOKEN_SOURCE"
  if [[ "$SERVICE_MANAGER" != "none" && -z "$ENROLL_CODE" && "$CAN_VERIFY_REGISTRATION" == "1" ]]; then
    echo "==> Verifying node ${NODE_ID} registration at ${CONTROL_URL} (up to 45s)..."
    wait_for_node "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON" "$NODE_BASELINE"
    show_association "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON"
  elif [[ "$CAN_VERIFY_REGISTRATION" == "0" ]]; then
    echo "WARN: 使用 agent.env 继承的节点专属 Token，跳过控制面注册查询（节点 Token 无管理面只读权限）" >&2
  fi
  echo "OK: agent ${NODE_ID} joined ${CONTROL_URL}"
  exit 0
fi

# --mode all: install control (deferred finalize), local agent, verify, then finalize.
echo "==> [1/3] Installing control plane..."
HANDOFF_DIR="${STATE_DIR}/backups"
(
  umask 077
  mkdir -p "$HANDOFF_DIR"
  chmod 700 "$HANDOFF_DIR" 2>/dev/null || true
)
HANDOFF_FILE="${HANDOFF_DIR}/all-in-one-handoff-$(date -u +%Y%m%dT%H%M%SZ)-$$.txt"
if ! install_control "${VERSION}-control" --defer-finalize --handoff-file "$HANDOFF_FILE"; then
  if [[ -f "$HANDOFF_FILE" ]]; then HANDOFF_ACTIVE="1"; fi
  exit 1
fi
if [[ ! -f "$HANDOFF_FILE" ]]; then
  echo "ERROR: control installer completed without writing handoff file ${HANDOFF_FILE}" >&2
  exit 1
fi
HANDOFF_ACTIVE="1"

CONTROL_ENV_FILE="${ENV_DIR}/control.env"
EFFECTIVE_CONTROL_PORT="$(env_read_value "$CONTROL_ENV_FILE" INFERBENCH_CONTROL_PORT)"
if [[ "$EFFECTIVE_CONTROL_PORT" =~ ^[0-9]+$ ]]; then
  CONTROL_PORT="$EFFECTIVE_CONTROL_PORT"
fi
CONTROL_LOCAL_URL="http://127.0.0.1:${CONTROL_PORT}"
CONTROL_URL_ENV="$(env_read_value "$CONTROL_ENV_FILE" INFERBENCH_ADVERTISED_CONTROL_URL)"
if [[ -n "$CONTROL_URL_ENV" ]]; then
  BASE_UI_URL="$CONTROL_URL_ENV"
else
  URL_HOST="$ADVERTISE_HOST"
  [[ -n "$URL_HOST" ]] || URL_HOST="127.0.0.1"
  if [[ "$URL_HOST" == *:* && "$URL_HOST" != \[* ]]; then URL_HOST="[${URL_HOST}]"; fi
  BASE_UI_URL="http://${URL_HOST}:${CONTROL_PORT}"
fi
if [[ -z "$TOKEN_SOURCE" ]]; then
  CLUSTER_TOKEN="$(read_control_token "$CONTROL_ENV_FILE")"
  if [[ -z "$CLUSTER_TOKEN" ]]; then
    echo "ERROR: control installer succeeded but ${CONTROL_ENV_FILE} has no cluster token" >&2
    exit 1
  fi
  TOKEN_SOURCE="${SCRATCH_DIR}/install.token"
  (
    umask 077
    printf '%s' "$CLUSTER_TOKEN" > "$TOKEN_SOURCE"
  )
  VERIFY_TOKEN_SOURCE="$TOKEN_SOURCE"
fi
if [[ -z "$VERIFY_TOKEN_SOURCE" ]]; then
  VERIFY_TOKEN_SOURCE="${SCRATCH_DIR}/verify.token"
  (
    umask 077
    printf '%s' "$CLUSTER_TOKEN" > "$VERIFY_TOKEN_SOURCE"
  )
fi

NODE_BASELINE=""
if [[ "$SERVICE_MANAGER" != "none" ]]; then
  if ! NODE_BASELINE="$(capture_node_observation "$CONTROL_LOCAL_URL" "$NODE_ID" "$TOKEN_SOURCE" "$RUNTIME_PYTHON")"; then
    echo "ERROR: unable to capture existing node state before agent installation" >&2
    exit 1
  fi
fi
echo "==> [2/3] Installing local agent..."
install_agent "${VERSION}-agent" "$CONTROL_LOCAL_URL" "$TOKEN_SOURCE" "--is-control-host" "control,agent" "1"

if [[ "$SERVICE_MANAGER" != "none" ]]; then
  echo "==> [3/3] Verifying node registration and readiness..."
  wait_for_node "$CONTROL_LOCAL_URL" "$NODE_ID" "$TOKEN_SOURCE" "$RUNTIME_PYTHON" "$NODE_BASELINE"
  ASSOCIATION_JSON="$(show_association "$CONTROL_LOCAL_URL" "$NODE_ID" "$TOKEN_SOURCE" "$RUNTIME_PYTHON")"
  if [[ -x "${INSTALL_ROOT}/bin/inferbench" ]]; then
    DOCTOR_USER="${INSTALL_USER:-${SUDO_USER:-}}"
    DOCTOR_HOME=""
    if [[ -n "$DOCTOR_USER" && "$DOCTOR_USER" != "root" ]]; then
      DOCTOR_HOME="$(getent passwd "$DOCTOR_USER" | cut -d: -f6 || true)"
    fi
    if [[ "${EUID:-$(id -u)}" -eq 0 && -n "$DOCTOR_USER" && "$DOCTOR_USER" != "root" && -n "$DOCTOR_HOME" && -f "${DOCTOR_HOME}/.config/inferbench/client.env" ]] && command -v su >/dev/null 2>&1; then
      DOCTOR_HOME_Q="'${DOCTOR_HOME//\'/\'\\\'\'}'"
      DOCTOR_BIN_Q="'${INSTALL_ROOT//\'/\'\\\'\'}/bin/inferbench'"
      if ! DOCTOR_OUT="$(su -s /bin/sh "$DOCTOR_USER" -c "HOME=${DOCTOR_HOME_Q} ${DOCTOR_BIN_Q} doctor")"; then
        [[ -n "$DOCTOR_OUT" ]] && printf '%s\n' "$DOCTOR_OUT" >&2
        echo "ERROR: installed services failed readiness checks as ${DOCTOR_USER}" >&2
        exit 1
      fi
    elif ! DOCTOR_OUT="$("${INSTALL_ROOT}/bin/inferbench" doctor --token-file "$TOKEN_SOURCE")"; then
      [[ -n "$DOCTOR_OUT" ]] && printf '%s\n' "$DOCTOR_OUT" >&2
      echo "ERROR: installed services failed readiness checks" >&2
      exit 1
    fi
    "$RUNTIME_PYTHON" - "$DOCTOR_OUT" <<'PY'
import json, sys
report = json.loads(sys.argv[1])
control = next((c for c in report.get("checks", []) if c.get("check") == "control_plane"), None)
if not control or control.get("status") != "PASS":
    raise SystemExit(f"ERROR: installed control plane did not pass doctor: {control}")
print(f"Readiness: {report.get('overall', 'UNKNOWN')} (control_plane=PASS)")
PY
  fi
  echo "Association: ${ASSOCIATION_JSON}"
else
  echo "==> [3/3] Skipping registration check (--service-manager none)"
fi

echo "==> [finalize] Seeding versioned Agent bank and pruning old releases..."
if ! bash "${SCRATCH_DIR}/deploy/install-control.sh" --finalize-handoff "$HANDOFF_FILE"; then
  echo "ERROR: All-in-One finalize failed; handoff retained at ${HANDOFF_FILE}" >&2
  exit 1
fi
HANDOFF_ACTIVE="0"

if [[ "$SERVICE_MANAGER" == "none" ]]; then
  echo "OK: control plane and agent installed under ${INSTALL_ROOT} (services not started: --service-manager none)"
else
  echo "OK: InferBench is ready"
  echo "  Web UI          : ${BASE_UI_URL}/"
  echo "  Control service : ${INSTALL_ROOT}/bin/inferbench-service control status"
  echo "  Agent service   : ${INSTALL_ROOT}/bin/inferbench-service agent status"
  echo "  Readiness       : ${INSTALL_ROOT}/bin/inferbench doctor"
fi
