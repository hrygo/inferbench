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

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --mode) require_arg "$1" "${2:-}"; MODE="$2"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; shift 2 ;;
    --env-dir) require_arg "$1" "${2:-}"; ENV_DIR="$2"; shift 2 ;;
    --control-port) require_arg "$1" "${2:-}"; CONTROL_PORT="$2"; shift 2 ;;
    --agent-port) require_arg "$1" "${2:-}"; AGENT_PORT="$2"; shift 2 ;;
    --port)
      require_arg "$1" "${2:-}"
      PORT_ALIAS="$2"
      shift 2
      ;;
    --control-url) require_arg "$1" "${2:-}"; CONTROL_URL="$2"; shift 2 ;;
    --advertise-host) require_arg "$1" "${2:-}"; ADVERTISE_HOST="$2"; shift 2 ;;
    --token) require_arg "$1" "${2:-}"; CLUSTER_TOKEN="$2"; shift 2 ;;
    --enroll-code) require_arg "$1" "${2:-}"; ENROLL_CODE="$2"; shift 2 ;;
    --token-file) require_arg "$1" "${2:-}"; TOKEN_FILE="$2"; shift 2 ;;
    --token-stdin) TOKEN_STDIN="1"; shift 1 ;;
    --delete-token-file) DELETE_TOKEN_FILE="1"; shift 1 ;;
    --dry-run) DRY_RUN="1"; shift 1 ;;
    -y|--yes) ASSUME_YES="1"; shift 1 ;;
    --skip-preflight) SKIP_PREFLIGHT="1"; shift 1 ;;
    --uninstall) UNINSTALL="1"; shift 1 ;;
    --purge) PURGE="1"; shift 1 ;;
    --state-dir) require_arg "$1" "${2:-}"; STATE_DIR="$2"; shift 2 ;;
    --work-dir) require_arg "$1" "${2:-}"; WORK_DIR="$2"; shift 2 ;;
    --node-id) require_arg "$1" "${2:-}"; NODE_ID="$2"; shift 2 ;;
    --host-ip) require_arg "$1" "${2:-}"; HOST_IP="$2"; shift 2 ;;
    --vendor) require_arg "$1" "${2:-}"; VENDOR="$2"; shift 2 ;;
    --dsh-group) require_arg "$1" "${2:-}"; DSH_GROUP="$2"; shift 2 ;;
    --install-user) require_arg "$1" "${2:-}"; INSTALL_USER="$2"; shift 2 ;;
    --rotate-install-user-token) ROTATE_INSTALL_USER_TOKEN="1"; shift 1 ;;
    --print-admin-token) PRINT_ADMIN_TOKEN="1"; shift 1 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; shift 2 ;;
    --service-manager) require_arg "$1" "${2:-}"; SERVICE_MANAGER="$2"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

case "$MODE" in
  all|control|agent) ;;
  join) MODE="agent" ;;
  *) echo "ERROR: --mode must be all, control, or agent" >&2; exit 2 ;;
esac
if [[ -n "$PORT_ALIAS" ]]; then
  if [[ "$MODE" == "agent" ]]; then AGENT_PORT="$PORT_ALIAS"; else CONTROL_PORT="$PORT_ALIAS"; fi
fi
case "$SERVICE_MANAGER" in
  auto|systemd|process|none) ;;
  *) echo "ERROR: --service-manager must be auto, systemd, process, or none" >&2; exit 2 ;;
