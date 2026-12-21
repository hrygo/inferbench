#!/usr/bin/env bash
set -euo pipefail

# One-click offline installer for the Zone A Control Plane (e.g. NODE-0).
# Usage: bash install-control.sh --kit-tar <TAR_GZ> [--port 8800] [--token <TOKEN>]

KIT_TAR=""
CONTROL_PORT="8800"
CLUSTER_TOKEN=""
INSTALL_ROOT="/opt/inferbench"
STATE_DIR="/var/lib/inferbench"
DSH_GROUP=""
PYTHON_BIN=""
VERSION="$(date +%Y%m%d_%H%M%S)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kit-tar) KIT_TAR="$2"; shift 2 ;;
    --port) CONTROL_PORT="$2"; shift 2 ;;
    --token) CLUSTER_TOKEN="$2"; shift 2 ;;
    --install-root) INSTALL_ROOT="$2"; shift 2 ;;
    --state-dir) STATE_DIR="$2"; shift 2 ;;
    --dsh-group) DSH_GROUP="$2"; shift 2 ;;
    --python-bin)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "ERROR: --python-bin requires a non-empty value" >&2
        exit 2
      fi
      PYTHON_BIN="$2"
      shift 2
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar is required" >&2
  exit 2
fi

REL_DIR="${INSTALL_ROOT}/releases/${VERSION}"
CUR_LINK="${INSTALL_ROOT}/current"
PREV_TARGET=""
if [[ -L "$CUR_LINK" ]]; then
  PREV_TARGET="$(readlink -f "$CUR_LINK" || true)"
fi
mkdir -p "$REL_DIR" "$STATE_DIR"
tar -xzf "$KIT_TAR" -C "$REL_DIR"

if [[ -n "$PYTHON_BIN" ]]; then
  if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "ERROR: --python-bin is not executable: ${PYTHON_BIN}" >&2
    exit 1
  fi
  if ! "$PYTHON_BIN" -c 'import sys; assert sys.version_info[:2] == (3, 14), sys.version'; then
    echo "ERROR: --python-bin must be Python 3.14: ${PYTHON_BIN}" >&2
    exit 1
  fi
  RUNTIME_PYTHON="$PYTHON_BIN"
  RUNTIME_PYTHON_EXEC="$PYTHON_BIN"
else
  RUNTIME_PYTHON="${REL_DIR}/runtime/bin/python3"
  RUNTIME_PYTHON_EXEC="${CUR_LINK}/runtime/bin/python3"
  if [[ ! -x "$RUNTIME_PYTHON" ]]; then
    echo "ERROR: self-contained kit is missing runtime/bin/python3 (or pass --python-bin /path/to/python3.14)" >&2
    exit 1
  fi
fi
export PYTHONPATH="${REL_DIR}:${REL_DIR}/pydeps${PYTHONPATH:+:${PYTHONPATH}}"
if ! "$RUNTIME_PYTHON" -c 'import pathlib, sys, inferbench; rel = pathlib.Path(sys.argv[1]).resolve(); pkg = pathlib.Path(inferbench.__file__).resolve(); assert rel in pkg.parents and (rel / "pyproject.toml").is_file()' "$REL_DIR"; then
  echo "ERROR: kit is missing the standalone inferbench package metadata" >&2
  exit 1
fi
"$RUNTIME_PYTHON" -c 'import fastapi, httpx, inferbench, pydantic, uvicorn'

ENV_DIR="/etc/inferbench"
if [[ -z "$CLUSTER_TOKEN" && -f "${ENV_DIR}/control.env" ]]; then
  CLUSTER_TOKEN="$(awk -F= '/^INFERBENCH_CLUSTER_TOKEN=/{print substr($0, index($0, "=")+1); exit}' "${ENV_DIR}/control.env")"
fi
if [[ -z "$CLUSTER_TOKEN" ]]; then
  CLUSTER_TOKEN="$("$RUNTIME_PYTHON" -c 'import secrets; print(secrets.token_hex(24))')"
fi

if [[ -f "${REL_DIR}/kit_manifest.json" ]]; then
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
exec "${RUNTIME_PYTHON_EXEC}" -m inferbench.interfaces.cli.main "\$@"
EOF
chmod 755 "${BIN_DIR}/inferbench"
if [[ -d /usr/local/bin && -w /usr/local/bin ]]; then
  ln -sfn "${BIN_DIR}/inferbench" /usr/local/bin/inferbench
