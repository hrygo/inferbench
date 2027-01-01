#!/usr/bin/env bash
# Hygon BW1100 x Muse-Glimmer-1.5-30B (Multimodal +ViT + DFlash-2) Half-Node Golden Unit Launcher
# Topology: 1 NUMA Socket (4x BW1100 144GiB) = 2 x TP=2 Workers + 1 cache_aware sglang-router
# Example A (Socket 0, GPUs 0-3, Router :30010):
#   HALF_TAG=A NUMA_NODE=0 GPU_PAIR_0=0,1 GPU_PAIR_1=2,3 BASE_PORT=8100 ROUTER_PORT=30010 ./start_half_node_multimodal.sh
# Example B (Socket 1, GPUs 4-7, Router :30020):
#   HALF_TAG=B NUMA_NODE=1 GPU_PAIR_0=4,5 GPU_PAIR_1=6,7 BASE_PORT=8200 ROUTER_PORT=30020 ./start_half_node_multimodal.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HALF_TAG="${HALF_TAG:-A}"
MODEL_DIR="${MODEL_DIR:-<model-dir>/Muse-Glimmer-1.5-30B}"
DRAFT_DIR="${DRAFT_DIR:-<model-dir>/Muse-Glimmer-1.5-30B-assistant}"
LOG_DIR="${LOG_DIR:-${SCRIPT_DIR}/logs_half_${HALF_TAG}}"
mkdir -p "$LOG_DIR"

NUMA_NODE="${NUMA_NODE:-0}"
GPU_PAIR_0="${GPU_PAIR_0:-0,1}"
GPU_PAIR_1="${GPU_PAIR_1:-2,3}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-30010}"

DRAFT_TOKENS="${DRAFT_TOKENS:-8}"           # Wave 1: 16 vs 8
CHUNK_SIZE="${CHUNK_SIZE:-8192}"            # Wave 2: 8192 vs 4096
MAX_RUNNING="${MAX_RUNNING:-16}"            # Wave 3: 16 vs 24
MEM_FRAC="${MEM_FRAC:-0.84}"                # Wave 3: 0.84 vs 0.86 (never >0.86 with +ViT)
CACHE_THRESH="${CACHE_THRESH:-0.55}"        # Wave 4: 0.55 vs 0.40
CONTEXT_LEN="${CONTEXT_LEN:-262144}"        # Default 256K context window
HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-360}"
DRY_RUN="${DRY_RUN:-0}"

if [[ "$GPU_PAIR_0" == "3,4" || "$GPU_PAIR_1" == "3,4" || "$GPU_PAIR_0" == "4,3" || "$GPU_PAIR_1" == "4,3" ]]; then
  echo "[Half-${HALF_TAG}] FATAL: Cross-socket GPU pair (${GPU_PAIR_0} / ${GPU_PAIR_1}) is forbidden." >&2
  exit 2
fi

if [[ "$MODEL_DIR" == *"<model-dir>"* || "$DRAFT_DIR" == *"<model-dir>"* ]]; then
  if [[ "$DRY_RUN" != "1" ]]; then
    echo "[Half-${HALF_TAG}] FATAL: Set MODEL_DIR and DRAFT_DIR to real checkpoint paths (or DRY_RUN=1)." >&2
    exit 2
  fi
fi

export NCCL_GRAPH_MIXING_SUPPORT=1
unset USE_DCU_CUSTOM_ALLREDUCE || true

cat > "${LOG_DIR}/active_profile.json" <<EOF
{
  "half_tag": "${HALF_TAG}",
  "numa_node": ${NUMA_NODE},
  "gpu_pair_0": "${GPU_PAIR_0}",
  "gpu_pair_1": "${GPU_PAIR_1}",
  "base_port": ${BASE_PORT},
  "router_port": ${ROUTER_PORT},
  "model_dir": "${MODEL_DIR}",
  "draft_dir": "${DRAFT_DIR}",
  "tp_size": 2,
  "speculative_algorithm": "DFLASH",
  "speculative_num_draft_tokens": ${DRAFT_TOKENS},
  "speculative_block_size": $((DRAFT_TOKENS - 1)),
  "chunked_prefill_size": ${CHUNK_SIZE},
  "max_running_requests": ${MAX_RUNNING},
  "cuda_graph_max_bs": ${MAX_RUNNING},
  "mem_fraction_static": ${MEM_FRAC},
  "router_cache_threshold": ${CACHE_THRESH},
  "context_length": ${CONTEXT_LEN},
  "multimodal_vit_enabled": true
}
EOF

