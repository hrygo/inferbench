#!/usr/bin/env bash
set -euo pipefail

# Single-line target-node bootstrap & atomic upgrade with 60s health watchdog + full auto-rollback.
# Usage: sudo bash bootstrap-agent.sh --control-url <URL> --token <TOKEN> --kit-tar <TAR_GZ> [--node-id <ID>] [--port 8810]

CONTROL_URL=""
CLUSTER_TOKEN=""
KIT_TAR=""
NODE_ID="$(hostname -s)"
HOST_IP=""
VENDOR=""
AGENT_PORT="8810"
INSTALL_ROOT="/opt/inferbench"
WORK_DIR="/var/lib/inferbench-agent"
KEEP_RELEASES="3"
MIN_FREE_MIB="2048"
ALLOW_NON_ROOT="0"
PYTHON_BIN=""
VERSION="$(date +%Y%m%d_%H%M%S)"
SCHEME="http"

require_arg() {
  if [[ $# -lt 2 || -z "$2" ]]; then
    echo "ERROR: $1 requires a non-empty value" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --control-url) require_arg "$1" "${2:-}"; CONTROL_URL="$2"; shift 2 ;;
    --token) require_arg "$1" "${2:-}"; CLUSTER_TOKEN="$2"; shift 2 ;;
    --kit-tar) require_arg "$1" "${2:-}"; KIT_TAR="$2"; shift 2 ;;
    --node-id) require_arg "$1" "${2:-}"; NODE_ID="$2"; shift 2 ;;
    --host-ip) require_arg "$1" "${2:-}"; HOST_IP="$2"; shift 2 ;;
    --vendor) require_arg "$1" "${2:-}"; VENDOR="$2"; shift 2 ;;
    --port) require_arg "$1" "${2:-}"; AGENT_PORT="$2"; shift 2 ;;
    --install-root) require_arg "$1" "${2:-}"; INSTALL_ROOT="$2"; shift 2 ;;
    --work-dir) require_arg "$1" "${2:-}"; WORK_DIR="$2"; shift 2 ;;
    --keep-releases) require_arg "$1" "${2:-}"; KEEP_RELEASES="$2"; shift 2 ;;
    --version) require_arg "$1" "${2:-}"; VERSION="$2"; shift 2 ;;
    --python-bin) require_arg "$1" "${2:-}"; PYTHON_BIN="$2"; shift 2 ;;
    --allow-non-root) ALLOW_NON_ROOT="1"; shift 1 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$CONTROL_URL" || -z "$CLUSTER_TOKEN" || -z "$KIT_TAR" ]]; then
  echo "ERROR: --control-url, --token, and --kit-tar are required" >&2
  exit 2
fi

if [[ "$ALLOW_NON_ROOT" != "1" && "${EUID:-$(id -u)}" -ne 0 ]]; then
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

# Port occupancy precheck (allow in-place upgrade when active inferbench-agent already owns this port)
PORT_IN_USE=0
if command -v ss >/dev/null 2>&1; then
  if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]${AGENT_PORT}$"; then
    PORT_IN_USE=1
  fi
elif command -v netstat >/dev/null 2>&1; then
  if netstat -ltn 2>/dev/null | awk 'NR>2 {print $4}' | grep -Eq "[:.]${AGENT_PORT}$"; then
    PORT_IN_USE=1
  fi
elif command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:"${AGENT_PORT}" -sTCP:LISTEN -P -n >/dev/null 2>&1; then
    PORT_IN_USE=1
  fi
fi
if [[ "$PORT_IN_USE" -eq 1 ]]; then
  UPGRADING_SAME_PORT=0
  if command -v systemctl >/dev/null 2>&1 \
    && systemctl is-active --quiet inferbench-agent.service 2>/dev/null \
    && [[ -f /etc/systemd/system/inferbench-agent.service ]] \
    && grep -Eq -- "--port[= ]+${AGENT_PORT}([[:space:]]|$)" /etc/systemd/system/inferbench-agent.service; then
    UPGRADING_SAME_PORT=1
  fi
  if [[ "$UPGRADING_SAME_PORT" -ne 1 ]]; then
    echo "ERROR: port ${AGENT_PORT} is already in use by another process" >&2
    exit 1
  fi
fi

if ! [[ "$KEEP_RELEASES" =~ ^[0-9]+$ ]] || (( KEEP_RELEASES < 1 )); then
  echo "ERROR: --keep-releases must be a positive integer, got: ${KEEP_RELEASES}" >&2
  exit 2
fi

for val in "$CONTROL_URL" "$CLUSTER_TOKEN" "$NODE_ID" "$HOST_IP" "$INSTALL_ROOT" "$WORK_DIR"; do
  if [[ "$val" == *$'\n'* || "$val" == *$'\r'* ]]; then
    echo "ERROR: newline characters are not permitted in bootstrap arguments" >&2
    exit 2
  fi
