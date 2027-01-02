#!/usr/bin/env bash
# Hygon BW1100 x Muse-Glimmer-1.5-30B (Multimodal +ViT + DFlash-2) Half-Node Golden Unit Launcher
# Dual-DTK Ready: DTK 26.10 (Python 3.12, SGLang 0.5.22+) Primary & DTK 26.04.1 (Python 3.10, SGLang 0.5.18/0.5.23) Compatible
# Topology: 1 NUMA Socket (4x BW1100 144GiB) = 2 x TP=2 Workers + 1 Offline cache_aware sglang-router
#
# Example Stage-1 Non-Speculative Smoke (Socket 0, GPUs 0-3):
#   SPEC_MODE=off HALF_TAG=A NUMA_NODE=0 GPU_PAIR_0=0,1 GPU_PAIR_1=2,3 ./start_half_node_multimodal.sh
# Example Stage-2 Full Multimodal + DFlash-2 Half-Node A (Socket 0, GPUs 0-3, Router :30010):
#   HALF_TAG=A NUMA_NODE=0 GPU_PAIR_0=0,1 GPU_PAIR_1=2,3 BASE_PORT=8100 ROUTER_PORT=30010 ./start_half_node_multimodal.sh
# Example Stage-2 Full Multimodal + DFlash-2 Half-Node B (Socket 1, GPUs 4-7, Router :30020):
#   HALF_TAG=B NUMA_NODE=1 GPU_PAIR_0=4,5 GPU_PAIR_1=6,7 BASE_PORT=8200 ROUTER_PORT=30020 ./start_half_node_multimodal.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HALF_TAG="${HALF_TAG:-A}"
MODEL_DIR="${MODEL_DIR:-<model-dir>/Muse-Glimmer-1.5-30B}"
DRAFT_DIR="${DRAFT_DIR:-<model-dir>/Muse-Glimmer-1.5-30B-assistant}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-Muse-Glimmer-1.5-30B}"
LOG_DIR="${LOG_DIR:-${SCRIPT_DIR}/logs_half_${HALF_TAG}}"
mkdir -p "$LOG_DIR"

NUMA_NODE="${NUMA_NODE:-0}"
GPU_PAIR_0="${GPU_PAIR_0:-0,1}"
GPU_PAIR_1="${GPU_PAIR_1:-2,3}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-30010}"

# Tunable Knobs & Tiered Bring-up / Emergency Escape Switches
SPEC_MODE="${SPEC_MODE:-dflash}"                        # dflash (default) | off (Stage-1 non-speculative smoke)
DRAFT_TOKENS="${DRAFT_TOKENS:-8}"                       # Wave 1: 16 vs 8
CHUNK_SIZE="${CHUNK_SIZE:-8192}"                        # Wave 2: 8192 vs 4096
MAX_RUNNING="${MAX_RUNNING:-16}"                        # Wave 3: 16 vs 24
MEM_FRAC="${MEM_FRAC:-0.84}"                            # Wave 3: 0.84 vs 0.86 (reserve >=14% for ViT + DFlash lazy Triton JIT)
CACHE_THRESH="${CACHE_THRESH:-0.55}"                    # Wave 4: 0.55 vs 0.40
CONTEXT_LEN="${CONTEXT_LEN:-131072}"                    # Default 128K steady-state (set 262144 for 256K long-context runs)
ATTN_BACKEND="${ATTN_BACKEND:-triton}"                  # Main attention backend on Hygon BW1100 (gfx938)
MM_ATTN_BACKEND="${MM_ATTN_BACKEND:-triton_attn}"       # O(N) VisionTritonAttention for 4K single/multi-image zero-OOM
DRAFT_ATTN_BACKEND="${DRAFT_ATTN_BACKEND:-triton}"      # Prevent non-SM100 flashinfer override (#60165)
DISABLE_CUDA_GRAPH="${DISABLE_CUDA_GRAPH:-0}"           # Escape hatch: set 1 if draft-verify graph capture hangs (#60165)
DISABLE_OVERLAP_SCHEDULE="${DISABLE_OVERLAP_SCHEDULE:-0}" # Escape hatch: set 1 if ROCm greedy verify stream stalls (#29347)
DISABLE_RADIX_CACHE="${DISABLE_RADIX_CACHE:-0}"         # Escape hatch: set 1 only for #24153 swa_lock_ref diagnostic isolation
CACHE_ROOT="${CACHE_ROOT:-/cache/muse_dtk2610}"
HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-900}"
DRY_RUN="${DRY_RUN:-0}"

