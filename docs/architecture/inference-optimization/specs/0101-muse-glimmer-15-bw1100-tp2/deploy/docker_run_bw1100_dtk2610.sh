#!/usr/bin/env bash
# docker_run_bw1100_dtk2610.sh — Turnkey Docker/Nerdctl Container Launcher for Hygon BW1100
# Supports DTK 26.10 (Python 3.12, SGLang 0.5.22+) Primary & DTK 26.04.1 (Python 3.10, SGLang 0.5.18/0.5.23) Fallback.
#
# Enforces Hygon DTK 26.10 Container Redlines:
#   - Mounts /dev/kfd + /dev/mkfd (required for hy-smi power/perf telemetry) + /dev/dri
#   - Mounts ONLY /opt/hyhal (and /usr/local/hyhal if present); NEVER mounts host /opt/dtk over container DTK 26.10!
#   - Uses --ipc=host (providing >=64 GiB /dev/shm), --ulimit memlock=-1:-1, and `bash -lc` so /etc/profile.d/vendor.sh loads.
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

CONTAINER_NAME="${CONTAINER_NAME:-muse_glimmer_15_bw1100}"
MODEL_ROOT="${MODEL_ROOT:-/data/models/meta-models}"
IMAGE="${SGLANG_IMAGE:-hygon-sglang:muse-glimmer-15-dtk}"
RUNTIME="docker"
if ! command -v docker >/dev/null 2>&1 && command -v nerdctl >/dev/null 2>&1; then
  RUNTIME="nerdctl"
fi

if [[ ! -d "$MODEL_ROOT" ]]; then
  echo "[container] ERROR: MODEL_ROOT (${MODEL_ROOT}) does not exist on host." >&2
  exit 1
fi

DEV_MOUNTS=()
[[ -e /dev/kfd ]] && DEV_MOUNTS+=(--device=/dev/kfd)
[[ -e /dev/mkfd ]] && DEV_MOUNTS+=(--device=/dev/mkfd)
[[ -e /dev/dri ]] && DEV_MOUNTS+=(--device=/dev/dri)
[[ -d /opt/hyhal ]] && DEV_MOUNTS+=(-v /opt/hyhal:/opt/hyhal:ro)
[[ -d /usr/local/hyhal ]] && DEV_MOUNTS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)

echo "[container] Launching ${CONTAINER_NAME} from ${IMAGE} via ${RUNTIME} (MODEL_ROOT=${MODEL_ROOT}) ..."
"$RUNTIME" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
"$RUNTIME" run -d --name "$CONTAINER_NAME" \
  --privileged \
  --cap-add=SYS_PTRACE \
  --cap-add=SYS_NICE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ipc=host \
  --network host \
  "${DEV_MOUNTS[@]:+${DEV_MOUNTS[@]}}" \
  -v "${MODEL_ROOT}:/data/models/meta-models:ro" \
  -v "${KIT_ROOT}:/workspace/muse_kit" \
  "$IMAGE" bash -lc "sleep infinity"

echo "[container] Running in-container overlay & readiness check via bash -lc ..."
"$RUNTIME" exec "$CONTAINER_NAME" bash -lc \
  "cd /workspace/muse_kit && bash bin/02_prepare_sglang_dtk.sh apply-in-place && python3 bin/audit_bw1100_env.py --mode full"

cat <<EOF
[container] READY: ${CONTAINER_NAME}
Next commands (inside container via bash -lc):
  # 1. Stage-1 non-speculative smoke test (Socket 0):
  ${RUNTIME} exec -it ${CONTAINER_NAME} bash -lc "cd /workspace/muse_kit && MODEL_DIR=/data/models/meta-models/Muse-Glimmer-1.5-30B DRAFT_DIR=/data/models/meta-models/Muse-Glimmer-1.5-30B-assistant SPEC_MODE=off ./start_half_node_multimodal.sh"

  # 2. Full Half-Node A + Half-Node B (DFlash-2 + ViT + cache_aware Router):
  ${RUNTIME} exec -it ${CONTAINER_NAME} bash -lc "cd /workspace/muse_kit && MODEL_DIR=/data/models/meta-models/Muse-Glimmer-1.5-30B DRAFT_DIR=/data/models/meta-models/Muse-Glimmer-1.5-30B-assistant ./bin/03_half_node_ctl.sh start-both"
EOF
