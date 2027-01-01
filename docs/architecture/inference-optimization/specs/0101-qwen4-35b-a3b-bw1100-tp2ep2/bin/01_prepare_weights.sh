#!/usr/bin/env bash
# 01_prepare_weights.sh — Download, verify, 16 GiB chunk-pack, and unpack hygon/Qwen4-35B-A3B-channel-w8a8-slimquant.
# Enforces ModelScope-first (魔搭优先) by default to save international VPN traffic, with optional HuggingFace fallback.
# Supports Zone B internet download -> 16 GiB chunked tar relay (Zone A2) -> Zone A1 BW1100 offline byte/SHA256 audit.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY_PY="${SCRIPT_DIR}/verify_weights_offline.py"

MODE="download"
SOURCE="auto"
MAX_WORKERS="8"
DEST_DIR="${MODEL_ROOT:-./weights/hygon}"
PACK_DIR="./weights_relay_chunks"
CHUNK_GIB="16"
MAIN_REPO="hygon/Qwen4-35B-A3B-channel-w8a8-slimquant"
MODEL_SUBDIR="Qwen4-35B-A3B-channel-w8a8-slimquant"
COMPUTE_SHA256="0"
ALLOW_TEXT_ONLY="0"

usage() {
  cat <<'EOF'
Usage:
  01_prepare_weights.sh --mode <download|verify|pack|unpack> [options]

Modes:
  download   Resumable download of hygon/Qwen4-35B-A3B-channel-w8a8-slimquant (SlimQuant INT8 W8A8 + 20.48B PLE + ViT + MTP)
             + offline safetensors header byte-completeness verification. Defaults to ModelScope-first (--source auto).
  verify     Run pure-stdlib offline safetensors binary header & Qwen4 hybrid architecture config audit.
  pack       Verify weights and split into 16 GiB chunks + SHA256SUMS for Zone A2 relay transfer.
  unpack     Verify chunk SHA256SUMS on Zone A1 BW1100, reassemble, extract, and audit weights.

Options:
  --source <src>       Download source: auto (ModelScope first, default) | modelscope | hf
  --repo <repo_id>     Override repository ID (default: hygon/Qwen4-35B-A3B-channel-w8a8-slimquant)
  --max-workers <int>  Parallel download worker count (default: 8)
  --dest-dir <dir>     Parent folder holding Qwen4-35B-A3B-channel-w8a8-slimquant (default: ./weights/hygon)
  --pack-dir <dir>     Folder for 16 GiB relay chunks (default: ./weights_relay_chunks)
  --chunk-gib <int>    Chunk size in GiB for relay splitting (default: 16)
  --allow-text-only    Permit checkpoints stripped of vision_config (only when TEXT_ONLY=1)
  --sha256             Compute and verify/write full SHA256SUMS across all safetensors shards
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --source) SOURCE="$2"; shift 2 ;;
    --repo) MAIN_REPO="$2"; MODEL_SUBDIR="${2##*/}"; shift 2 ;;
    --max-workers) MAX_WORKERS="$2"; shift 2 ;;
    --dest-dir) DEST_DIR="$2"; shift 2 ;;
    --pack-dir) PACK_DIR="$2"; shift 2 ;;
    --chunk-gib) CHUNK_GIB="$2"; shift 2 ;;
    --allow-text-only) ALLOW_TEXT_ONLY="1"; shift ;;
    --sha256) COMPUTE_SHA256="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

MAIN_DIR="${DEST_DIR}/${MODEL_SUBDIR}"

