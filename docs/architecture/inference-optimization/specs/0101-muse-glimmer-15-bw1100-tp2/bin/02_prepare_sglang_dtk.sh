#!/usr/bin/env bash
# 02_prepare_sglang_dtk.sh — Prepare SGLang PR #59492 (Muse-Glimmer-1.5 + DFlash-2 + SWAKVPool) on Hygon BW1100 DTK.
# Preserves Hygon DTK binary torch / rccl / aiter / triton inside the base container by applying a pure-Python overlay!
# Uses Gitee mirror pre-fetch + Aliyun PyPI mirror first on Zone B to minimize international VPN traffic.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
AUDIT_PY="${SCRIPT_DIR}/audit_bw1100_env.py"

MODE="help"
OVERLAY_DIR="${KIT_ROOT}/engine_overlay"
PR_NUMBER="59492"
GITEE_MIRROR_URL="https://gitee.com/sglang/sglang.git"
SGLANG_REPO_URL="https://github.com/sgl-project/sglang.git"
PYPI_MIRROR_URL="${PYPI_MIRROR_URL:-https://mirrors.aliyun.com/pypi/simple/}"
BASE_DTK_IMAGE="${BASE_DTK_IMAGE:-hygon-sglang:0.5.18-dtk26.04}"
TARGET_DTK_IMAGE="${TARGET_DTK_IMAGE:-hygon-sglang:muse-glimmer-15-dtk}"
CONTAINER_NAME="sglang_muse_dtk_builder"