fi

rollback_control() {
  echo "WARN: Control plane health check failed; rolling back symlink..." >&2
  if [[ -n "$PREV_TARGET" && -d "$PREV_TARGET" ]]; then
    ln -sfn "$PREV_TARGET" "${CUR_LINK}.rollback"
    mv -Tf "${CUR_LINK}.rollback" "$CUR_LINK"
    systemctl restart inferbench-control.service 2>/dev/null || true
  fi
  exit 1
}

mkdir -p "$ENV_DIR"
cat > "${ENV_DIR}/control.env" <<EOF
INFERBENCH_CLUSTER_TOKEN=${CLUSTER_TOKEN}
EOF
chmod 600 "${ENV_DIR}/control.env"

SYSTEMD_ACTIVE=0
if command -v systemctl >/dev/null 2>&1 && [[ -f "${CUR_LINK}/deploy/systemd/inferbench-control.service.tmpl" ]]; then
  sed \
    -e "s|__INSTALL_ROOT__|${INSTALL_ROOT}|g" \
    -e "s|__STATE_DIR__|${STATE_DIR}|g" \
    -e "s|__CONTROL_PORT__|${CONTROL_PORT}|g" \
    -e "s|__PYTHON_BIN__|${RUNTIME_PYTHON_EXEC}|g" \
    "${CUR_LINK}/deploy/systemd/inferbench-control.service.tmpl" \
    > /etc/systemd/system/inferbench-control.service
  systemctl daemon-reload
  systemctl enable inferbench-control.service
  systemctl restart inferbench-control.service
  SYSTEMD_ACTIVE=1
fi

if [[ "$SYSTEMD_ACTIVE" -eq 1 ]]; then
  HEALTH_OK=0
  SCHEME="http"
  LOOPBACK="127.0.0.1"
  HEALTH_ENDPOINT="${SCHEME}://${LOOPBACK}:${CONTROL_PORT}/v1/health"
  for _ in $(seq 1 30); do
    if curl -fsS "$HEALTH_ENDPOINT" >/dev/null 2>&1; then
      HEALTH_OK=1
      break
    fi
    sleep 2
  done
  if [[ "$HEALTH_OK" -ne 1 ]]; then
    rollback_control
  fi
fi

HOST_FQDN="$(hostname -I 2>/dev/null | awk '{print $1}')"
CONTROL_URL="http://${HOST_FQDN:-localhost}:${CONTROL_PORT}"
cat > "${ENV_DIR}/dsh-client.env" <<EOF
PATH=${BIN_DIR}:\${PATH}
INFERBENCH_BIN=${BIN_DIR}/inferbench
INFERBENCH_CONTROL_URL=${CONTROL_URL}
INFERBENCH_CLUSTER_TOKEN=${CLUSTER_TOKEN}
INFERBENCH_SKILLS_DIR=${CUR_LINK}/.agents/skills
EOF
if [[ -z "$DSH_GROUP" ]]; then
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    DSH_GROUP="$(id -gn "${SUDO_USER}" 2>/dev/null || true)"
  elif getent group dsh >/dev/null 2>&1; then
    DSH_GROUP="dsh"
  fi
fi
if [[ -n "$DSH_GROUP" ]]; then
  chgrp "$DSH_GROUP" "${ENV_DIR}/dsh-client.env" 2>/dev/null || true
fi
chmod 640 "${ENV_DIR}/dsh-client.env"

if [[ -n "${DSH_SKILLS_TARGET:-}" ]]; then
  mkdir -p "$DSH_SKILLS_TARGET"
  for skill_dir in "${CUR_LINK}/.agents/skills"/inferbench-*; do
    [[ -d "$skill_dir" ]] || continue
    ln -sfn "$skill_dir" "${DSH_SKILLS_TARGET}/$(basename "$skill_dir")"
  done
fi

echo "OK: inferbench-control installed at ${CUR_LINK} (bin=${BIN_DIR}/inferbench, port=${CONTROL_PORT}, state=${STATE_DIR}, env=${ENV_DIR}/dsh-client.env)"
echo "Next steps:"
echo "  1. Readiness check : inferbench doctor"
echo "  2. Web UI          : ${CONTROL_URL}/"
echo "  3. Node bootstrap  : inferbench api bootstrap --kit-tar $(basename "$KIT_TAR") --node-id <NODE_ID> --host-ip <NODE_IP>"
