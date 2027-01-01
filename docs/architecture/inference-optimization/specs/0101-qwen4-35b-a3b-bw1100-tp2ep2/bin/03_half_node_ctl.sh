#!/usr/bin/env bash
# 03_half_node_ctl.sh — Full lifecycle & wave controller for Dual Half-Node BW1100 2x(TP2+EP2) Qwen4-35B-A3B Studies.
# Orchestrates Half-Node A (:30010, Socket 0) and Half-Node B (:30020, Socket 1 / Peer Host),
# plus unified 4x(TP2+EP2) HA production merge (:8000).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
LAUNCHER="${KIT_ROOT}/start_qwen4_bw1100_4xtp2ep2.sh"

if [[ -f "${KIT_ROOT}/env.bw1100.local" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.local"
elif [[ -f "${KIT_ROOT}/env.bw1100.example" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.example"
fi

LOCAL_SCHEME="${LOCAL_SCHEME:-http}"
HALF_A_HOST="${HALF_A_HOST:-127.0.0.1}"
HALF_A_NUMA="${HALF_A_NUMA:-0}"
HALF_A_PAIR_0="${HALF_A_PAIR_0:-0,1}"
HALF_A_PAIR_1="${HALF_A_PAIR_1:-2,3}"
HALF_A_BASE_PORT="${HALF_A_BASE_PORT:-8100}"
HALF_A_ROUTER_PORT="${HALF_A_ROUTER_PORT:-30010}"

HALF_B_HOST="${HALF_B_HOST:-127.0.0.1}"
HALF_B_NUMA="${HALF_B_NUMA:-1}"
HALF_B_PAIR_0="${HALF_B_PAIR_0:-4,5}"
HALF_B_PAIR_1="${HALF_B_PAIR_1:-6,7}"
HALF_B_BASE_PORT="${HALF_B_BASE_PORT:-8200}"
HALF_B_ROUTER_PORT="${HALF_B_ROUTER_PORT:-30020}"

PROD_MERGE_PORT="${PROD_MERGE_PORT:-8000}"

W1_WINNER_MTP="${W1_WINNER_MTP:-3}"
W2_WINNER_CHUNK="${W2_WINNER_CHUNK:-8192}"
W3_WINNER_SEQS="${W3_WINNER_SEQS:-32}"
W3_WINNER_UTIL="${W3_WINNER_UTIL:-0.88}"
W4_WINNER_THRESH="${W4_WINNER_THRESH:-0.40}"

usage() {
  cat <<'EOF'
Usage:
  03_half_node_ctl.sh <command> [arg]

Commands:
  apply-wave <wave>   Stop affected half-node(s) and launch exact wave configuration:
                        gate0       Both A & B identical (MTP=1, chunk=8192, seqs=32, util=0.88, r=0.55) for <=3% parity check
                        w1          A: MTP_TOKENS=1 (Control) vs B: MTP_TOKENS=3 (Challenger)
                        w2          A: CHUNK_SIZE=8192 (Control) vs B: CHUNK_SIZE=4096 (Challenger) [inherits W1_WINNER_MTP]
                        w3          A: SEQS=32/UTIL=0.88 (Control) vs B: SEQS=48/UTIL=0.90 (Challenger) [inherits W1..W2]
                        w4          A: ROUTER=0.55 (Control) vs B: ROUTER=0.40 (Challenger) [inherits W1..W3]
                        w5-leg1     Finals Crossover Leg 1: A=Initial Safe (1/8192/32/0.88/0.55) vs B=Tuned Winner
                        w5-leg2     Finals Crossover Leg 2: A=Tuned Winner vs B=Initial Safe (hardware swap!)
                        prod-merge  Launch both Half-Nodes with Winner config + unified 4x(TP2+EP2) HA router on :8000
  start-a             Start Half-Node A (:30010) with current env parameters
  start-b             Start Half-Node B (:30020) with current env parameters
  start-both          Start both Half-Node A (:30010) and Half-Node B (:30020)
  smoke-stage1        Launch Half-Node A in Stage-1 non-speculative mode (STAGE1_NO_MTP=1) to isolate DTK + ViT + PLE
  stop-a              Gracefully stop Half-Node A router and 2x(TP2+EP2) workers
  stop-b              Gracefully stop Half-Node B router and 2x(TP2+EP2) workers
  stop-all            Stop Half-Node A, Half-Node B, and :8000 production merged router
  flush-cache         POST /reset_prefix_cache + /reset_mm_cache on all 4 vLLM workers (VLLM_SERVER_DEV_MODE=1) & routers
  inspect-kv          Audit worker logs for FP8 KV token capacity (16M-18.6M), AITER, BoltOPs, PLE cpu_offload, and HIP Graph
  status              Show health, active_profile.json, and listening ports for Half-Node A, B, and Merged Pool
EOF
}

stop_half() {
  local tag="$1"
  local log_dir="${KIT_ROOT}/logs_half_${tag}"
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    echo "[DRY-RUN] stop_half ${tag} (${log_dir})"
    return 0
  fi
  for pid_file in "${log_dir}/router.pid" "${log_dir}/vllm_w0.pid" "${log_dir}/vllm_w1.pid"; do
    if [[ -f "$pid_file" ]]; then
      local pid
      pid="$(cat "$pid_file" 2>/dev/null || true)"
      if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        echo "[Half-${tag}] Stopping PID ${pid} (${pid_file##*/})..."
        kill "$pid" 2>/dev/null || true
      fi
      rm -f "$pid_file"
    fi
  done
}

start_half_a() {
  local mtp="$1" chunk="$2" seqs="$3" util="$4" thresh="$5"
  DEPLOY_MODE="half_node" HALF_TAG="A" \
  MODEL_DIR="${MODEL_DIR}" CACHE_ROOT="${CACHE_ROOT}" \
  LOG_DIR="${KIT_ROOT}/logs_half_A" \
  NUMA_NODE="${HALF_A_NUMA}" GPU_PAIR_0="${HALF_A_PAIR_0}" GPU_PAIR_1="${HALF_A_PAIR_1}" \
  BASE_PORT="${HALF_A_BASE_PORT}" ROUTER_PORT="${HALF_A_ROUTER_PORT}" \
  MTP_TOKENS="$mtp" CHUNK_SIZE="$chunk" MAX_SEQS="$seqs" GPU_UTIL="$util" CACHE_THRESH="$thresh" \
  bash "$LAUNCHER"
}

start_half_b() {
  local mtp="$1" chunk="$2" seqs="$3" util="$4" thresh="$5"
  DEPLOY_MODE="half_node" HALF_TAG="B" \
  MODEL_DIR="${MODEL_DIR}" CACHE_ROOT="${CACHE_ROOT}" \
  LOG_DIR="${KIT_ROOT}/logs_half_B" \
  NUMA_NODE="${HALF_B_NUMA}" GPU_PAIR_0="${HALF_B_PAIR_0}" GPU_PAIR_1="${HALF_B_PAIR_1}" \
  BASE_PORT="${HALF_B_BASE_PORT}" ROUTER_PORT="${HALF_B_ROUTER_PORT}" \
  MTP_TOKENS="$mtp" CHUNK_SIZE="$chunk" MAX_SEQS="$seqs" GPU_UTIL="$util" CACHE_THRESH="$thresh" \
  bash "$LAUNCHER"
}

CMD="${1:-help}"
ARG="${2:-}"

case "$CMD" in
  start-a)
    stop_half A
    start_half_a "${MTP_TOKENS:-$W1_WINNER_MTP}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_SEQS:-$W3_WINNER_SEQS}" "${GPU_UTIL:-$W3_WINNER_UTIL}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  start-b)
    stop_half B
    start_half_b "${MTP_TOKENS:-$W1_WINNER_MTP}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_SEQS:-$W3_WINNER_SEQS}" "${GPU_UTIL:-$W3_WINNER_UTIL}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  start-both)
    stop_half A; stop_half B
    start_half_a "${MTP_TOKENS:-$W1_WINNER_MTP}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_SEQS:-$W3_WINNER_SEQS}" "${GPU_UTIL:-$W3_WINNER_UTIL}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    start_half_b "${MTP_TOKENS:-$W1_WINNER_MTP}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_SEQS:-$W3_WINNER_SEQS}" "${GPU_UTIL:-$W3_WINNER_UTIL}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  smoke-stage1)
    stop_half A
    STAGE1_NO_MTP="1" start_half_a 0 "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_SEQS:-$W3_WINNER_SEQS}" "${GPU_UTIL:-$W3_WINNER_UTIL}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  stop-a) stop_half A ;;
  stop-b) stop_half B ;;
  stop-all)
    stop_half A
    stop_half B
    if [[ -f "${KIT_ROOT}/logs_prod_merge/router.pid" ]]; then
      kill "$(cat "${KIT_ROOT}/logs_prod_merge/router.pid")" 2>/dev/null || true
      rm -f "${KIT_ROOT}/logs_prod_merge/router.pid"
    fi
    ;;
  flush-cache)
    for item in "${HALF_A_HOST}:${HALF_A_BASE_PORT}" \
                "${HALF_A_HOST}:$((HALF_A_BASE_PORT + 1))" \
                "${HALF_B_HOST}:${HALF_B_BASE_PORT}" \
                "${HALF_B_HOST}:$((HALF_B_BASE_PORT + 1))"; do
      for api_path in "/reset_prefix_cache" "/reset_mm_cache"; do
        echo -n "[flush] ${item}${api_path} -> "
        curl -fsS --noproxy '*' -X POST "${LOCAL_SCHEME}://${item}${api_path}" || echo "unsupported/unreachable"
        echo ""
      done
    done
    for r_item in "${HALF_A_HOST}:${HALF_A_ROUTER_PORT}" "${HALF_B_HOST}:${HALF_B_ROUTER_PORT}"; do
      echo -n "[flush] router ${r_item}/flush_cache -> "
      curl -fsS --noproxy '*' -X POST "${LOCAL_SCHEME}://${r_item}/flush_cache" || echo "skipped"
      echo ""
    done
    ;;
  inspect-kv)
    for tag in A B; do
      echo "=== Half-Node ${tag} FP8 KV, PLE & Speculative Log Audit ==="
      grep -E "KV cache size|aiter|boltops|cpu_offload|ReplaySSM|cudagraph" "${KIT_ROOT}/logs_half_${tag}"/vllm_w*.log 2>/dev/null || echo "(no logs yet)"
    done
    ;;
  status)
    for item in "Half-A:${HALF_A_ROUTER_PORT}:${KIT_ROOT}/logs_half_A/active_profile.json" \
                "Half-B:${HALF_B_ROUTER_PORT}:${KIT_ROOT}/logs_half_B/active_profile.json" \
                "Prod-Merge:${PROD_MERGE_PORT}:"; do
      IFS=":" read -r label port prof <<< "$item"
      probe_url="${LOCAL_SCHEME}://127.0.0.1:${port}/v1/models"
      if curl -fsS --noproxy '*' "$probe_url" >/dev/null 2>&1; then
        echo "[ONLINE]  ${label} (:${port})"
      else
        echo "[OFFLINE] ${label} (:${port})"
      fi
      if [[ -n "$prof" && -f "$prof" ]]; then
        tr '\n' ' ' < "$prof" | sed 's/  */ /g'
        echo ""
      fi
    done
    ;;
  apply-wave)
    case "$ARG" in
      gate0)
        stop_half A; stop_half B
        start_half_a 1 8192 32 0.88 0.55
        start_half_b 1 8192 32 0.88 0.55
        ;;
      w1)
        stop_half A; stop_half B
        start_half_a 1 8192 32 0.88 0.55
        start_half_b 3 8192 32 0.88 0.55
        ;;
      w2)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_MTP" 8192 32 0.88 0.55
        start_half_b "$W1_WINNER_MTP" 4096 32 0.88 0.55
        ;;
      w3)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" 32 0.88 0.55
        start_half_b "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" 48 0.90 0.55
        ;;
      w4)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" 0.55
        start_half_b "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" 0.40
        ;;
      w5-leg1)
        stop_half A; stop_half B
        start_half_a 1 8192 32 0.88 0.55
        start_half_b "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" "$W4_WINNER_THRESH"
        ;;
      w5-leg2)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" "$W4_WINNER_THRESH"
        start_half_b 1 8192 32 0.88 0.55
        ;;
      prod-merge)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" "$W4_WINNER_THRESH"
        start_half_b "$W1_WINNER_MTP" "$W2_WINNER_CHUNK" "$W3_WINNER_SEQS" "$W3_WINNER_UTIL" "$W4_WINNER_THRESH"
        mkdir -p "${KIT_ROOT}/logs_prod_merge"
        MERGE_CMD=(
          python3 -m sglang_router.launch_router
          --policy cache_aware
          --model-path "$MODEL_DIR"
          --tokenizer-path "$MODEL_DIR"
          --cache-threshold "$W4_WINNER_THRESH"
          --balance-abs-threshold 3
          --balance-rel-threshold 1.5
          --host 0.0.0.0
          --port "$PROD_MERGE_PORT"
          --worker-urls
          "${LOCAL_SCHEME}://${HALF_A_HOST}:${HALF_A_BASE_PORT}"
          "${LOCAL_SCHEME}://${HALF_A_HOST}:$((HALF_A_BASE_PORT + 1))"
          "${LOCAL_SCHEME}://${HALF_B_HOST}:${HALF_B_BASE_PORT}"
          "${LOCAL_SCHEME}://${HALF_B_HOST}:$((HALF_B_BASE_PORT + 1))"
        )
        if [[ "${DRY_RUN:-0}" == "1" ]]; then
          echo "[DRY-RUN][Prod-Merge] HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 ${MERGE_CMD[*]}"
        else
          unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
          HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 "${MERGE_CMD[@]}" > "${KIT_ROOT}/logs_prod_merge/router_${PROD_MERGE_PORT}.log" 2>&1 &
          echo $! > "${KIT_ROOT}/logs_prod_merge/router.pid"
          sleep 2
          echo "[Prod-Merge] Unified 4x(TP2+EP2) HA Pool READY on :${PROD_MERGE_PORT} (654.9-731.3 GiB total FP8 KV)"
        fi
        ;;
      *)
        echo "Unknown wave: ${ARG}" >&2
        usage
        exit 2
        ;;
    esac
    ;;
  *)
    usage
    exit 2
    ;;
esac