if [[ "$GPU_PAIR_0" == "3,4" || "$GPU_PAIR_1" == "3,4" || "$GPU_PAIR_0" == "4,3" || "$GPU_PAIR_1" == "4,3" ]]; then
  echo "[Half-${HALF_TAG}] FATAL: Cross-socket GPU pair (${GPU_PAIR_0} / ${GPU_PAIR_1}) is forbidden." >&2
  exit 2
fi

if [[ "$MODEL_DIR" == *"<model-dir>"* ]] || [[ "$SPEC_MODE" == "dflash" && "$DRAFT_DIR" == *"<model-dir>"* ]]; then
  if [[ "$DRY_RUN" != "1" ]]; then
    echo "[Half-${HALF_TAG}] FATAL: Set MODEL_DIR and DRAFT_DIR to real checkpoint paths (or DRY_RUN=1)." >&2
    exit 2
  fi
fi

# --- Hygon BW1100 DTK 26.10 / 26.04.1 Hardened Runtime Environment ---
# 1. Prepend unpacked PR #59492 overlay ahead of /home/sglang/sglang-das/python if present
OVERLAY_PY="${SCRIPT_DIR}/engine_overlay/sglang-pr59492/python"
if [[ -d "${OVERLAY_PY}/sglang" ]]; then
  export PYTHONPATH="${OVERLAY_PY}${PYTHONPATH:+:${PYTHONPATH}}"
fi

# 2. DTK 26.10 vendor environment & COV6 protection: never let legacy COV5 clang wrapper or HTTP proxy leak
if [[ -f /etc/profile.d/vendor.sh ]]; then
  # shellcheck disable=SC1091
  source /etc/profile.d/vendor.sh
fi
unset TRITON_HIP_CLANG_PATH || true
unset USE_DCU_CUSTOM_ALLREDUCE || true
unset DCU_VISIBLE_DEVICES || true
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY || true

# Persistent NVMe Triton / TorchInductor JIT cache (falls back to local dir when /cache is unmounted)
if mkdir -p "${CACHE_ROOT}/triton" "${CACHE_ROOT}/inductor" 2>/dev/null; then
  export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${CACHE_ROOT}/triton}"
  export TORCHINDUCTOR_CACHE_DIR="${TORCHINDUCTOR_CACHE_DIR:-${CACHE_ROOT}/inductor}"
else
  mkdir -p "${LOG_DIR}/.jit_cache/triton" "${LOG_DIR}/.jit_cache/inductor"
  export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${LOG_DIR}/.jit_cache/triton}"
  export TORCHINDUCTOR_CACHE_DIR="${TORCHINDUCTOR_CACHE_DIR:-${LOG_DIR}/.jit_cache/inductor}"
fi

# 3. Offline air-gap protection (#29764 router 120s hang prevention) & long-connection keepalive
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
export TRANSFORMERS_OFFLINE="${TRANSFORMERS_OFFLINE:-1}"
export SGLANG_TIMEOUT_KEEP_ALIVE="${SGLANG_TIMEOUT_KEEP_ALIVE:-900}"