esac
if [[ -z "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required" >&2
  exit 2
fi
if [[ ! -f "$KIT_TAR" ]]; then
  echo "ERROR: kit archive not found: ${KIT_TAR}" >&2
  exit 2
fi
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
INSTALL_ROOT="$(absolute_path "$INSTALL_ROOT")"
if [[ -n "$ENV_DIR" ]]; then ENV_DIR="$(absolute_path "$ENV_DIR")"; fi
if [[ -n "$STATE_DIR" ]]; then STATE_DIR="$(absolute_path "$STATE_DIR")"; fi
if [[ -n "$WORK_DIR" ]]; then WORK_DIR="$(absolute_path "$WORK_DIR")"; fi
if [[ -n "$PYTHON_BIN" ]] && [[ -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(readlink -f "$PYTHON_BIN" 2>/dev/null || printf '%s' "$PYTHON_BIN")"
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  ALLOW_NON_ROOT="1"
  if [[ "$INSTALL_ROOT" == "/opt/inferbench" ]]; then
    echo "ERROR: non-root installs require --install-root <writable-dir>" >&2
    exit 1
  fi
fi
if [[ -z "$ENV_DIR" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    ENV_DIR="/etc/inferbench"
  else
    ENV_DIR="${INSTALL_ROOT}/etc/inferbench"
  fi
fi
if [[ -z "$NODE_ID" ]]; then
  NODE_ID="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'node')"
fi
if [[ -z "$ADVERTISE_HOST" && "$MODE" != "agent" ]]; then
  ADVERTISE_HOST="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)"
  [[ -n "$ADVERTISE_HOST" ]] || ADVERTISE_HOST="127.0.0.1"
fi

echo "==> InferBench installer (mode=${MODE}, manager=${SERVICE_MANAGER})"
echo "    install_root=${INSTALL_ROOT} env_dir=${ENV_DIR}"
SCRATCH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-installer.XXXXXX")"
chmod 700 "$SCRATCH_DIR"
cleanup() {
  rm -rf "$SCRATCH_DIR"
}
trap cleanup EXIT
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
        with urllib.request.urlopen(req, timeout=2.0) as resp:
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
    with urllib.request.urlopen(req, timeout=5.0) as resp:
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
with urllib.request.urlopen(request, timeout=5.0) as resp:
    payload = json.loads(resp.read().decode("utf-8"))
nodes = payload if isinstance(payload, list) else payload.get("nodes", [])
node = next((item for item in nodes if str(item.get("node_id")) == node_id), None)
print(json.dumps({"node_id": node_id, "registered": node is not None, "status": node.get("status") if node else None, "registered_nodes": len(nodes)}))
PY
}

install_control() {
  local control_version="$1"
  local args=(
    --kit-tar "$KIT_TAR"
    --port "$CONTROL_PORT"
    --install-root "$INSTALL_ROOT"
    --env-dir "$ENV_DIR"
    --service-manager "$SERVICE_MANAGER"
    --keep-releases "$KEEP_RELEASES"
    --version "$control_version"
    ${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"}
  )
  [[ -n "$STATE_DIR" ]] && args+=(--state-dir "$STATE_DIR")
  [[ -n "$ADVERTISE_HOST" ]] && args+=(--advertise-host "$ADVERTISE_HOST")
  [[ -n "$DSH_GROUP" ]] && args+=(--dsh-group "$DSH_GROUP")
  [[ -n "${INSTALL_USER:-}" ]] && args+=(--install-user "$INSTALL_USER")
  [[ "${ROTATE_INSTALL_USER_TOKEN:-0}" -eq 1 ]] && args+=(--rotate-install-user-token)
  [[ "${PRINT_ADMIN_TOKEN:-0}" -eq 1 ]] && args+=(--print-admin-token)
  [[ -n "$PYTHON_BIN" ]] && args+=(--python-bin "$PYTHON_BIN")
  [[ -n "$TOKEN_SOURCE" ]] && args+=(--token-file "$TOKEN_SOURCE")
  INFERBENCH_INSTALLER_PATH="${INFERBENCH_INSTALLER_PATH:-$KIT_TAR}" \
  INFERBENCH_INSTALLER_DIR="${INFERBENCH_INSTALLER_DIR:-$(dirname -- "$KIT_TAR")}" \
    bash "${SCRATCH_DIR}/deploy/install-control.sh" "${args[@]}"
}

install_agent() {
  local agent_version="$1"
  local target_control_url="$2"
  local token_path="$3"
  local control_host_flag="${4:-}"
  local node_roles_val="${5:-}"
  local args=(
    --kit-tar "$KIT_TAR"
    --control-url "$target_control_url"
    --port "$AGENT_PORT"
    --install-root "$INSTALL_ROOT"
    --env-dir "$ENV_DIR"
    --service-manager "$SERVICE_MANAGER"
    --keep-releases "$KEEP_RELEASES"
    --version "$agent_version"
    ${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"}
  )
  if [[ -n "$ENROLL_CODE" ]]; then
    args+=(--enroll-code "$ENROLL_CODE")
  else
    args+=(--token-file "$token_path")
  fi
  [[ "$DELETE_TOKEN_FILE" == "1" ]] && args+=(--delete-token-file)
  [[ "$DRY_RUN" == "1" ]] && args+=(--dry-run)
  [[ "$ASSUME_YES" == "1" ]] && args+=(--yes)
  [[ "$SKIP_PREFLIGHT" == "1" ]] && args+=(--skip-preflight)
  [[ -n "$WORK_DIR" ]] && args+=(--work-dir "$WORK_DIR")
  [[ -n "$NODE_ID" ]] && args+=(--node-id "$NODE_ID")
  [[ -n "$HOST_IP" ]] && args+=(--host-ip "$HOST_IP")
  [[ -n "$VENDOR" ]] && args+=(--vendor "$VENDOR")
  [[ -n "$PYTHON_BIN" ]] && args+=(--python-bin "$PYTHON_BIN")
  [[ -n "$DSH_GROUP" ]] && args+=(--dsh-group "$DSH_GROUP")
  [[ "$control_host_flag" == "--is-control-host" ]] && args+=(--is-control-host)
  [[ -n "$node_roles_val" ]] && args+=(--node-roles "$node_roles_val")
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
URL_HOST="$ADVERTISE_HOST"
if [[ -n "$URL_HOST" && "$URL_HOST" == *:* && "$URL_HOST" != \[* ]]; then URL_HOST="[${URL_HOST}]"; fi
BASE_UI_URL="http://${URL_HOST}:${CONTROL_PORT}"

if [[ "$MODE" == "control" ]]; then
  echo "==> Installing control plane..."
  finish_rc=0
  install_control "${VERSION}-control" || finish_rc=$?
  exit "$finish_rc"
fi

if [[ "$MODE" == "agent" ]]; then
  if [[ "$UNINSTALL" == "1" ]]; then
    un_args=(--uninstall --install-root "$INSTALL_ROOT" --env-dir "$ENV_DIR" ${CHILD_FLAGS[@]+"${CHILD_FLAGS[@]}"})
    [[ -n "$WORK_DIR" ]] && un_args+=(--work-dir "$WORK_DIR")
    [[ "$PURGE" == "1" ]] && un_args+=(--purge)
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
  NODE_BASELINE=""
  if [[ "$SERVICE_MANAGER" != "none" && -z "$ENROLL_CODE" ]]; then
    if [[ -x "$RUNTIME_PYTHON" ]] && ! NODE_BASELINE="$(capture_node_observation "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON")"; then
      echo "ERROR: unable to capture existing node state before agent installation" >&2
      exit 1
    fi
  fi
  echo "==> Installing agent node and waiting for registration..."
  install_agent "${VERSION}-agent" "$CONTROL_URL" "$TOKEN_SOURCE"
  if [[ "$SERVICE_MANAGER" != "none" && -z "$ENROLL_CODE" ]]; then
    echo "==> Verifying node ${NODE_ID} registration at ${CONTROL_URL} (up to 45s)..."
    wait_for_node "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON" "$NODE_BASELINE"
    show_association "$CONTROL_URL" "$NODE_ID" "$VERIFY_TOKEN_SOURCE" "$RUNTIME_PYTHON"
  fi
  echo "OK: agent ${NODE_ID} joined ${CONTROL_URL}"
  exit 0
fi

# --mode all: install control, derive the shared token, install + register the local agent.
echo "==> [1/3] Installing control plane..."
install_control "${VERSION}-control"
CONTROL_ENV_FILE="${ENV_DIR}/control.env"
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
fi

AGENT_ADVERTISE_IP="$HOST_IP"
if [[ -z "$AGENT_ADVERTISE_IP" ]]; then AGENT_ADVERTISE_IP="$ADVERTISE_HOST"; fi
HOST_IP="$AGENT_ADVERTISE_IP"
NODE_BASELINE=""
if [[ "$SERVICE_MANAGER" != "none" ]]; then
  if ! NODE_BASELINE="$(capture_node_observation "$CONTROL_LOCAL_URL" "$NODE_ID" "$TOKEN_SOURCE" "$RUNTIME_PYTHON")"; then
    echo "ERROR: unable to capture existing node state before agent installation" >&2
    exit 1
  fi
fi
echo "==> [2/3] Installing local agent..."
install_agent "${VERSION}-agent" "$CONTROL_LOCAL_URL" "$TOKEN_SOURCE" "--is-control-host" "control,agent"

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

if [[ "$SERVICE_MANAGER" == "none" ]]; then
  echo "OK: control plane and agent installed under ${INSTALL_ROOT} (services not started: --service-manager none)"
else
  echo "OK: InferBench is ready"
  echo "  Web UI          : ${BASE_UI_URL}/"
  echo "  Control service : ${INSTALL_ROOT}/bin/inferbench-service control status"
  echo "  Agent service   : ${INSTALL_ROOT}/bin/inferbench-service agent status"
  echo "  Readiness       : ${INSTALL_ROOT}/bin/inferbench doctor"
fi
