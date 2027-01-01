#!/usr/bin/env bash
# 02_prepare_vllm_dtk.sh — Prepare & verify DTK 26.10 vLLM + sglang-router runtime & persistent NVMe compile cache.
# Enforces DTK 26.10 ABI preservation:
#   - Never overwrites torch+dtk2610, triton, aiter, boltops, or numpy==1.26.4 (< 2.0)
#   - Installs optional offline helper wheels (e.g. sglang-router) ONLY with `pip install --no-deps --no-index`
#   - Initializes persistent NVMe JIT compilation cache directories (`vllm`, `triton`, `inductor`)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
WHEEL_DIR="${KIT_ROOT}/offline_wheels"

if [[ -f "${KIT_ROOT}/env.bw1100.local" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.local"
elif [[ -f "${KIT_ROOT}/env.bw1100.example" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.example"
fi

CACHE_ROOT="${CACHE_ROOT:-/data/nvme_cache/qwen4_dtk2610}"

usage() {
  cat <<'EOF'
Usage:
  02_prepare_vllm_dtk.sh <command>

Commands:
  init-cache          Initialize persistent NVMe compilation cache directories (vllm/triton/inductor)
  fetch-router-wheel  [Zone B Online] Pre-download sglang-router linux_x86_64 wheel into ./offline_wheels
  install-offline     [Zone A1 Container] Install missing sglang_router from ./offline_wheels with --no-deps
                      and verify numpy < 2.0 + DTK 26.10 ABI integrity
  verify-runtime      [Zone A1 Container] Run audit_bw1100_env.py full readiness audit
EOF
}

CMD="${1:-help}"

case "$CMD" in
  init-cache)
    mkdir -p "${CACHE_ROOT}/vllm" "${CACHE_ROOT}/triton" "${CACHE_ROOT}/inductor"
    chmod 755 "$CACHE_ROOT" "${CACHE_ROOT}/vllm" "${CACHE_ROOT}/triton" "${CACHE_ROOT}/inductor"
    echo "[vllm-dtk] Persistent compile cache initialized under ${CACHE_ROOT}"
    ls -ld "${CACHE_ROOT}"/*
    ;;
  fetch-router-wheel)
    mkdir -p "$WHEEL_DIR"
    echo "[vllm-dtk] Downloading sglang-router manylinux x86_64 wheels (cp312 & abi3) into ${WHEEL_DIR} ..."
    python3 -m pip download \
      --only-binary=:all: \
      --platform manylinux_2_28_x86_64 \
      --python-version 312 \
      --no-deps \
      -d "$WHEEL_DIR" \
      "sglang-router>=0.3.2"
    ls -lh "$WHEEL_DIR"
    ;;
  install-offline)
    if [[ -f /etc/profile.d/vendor.sh ]]; then
      # shellcheck disable=SC1091
      source /etc/profile.d/vendor.sh
    fi
    unset TRITON_HIP_CLANG_PATH
    if python3 -c "import sglang_router" >/dev/null 2>&1; then
      echo "[vllm-dtk] sglang_router already present in container; skipping install."
    else
      if ! compgen -G "${WHEEL_DIR}/sglang_router*.whl" >/dev/null; then
        echo "[vllm-dtk] ERROR: sglang_router missing and no wheel found in ${WHEEL_DIR}" >&2
        exit 1
      fi
      echo "[vllm-dtk] Installing sglang_router offline with --no-deps --no-index ..."
      python3 -m pip install --no-deps --no-index --find-links "$WHEEL_DIR" sglang-router
    fi
    python3 - <<'PY'
import numpy as np
major = int(np.__version__.split(".")[0])
assert major < 2, f"ABI VIOLATION: numpy {np.__version__} >= 2.0 detected inside DTK container!"
print(f"[vllm-dtk] ABI check OK: numpy={np.__version__} (< 2.0)")
PY
    ;;
  verify-runtime)
    python3 "${SCRIPT_DIR}/audit_bw1100_env.py" --mode full
    ;;
  *)
    usage
    exit 2
    ;;
esac
