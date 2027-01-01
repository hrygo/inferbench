#!/usr/bin/env bash
# 01_prepare_weights.sh — Download, verify, chunk-pack, and unpack Muse-Glimmer-1.5-30B (+ViT) & DFlash-2 assistant weights.
# Supports Zone B internet download -> 16 GiB chunked tar relay (Zone A2) -> Zone A1 BW1100 offline byte/SHA256 verification.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY_PY="${SCRIPT_DIR}/verify_weights_offline.py"

MODE="download"
DEST_DIR="${MODEL_ROOT:-./weights/meta-models}"
PACK_DIR="./weights_relay_chunks"
CHUNK_GIB="16"
MAIN_REPO="meta-models/Muse-Glimmer-1.5-30B"
DRAFT_REPO="meta-models/Muse-Glimmer-1.5-30B-assistant"
COMPUTE_SHA256="0"

usage() {
  cat <<'EOF'
Usage:
  01_prepare_weights.sh --mode <download|verify|pack|unpack> [options]

Modes:
  download   Resumable download of Muse-Glimmer-1.5-30B (~59.6 GB BF16 + 1.8B ViT)
             and Muse-Glimmer-1.5-30B-assistant (~5.5 GB DFlash-2) + offline verification.
  verify     Run pure-stdlib offline safetensors header byte-completeness & config audit.
  pack       Verify weights and split into 16 GiB chunks + SHA256SUMS for Zone A2 relay transfer.
  unpack     Verify chunk SHA256SUMS on Zone A1 BW1100, reassemble, extract, and audit weights.

Options:
  --dest-dir <dir>     Root folder holding Muse-Glimmer-1.5-30B* directories (default: ./weights/meta-models)
  --pack-dir <dir>     Folder for 16 GiB relay chunks (default: ./weights_relay_chunks)
  --chunk-gib <int>    Chunk size in GiB for relay splitting (default: 16)
  --hf-endpoint <url>  Optional HuggingFace mirror endpoint (exports HF_ENDPOINT)
  --sha256             Compute and verify/write full SHA256SUMS across all safetensors shards
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --dest-dir) DEST_DIR="$2"; shift 2 ;;
    --pack-dir) PACK_DIR="$2"; shift 2 ;;
    --chunk-gib) CHUNK_GIB="$2"; shift 2 ;;
    --hf-endpoint) export HF_ENDPOINT="$2"; shift 2 ;;
    --sha256) COMPUTE_SHA256="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

MAIN_DIR="${DEST_DIR}/Muse-Glimmer-1.5-30B"
DRAFT_DIR="${DEST_DIR}/Muse-Glimmer-1.5-30B-assistant"

download_repo() {
  local repo="$1"
  local out_dir="$2"
  mkdir -p "$out_dir"
  echo "[weights] Downloading ${repo} -> ${out_dir} ..."
  if command -v hf >/dev/null 2>&1; then
    hf download "$repo" --local-dir "$out_dir"
  elif command -v huggingface-cli >/dev/null 2>&1; then
    huggingface-cli download "$repo" --resume-download --local-dir "$out_dir" --local-dir-use-symlinks False
  else
    python3 - "$repo" "$out_dir" <<'PY'
import sys
try:
    from huggingface_hub import snapshot_download
except ImportError as exc:
    raise SystemExit("Install huggingface_hub (`pip install -U huggingface_hub[cli]`) before --mode download") from exc

snapshot_download(
    repo_id=sys.argv[1],
    local_dir=sys.argv[2],
    local_dir_use_symlinks=False,
    resume_download=True,
)
PY
  fi
}

run_verify() {
  local extra_flags=()
  if [[ "$COMPUTE_SHA256" == "1" ]]; then
    extra_flags+=(--sha256 --write-sha256)
  fi
  python3 "$VERIFY_PY" --main-dir "$MAIN_DIR" --draft-dir "$DRAFT_DIR" "${extra_flags[@]:+${extra_flags[@]}}"
}

case "$MODE" in
  download)
    export HF_HUB_ENABLE_HF_TRANSFER="${HF_HUB_ENABLE_HF_TRANSFER:-1}"
    download_repo "$MAIN_REPO" "$MAIN_DIR"
    download_repo "$DRAFT_REPO" "$DRAFT_DIR"
    run_verify
    ;;
  verify)
    run_verify
    ;;
  pack)
    run_verify
    mkdir -p "$PACK_DIR"
    BYTES=$((CHUNK_GIB * 1024 * 1024 * 1024))
    echo "[weights] Packing ${DEST_DIR} into ${CHUNK_GIB} GiB chunks under ${PACK_DIR} ..."
    tar -C "$DEST_DIR" -cf - Muse-Glimmer-1.5-30B Muse-Glimmer-1.5-30B-assistant \
      | split -b "$BYTES" - "${PACK_DIR}/muse_glimmer_15_bf16.tar.part_"
    (
      cd "$PACK_DIR"
      if command -v sha256sum >/dev/null 2>&1; then
        sha256sum muse_glimmer_15_bf16.tar.part_* > SHA256SUMS
      else
        shasum -a 256 muse_glimmer_15_bf16.tar.part_* > SHA256SUMS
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
    cat "${PACK_DIR}"/muse_glimmer_15_bf16.tar.part_* | tar -C "$DEST_DIR" -xf -
    run_verify
    ;;
  *)
    echo "Unsupported --mode: ${MODE}" >&2
    usage
    exit 2
    ;;
esac
