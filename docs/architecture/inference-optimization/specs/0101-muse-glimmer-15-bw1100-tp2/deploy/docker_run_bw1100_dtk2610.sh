#!/usr/bin/env bash
# docker_run_bw1100_dtk2610.sh — Least-Privilege Turnkey Docker/Nerdctl Launcher for Hygon BW1100
# Supports DTK 26.10 (Python 3.12, SGLang 0.5.22+) Primary & DTK 26.04.1 (Python 3.10, SGLang 0.5.18/0.5.23) Fallback.
#
# Enforces Hygon DTK 26.10 Container Redlines:
#   - Asserts /dev/kfd + /dev/mkfd character devices on host (set ALLOW_MISSING_MKFD=1 ONLY on legacy DTK 26.04.1 rock-6.3.30 hosts)
#   - Drops --privileged in favor of least-privilege --group-add video + SYS_PTRACE + SYS_NICE
#   - Mounts ONLY /opt/hyhal (and /usr/local/hyhal if present); NEVER mounts host /opt/dtk over container DTK 26.10!
#   - Mounts persistent NVMe Triton/TorchInductor compile cache + --ipc=host + `bash -lc`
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
HOST_CACHE_DIR="${HOST_CACHE_DIR:-/data/nvme_cache/muse_dtk2610}"
IMAGE="${SGLANG_IMAGE:-hygon-sglang:muse-glimmer-15-dtk}"
ALLOW_MISSING_MKFD="${ALLOW_MISSING_MKFD:-0}"
RUNTIME="docker"
if ! command -v docker >/dev/null 2>&1 && command -v nerdctl >/dev/null 2>&1; then
  RUNTIME="nerdctl"
fi

test -c /dev/kfd || { echo "[container] FATAL: /dev/kfd missing on host." >&2; exit 1; }
if ! test -c /dev/mkfd; then
  if [[ "$ALLOW_MISSING_MKFD" == "1" ]]; then
    echo "[container] WARN: /dev/mkfd missing (ALLOW_MISSING_MKFD=1 legacy DTK 26.04.1 mode; hy-smi power telemetry unavailable)." >&2
  else
    echo "[container] FATAL: /dev/mkfd missing on host (upgrade host driver >= rock-6.4.2-V2.1.0 for DTK 26.10, or set ALLOW_MISSING_MKFD=1 on legacy DTK 26.04.1)." >&2
    exit 1
  fi
fi

if [[ ! -d "$MODEL_ROOT" ]]; then
  echo "[container] ERROR: MODEL_ROOT (${MODEL_ROOT}) does not exist on host." >&2
  exit 1
fi
mkdir -p "$HOST_CACHE_DIR"

DEV_MOUNTS=(--device=/dev/kfd)
[[ -c /dev/mkfd ]] && DEV_MOUNTS+=(--device=/dev/mkfd)
[[ -e /dev/dri ]] && DEV_MOUNTS+=(--device=/dev/dri)
[[ -d /opt/hyhal ]] && DEV_MOUNTS+=(-v /opt/hyhal:/opt/hyhal:ro)
[[ -d /usr/local/hyhal ]] && DEV_MOUNTS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)

echo "[container] Launching ${CONTAINER_NAME} from ${IMAGE} via ${RUNTIME} (MODEL_ROOT=${MODEL_ROOT}, CACHE=${HOST_CACHE_DIR}) ..."
"$RUNTIME" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
"$RUNTIME" run -d --name "$CONTAINER_NAME" \
  --group-add video \
  --cap-add=SYS_PTRACE \
  --cap-add=SYS_NICE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ulimit stack=67108864:67108864 \
  --ipc=host \
  --network host \
  "${DEV_MOUNTS[@]}" \
  -v "${MODEL_ROOT}:/data/models/meta-models:ro" \
  -v "${HOST_CACHE_DIR}:/cache/muse_dtk2610" \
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
