#!/usr/bin/env bash
set -euo pipefail

# Single-line target-node bootstrap & atomic upgrade with 60s health watchdog + auto-rollback.
# Usage: bash bootstrap-agent.sh --control-url <URL> --token <TOKEN> --kit-tar <TAR_GZ> [--node-id <ID>] [--port 8810]

CONTROL_URL=""
CLUSTER_TOKEN=""
KIT_TAR=""
NODE_ID="$(hostname -s)"
HOST_IP=""
VENDOR=""
AGENT_PORT="8810"
INSTALL_ROOT="/opt/inferbench"
VERSION="$(date +%Y%m%d_%H%M%S)"
SCHEME="http"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --control-url) CONTROL_URL="$2"; shift 2 ;;
    --token) CLUSTER_TOKEN="$2"; shift 2 ;;
    --kit-tar) KIT_TAR="$2"; shift 2 ;;
    --node-id) NODE_ID="$2"; shift 2 ;;
    --host-ip) HOST_IP="$2"; shift 2 ;;
    --vendor) VENDOR="$2"; shift 2 ;;
    --port) AGENT_PORT="$2"; shift 2 ;;
    --install-root) INSTALL_ROOT="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$CONTROL_URL" || -z "$CLUSTER_TOKEN" || -z "$KIT_TAR" ]]; then
  echo "ERROR: --control-url, --token, and --kit-tar are required" >&2
  exit 2
fi

ARCH="$(uname -m)"
if [[ -z "$VENDOR" ]]; then
  if command -v npu-smi >/dev/null 2>&1 || [[ "$ARCH" == "aarch64" ]]; then
    VENDOR="ascend"
  else
    VENDOR="hygon"
  fi
fi
REL_DIR="${INSTALL_ROOT}/releases/${VERSION}"
CUR_LINK="${INSTALL_ROOT}/current"
PREV_TARGET=""
if [[ -L "$CUR_LINK" ]]; then
  PREV_TARGET="$(readlink -f "$CUR_LINK" || true)"
fi

mkdir -p "$REL_DIR"
tar -xzf "$KIT_TAR" -C "$REL_DIR"

RUNTIME_PYTHON="${REL_DIR}/runtime/bin/python3"
if [[ ! -x "$RUNTIME_PYTHON" ]]; then
  echo "ERROR: self-contained kit is missing runtime/bin/python3" >&2
  exit 1
fi
export PYTHONPATH="${REL_DIR}:${REL_DIR}/pydeps${PYTHONPATH:+:${PYTHONPATH}}"
if ! "$RUNTIME_PYTHON" -c 'import pathlib, sys, inferbench; rel = pathlib.Path(sys.argv[1]).resolve(); pkg = pathlib.Path(inferbench.__file__).resolve(); assert rel in pkg.parents and (rel / "inferbench" / "pyproject.toml").is_file()' "$REL_DIR"; then
  echo "ERROR: kit is missing the standalone inferbench package metadata" >&2
  exit 1
fi
"$RUNTIME_PYTHON" -c 'import fastapi, httpx, inferbench, psutil, pydantic, uvicorn'
if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
  KIT_ARCH="$("$RUNTIME_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["arch"])' "${REL_DIR}/kit_manifest.json")"
  if [[ "$KIT_ARCH" != "$ARCH" ]]; then
    echo "ERROR: kit arch ${KIT_ARCH} does not match host ${ARCH}" >&2
    exit 1
  fi
  BUNDLED_TOOLS="$("$RUNTIME_PYTHON" -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1], encoding="utf-8")).get("bundled_external_tools", [])))' "${REL_DIR}/kit_manifest.json")"
  if [[ -n "$BUNDLED_TOOLS" ]]; then
    REQUIRE_ARGS=()
    for tool in $BUNDLED_TOOLS; do
      REQUIRE_ARGS+=(--require "$tool")
    done
    "$RUNTIME_PYTHON" -m inferbench.interfaces.cli.main toolchain status "${REQUIRE_ARGS[@]}" >/dev/null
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
exec "\${CUR_DIR}/runtime/bin/python3" -m inferbench.interfaces.cli.main "\$@"
EOF
chmod 755 "${BIN_DIR}/inferbench"
if [[ -d /usr/local/bin && -w /usr/local/bin ]]; then
  ln -sfn "${BIN_DIR}/inferbench" /usr/local/bin/inferbench
fi

rollback() {
  echo "WARN: Health watchdog failed; rolling back symlink..." >&2
  if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
    ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
    mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
    systemctl restart inferbench-agent.service 2>/dev/null || true
  fi
  exit 1
}

ENV_DIR="/etc/inferbench"
mkdir -p "$ENV_DIR"
cat > "${ENV_DIR}/agent.env" <<EOF
INFERBENCH_CLUSTER_TOKEN=${CLUSTER_TOKEN}
EOF
if [[ -n "$HOST_IP" ]]; then
  echo "INFERBENCH_HOST_IP=${HOST_IP}" >> "${ENV_DIR}/agent.env"
fi
chmod 600 "${ENV_DIR}/agent.env"

if command -v systemctl >/dev/null 2>&1 && [[ -f "${CUR_LINK}/deploy/systemd/inferbench-agent.service.tmpl" ]]; then
  sed \
    -e "s|__INSTALL_ROOT__|${INSTALL_ROOT}|g" \
    -e "s|__NODE_ID__|${NODE_ID}|g" \
    -e "s|__VENDOR__|${VENDOR}|g" \
    -e "s|__AGENT_PORT__|${AGENT_PORT}|g" \
    -e "s|__CONTROL_URL__|${CONTROL_URL}|g" \
    "${CUR_LINK}/deploy/systemd/inferbench-agent.service.tmpl" \
    > /etc/systemd/system/inferbench-agent.service
  systemctl daemon-reload
  systemctl enable inferbench-agent.service
  systemctl restart inferbench-agent.service
fi

# 60s health watchdog
HEALTH_OK=0
HEALTH_ENDPOINT="${SCHEME}://127.0.0.1:${AGENT_PORT}/v1/health"
for _ in $(seq 1 30); do
  if curl -fsS -H "X-Cluster-Token: ${CLUSTER_TOKEN}" -H "X-Protocol-Version: 1.0" \
    "$HEALTH_ENDPOINT" >/dev/null 2>&1; then
    HEALTH_OK=1
    break
  fi
  sleep 2
done

if [[ "$HEALTH_OK" -ne 1 ]]; then
  rollback
fi

echo "OK: inferbench-agent (${ARCH}) active on ${NODE_ID}:${AGENT_PORT} -> ${REL_DIR}"
