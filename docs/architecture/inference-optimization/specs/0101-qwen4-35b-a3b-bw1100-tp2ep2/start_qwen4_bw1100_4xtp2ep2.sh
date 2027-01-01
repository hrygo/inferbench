#!/usr/bin/env bash
# start_qwen4_bw1100_4xtp2ep2.sh — Hardened Dual-Mode Launcher for Qwen4-35B-A3B on Hygon BW1100 (144GiB HBM3).
# Supports:
#   1. DEPLOY_MODE=half_node (2 x TP2+EP2 workers on 1 NUMA Socket + offline-hardened cache_aware sglang-router)
#   2. DEPLOY_MODE=full_node (4 x TP2+EP2 workers across Socket 0 & 1 + unified cache_aware sglang-router)
#   3. STAGE1_NO_MTP=1 non-speculative smoke isolation, COMPAT_VLLM_028=1 fallback, and DRY_RUN=1 audit mode.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/env.bw1100.local" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/env.bw1100.local"
elif [[ -f "${SCRIPT_DIR}/env.bw1100.example" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/env.bw1100.example"
fi

DEPLOY_MODE="${DEPLOY_MODE:-full_node}"   # full_node | half_node
HALF_TAG="${HALF_TAG:-A}"
MODEL_DIR="${MODEL_DIR:-/models/Qwen4-35B-A3B-channel-w8a8-slimquant}"
SERVED_NAME="${SERVED_NAME:-Qwen4-35B-A3B}"
CACHE_ROOT="${CACHE_ROOT:-/cache/qwen4_dtk2610}"
if [[ "$DEPLOY_MODE" == "half_node" ]]; then
  DEFAULT_LOG_DIR="${SCRIPT_DIR}/logs_half_${HALF_TAG}"
else
  DEFAULT_LOG_DIR="${SCRIPT_DIR}/logs_full_node"
fi
LOG_DIR="${LOG_DIR:-$DEFAULT_LOG_DIR}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-8000}"
LOCAL_SCHEME="${LOCAL_SCHEME:-http}"
LOCAL_HOST="${LOCAL_HOST:-127.0.0.1}"
DRY_RUN="${DRY_RUN:-0}"

# Tunable knobs (overridable per wave by bin/03_half_node_ctl.sh)
MTP_TOKENS="${MTP_TOKENS:-1}"
MTP_INDEX_SHARE="${MTP_INDEX_SHARE:-1}"
STAGE1_NO_MTP="${STAGE1_NO_MTP:-0}"
CHUNK_SIZE="${CHUNK_SIZE:-8192}"
MAX_SEQS="${MAX_SEQS:-32}"
GPU_UTIL="${GPU_UTIL:-0.88}"
CACHE_THRESH="${CACHE_THRESH:-0.55}"
CONTEXT_LEN="${CONTEXT_LEN:-262144}"
MM_CACHE_GB="${MM_CACHE_GB:-4}"
TEXT_ONLY="${TEXT_ONLY:-0}"
USE_RUST_FE="${USE_RUST_FE:-1}"
COMPAT_VLLM_028="${COMPAT_VLLM_028:-0}"
MTP_METHOD="${MTP_METHOD:-mtp}"

mkdir -p "$LOG_DIR"

# Load DTK 26.10 vendor environment & protect dual clang-18/clang-22 toolchain
if [[ -f /etc/profile.d/vendor.sh ]]; then
  # shellcheck disable=SC1091
  source /etc/profile.d/vendor.sh
fi
unset TRITON_HIP_CLANG_PATH
unset DCU_VISIBLE_DEVICES
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY

# Air-gap hardening (prevents sglang-router v0.3.2 120s /health Tokio thread starvation: sglang#29764)
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export VLLM_USE_MODELSCOPE=false
export VLLM_SERVER_DEV_MODE="${VLLM_SERVER_DEV_MODE:-1}"
export VLLM_ROCM_USE_AITER=1
export VLLM_HCU_QSA_BACKEND=boltops
export VLLM_USE_RUST_FRONTEND="$USE_RUST_FE"
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1

# Persistent NVMe JIT compile caches (falls back to local dir when CACHE_ROOT is unmounted/read-only)
if ! mkdir -p "${CACHE_ROOT}/vllm" "${CACHE_ROOT}/triton" "${CACHE_ROOT}/inductor" 2>/dev/null; then
  CACHE_ROOT="${LOG_DIR}/.jit_cache"
  mkdir -p "${CACHE_ROOT}/vllm" "${CACHE_ROOT}/triton" "${CACHE_ROOT}/inductor"
fi
export VLLM_CACHE_ROOT="${CACHE_ROOT}/vllm"
export TRITON_CACHE_DIR="${CACHE_ROOT}/triton"
export TORCHINDUCTOR_CACHE_DIR="${CACHE_ROOT}/inductor"

declare -a PAIRS=()
declare -a NUMAS=()
if [[ "$DEPLOY_MODE" == "half_node" ]]; then
  NUMA_NODE="${NUMA_NODE:-0}"
  PAIRS=("${GPU_PAIR_0:-0,1}" "${GPU_PAIR_1:-2,3}")
  NUMAS=("$NUMA_NODE" "$NUMA_NODE")
else
  PAIRS=("0,1" "2,3" "4,5" "6,7")
  NUMAS=("0"   "0"   "1"   "1")
fi

# Fatal guard: strictly forbid cross-socket GPU pair (3,4)
for pair in "${PAIRS[@]}"; do
  if [[ "$pair" == "3,4" || "$pair" == "4,3" ]]; then
    echo "[FATAL] Cross-socket GPU pair (${pair}) is strictly forbidden for TP2+EP2!" >&2
    exit 2
  fi
done

run_with_numa() {
  local node="$1"
  shift
  if command -v numactl >/dev/null 2>&1; then
    if numactl --cpunodebind="$node" --membind="$node" true >/dev/null 2>&1; then
      numactl --cpunodebind="$node" --membind="$node" "$@"
      return
    elif numactl --cpunodebind="$node" true >/dev/null 2>&1; then
      numactl --cpunodebind="$node" "$@"
      return
    fi
  fi
  "$@"
}

EFFECTIVE_MTP="$MTP_TOKENS"
if [[ "$STAGE1_NO_MTP" == "1" ]]; then
  EFFECTIVE_MTP="0"
fi

declare -a EXTRA_FLAGS=()
if [[ "$COMPAT_VLLM_028" != "1" ]]; then
  EXTRA_FLAGS+=(--attention-config.indexer_kv_dtype fp8 --use-replayssm)
fi
if [[ "$TEXT_ONLY" == "1" ]]; then
  EXTRA_FLAGS+=(--language-model-only)
else
  EXTRA_FLAGS+=(--mm-processor-cache-gb "$MM_CACHE_GB")
fi
if [[ "$EFFECTIVE_MTP" -gt 0 ]]; then
  if [[ "$MTP_INDEX_SHARE" == "1" && "$COMPAT_VLLM_028" != "1" ]]; then
    SPEC_JSON="{\"method\":\"${MTP_METHOD}\",\"num_speculative_tokens\":${EFFECTIVE_MTP},\"index_share_for_mtp_iteration\":true}"
  else
    SPEC_JSON="{\"method\":\"${MTP_METHOD}\",\"num_speculative_tokens\":${EFFECTIVE_MTP}}"
  fi
  EXTRA_FLAGS+=(--speculative-config "$SPEC_JSON")
fi

if [[ "$MAX_SEQS" -gt 32 ]]; then
  DECODE_GRAPH_SIZES="[1,2,4,8,12,16,24,32,${MAX_SEQS}]"
else
  DECODE_GRAPH_SIZES="[1,2,4,8,12,16,24,32]"
fi
COMPILATION_JSON="{\"cudagraph_mode\":\"FULL_DECODE_ONLY\",\"decode_cudagraph_capture_request_sizes\":${DECODE_GRAPH_SIZES}}"

cat > "${LOG_DIR}/active_profile.json" <<EOF
{
  "deploy_mode": "${DEPLOY_MODE}",
  "half_tag": "${HALF_TAG}",
  "model_dir": "${MODEL_DIR}",
  "served_model_name": "${SERVED_NAME}",
  "mtp_tokens": ${EFFECTIVE_MTP},
  "mtp_index_share": ${MTP_INDEX_SHARE},
  "stage1_no_mtp": ${STAGE1_NO_MTP},
  "chunk_size": ${CHUNK_SIZE},
  "max_num_seqs": ${MAX_SEQS},
  "decode_cudagraph_capture_request_sizes": ${DECODE_GRAPH_SIZES},
  "vllm_server_dev_mode": "${VLLM_SERVER_DEV_MODE}",
  "gpu_memory_utilization": ${GPU_UTIL},
  "router_cache_threshold": ${CACHE_THRESH},
  "text_only": ${TEXT_ONLY},
  "use_rust_frontend": ${USE_RUST_FE},
  "compat_vllm_028": ${COMPAT_VLLM_028},
  "base_port": ${BASE_PORT},
  "router_port": ${ROUTER_PORT}
}
EOF

declare -a WORKER_URLS=()
for idx in "${!PAIRS[@]}"; do
  PAIR="${PAIRS[$idx]}"
  NUMA="${NUMAS[$idx]}"
  PORT=$((BASE_PORT + idx))
  WORKER_URLS+=("${LOCAL_SCHEME}://${LOCAL_HOST}:${PORT}")
  echo "[Qwen4-${HALF_TAG}-W${idx}] GPUs=${PAIR} (NUMA=${NUMA}) -> :${PORT} (MTP=${EFFECTIVE_MTP}, chunk=${CHUNK_SIZE}, seqs=${MAX_SEQS}, util=${GPU_UTIL})"
  if [[ "$DRY_RUN" == "1" ]]; then
    continue
  fi
  HIP_VISIBLE_DEVICES="$PAIR" CUDA_VISIBLE_DEVICES="$PAIR" \
    run_with_numa "$NUMA" \
    vllm serve "$MODEL_DIR" \
      --served-model-name "$SERVED_NAME" \
      --host 0.0.0.0 \
      --port "$PORT" \
      --trust-remote-code \
      --tokenizer-mode qwen4 \
      --tensor-parallel-size 2 \
      --enable-expert-parallel \
      --attention-backend FLASH_ATTN \
      --moe-backend aiter \
      --kv-cache-dtype fp8_e4m3 \
      --engram-config '{"cpu_offload":false}' \
      --max-model-len "$CONTEXT_LEN" \
      --max-num-seqs "$MAX_SEQS" \
      --enable-chunked-prefill \
      --max-num-batched-tokens "$CHUNK_SIZE" \
      --gpu-memory-utilization "$GPU_UTIL" \
      --enable-prefix-caching \
      --prefix-match-unit 64 \
      --async-scheduling \
      --enable-auto-tool-choice \
      --tool-call-parser qwen4 \
      --reasoning-parser qwen4 \
      --compilation-config "$COMPILATION_JSON" \
      "${EXTRA_FLAGS[@]}" \
      > "${LOG_DIR}/vllm_w${idx}_${PORT}.log" 2>&1 &
  echo $! > "${LOG_DIR}/vllm_w${idx}.pid"
done

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[DRY_RUN] Validation passed. Profile written to ${LOG_DIR}/active_profile.json"
  exit 0
fi

# Allow up to 400 x 3s = 1200s on uncached cold AITER/Triton compile
for idx in "${!PAIRS[@]}"; do
  PORT=$((BASE_PORT + idx))
  WORKER_HEALTH="${LOCAL_SCHEME}://${LOCAL_HOST}:${PORT}/health"
  echo "[Qwen4-${HALF_TAG}-W${idx}] Waiting for ${WORKER_HEALTH} (up to 1200s for cold compile)..."
  for _ in $(seq 1 400); do
    if curl -fsS --noproxy '*' "$WORKER_HEALTH" >/dev/null 2>&1; then
      break
    fi
    sleep 3
  done
  curl -fsS --noproxy '*' "$WORKER_HEALTH" >/dev/null
  grep -E "KV cache size|aiter|boltops|cpu_offload|cudagraph" "${LOG_DIR}/vllm_w${idx}_${PORT}.log" | tail -n 6 || true
done

echo "[Router] Starting offline-hardened cache-aware sglang-router on :${ROUTER_PORT} (threshold=${CACHE_THRESH})..."
run_with_numa "${NUMAS[0]}" \
  python3 -m sglang_router.launch_router \
    --model-path "$MODEL_DIR" \
    --tokenizer-path "$MODEL_DIR" \
    --policy cache_aware \
    --cache-threshold "$CACHE_THRESH" \
    --balance-abs-threshold 3 \
    --balance-rel-threshold 1.5 \
    --host 0.0.0.0 \
    --port "$ROUTER_PORT" \
    --worker-urls "${WORKER_URLS[@]}" \
    > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &
echo $! > "${LOG_DIR}/router.pid"

ROUTER_MODELS_URL="${LOCAL_SCHEME}://${LOCAL_HOST}:${ROUTER_PORT}/v1/models"
for _ in $(seq 1 30); do
  if curl -fsS --noproxy '*' "$ROUTER_MODELS_URL" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS --noproxy '*' "$ROUTER_MODELS_URL" | head -c 400
echo ""
echo "[READY] Qwen4-35B-A3B (${DEPLOY_MODE}, tag=${HALF_TAG}) listening on :${ROUTER_PORT}"