done

ARCH="$(uname -m)"
if [[ -z "$VENDOR" ]]; then
  if command -v npu-smi >/dev/null 2>&1 || [[ "$ARCH" == "aarch64" ]]; then
    VENDOR="ascend"
  else
    VENDOR="hygon"
  fi
fi
if [[ "$VENDOR" != "hygon" && "$VENDOR" != "ascend" ]]; then
  echo "ERROR: --vendor must be 'hygon' or 'ascend', got: ${VENDOR}" >&2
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

REL_DIR="${INSTALL_ROOT}/releases/${VERSION}"
CUR_LINK="${INSTALL_ROOT}/current"
PREV_TARGET=""
if [[ -L "$CUR_LINK" ]]; then
  PREV_TARGET="$(readlink -f "$CUR_LINK" || true)"
fi

BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-agent-backup.XXXXXX")"
ENV_DIR="/etc/inferbench"
ENV_FILE="${ENV_DIR}/agent.env"
UNIT_FILE="/etc/systemd/system/inferbench-agent.service"
HAD_ENV_FILE=0
HAD_UNIT_FILE=0
SYSTEMD_ACTIVE=0

cleanup_backup() {
  rm -rf "$BACKUP_DIR" 2>/dev/null || true
}
trap cleanup_backup EXIT

if [[ -f "$ENV_FILE" ]]; then
  cp -p "$ENV_FILE" "${BACKUP_DIR}/agent.env"
  HAD_ENV_FILE=1
fi
if [[ -f "$UNIT_FILE" ]]; then
  cp -p "$UNIT_FILE" "${BACKUP_DIR}/inferbench-agent.service"
  HAD_UNIT_FILE=1
fi

mkdir -p "$REL_DIR" "$WORK_DIR"
tar -xzf "$KIT_TAR" -C "$REL_DIR"

if [[ -n "$PYTHON_BIN" ]]; then
  if [[ ! -x "$PYTHON_BIN" ]]; then
    rm -rf "$REL_DIR"
    echo "ERROR: --python-bin is not executable: ${PYTHON_BIN}" >&2
    exit 1
  fi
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
if ! "$RUNTIME_PYTHON" -c 'import pathlib, sys, inferbench; rel = pathlib.Path(sys.argv[1]).resolve(); pkg = pathlib.Path(inferbench.__file__).resolve(); assert rel in pkg.parents and (rel / "pyproject.toml").is_file()' "$REL_DIR"; then
  rm -rf "$REL_DIR"
  echo "ERROR: kit is missing the standalone inferbench package metadata" >&2
  exit 1
fi
if ! "$RUNTIME_PYTHON" -c 'import fastapi, httpx, inferbench, psutil, pydantic, uvicorn'; then
  rm -rf "$REL_DIR"
  echo "ERROR: kit is missing required Python dependencies" >&2
  exit 1
fi
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  KIT_ARCH="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["arch"])' "${REL_DIR}/kit_manifest.json")"
  if [[ "$KIT_ARCH" != "$ARCH" ]]; then
    rm -rf "$REL_DIR"
    echo "ERROR: kit arch ${KIT_ARCH} does not match host ${ARCH}" >&2
    exit 1
  fi
  BUNDLED_TOOLS="$("$RUNTIME_PYTHON" -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1], encoding="utf-8")).get("bundled_external_tools", [])))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$BUNDLED_TOOLS" ]]; then
    REQUIRE_ARGS=()
    for tool in $BUNDLED_TOOLS; do
      REQUIRE_ARGS+=(--require "$tool")
    done
    if ! "$RUNTIME_PYTHON" -m inferbench.interfaces.cli.main toolchain status "${REQUIRE_ARGS[@]}" >/dev/null; then
      rm -rf "$REL_DIR"
      echo "ERROR: bundled external toolchain self-check failed" >&2
      exit 1
    fi
  fi
fi

ln -sfn "$REL_DIR" "${CUR_LINK}.next"
mv -Tf "${CUR_LINK}.next" "$CUR_LINK"

BIN_DIR="${INSTALL_ROOT}/bin"
mkdir -p "$BIN_DIR"
cat > "${BIN_DIR}/inferbench" <<EOF
#!/usr/bin/env bash
set -euo pipefail
CUR_DIR="${CUR_LINK}"
export PYTHONPATH="\${CUR_DIR}:\${CUR_DIR}/pydeps\${PYTHONPATH:+:\${PYTHONPATH}}"
exec "${RUNTIME_PYTHON_EXEC}" -m inferbench.interfaces.cli.main "\$@"
EOF
chmod 755 "${BIN_DIR}/inferbench"
if [[ -d /usr/local/bin && -w /usr/local/bin ]]; then
  ln -sfn "${BIN_DIR}/inferbench" /usr/local/bin/inferbench
