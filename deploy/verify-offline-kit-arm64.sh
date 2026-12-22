#!/usr/bin/env bash
set -euo pipefail

# Offline Linux ARM64 container E2E acceptance runner for InferBench offline kit (Issue #20).
# Unpacks an aarch64 offline kit inside a clean --network=none linux/arm64 container,
# uses ONLY the kit's bundled runtime + toolchains, and runs evalscope + sglang_bench E2E checks.

KIT_TAR=""
CONTAINER_IMAGE="${INFERBENCH_ARM64_IMAGE:-debian:bookworm-slim}"
CONTAINER_CLI="${CONTAINER_CLI:-}"
REPORT_OUT=""

usage() {
  cat <<'EOF'
Usage: deploy/verify-offline-kit-arm64.sh --kit-tar <path/to/inferbench-offline-kit-aarch64-*.tar.gz> [options]

Options:
  --kit-tar PATH      Path to aarch64 offline kit tarball (required)
  --image IMAGE       Base Linux ARM64 container image (default: debian:bookworm-slim)
  --runtime CLI       Container runtime: docker or podman (auto-detected if omitted)
  --output-json PATH  Write JSON E2E report to host file
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kit-tar) KIT_TAR="${2:-}"; shift 2 ;;
    --image) CONTAINER_IMAGE="${2:-}"; shift 2 ;;
    --runtime) CONTAINER_CLI="${2:-}"; shift 2 ;;
    --output-json) REPORT_OUT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -z "$KIT_TAR" || ! -f "$KIT_TAR" ]]; then
  echo "ERROR: --kit-tar must point to an existing aarch64 offline kit .tar.gz" >&2
  exit 2
fi

if [[ -z "$CONTAINER_CLI" ]]; then
  if command -v docker >/dev/null 2>&1; then
    CONTAINER_CLI="docker"
  elif command -v podman >/dev/null 2>&1; then
    CONTAINER_CLI="podman"
  else
    echo "ERROR: neither docker nor podman was found on PATH" >&2
    exit 1
  fi
fi

KIT_ABS="$(cd "$(dirname "$KIT_TAR")" && pwd)/$(basename "$KIT_TAR")"
OUT_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR"' EXIT

echo "[verify-arm64] runtime=$CONTAINER_CLI image=$CONTAINER_IMAGE network=none platform=linux/arm64"
echo "[verify-arm64] kit=$KIT_ABS"

"$CONTAINER_CLI" run --rm \
  --platform linux/arm64 \
  --network none \
  -v "$KIT_ABS:/kit/offline-kit.tar.gz:ro" \
  -v "$OUT_DIR:/out" \
  "$CONTAINER_IMAGE" \
  /bin/sh -euxc '
    uname -m
    mkdir -p /tmp/ib-kit
    tar -xzf /kit/offline-kit.tar.gz -C /tmp/ib-kit
    test -x /tmp/ib-kit/runtime/bin/python3
    test -x /tmp/ib-kit/toolchains/_runtime/bin/python3
    export PYTHONPATH="/tmp/ib-kit:/tmp/ib-kit/pydeps"
    export INFERBENCH_TOOLCHAIN_ROOT="/tmp/ib-kit/toolchains"
    export INFERBENCH_TOOLCHAIN_PYTHON="/tmp/ib-kit/toolchains/_runtime/bin/python3"
    export HF_HUB_OFFLINE=1
    export TRANSFORMERS_OFFLINE=1
    export HF_DATASETS_OFFLINE=1
    /tmp/ib-kit/runtime/bin/python3 -B -s -m inferbench.adapters.packaging.offline_kit_e2e \
      --kit-dir /tmp/ib-kit \
      --engines evalscope,sglang_bench \
      --output-json /out/offline_kit_e2e_report.json
  '

if [[ -n "$REPORT_OUT" ]]; then
  mkdir -p "$(dirname "$REPORT_OUT")"
  cp "$OUT_DIR/offline_kit_e2e_report.json" "$REPORT_OUT"
  echo "[verify-arm64] wrote report to $REPORT_OUT"
fi
echo "[verify-arm64] PASS"