# 4. Hygon BW1100 + DFlash-2 + ViT stability & memory allocator guards
export TRITON_HIP_USE_ASYNC_COPY="${TRITON_HIP_USE_ASYNC_COPY:-0}"             # P0-3 (#60934): prevents Hygon BW DFlash-2 extend hang
export PYTORCH_HIP_ALLOC_CONF="${PYTORCH_HIP_ALLOC_CONF:-expandable_segments:True}" # Prevents long-prefill HIP allocator ratcheting (#36941)
export NCCL_GRAPH_MIXING_SUPPORT="${NCCL_GRAPH_MIXING_SUPPORT:-1}"
export NCCL_IB_DISABLE="${NCCL_IB_DISABLE:-1}"                                # Intra-node HSW 1-hop RCCL
export SGLANG_USE_AITER="${SGLANG_USE_AITER:-0}"                              # Prevents 0.85x silent mem_fraction shrinkage & gfx942-only ops
export SGLANG_ROCM_USE_AITER_MOE="${SGLANG_ROCM_USE_AITER_MOE:-0}"
export SGLANG_VIT_MAX_PATCHES="${SGLANG_VIT_MAX_PATCHES:-16384}"              # P1-1 (#55738): bounds uncached multi-image ViT activation spike

if [[ "$DISABLE_OVERLAP_SCHEDULE" == "1" ]]; then
  export SGLANG_DISABLE_OVERLAP_AFTER_PREFILL=1
fi

SPEC_JSON_ALGO="null"
SPEC_JSON_TOKENS=0
SPEC_JSON_BLOCK=0
if [[ "$SPEC_MODE" == "dflash" ]]; then
  SPEC_JSON_ALGO="\"DFLASH\""
  SPEC_JSON_TOKENS="${DRAFT_TOKENS}"
  SPEC_JSON_BLOCK=$((DRAFT_TOKENS - 1))
fi

cat > "${LOG_DIR}/active_profile.json" <<EOF
{
  "half_tag": "${HALF_TAG}",
  "numa_node": ${NUMA_NODE},
  "gpu_pair_0": "${GPU_PAIR_0}",
  "gpu_pair_1": "${GPU_PAIR_1}",
  "base_port": ${BASE_PORT},
  "router_port": ${ROUTER_PORT},
  "served_model_name": "${SERVED_MODEL_NAME}",
  "model_dir": "${MODEL_DIR}",
  "draft_dir": "${DRAFT_DIR}",
  "tp_size": 2,
  "spec_mode": "${SPEC_MODE}",
  "speculative_algorithm": ${SPEC_JSON_ALGO},
  "speculative_num_draft_tokens": ${SPEC_JSON_TOKENS},
  "speculative_block_size": ${SPEC_JSON_BLOCK},
  "attention_backend": "${ATTN_BACKEND}",
  "mm_attention_backend": "${MM_ATTN_BACKEND}",
  "draft_attention_backend": "${DRAFT_ATTN_BACKEND}",
  "chunked_prefill_size": ${CHUNK_SIZE},
  "max_running_requests": ${MAX_RUNNING},
  "cuda_graph_max_bs": ${MAX_RUNNING},
  "mem_fraction_static": ${MEM_FRAC},
  "router_cache_threshold": ${CACHE_THRESH},
  "context_length": ${CONTEXT_LEN},
  "triton_hip_use_async_copy": "${TRITON_HIP_USE_ASYNC_COPY}",
  "sglang_use_aiter": "${SGLANG_USE_AITER}",
  "disable_cuda_graph": ${DISABLE_CUDA_GRAPH},
  "disable_overlap_schedule": ${DISABLE_OVERLAP_SCHEDULE},
  "disable_radix_cache": ${DISABLE_RADIX_CACHE},
  "multimodal_vit_enabled": true
}
EOF