fi

rollback() {
  echo "WARN: Health watchdog failed; rolling back release, env, and systemd unit..." >&2
  if [[ "$HAD_ENV_FILE" -eq 1 && -f "${BACKUP_DIR}/agent.env" ]]; then
    install -m 600 "${BACKUP_DIR}/agent.env" "$ENV_FILE"
  elif [[ "$HAD_ENV_FILE" -eq 0 ]]; then
    rm -f "$ENV_FILE"
  fi
  if [[ "$HAD_UNIT_FILE" -eq 1 && -f "${BACKUP_DIR}/inferbench-agent.service" ]]; then
    cp -p "${BACKUP_DIR}/inferbench-agent.service" "$UNIT_FILE"
  elif [[ "$HAD_UNIT_FILE" -eq 0 ]]; then
    rm -f "$UNIT_FILE"
  fi
  if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
    ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
    mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
    if [[ "$SYSTEMD_ACTIVE" -eq 1 ]]; then
      systemctl daemon-reload 2>/dev/null || true
      systemctl restart inferbench-agent.service 2>/dev/null || true
    fi
  else
    if [[ "$SYSTEMD_ACTIVE" -eq 1 ]]; then
      systemctl stop inferbench-agent.service 2>/dev/null || true
      systemctl disable inferbench-agent.service 2>/dev/null || true
      systemctl daemon-reload 2>/dev/null || true
    fi
    rm -f "$CUR_LINK"
    rm -rf "$REL_DIR"
  fi
  exit 1
}

mkdir -p "$ENV_DIR"
(
  umask 077
  ENV_TMP="${ENV_FILE}.tmp.$$"
  {
    printf 'INFERBENCH_CLUSTER_TOKEN=%s\n' "$CLUSTER_TOKEN"
    if [[ -n "$HOST_IP" ]]; then
      printf 'INFERBENCH_HOST_IP=%s\n' "$HOST_IP"
    fi
  } > "$ENV_TMP"
  chmod 600 "$ENV_TMP"
  mv -f "$ENV_TMP" "$ENV_FILE"
)

if command -v systemctl >/dev/null 2>&1 && [[ -f "${CUR_LINK}/deploy/systemd/inferbench-agent.service.tmpl" ]]; then
  "$RUNTIME_PYTHON" - "$CUR_LINK/deploy/systemd/inferbench-agent.service.tmpl" "$UNIT_FILE" \
    "$INSTALL_ROOT" "$NODE_ID" "$VENDOR" "$AGENT_PORT" "$CONTROL_URL" "$WORK_DIR" "$RUNTIME_PYTHON_EXEC" <<'PY'
import pathlib, sys
tmpl_path, out_path, install_root, node_id, vendor, agent_port, control_url, work_dir, python_bin = sys.argv[1:10]
text = pathlib.Path(tmpl_path).read_text(encoding="utf-8")
for k, v in (
    ("__INSTALL_ROOT__", install_root),
    ("__NODE_ID__", node_id),
    ("__VENDOR__", vendor),
    ("__AGENT_PORT__", agent_port),
    ("__CONTROL_URL__", control_url),
    ("__WORK_DIR__", work_dir),
    ("__PYTHON_BIN__", python_bin),
):
    text = text.replace(k, v)
pathlib.Path(out_path).write_text(text, encoding="utf-8")
PY
  systemctl daemon-reload
  systemctl enable inferbench-agent.service
  systemctl restart inferbench-agent.service
  SYSTEMD_ACTIVE=1
fi

if [[ "$SYSTEMD_ACTIVE" -eq 1 ]]; then
  # 60s health watchdog using bundled Python runtime (zero external curl dependency)
  HEALTH_OK=0
  HEALTH_ENDPOINT="${SCHEME}://127.0.0.1:${AGENT_PORT}/v1/health"
  for _ in $(seq 1 30); do
    if "$RUNTIME_PYTHON" - "$HEALTH_ENDPOINT" "$CLUSTER_TOKEN" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
url, token = sys.argv[1], sys.argv[2]
req = urllib.request.Request(
    url,
    headers={"X-Cluster-Token": token, "X-Protocol-Version": "1.0"},
    method="GET",
)
with urllib.request.urlopen(req, timeout=2.0) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    sys.exit(0 if resp.status == 200 and data.get("ok") else 1)
PY
    then
      HEALTH_OK=1
      break
    fi
    sleep 2
  done

  if [[ "$HEALTH_OK" -ne 1 ]]; then
    rollback
  fi
fi

# Prune older releases beyond KEEP_RELEASES while preserving current & newly activated release
if [[ -d "${INSTALL_ROOT}/releases" ]]; then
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

echo "OK: inferbench-agent (${ARCH}) active on ${NODE_ID}:${AGENT_PORT} -> ${REL_DIR}"