find_modelscope_python() {
  local cand
  for cand in "${MODELSCOPE_PYTHON:-}" "/tmp/ms_venv/bin/python" "$(command -v python3 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]] && "$cand" -c "import modelscope" >/dev/null 2>&1; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

download_via_modelscope() {
  local repo="$1"
  local out_dir="$2"
  local ms_py=""
  mkdir -p "$out_dir"

  if ms_py="$(find_modelscope_python)"; then
    echo "[weights][ModelScope] Downloading ${repo} -> ${out_dir} (max_workers=${MAX_WORKERS}) ..."
    "$ms_py" - "$repo" "$out_dir" "$MAX_WORKERS" <<'PY'
import sys
from modelscope.hub.snapshot_download import snapshot_download

repo_id, local_dir, workers = sys.argv[1], sys.argv[2], int(sys.argv[3])
snapshot_download(model_id=repo_id, local_dir=local_dir, max_workers=workers)
PY
    return 0
  elif command -v modelscope >/dev/null 2>&1; then
    echo "[weights][ModelScope CLI] Downloading ${repo} -> ${out_dir} (max_workers=${MAX_WORKERS}) ..."
    modelscope download --model "$repo" --local_dir "$out_dir" --max-workers "$MAX_WORKERS"
    return 0
  fi
  return 1
}

download_via_hf() {
  local repo="$1"
  local out_dir="$2"
  mkdir -p "$out_dir"
  export HF_HUB_ENABLE_HF_TRANSFER="${HF_HUB_ENABLE_HF_TRANSFER:-1}"
  echo "[weights][HuggingFace] Downloading ${repo} -> ${out_dir} ..."
  if command -v hf >/dev/null 2>&1; then
    hf download "$repo" --local-dir "$out_dir"
  elif command -v huggingface-cli >/dev/null 2>&1; then
    huggingface-cli download "$repo" --resume-download --local-dir "$out_dir" --local-dir-use-symlinks False
  else
    python3 - "$repo" "$out_dir" "$MAX_WORKERS" <<'PY'
import sys
try:
    from huggingface_hub import snapshot_download
except ImportError as exc:
    raise SystemExit("Neither modelscope nor huggingface_hub is installed; install modelscope SDK first.") from exc

snapshot_download(
    repo_id=sys.argv[1],
    local_dir=sys.argv[2],
    local_dir_use_symlinks=False,
    resume_download=True,
    max_workers=int(sys.argv[3]),
)
PY
  fi
}

download_repo() {
  local repo="$1"
  local out_dir="$2"
  case "$SOURCE" in
    modelscope)
      if ! download_via_modelscope "$repo" "$out_dir"; then
        echo "[weights] ERROR: ModelScope SDK/CLI not found or download failed for ${repo}." >&2
        exit 1
      fi
      ;;
    auto)
      if download_via_modelscope "$repo" "$out_dir"; then
        return 0
      fi
      echo "[weights] WARN: ModelScope unavailable; falling back to HuggingFace for ${repo} ..." >&2
      download_via_hf "$repo" "$out_dir"
      ;;
    hf)
      download_via_hf "$repo" "$out_dir"
      ;;
    *)
      echo "Unsupported --source: ${SOURCE} (expected auto|modelscope|hf)" >&2
      exit 2
      ;;
  esac
}

run_verify() {
  local extra_flags=()
  if [[ "$COMPUTE_SHA256" == "1" ]]; then
    extra_flags+=(--sha256 --write-sha256)
  fi
  if [[ "$ALLOW_TEXT_ONLY" == "1" ]]; then
    extra_flags+=(--allow-text-only)
  fi
  python3 "$VERIFY_PY" --model-dir "$MAIN_DIR" "${extra_flags[@]:+${extra_flags[@]}}"
}

case "$MODE" in
  download)
    download_repo "$MAIN_REPO" "$MAIN_DIR"
    run_verify
    ;;
  verify)
    run_verify
    ;;
  pack)
    run_verify
    mkdir -p "$PACK_DIR"
    BYTES=$((CHUNK_GIB * 1024 * 1024 * 1024))
    echo "[weights] Packing ${MAIN_DIR} into ${CHUNK_GIB} GiB chunks under ${PACK_DIR} ..."
    tar -C "$DEST_DIR" --exclude=".mdl" --exclude=".msc" --exclude=".temp" \
      -cf - "$MODEL_SUBDIR" \
      | split -b "$BYTES" - "${PACK_DIR}/qwen4_35b_a3b_w8a8_slimquant.tar.part_"
    (
      cd "$PACK_DIR"
      if command -v sha256sum >/dev/null 2>&1; then
        sha256sum qwen4_35b_a3b_w8a8_slimquant.tar.part_* > SHA256SUMS
      else
        shasum -a 256 qwen4_35b_a3b_w8a8_slimquant.tar.part_* > SHA256SUMS
      fi
    )
    echo "[weights] Relay pack ready in ${PACK_DIR} (chunks + SHA256SUMS)."
    ls -lh "$PACK_DIR"
    ;;
  unpack)
    if [[ ! -f "${PACK_DIR}/SHA256SUMS" ]]; then
      echo "[weights] ERROR: Missing ${PACK_DIR}/SHA256SUMS" >&2
      exit 1
    fi
    echo "[weights] Verifying relay chunk checksums in ${PACK_DIR} ..."
    (
      cd "$PACK_DIR"
      if command -v sha256sum >/dev/null 2>&1; then
        sha256sum -c SHA256SUMS
      else
        shasum -a 256 -c SHA256SUMS
      fi
    )
    mkdir -p "$DEST_DIR"
    echo "[weights] Extracting chunks into ${DEST_DIR} ..."
    cat "${PACK_DIR}"/qwen4_35b_a3b_w8a8_slimquant.tar.part_* | tar -C "$DEST_DIR" -xf -
    run_verify
    ;;
  *)
    echo "Unsupported --mode: ${MODE}" >&2
    usage
    exit 2
    ;;
esac
