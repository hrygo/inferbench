#!/usr/bin/env bash
# docker_run_bw1100_dtk2610.sh — Launch hardened DTK 26.10 container for Qwen4-35B-A3B on Hygon BW1100.
# Enforces all 7 DTK 26.10 container redlines:
#   1. Asserts /dev/kfd + /dev/mkfd character devices on host (rock >= 6.4.2-V2.1.0)
#   2. Mounts ONLY /opt/hyhal:ro (NEVER host /opt/dtk!)
#   3. Passes --device=/dev/kfd --device=/dev/mkfd --device=/dev/dri --group-add video
#   4. Uses --ipc=host + SYS_NICE + unlimited memlock
#   5. Mounts persistent NVMe compile cache (/cache/qwen4_dtk2610) to avoid 15-min cold recompiles
#   6. Launches via `bash -lc` to initialize /etc/profile.d/vendor.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -f "${KIT_ROOT}/env.bw1100.local" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.local"
elif [[ -f "${KIT_ROOT}/env.bw1100.example" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.example"
fi

RUNTIME_BIN="${RUNTIME_BIN:-docker}"
IMAGE="${VLLM_IMAGE:-hygon-vllm:0.33.0-ubuntu22.04-dtk2610-py3.12}"
CONTAINER_NAME="${CONTAINER_NAME:-qwen4_35b_a3b_bw1100}"
HOST_MODEL_DIR="${MODEL_DIR:-/data/models/Qwen4-35B-A3B-channel-w8a8-slimquant}"
HOST_CACHE_DIR="${CACHE_ROOT:-/data/nvme_cache/qwen4_dtk2610}"
DRY_RUN="${DRY_RUN:-0}"

if [[ "$DRY_RUN" != "1" ]]; then
  test -c /dev/kfd  || { echo "[FATAL] /dev/kfd missing on host" >&2; exit 1; }
  test -c /dev/mkfd || { echo "[FATAL] /dev/mkfd missing on host (upgrade rock >= 6.4.2-V2.1.0)" >&2; exit 1; }
  test -d /opt/hyhal || { echo "[FATAL] /opt/hyhal missing on host" >&2; exit 1; }
  mkdir -p "$HOST_CACHE_DIR"
fi

CMD=(
  "$RUNTIME_BIN" run -d
  --name "$CONTAINER_NAME"
  --network=host
  --ipc=host
  --device=/dev/kfd
  --device=/dev/mkfd
  --device=/dev/dri
  --group-add video
  --cap-add=SYS_PTRACE
  --cap-add=SYS_NICE
  --security-opt seccomp=unconfined
  --ulimit memlock=-1:-1
  --ulimit stack=67108864:67108864
  -v /opt/hyhal:/opt/hyhal:ro
  -v "${HOST_MODEL_DIR}:/models/Qwen4-35B-A3B-channel-w8a8-slimquant:ro"
  -v "${HOST_CACHE_DIR}:/cache/qwen4_dtk2610"
  -v "${KIT_ROOT}:/workspace/qwen4_kit"
  -w /workspace/qwen4_kit
  "$IMAGE"
  bash -lc "sleep infinity"
)

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[DRY-RUN] ${CMD[*]}"
  exit 0
fi

if "$RUNTIME_BIN" ps -a --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
  echo "[docker] Removing existing container ${CONTAINER_NAME} ..."
  "$RUNTIME_BIN" rm -f "$CONTAINER_NAME" >/dev/null
fi

"${CMD[@]}"
echo "[docker] Container ${CONTAINER_NAME} started. Next step:"
echo "  ${RUNTIME_BIN} exec -it ${CONTAINER_NAME} bash -lc 'cd /workspace/qwen4_kit && python3 ./bin/audit_bw1100_env.py'"