# 5. Capability-aware numactl probe (P0-6: prevents exit in K8s containers without CAP_SYS_NICE / set_mempolicy)
NUMACTL_PREFIX=()
if command -v numactl >/dev/null 2>&1; then
  if [[ "$DRY_RUN" == "1" ]] || numactl --cpunodebind="${NUMA_NODE}" --membind="${NUMA_NODE}" true >/dev/null 2>&1; then
    NUMACTL_PREFIX=(numactl --cpunodebind="${NUMA_NODE}" --membind="${NUMA_NODE}")
  elif numactl --cpunodebind="${NUMA_NODE}" true >/dev/null 2>&1; then
    echo "[Half-${HALF_TAG}] WARN: Container blocks set_mempolicy (--membind); falling back to numactl --cpunodebind=${NUMA_NODE}."
    NUMACTL_PREFIX=(numactl --cpunodebind="${NUMA_NODE}")
  else
    echo "[Half-${HALF_TAG}] WARN: numactl blocked by container seccomp; launching without numactl wrapper."
  fi
else
  echo "[Half-${HALF_TAG}] WARN: numactl not found; launching without explicit CPU/DRAM bind."
fi

SPEC_CLI_ARGS=()
if [[ "$SPEC_MODE" == "dflash" ]]; then
  SPEC_CLI_ARGS=(
    --speculative-algorithm DFLASH
    --speculative-draft-model-path "$DRAFT_DIR"
    --speculative-num-draft-tokens "$DRAFT_TOKENS"
    --speculative-draft-attention-backend "$DRAFT_ATTN_BACKEND"
  )
elif [[ "$SPEC_MODE" == "off" ]]; then
  echo "[Half-${HALF_TAG}] INFO: SPEC_MODE=off -> launching Stage-1 non-speculative TP=2 + ViT baseline."
else
  echo "[Half-${HALF_TAG}] FATAL: Unsupported SPEC_MODE=${SPEC_MODE} (expected dflash|off)" >&2
  exit 2
fi

EXTRA_SAFETY_ARGS=()
if [[ "$DISABLE_CUDA_GRAPH" == "1" ]]; then
  EXTRA_SAFETY_ARGS+=(--disable-cuda-graph)
fi
if [[ "$DISABLE_OVERLAP_SCHEDULE" == "1" ]]; then
  EXTRA_SAFETY_ARGS+=(--disable-overlap-schedule)
fi
if [[ "$DISABLE_RADIX_CACHE" == "1" ]]; then
  EXTRA_SAFETY_ARGS+=(--disable-radix-cache)
fi

echo "[Half-${HALF_TAG}] Starting 2xTP=2 multimodal workers on NUMA=${NUMA_NODE} (${GPU_PAIR_0} & ${GPU_PAIR_1}, mode=${SPEC_MODE})..."
for idx in 0 1; do
  PAIR=$([ "$idx" -eq 0 ] && echo "$GPU_PAIR_0" || echo "$GPU_PAIR_1")
  PORT=$((BASE_PORT + idx))
  CMD=(
    python3 -m sglang.launch_server
    --model-path "$MODEL_DIR"
    --served-model-name "$SERVED_MODEL_NAME"
    --tp 2
    "${SPEC_CLI_ARGS[@]:+${SPEC_CLI_ARGS[@]}}"
    --attention-backend "$ATTN_BACKEND"
    --mm-attention-backend "$MM_ATTN_BACKEND"
    --reasoning-parser muse
    --tool-call-parser muse
    --context-length "$CONTEXT_LEN"
    --mem-fraction-static "$MEM_FRAC"
    --kv-cache-dtype auto
    --chunked-prefill-size "$CHUNK_SIZE"
    --max-running-requests "$MAX_RUNNING"
    --cuda-graph-max-bs "$MAX_RUNNING"
    --disable-custom-all-reduce
    --disable-prefill-cuda-graph
    --enable-metrics
    "${EXTRA_SAFETY_ARGS[@]:+${EXTRA_SAFETY_ARGS[@]}}"
    --host 0.0.0.0
    --port "$PORT"
  )
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "[DRY-RUN][Half-${HALF_TAG}][w${idx}] HIP_VISIBLE_DEVICES=${PAIR} CUDA_VISIBLE_DEVICES=${PAIR} ${NUMACTL_PREFIX[*]:-} ${CMD[*]}"
  else
    HIP_VISIBLE_DEVICES="$PAIR" CUDA_VISIBLE_DEVICES="$PAIR" \
      "${NUMACTL_PREFIX[@]:+${NUMACTL_PREFIX[@]}}" "${CMD[@]}" \
      > "${LOG_DIR}/sglang_w${idx}_${PORT}.log" 2>&1 &
    echo $! > "${LOG_DIR}/sglang_w${idx}.pid"
  fi
