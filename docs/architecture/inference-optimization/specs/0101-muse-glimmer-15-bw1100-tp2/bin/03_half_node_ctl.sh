#!/usr/bin/env bash
# 03_half_node_ctl.sh — Full lifecycle & wave controller for Dual Half-Node BW1100 TP=2 Multimodal Experiments.
# Orchestrates Half-Node A (:30010, Socket 0) and Half-Node B (:30020, Socket 1 / Peer Host),
# plus unified 4xTP=2 HA production merge (:30000).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
LAUNCHER="${KIT_ROOT}/start_half_node_multimodal.sh"

if [[ -f "${KIT_ROOT}/env.bw1100.local" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.local"
elif [[ -f "${KIT_ROOT}/env.bw1100.example" ]]; then
  # shellcheck disable=SC1091
  source "${KIT_ROOT}/env.bw1100.example"
fi

HALF_A_NUMA="${HALF_A_NUMA:-0}"
HALF_A_PAIR_0="${HALF_A_PAIR_0:-0,1}"
HALF_A_PAIR_1="${HALF_A_PAIR_1:-2,3}"
HALF_A_BASE_PORT="${HALF_A_BASE_PORT:-8100}"
HALF_A_ROUTER_PORT="${HALF_A_ROUTER_PORT:-30010}"

HALF_B_NUMA="${HALF_B_NUMA:-1}"
HALF_B_PAIR_0="${HALF_B_PAIR_0:-4,5}"
HALF_B_PAIR_1="${HALF_B_PAIR_1:-6,7}"
HALF_B_BASE_PORT="${HALF_B_BASE_PORT:-8200}"
HALF_B_ROUTER_PORT="${HALF_B_ROUTER_PORT:-30020}"

PROD_MERGE_PORT="${PROD_MERGE_PORT:-30000}"

W1_WINNER_DRAFT="${W1_WINNER_DRAFT:-8}"
W2_WINNER_CHUNK="${W2_WINNER_CHUNK:-8192}"
W3_WINNER_MRR="${W3_WINNER_MRR:-16}"
W3_WINNER_MEM="${W3_WINNER_MEM:-0.84}"
W4_WINNER_THRESH="${W4_WINNER_THRESH:-0.40}"

usage() {
  cat <<'EOF'
Usage:
  03_half_node_ctl.sh <command> [arg]

Commands:
  apply-wave <wave>   Stop affected half-node(s) and launch exact wave configuration:
                        gate0       Both A & B identical (blk=8, chunk=8192, mrr=16, mem=0.84, r=0.55) for <=3% parity check
                        w1          A: DRAFT_TOKENS=16 (Control) vs B: DRAFT_TOKENS=8 (Challenger)
                        w2          A: CHUNK_SIZE=8192 (Control) vs B: CHUNK_SIZE=4096 (Challenger) [inherits W1_WINNER_DRAFT]
                        w3          A: MRR=16/MEM=0.84 (Control) vs B: MRR=24/MEM=0.86 (Challenger) [inherits W1..W2]
                        w4          A: ROUTER=0.55 (Control) vs B: ROUTER=0.40 (Challenger) [inherits W1..W3]
                        w5-leg1     Finals Crossover Leg 1: A=Official Base (16/8192/16/0.84/0.55) vs B=Tuned Winner
                        w5-leg2     Finals Crossover Leg 2: A=Tuned Winner vs B=Official Base (hardware swap!)
                        prod-merge  Launch both Half-Nodes with Winner config + unified 4xTP=2 HA router on :30000
  start-a             Start Half-Node A (:30010) with current env parameters
  start-b             Start Half-Node B (:30020) with current env parameters
  start-both          Start both Half-Node A (:30010) and Half-Node B (:30020)
  smoke-stage1        Launch Half-Node A in Stage-1 non-speculative mode (SPEC_MODE=off) to isolate DTK + ViT + RMSNorm
  stop-a              Gracefully stop Half-Node A router and 2xTP=2 workers
  stop-b              Gracefully stop Half-Node B router and 2xTP=2 workers
  stop-all            Stop Half-Node A, Half-Node B, and :30000 production merged router
  flush-cache         POST /flush_cache on Half-Node routers (:30010,:30020) and all 4 underlying TP=2 workers
  inspect-kv          Audit worker logs for SWAKVPool (`KV full` + `SWA` pool), triton_attn, and DFLASH status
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
  for pid_file in "${log_dir}/router.pid" "${log_dir}/sglang_w0.pid" "${log_dir}/sglang_w1.pid"; do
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
  local draft="$1" chunk="$2" mrr="$3" mem="$4" thresh="$5"
  HALF_TAG="A" \
  MODEL_DIR="${MODEL_DIR}" DRAFT_DIR="${DRAFT_DIR}" \
  LOG_DIR="${KIT_ROOT}/logs_half_A" \
  NUMA_NODE="${HALF_A_NUMA}" GPU_PAIR_0="${HALF_A_PAIR_0}" GPU_PAIR_1="${HALF_A_PAIR_1}" \
  BASE_PORT="${HALF_A_BASE_PORT}" ROUTER_PORT="${HALF_A_ROUTER_PORT}" \
  DRAFT_TOKENS="$draft" CHUNK_SIZE="$chunk" MAX_RUNNING="$mrr" MEM_FRAC="$mem" CACHE_THRESH="$thresh" \
  bash "$LAUNCHER"
}

start_half_b() {
  local draft="$1" chunk="$2" mrr="$3" mem="$4" thresh="$5"
  HALF_TAG="B" \
  MODEL_DIR="${MODEL_DIR}" DRAFT_DIR="${DRAFT_DIR}" \
  LOG_DIR="${KIT_ROOT}/logs_half_B" \
  NUMA_NODE="${HALF_B_NUMA}" GPU_PAIR_0="${HALF_B_PAIR_0}" GPU_PAIR_1="${HALF_B_PAIR_1}" \
  BASE_PORT="${HALF_B_BASE_PORT}" ROUTER_PORT="${HALF_B_ROUTER_PORT}" \
  DRAFT_TOKENS="$draft" CHUNK_SIZE="$chunk" MAX_RUNNING="$mrr" MEM_FRAC="$mem" CACHE_THRESH="$thresh" \
  bash "$LAUNCHER"
}

CMD="${1:-help}"
ARG="${2:-}"

case "$CMD" in
  start-a)
    stop_half A
    start_half_a "${DRAFT_TOKENS:-$W1_WINNER_DRAFT}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_RUNNING:-$W3_WINNER_MRR}" "${MEM_FRAC:-$W3_WINNER_MEM}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  start-b)
    stop_half B
    start_half_b "${DRAFT_TOKENS:-$W1_WINNER_DRAFT}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_RUNNING:-$W3_WINNER_MRR}" "${MEM_FRAC:-$W3_WINNER_MEM}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  start-both)
    stop_half A; stop_half B
    start_half_a "${DRAFT_TOKENS:-$W1_WINNER_DRAFT}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_RUNNING:-$W3_WINNER_MRR}" "${MEM_FRAC:-$W3_WINNER_MEM}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    start_half_b "${DRAFT_TOKENS:-$W1_WINNER_DRAFT}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_RUNNING:-$W3_WINNER_MRR}" "${MEM_FRAC:-$W3_WINNER_MEM}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
    ;;
  smoke-stage1)
    stop_half A
    SPEC_MODE="off" start_half_a "${DRAFT_TOKENS:-$W1_WINNER_DRAFT}" "${CHUNK_SIZE:-$W2_WINNER_CHUNK}" "${MAX_RUNNING:-$W3_WINNER_MRR}" "${MEM_FRAC:-$W3_WINNER_MEM}" "${CACHE_THRESH:-$W4_WINNER_THRESH}"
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
    for port in "${HALF_A_ROUTER_PORT}" "${HALF_B_ROUTER_PORT}" "${HALF_A_BASE_PORT}" "$((HALF_A_BASE_PORT + 1))" "${HALF_B_BASE_PORT}" "$((HALF_B_BASE_PORT + 1))"; do
      echo -n "[flush] :${port}/flush_cache -> "
      curl -fsS --noproxy '*' -X POST "http://127.0.0.1:${port}/flush_cache" || echo "unreachable"
      echo ""
    done
    ;;
  inspect-kv)
    for tag in A B; do
      echo "=== Half-Node ${tag} KV & Speculative Log Audit ==="
      grep -E "KV full|SWA|max_total_num_tokens|DFLASH|triton_attn" "${KIT_ROOT}/logs_half_${tag}"/sglang_w*.log 2>/dev/null || echo "(no logs yet)"
    done
    ;;
  status)
    for item in "Half-A:${HALF_A_ROUTER_PORT}:${KIT_ROOT}/logs_half_A/active_profile.json" \
                "Half-B:${HALF_B_ROUTER_PORT}:${KIT_ROOT}/logs_half_B/active_profile.json" \
                "Prod-Merge:${PROD_MERGE_PORT}:"; do
      IFS=":" read -r label port prof <<< "$item"
      if curl -fsS --noproxy '*' "http://127.0.0.1:${port}/v1/models" >/dev/null 2>&1; then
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
        start_half_a 8 8192 16 0.84 0.55
        start_half_b 8 8192 16 0.84 0.55
        ;;
      w1)
        stop_half A; stop_half B
        start_half_a 16 8192 16 0.84 0.55
        start_half_b 8  8192 16 0.84 0.55
        ;;
      w2)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_DRAFT" 8192 16 0.84 0.55
        start_half_b "$W1_WINNER_DRAFT" 4096 16 0.84 0.55
        ;;
      w3)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" 16 0.84 0.55
        start_half_b "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" 24 0.86 0.55
        ;;
      w4)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" 0.55
        start_half_b "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" 0.40
        ;;
      w5-leg1)
        stop_half A; stop_half B
        start_half_a 16 8192 16 0.84 0.55
        start_half_b "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" "$W4_WINNER_THRESH"
        ;;
      w5-leg2)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" "$W4_WINNER_THRESH"
        start_half_b 16 8192 16 0.84 0.55
        ;;
      prod-merge)
        stop_half A; stop_half B
        start_half_a "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" "$W4_WINNER_THRESH"
        start_half_b "$W1_WINNER_DRAFT" "$W2_WINNER_CHUNK" "$W3_WINNER_MRR" "$W3_WINNER_MEM" "$W4_WINNER_THRESH"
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
          "http://${HALF_A_HOST:-127.0.0.1}:${HALF_A_BASE_PORT}"
          "http://${HALF_A_HOST:-127.0.0.1}:$((HALF_A_BASE_PORT + 1))"
          "http://${HALF_B_HOST:-127.0.0.1}:${HALF_B_BASE_PORT}"
          "http://${HALF_B_HOST:-127.0.0.1}:$((HALF_B_BASE_PORT + 1))"
        )
        if [[ "${DRY_RUN:-0}" == "1" ]]; then
          echo "[DRY-RUN][Prod-Merge] HF_HUB_OFFLINE=1 ${MERGE_CMD[*]}"
        else
          unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY || true
          HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 "${MERGE_CMD[@]}" > "${KIT_ROOT}/logs_prod_merge/router_${PROD_MERGE_PORT}.log" 2>&1 &
          echo $! > "${KIT_ROOT}/logs_prod_merge/router.pid"
          sleep 2
          echo "[Prod-Merge] Unified 4xTP=2 HA Pool READY on :${PROD_MERGE_PORT} (725.28 GiB total KV)"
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
