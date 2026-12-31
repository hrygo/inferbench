#!/usr/bin/env bash
set -euo pipefail

# Air-gapped Linux ARM64 container E2E acceptance for InferBench (Issue #20).
# Canonical mode accepts the release aarch64 installer plus the full standalone
# x86_64 agent it embeds as its opposite-arch payload, compares those original
# bytes, and checks the full
# payload inside a clean --network=none linux/arm64 container using only bundled
# runtime/toolchains to execute evalscope + sglang_bench checks. The legacy
# --kit-tar alias remains for local development compatibility only.

KIT_TAR=""
INSTALLER_TAR=""
AGENT_TAR=""
CONTAINER_IMAGE="${INFERBENCH_ARM64_IMAGE:-debian:bookworm-slim}"
CONTAINER_CLI="${CONTAINER_CLI:-}"
REPORT_OUT=""

usage() {
  cat <<'EOF'
Usage: deploy/verify-offline-kit-arm64.sh [--installer-tar PATH --agent-tar PATH | --kit-tar PATH] [options]

Canonical release mode:
  --installer-tar PATH  aarch64 inferbench-installer tar.gz with embedded x86_64 agent (required)
  --agent-tar PATH      standalone x86_64 inferbench-agent tar.gz embedded in this aarch64 installer (required)

Local development compatibility (not a release distribution path):
  --kit-tar PATH        legacy inferbench-offline-kit-aarch64-*.tar.gz

Other options:
  --image IMAGE       Base Linux ARM64 container image (default: debian:bookworm-slim)
  --runtime CLI       Container runtime: docker or podman (auto-detected if omitted)
  --output-json PATH  Write JSON E2E report to host file
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --installer-tar) INSTALLER_TAR="${2:-}"; shift 2 ;;
    --agent-tar) AGENT_TAR="${2:-}"; shift 2 ;;
    --kit-tar) KIT_TAR="${2:-}"; shift 2 ;;
    --image) CONTAINER_IMAGE="${2:-}"; shift 2 ;;
    --runtime) CONTAINER_CLI="${2:-}"; shift 2 ;;
    --output-json) REPORT_OUT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

MODE="legacy"
if [[ -n "$INSTALLER_TAR" ]]; then
  if [[ -n "$KIT_TAR" ]]; then echo "ERROR: use --installer-tar/--agent-tar or legacy --kit-tar, not both" >&2; exit 2; fi
  if [[ -z "$AGENT_TAR" ]]; then echo "ERROR: --installer-tar requires --agent-tar for the embedded standalone x86_64 agent" >&2; exit 2; fi
  if [[ ! -f "$INSTALLER_TAR" || ! -f "$AGENT_TAR" ]]; then echo "ERROR: canonical installer and agent archives must exist" >&2; exit 2; fi
  SOURCE_TAR="$INSTALLER_TAR"
  MODE="canonical"
else
  if [[ -n "$AGENT_TAR" ]]; then echo "ERROR: --agent-tar requires --installer-tar" >&2; exit 2; fi
  if [[ -z "$KIT_TAR" || ! -f "$KIT_TAR" ]]; then
    echo "ERROR: pass canonical --installer-tar and --agent-tar (or local development --kit-tar)" >&2
    exit 2
  fi
  SOURCE_TAR="$KIT_TAR"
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

SOURCE_ABS="$(cd "$(dirname "$SOURCE_TAR")" && pwd)/$(basename "$SOURCE_TAR")"
AGENT_ABS=""
if [[ "$MODE" == "canonical" ]]; then
  AGENT_ABS="$(cd "$(dirname "$AGENT_TAR")" && pwd)/$(basename "$AGENT_TAR")"
fi
OUT_DIR="$(mktemp -d)"
trap 'rm -rf "$OUT_DIR"' EXIT

MOUNTS=(-v "$SOURCE_ABS:/kit/source.tar.gz:ro" -v "$OUT_DIR:/out")
if [[ "$MODE" == "canonical" ]]; then
  MOUNTS+=(-v "$AGENT_ABS:/kit/agent.tar.gz:ro")
fi

echo "[verify-arm64] mode=$MODE runtime=$CONTAINER_CLI image=$CONTAINER_IMAGE network=none platform=linux/arm64"
echo "[verify-arm64] source=$SOURCE_ABS agent=$AGENT_ABS"

"$CONTAINER_CLI" run --rm \
  --platform linux/arm64 \
  --network none \
  "${MOUNTS[@]}" \
  "$CONTAINER_IMAGE" \
  /bin/sh -euxc '
    uname -m
    mkdir -p /tmp/ib-kit
    tar -xzf /kit/source.tar.gz -C /tmp/ib-kit
    test -x /tmp/ib-kit/runtime/bin/python3
    test -x /tmp/ib-kit/toolchains/_runtime/bin/python3
    test -f /tmp/ib-kit/kit_manifest.json
    if [ -f /kit/agent.tar.gz ]; then
      test -f /tmp/ib-kit/agent-packages/SHA256SUMS
      count="$(find /tmp/ib-kit/agent-packages/x86_64 -maxdepth 1 -type f -name "inferbench-agent-x86_64-*.tar.gz" | wc -l | tr -d " ")"
      test "$count" -eq 1
      nested="$(find /tmp/ib-kit/agent-packages/x86_64 -maxdepth 1 -type f -name "inferbench-agent-x86_64-*.tar.gz" -print -quit)"
      cmp "$nested" /kit/agent.tar.gz
      if find /tmp/ib-kit -name "*.run" -type f | grep -q .; then
        echo "ERROR: canonical installer unexpectedly contains .run members" >&2
        exit 1
      fi
      mkdir -p /tmp/ib-agent
      tar -xzf /kit/agent.tar.gz -C /tmp/ib-agent
      test -x /tmp/ib-agent/runtime/bin/python3
      /tmp/ib-kit/runtime/bin/python3 -c "import json; i=json.load(open(\"/tmp/ib-kit/kit_manifest.json\", encoding=\"utf-8\")); a=json.load(open(\"/tmp/ib-agent/kit_manifest.json\", encoding=\"utf-8\")); assert i[\"kit\"] == \"inferbench-installer\" and i[\"role\"] == \"all\" and i[\"arch\"] == \"aarch64\", i; assert len(i[\"agent_packages\"]) == 2 and {(x[\"arch\"], x[\"source\"]) for x in i[\"agent_packages\"]} == {(\"aarch64\", \"self\"), (\"x86_64\", \"embedded\")}, i; assert any(x.get(\"path\") == \"agent-packages/x86_64/\" + a[\"archive\"] for x in i[\"agent_packages\"]), i; assert a[\"kit\"] == \"inferbench-agent\" and a[\"role\"] == \"agent\" and a[\"arch\"] == \"x86_64\" and a[\"self_contained\"] is True, a"
    fi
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