NUMACTL_PREFIX=()
if command -v numactl >/dev/null 2>&1; then
  NUMACTL_PREFIX=(numactl --cpunodebind="${NUMA_NODE}" --membind="${NUMA_NODE}")
else
  echo "[Half-${HALF_TAG}] WARN: numactl not found; launching without explicit CPU/DRAM bind."
fi

echo "[Half-${HALF_TAG}] Starting 2xTP=2 multimodal workers on NUMA=${NUMA_NODE} (${GPU_PAIR_0} & ${GPU_PAIR_1})..."
for idx in 0 1; do
  PAIR=$([ "$idx" -eq 0 ] && echo "$GPU_PAIR_0" || echo "$GPU_PAIR_1")
  PORT=$((BASE_PORT + idx))
  CMD=(
    python3 -m sglang.launch_server
    --model-path "$MODEL_DIR"
    --tp 2
    --speculative-algorithm DFLASH
    --speculative-draft-model-path "$DRAFT_DIR"
    --speculative-num-draft-tokens "$DRAFT_TOKENS"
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
    --host 0.0.0.0
    --port "$PORT"
  )
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "[DRY-RUN][Half-${HALF_TAG}][w${idx}] CUDA_VISIBLE_DEVICES=${PAIR} ${NUMACTL_PREFIX[*]:-} ${CMD[*]}"
  else
    CUDA_VISIBLE_DEVICES="$PAIR" "${NUMACTL_PREFIX[@]}" "${CMD[@]}" \
      > "${LOG_DIR}/sglang_w${idx}_${PORT}.log" 2>&1 &
    echo $! > "${LOG_DIR}/sglang_w${idx}.pid"
  fi
done

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[DRY-RUN][Half-${HALF_TAG}][router] ${NUMACTL_PREFIX[*]:-} python3 -m sglang_router.launch_router --policy cache_aware --cache-threshold ${CACHE_THRESH} --balance-abs-threshold 3 --balance-rel-threshold 1.5 --host 0.0.0.0 --port ${ROUTER_PORT} --worker-urls http://127.0.0.1:${BASE_PORT} http://127.0.0.1:$((BASE_PORT + 1))"
  exit 0
fi

STEPS=$((HEALTH_TIMEOUT_SEC / 2))
for idx in 0 1; do
  PORT=$((BASE_PORT + idx))
  echo "[Half-${HALF_TAG}] Waiting for worker :${PORT}/health (up to ${HEALTH_TIMEOUT_SEC}s)..."
  READY=0
  for _ in $(seq 1 "$STEPS"); do
    if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      READY=1
      break
    fi
    sleep 2
  done
  if [[ "$READY" != "1" ]]; then
    echo "[Half-${HALF_TAG}] ERROR: Worker :${PORT} failed readiness check. Tail of ${LOG_DIR}/sglang_w${idx}_${PORT}.log:" >&2
    tail -n 40 "${LOG_DIR}/sglang_w${idx}_${PORT}.log" >&2 || true
    exit 1
  fi
  grep -E "KV full|SWA|max_total_num_tokens|Disable DFLASH" "${LOG_DIR}/sglang_w${idx}_${PORT}.log" | tail -n 6 || true
done

echo "[Half-${HALF_TAG}] Starting cache-aware sglang-router on :${ROUTER_PORT} (cache_threshold=${CACHE_THRESH})..."
"${NUMACTL_PREFIX[@]}" python3 -m sglang_router.launch_router \
  --policy cache_aware \
  --cache-threshold "$CACHE_THRESH" \
  --balance-abs-threshold 3 \
  --balance-rel-threshold 1.5 \
  --host 0.0.0.0 \
  --port "$ROUTER_PORT" \
  --worker-urls "http://127.0.0.1:${BASE_PORT}" "http://127.0.0.1:$((BASE_PORT + 1))" \
  > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &
echo $! > "${LOG_DIR}/router.pid"

for _ in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${ROUTER_PORT}/v1/models" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS "http://127.0.0.1:${ROUTER_PORT}/v1/models" | head -c 400
echo ""
echo "[Half-${HALF_TAG}] READY on http://127.0.0.1:${ROUTER_PORT} (profile: ${LOG_DIR}/active_profile.json)"
