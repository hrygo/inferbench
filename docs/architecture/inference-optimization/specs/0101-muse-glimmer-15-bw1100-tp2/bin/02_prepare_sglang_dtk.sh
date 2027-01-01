#!/usr/bin/env bash
# 02_prepare_sglang_dtk.sh — Prepare SGLang PR #59492 (Muse-Glimmer-1.5 + DFlash-2 + SWAKVPool) on Hygon BW1100 DTK.
# Preserves Hygon DTK binary torch / rccl / aiter / triton inside the base container by applying a pure-Python overlay!
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
AUDIT_PY="${SCRIPT_DIR}/audit_bw1100_env.py"

MODE="help"
OVERLAY_DIR="${KIT_ROOT}/engine_overlay"
PR_NUMBER="59492"
SGLANG_REPO_URL="https://github.com/sgl-project/sglang.git"
BASE_DTK_IMAGE="${BASE_DTK_IMAGE:-hygon-sglang:0.5.18-dtk26.04}"
TARGET_DTK_IMAGE="${TARGET_DTK_IMAGE:-hygon-sglang:muse-glimmer-15-dtk}"
CONTAINER_NAME="sglang_muse_dtk_builder"

usage() {
  cat <<'EOF'
Usage:
  02_prepare_sglang_dtk.sh <fetch-online|apply-in-place|build-container|audit> [options]

Subcommands:
  fetch-online      (Zone B / Internet host) Fetch sgl-project/sglang PR #59492 source tree
                    and linux_x86_64 sglang-router wheel into engine_overlay/ + SHA256SUMS.
  apply-in-place    (Zone A1 inside running Hygon DTK container) Overlay sglang PR #59492
                    via `pip install --no-deps --no-build-isolation -e` so Hygon DTK torch/rccl/aiter
                    binaries remain untouched, install offline sglang-router wheel, and run audit.
  build-container   (Zone A1 host with docker/nerdctl) Launch BASE_DTK_IMAGE, apply overlay,
                    run engine symbol audit, and commit TARGET_DTK_IMAGE.
  audit             Run audit_bw1100_env.py to verify NUMA/HSW pairs, cgroup RAM, and SGLang symbols.

Options:
  --overlay-dir <dir>   Directory for offline SGLang PR #59492 bundle (default: ../engine_overlay)
  --base-image <img >   Existing Hygon DTK SGLang image (default: hygon-sglang:0.5.18-dtk26.04)
  --target-image <img>  Output committed image tag (default: hygon-sglang:muse-glimmer-15-dtk)
EOF
}

if [[ $# -gt 0 ]]; then
  MODE="$1"
  shift
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --overlay-dir) OVERLAY_DIR="$2"; shift 2 ;;
    --base-image) BASE_DTK_IMAGE="$2"; shift 2 ;;
    --target-image) TARGET_DTK_IMAGE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

case "$MODE" in
  fetch-online)
    mkdir -p "${OVERLAY_DIR}/wheels"
    SRC_DIR="${OVERLAY_DIR}/sglang-pr${PR_NUMBER}"
    rm -rf "$SRC_DIR"
    mkdir -p "$SRC_DIR"
    echo "[engine] Fetching sgl-project/sglang pull/${PR_NUMBER}/head ..."
    git -C "$SRC_DIR" init
    git -C "$SRC_DIR" remote add origin "$SGLANG_REPO_URL"
    git -C "$SRC_DIR" fetch --depth 1 origin "pull/${PR_NUMBER}/head:pr-${PR_NUMBER}"
    git -C "$SRC_DIR" checkout "pr-${PR_NUMBER}"
    COMMIT_SHA="$(git -C "$SRC_DIR" rev-parse --short HEAD)"
    echo "[engine] Checked out PR #${PR_NUMBER} at commit ${COMMIT_SHA}"

    echo "[engine] Downloading linux_x86_64 wheels for sglang-router (no-deps) ..."
    python3 -m pip download --only-binary=:all: --platform manylinux2014_x86_64 \
      --python-version 310 --implementation cp --no-deps \
      -d "${OVERLAY_DIR}/wheels" sglang-router || \
    python3 -m pip download --no-deps -d "${OVERLAY_DIR}/wheels" sglang-router || true

    tar -C "$OVERLAY_DIR" -czf "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" "sglang-pr${PR_NUMBER}" wheels
    (
      cd "$OVERLAY_DIR"
      if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "sglang_pr${PR_NUMBER}_overlay.tar.gz" > SHA256SUMS
      else
        shasum -a 256 "sglang_pr${PR_NUMBER}_overlay.tar.gz" > SHA256SUMS
      fi
    )
    echo "[engine] Offline overlay bundle ready: ${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz"
    ;;

  apply-in-place)
    if [[ -f "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" && ! -d "${OVERLAY_DIR}/sglang-pr${PR_NUMBER}" ]]; then
      tar -C "$OVERLAY_DIR" -xzf "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz"
    fi
    SRC_DIR="${OVERLAY_DIR}/sglang-pr${PR_NUMBER}"
    if [[ ! -d "${SRC_DIR}/python" ]]; then
      echo "[engine] ERROR: Missing ${SRC_DIR}/python. Run fetch-online first." >&2
      exit 1
    fi
    echo "[engine] Installing offline sglang-router wheel if present ..."
    if compgen -G "${OVERLAY_DIR}/wheels/sglang_router*.whl" >/dev/null; then
      python3 -m pip install --no-index --find-links "${OVERLAY_DIR}/wheels" --no-deps sglang-router
    fi
    echo "[engine] Overlaying sglang PR #${PR_NUMBER} python package (--no-deps --no-build-isolation) ..."
    python3 -m pip install --no-deps --no-build-isolation -e "${SRC_DIR}/python"
    python3 "$AUDIT_PY" --mode engine-only
    ;;

  build-container)
    RUNTIME="docker"
    if ! command -v docker >/dev/null 2>&1 && command -v nerdctl >/dev/null 2>&1; then
      RUNTIME="nerdctl"
    fi
    echo "[engine] Building ${TARGET_DTK_IMAGE} from ${BASE_DTK_IMAGE} via ${RUNTIME} ..."
    "$RUNTIME" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    "$RUNTIME" run -d --name "$CONTAINER_NAME" \
      -v "${KIT_ROOT}:/workspace/muse_kit" \
      "$BASE_DTK_IMAGE" sleep 600
    "$RUNTIME" exec "$CONTAINER_NAME" bash /workspace/muse_kit/bin/02_prepare_sglang_dtk.sh apply-in-place \
      --overlay-dir /workspace/muse_kit/engine_overlay
    "$RUNTIME" commit "$CONTAINER_NAME" "$TARGET_DTK_IMAGE"
    "$RUNTIME" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    echo "[engine] Committed ready image: ${TARGET_DTK_IMAGE}"
    ;;

  audit)
    python3 "$AUDIT_PY" --mode full
    ;;

  *)
    usage
    exit 2
    ;;
esac