done

ROUTER_CMD=(
  python3 -m sglang_router.launch_router
  --policy cache_aware
  --model-path "$MODEL_DIR"
  --tokenizer-path "$MODEL_DIR"
  --cache-threshold "$CACHE_THRESH"
  --balance-abs-threshold 3
  --balance-rel-threshold 1.5
  --host 0.0.0.0
  --port "$ROUTER_PORT"
  --worker-urls "http://127.0.0.1:${BASE_PORT}" "http://127.0.0.1:$((BASE_PORT + 1))"
)

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[DRY-RUN][Half-${HALF_TAG}][router] HF_HUB_OFFLINE=1 ${NUMACTL_PREFIX[*]:-} ${ROUTER_CMD[*]}"
  exit 0
fi

STEPS=$((HEALTH_TIMEOUT_SEC / 2))
for idx in 0 1; do
  PORT=$((BASE_PORT + idx))
  echo "[Half-${HALF_TAG}] Waiting for worker :${PORT}/health (up to ${HEALTH_TIMEOUT_SEC}s)..."
  READY=0
  for _ in $(seq 1 "$STEPS"); do
    if curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      READY=1
      break
    fi
    sleep 2
  done
  if [[ "$READY" != "1" ]]; then
    echo "[Half-${HALF_TAG}] ERROR: Worker :${PORT} failed readiness check. Tail of ${LOG_DIR}/sglang_w${idx}_${PORT}.log:" >&2
    tail -n 50 "${LOG_DIR}/sglang_w${idx}_${PORT}.log" >&2 || true
    echo "[Half-${HALF_TAG}] HINT: If stuck in 'Capture draft verify CUDA graph', retry with DISABLE_CUDA_GRAPH=1 or isolate with SPEC_MODE=off." >&2
    exit 1
  fi
  grep -E "KV full|SWA|max_total_num_tokens|Initialized DFLASH|triton_attn" "${LOG_DIR}/sglang_w${idx}_${PORT}.log" | tail -n 8 || true
done

echo "[Half-${HALF_TAG}] Starting air-gap cache-aware sglang-router on :${ROUTER_PORT} (cache_threshold=${CACHE_THRESH})..."
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  "${NUMACTL_PREFIX[@]:+${NUMACTL_PREFIX[@]}}" "${ROUTER_CMD[@]}" \
  > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &
echo $! > "${LOG_DIR}/router.pid"

ROUTER_READY=0
for _ in $(seq 1 30); do
  if curl -fsS --noproxy '*' "http://127.0.0.1:${ROUTER_PORT}/v1/models" >/dev/null 2>&1; then
    ROUTER_READY=1
    break
  fi
  sleep 1
done
if [[ "$ROUTER_READY" != "1" ]]; then
  echo "[Half-${HALF_TAG}] ERROR: Router :${ROUTER_PORT} failed readiness check. Tail of ${LOG_DIR}/router_${ROUTER_PORT}.log:" >&2
  tail -n 40 "${LOG_DIR}/router_${ROUTER_PORT}.log" >&2 || true
  exit 1
fi
curl -fsS --noproxy '*' "http://127.0.0.1:${ROUTER_PORT}/v1/models" | head -c 400
echo ""
echo "[Half-${HALF_TAG}] READY on http://127.0.0.1:${ROUTER_PORT} (served_model=${SERVED_MODEL_NAME}, profile: ${LOG_DIR}/active_profile.json)"