usage() {
  cat <<'EOF'
Usage:
  02_prepare_sglang_dtk.sh <fetch-online|apply-in-place|build-container|audit> [options]

Subcommands:
  fetch-online      (Zone B / Internet host) Pre-fetch base objects from Gitee mirror, fetch PR #59492 delta,
                    audit required MuseGlimmer/DFlash/SWAKVPool symbols, download linux_x86_64 sglang-router
                    wheels (cp310/cp311/cp312) via Aliyun PyPI mirror, and pack engine_overlay/ + SHA256SUMS.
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

resolve_pip_python() {
  local cand
  for cand in \
    "${PIP_PYTHON:-}" \
    "${VIRTUAL_ENV:+${VIRTUAL_ENV}/bin/python}" \
    "/tmp/ms_venv/bin/python" \
    "${KIT_ROOT}/.venv/bin/python" \
    "${KIT_ROOT}/../../.venv/bin/python" \
    "${KIT_ROOT}/../../../../.venv/bin/python" \
    "$(command -v python3 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]] && "$cand" -m pip --version >/dev/null 2>&1; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

case "$MODE" in
  fetch-online)
    mkdir -p "${OVERLAY_DIR}/wheels"
    SRC_DIR="${OVERLAY_DIR}/sglang-pr${PR_NUMBER}"
    rm -rf "$SRC_DIR"
    mkdir -p "$SRC_DIR"
    git -C "$SRC_DIR" init -q

    echo "[engine] Pre-fetching base SGLang objects from domestic Gitee mirror (${GITEE_MIRROR_URL}) to save VPN traffic ..."
    git -C "$SRC_DIR" remote add gitee "$GITEE_MIRROR_URL"
    if git -C "$SRC_DIR" -c http.proxy= -c https.proxy= fetch --depth 1 gitee main; then
      echo "[engine] Gitee base objects pre-fetched successfully."
    else
      echo "[engine] WARN: Gitee mirror pre-fetch skipped; will fetch directly from origin." >&2
    fi

    echo "[engine] Fetching sgl-project/sglang pull/${PR_NUMBER}/head delta ..."
    git -C "$SRC_DIR" remote add origin "$SGLANG_REPO_URL"
    git -C "$SRC_DIR" fetch --depth 1 origin "pull/${PR_NUMBER}/head:pr-${PR_NUMBER}"
    git -C "$SRC_DIR" checkout -q "pr-${PR_NUMBER}"
    COMMIT_SHA="$(git -C "$SRC_DIR" rev-parse HEAD)"
    COMMIT_SHORT="$(git -C "$SRC_DIR" rev-parse --short HEAD)"
    COMMIT_DATE="$(git -C "$SRC_DIR" log -1 --format=%cI)"
    echo "[engine] Checked out PR #${PR_NUMBER} at commit ${COMMIT_SHORT} (${COMMIT_DATE})"

    echo "[engine] Auditing offline SGLang PR #${PR_NUMBER} Python symbols ..."
    python3 - "$SRC_DIR" "$PR_NUMBER" "$COMMIT_SHA" "$COMMIT_DATE" "${OVERLAY_DIR}/COMMIT_METADATA.json" <<'PY'
import json
import sys
from pathlib import Path

src_dir = Path(sys.argv[1])
pr_num, commit_sha, commit_date, meta_out = sys.argv[2], sys.argv[3], sys.argv[4], Path(sys.argv[5])
sglang_pkg = src_dir / "python" / "sglang"
if not sglang_pkg.is_dir():
    raise SystemExit(f"Missing {sglang_pkg}")

texts = []
for sub in ("srt/models", "srt/mem_cache", "srt/function_call", "srt/reasoning_parser", "srt/server_args.py", "version.py"):
    target = sglang_pkg / sub
    if target.is_file():
        texts.append(target.read_text(encoding="utf-8", errors="replace"))
    elif target.is_dir():
        for f in target.rglob("*.py"):
            texts.append(f.read_text(encoding="utf-8", errors="replace"))
joined = "\n".join(texts)

required = ("MuseGlimmer", "DFlash", "SWAKVPool", "muse")
missing = [sym for sym in required if sym not in joined]
if missing:
    raise SystemExit(f"Offline symbol audit FAILED; missing symbols: {missing}")

pyproject = (src_dir / "python" / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
uses_scm = "setuptools_scm" in pyproject or "setuptools-scm" in pyproject
meta = {
    "pr_number": int(pr_num),
    "commit_sha": commit_sha,
    "commit_date": commit_date,
    "verified_symbols": list(required),
    "uses_setuptools_scm": uses_scm,
}
meta_out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
print("[engine] Offline symbol audit PASSED:", json.dumps(meta, ensure_ascii=False))
PY

    PIP_PY="$(resolve_pip_python)"
    echo "[engine] Downloading linux_x86_64 wheels for sglang-router (cp310/cp311/cp312) via ${PYPI_MIRROR_URL} ..."
    export PIP_USE_DEPRECATED=legacy-certs
    for pyver in 310 311 312; do
      "$PIP_PY" -m pip download --use-deprecated=legacy-certs \
        -i "$PYPI_MIRROR_URL" \
        --only-binary=:all: \
        --platform manylinux2014_x86_64 \
        --python-version "$pyver" \
        --implementation cp \
        --no-deps \
        -d "${OVERLAY_DIR}/wheels" sglang-router || \
      "$PIP_PY" -m pip download \
        -i "$PYPI_MIRROR_URL" \
        --only-binary=:all: \
        --platform manylinux2014_x86_64 \
        --python-version "$pyver" \
        --implementation cp \
        --no-deps \
        -d "${OVERLAY_DIR}/wheels" sglang-router || true
    done

    export COPYFILE_DISABLE=1
    tar -C "$OVERLAY_DIR" \
      --exclude=".git" \
      --exclude="__pycache__" \
      --exclude=".DS_Store" \
      --exclude="._*" \
      -czf "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" \
      "sglang-pr${PR_NUMBER}" wheels COMMIT_METADATA.json

    (
      cd "$OVERLAY_DIR"
      if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "sglang_pr${PR_NUMBER}_overlay.tar.gz" wheels/*.whl > SHA256SUMS
      else
        shasum -a 256 "sglang_pr${PR_NUMBER}_overlay.tar.gz" wheels/*.whl > SHA256SUMS
      fi
    )
    echo "[engine] Offline overlay bundle ready: ${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz"
    ls -lh "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" "${OVERLAY_DIR}/wheels"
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
    echo "[engine] Installing offline sglang-router wheel matching container Python ABI ..."
    if compgen -G "${OVERLAY_DIR}/wheels/sglang_router*.whl" >/dev/null; then
      python3 -m pip install --no-index --find-links "${OVERLAY_DIR}/wheels" --no-deps sglang-router
    fi
    echo "[engine] Overlaying sglang PR #${PR_NUMBER} python package (--no-deps --no-build-isolation, SGLANG_BUILD_RUST_EXTS=${SGLANG_BUILD_RUST_EXTS:-none}) ..."
    SGLANG_BUILD_RUST_EXTS="${SGLANG_BUILD_RUST_EXTS:-none}" \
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
