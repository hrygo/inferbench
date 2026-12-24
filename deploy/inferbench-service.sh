#!/usr/bin/env bash
set -euo pipefail

# Service controller installed as <install-root>/bin/inferbench-service.
# Usage: inferbench-service <control|agent> <start|stop|restart|status|logs> [line-count]

usage() {
  cat <<'EOF'
Usage: inferbench-service <control|agent> <start|stop|restart|status|logs> [line-count]

Manages the InferBench service with systemd when the installer selected it, or with a
detached process supervisor (pid file + append-only log) in containers and other
environments without systemd.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

if [[ $# -lt 2 ]]; then
  usage >&2
  exit 2
fi

SERVICE="$1"
ACTION="$2"
LINES="${3:-100}"
case "$SERVICE" in
  control|agent) ;;
  *) echo "ERROR: service must be 'control' or 'agent', got: ${SERVICE}" >&2; exit 2 ;;
esac

SOURCE_PATH="${BASH_SOURCE[0]}"
while [[ -L "$SOURCE_PATH" ]]; do
  SOURCE_DIR="$(cd -- "$(dirname -- "$SOURCE_PATH")" && pwd -P)"
  SOURCE_PATH="$(readlink "$SOURCE_PATH")"
  [[ "$SOURCE_PATH" == /* ]] || SOURCE_PATH="${SOURCE_DIR}/${SOURCE_PATH}"
done
SCRIPT_DIR="$(cd -- "$(dirname -- "$SOURCE_PATH")" && pwd -P)"
INSTALL_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
RUN_DIR="${INSTALL_ROOT}/run"
LOG_DIR="${INSTALL_ROOT}/logs"
PID_FILE="${RUN_DIR}/inferbench-${SERVICE}.pid"
MODE_FILE="${RUN_DIR}/inferbench-${SERVICE}.manager"
ENV_PATH_FILE="${RUN_DIR}/inferbench-${SERVICE}.env-path"
LOG_FILE="${LOG_DIR}/inferbench-${SERVICE}.log"
UNIT="inferbench-${SERVICE}.service"

if [[ ! -f "$MODE_FILE" ]]; then
  echo "ERROR: ${SERVICE} is not installed under ${INSTALL_ROOT} (missing ${MODE_FILE})" >&2
  exit 1
fi
MANAGER="$(head -n 1 "$MODE_FILE")"

if [[ "$MANAGER" == "systemd" ]]; then
  case "$ACTION" in
    start|stop|restart)
      systemctl "$ACTION" "$UNIT"
      ;;
    status)
      systemctl --no-pager --full status "$UNIT"
      ;;
    logs)
      if ! [[ "$LINES" =~ ^[0-9]+$ ]]; then
        echo "ERROR: line-count must be a non-negative integer" >&2
        exit 2
      fi
      journalctl -u "$UNIT" -n "$LINES" --no-pager
      ;;
    *) echo "ERROR: unsupported action: ${ACTION}" >&2; usage >&2; exit 2 ;;
  esac
  exit 0
fi

if [[ "$MANAGER" != "process" ]]; then
  echo "ERROR: unsupported service manager '${MANAGER}' in ${MODE_FILE}" >&2
  exit 1
fi

if [[ ! -f "$ENV_PATH_FILE" ]]; then
  echo "ERROR: missing environment path metadata for ${SERVICE}: ${ENV_PATH_FILE}" >&2
  exit 1
fi
IFS= read -r ENV_FILE < "$ENV_PATH_FILE"

read_pid() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(head -n 1 "$PID_FILE" 2>/dev/null || true)"
    if [[ "$pid" =~ ^[0-9]+$ ]]; then
      printf '%s' "$pid"
    fi
  fi
}

is_running() {
  local pid
  pid="$(read_pid)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || return 1
  local state=""
  if [[ -r "/proc/${pid}/stat" ]]; then
    state="$(awk '{print $3}' "/proc/${pid}/stat" 2>/dev/null || true)"
  elif command -v ps >/dev/null 2>&1; then
    state="$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
  fi
  [[ -z "$state" || "$state" != Z* ]]
}

stop_process() {
  if ! is_running; then
    rm -f "$PID_FILE"
    return 0
  fi
  local pid
  pid="$(read_pid)"
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 30); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      return 0
    fi
    sleep 0.2
  done
  kill -9 "$pid" 2>/dev/null || true
  rm -f "$PID_FILE"
}

start_process() {
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: environment file not found: ${ENV_FILE}" >&2
    return 1
  fi
  if is_running; then
    echo "${SERVICE} already running (pid $(read_pid))"
    return 0
  fi
  rm -f "$PID_FILE"
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  if [[ -f "$LOG_FILE" ]] && [[ "$(wc -c < "$LOG_FILE")" -gt 20971520 ]]; then
    mv -f "$LOG_FILE" "${LOG_FILE}.1"
  fi
  (
    cd "${INSTALL_ROOT}/current"
    set -a
    # shellcheck disable=SC1090 - installer-generated KEY="VALUE" file.
    source "$ENV_FILE"
    set +a
    # Never leak inherited upgrade locks or other non-stdio descriptors into
    # the restarted daemon.  Python's flock/FD paths use O_CLOEXEC, but a
    # process-mode restart still inspects the parent descriptor table.
    for fd_path in /proc/self/fd/*; do
      fd="${fd_path##*/}"
      if [[ "$fd" =~ ^[0-9]+$ ]] && (( fd > 2 )); then
        eval "exec ${fd}>&-" 2>/dev/null || true
      fi
    done
    nohup "${INSTALL_ROOT}/bin/inferbench" "$SERVICE" \
      >> "$LOG_FILE" 2>&1 < /dev/null &
    child_pid="$!"
    printf '%s\n' "$child_pid" > "$PID_FILE"
  )
  sleep 0.2
  if ! is_running; then
    echo "ERROR: ${SERVICE} exited during startup; recent log output:" >&2
    tail -n 40 "$LOG_FILE" >&2 || true
    return 1
  fi
  echo "${SERVICE} started (pid $(read_pid), log=${LOG_FILE})"
}

case "$ACTION" in
  start)
    start_process
    ;;
  stop)
    stop_process
    ;;
  restart)
    stop_process
    start_process
    ;;
  status)
    if is_running; then
      echo "${SERVICE} is running (pid $(read_pid), manager=process, log=${LOG_FILE})"
    else
      echo "${SERVICE} is stopped (manager=process)"
      exit 3
    fi
    ;;
  logs)
    if ! [[ "$LINES" =~ ^[0-9]+$ ]]; then
      echo "ERROR: line-count must be a non-negative integer" >&2
      exit 2
    fi
    tail -n "$LINES" "$LOG_FILE"
    ;;
  *)
    echo "ERROR: unsupported action: ${ACTION}" >&2
    usage >&2
    exit 2
    ;;
esac
