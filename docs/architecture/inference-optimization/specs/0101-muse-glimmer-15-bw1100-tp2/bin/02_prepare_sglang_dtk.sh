#!/usr/bin/env bash
# 02_prepare_sglang_dtk.sh — Dual-DTK (DTK 26.10 py3.12 Primary + DTK 26.04.1 py3.10 Compatible)
# Offline Installer & Container Builder for SGLang PR #59492 (Muse-Glimmer-1.5 + ViT + DFlash-2 + SWAKVPool).
#
# Key Safeguards:
#   1. Preserves Hygon DTK native torch / rccl / triton / flash_attn / sgl_kernel / numpy<2 binaries untouched!
#   2. Applies & verifies patches/sglang_pr59492_bw1100_p0_fixes.patch.txt (RMSNorm CPU tensor fix #59547,
#      Hygon Wave64 num_warps<=16 cap in bitmask_ops.py & metadata.py, #57232 prefix fix, Py3.10 tomllib fallback).
#   3. Installs missing-only auxiliary wheels offline from engine_overlay/wheels/ without touching existing DTK pkgs.
#   4. Enforces SGLANG_BUILD_RUST_EXTS=none + --ignore-requires-python and writes 00_sglang_pr59492_overlay.pth
#      so PR #59492 wins import precedence over legacy /home/sglang/sglang-das/python.
#   5. Uses `bash -lc` inside DTK containers so /etc/profile.d/vendor.sh loads DTK library paths properly.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
AUDIT_PY="${SCRIPT_DIR}/audit_bw1100_env.py"
P0_PATCH_PY="${KIT_ROOT}/patches/apply_sglang_pr59492_bw1100_fixes.py"
P0_PATCH_TXT="${KIT_ROOT}/patches/sglang_pr59492_bw1100_p0_fixes.patch.txt"

MODE="help"
OVERLAY_DIR="${KIT_ROOT}/engine_overlay"
PR_NUMBER="59492"
GITEE_MIRROR_URL="https://gitee.com/sglang/sglang.git"
SGLANG_REPO_URL="https://github.com/sgl-project/sglang.git"
PYPI_MIRROR_URL="${PYPI_MIRROR_URL:-https://mirrors.aliyun.com/pypi/simple/}"
# Default to DTK 26.10 (py3.12) official SGLang base; override with --base-image for DTK 26.04.1 (0.5.18/0.5.23)
BASE_DTK_IMAGE="${BASE_DTK_IMAGE:-harbor.sourcefind.cn:5443/hcu/admin/base/custom:sglang0.5.22-ubuntu22.04-dtk2610-py3.12-sf_b075-20261203-2255}"
TARGET_DTK_IMAGE="${TARGET_DTK_IMAGE:-hygon-sglang:muse-glimmer-15-dtk}"
CONTAINER_NAME="sglang_muse_dtk_builder"

usage() {
  cat <<'EOF'
Usage:
  02_prepare_sglang_dtk.sh <fetch-online|apply-in-place|build-container|audit> [options]

Subcommands:
  fetch-online      (Zone B / Internet host) Pre-fetch base objects from Gitee mirror, fetch PR #59492 delta,
                    apply BW1100 P0/Wave64 source fixes, download linux_x86_64 wheels (cp310/cp312/abi3/any)
                    via Aliyun PyPI mirror, and pack engine_overlay/sglang_pr59492_overlay.tar.gz + SHA256SUMS.
  apply-in-place    (Zone A1 inside running Hygon DTK 26.10 or 26.04.1 container) Unset TRITON_HIP_CLANG_PATH,
                    verify BW1100 P0/Wave64 patch, install sglang-router & missing-only auxiliary wheels offline,
                    overlay sglang PR #59492 (--no-deps --no-build-isolation --ignore-requires-python), write
                    high-priority .pth file ahead of /home/sglang/sglang-das/python, and run engine symbol audit.
  build-container   (Zone A1 host with docker/nerdctl) Launch BASE_DTK_IMAGE with /dev/kfd + /dev/mkfd + /opt/hyhal
                    (never bind-mounting host /opt/dtk!), run apply-in-place via `bash -lc`, and commit TARGET_DTK_IMAGE.
  audit             Run audit_bw1100_env.py to verify DTK/driver compatibility, NUMA/HSW pairs, /dev/shm, and SGLang symbols.

Options:
  --overlay-dir <dir>   Directory for offline SGLang PR #59492 bundle (default: ../engine_overlay)
  --base-image <img>    Existing Hygon DTK 26.10 or 26.04.1 SGLang image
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

ensure_bw1100_p0_patch_applied() {
  local src_dir="$1"
  if [[ -f "$P0_PATCH_PY" ]]; then
    python3 "$P0_PATCH_PY" "$src_dir"
    return 0
  fi
  echo "[engine] ERROR: Missing BW1100 P0 patch applier at ${P0_PATCH_PY} (diff ref: ${P0_PATCH_TXT})" >&2
  exit 1
}

pack_overlay_bundle() {
  local src_dir="$1"
  export COPYFILE_DISABLE=1
  tar -C "$OVERLAY_DIR" \
    --exclude=".git" \
    --exclude="__pycache__" \
    --exclude=".DS_Store" \
    --exclude="._*" \
    -czf "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" \
    "$(basename "$src_dir")" wheels COMMIT_METADATA.json

  (
    cd "$OVERLAY_DIR"
    if command -v sha256sum >/dev/null 2>&1; then
      sha256sum "sglang_pr${PR_NUMBER}_overlay.tar.gz" wheels/*.whl > SHA256SUMS
    else
      shasum -a 256 "sglang_pr${PR_NUMBER}_overlay.tar.gz" wheels/*.whl > SHA256SUMS
    fi
  )
  echo "[engine] Offline overlay bundle packed: ${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz"
  ls -lh "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" "${OVERLAY_DIR}/SHA256SUMS"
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

    ensure_bw1100_p0_patch_applied "$SRC_DIR"

    echo "[engine] Auditing offline SGLang PR #${PR_NUMBER} Python symbols & BW1100 patches ..."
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

ln_txt = (sglang_pkg / "srt/layers/layernorm.py").read_text(encoding="utf-8")
bm_txt = (sglang_pkg / "kernels/ops/grammar/bitmask_ops.py").read_text(encoding="utf-8")
if "register_buffer" not in ln_txt or 'getattr(torch.version, "hip", None)' not in bm_txt:
    raise SystemExit("BW1100 P0/Wave64 patch verification FAILED")

pyproject = (src_dir / "python" / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
uses_scm = "setuptools_scm" in pyproject or "setuptools-scm" in pyproject
meta = {
    "pr_number": int(pr_num),
    "commit_sha": commit_sha,
    "commit_date": commit_date,
    "verified_symbols": list(required),
    "bw1100_patches_applied": [
        "layernorm_rmsnorm_has_weight_false_register_buffer",
        "bitmask_ops_wave64_num_warps_cap_16",
        "attention_metadata_wave64_num_warps_cap_16",
        "muse_glimmer_format_could_start_header_whitespace_order",
        "py310_tomllib_tomli_fallback",
    ],
    "dual_dtk_support": ["dtk2610-py3.12", "dtk26041-py3.10"],
    "uses_setuptools_scm": uses_scm,
}
meta_out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
print("[engine] Offline symbol & patch audit PASSED:", json.dumps(meta, ensure_ascii=False))
PY

    PIP_PY="$(resolve_pip_python)"
    echo "[engine] Downloading linux_x86_64 offline wheels (cp310/cp312/abi3/any) via ${PYPI_MIRROR_URL} ..."
    for pkg in "tomli>=2.0.1" "compressed-tensors==0.18.0" "easydict" "partial-json-parser" "interegular" "openai-harmony==0.0.4"; do
      "$PIP_PY" -m pip download -i "$PYPI_MIRROR_URL" --only-binary=:all: --platform manylinux2014_x86_64 \
        --python-version 310 --implementation cp --no-deps -d "${OVERLAY_DIR}/wheels" "$pkg" || true
    done
    for pyver in 310 312; do
      for pkg in "sglang-router" "blake3>=1.0.0" "apache-tvm-ffi==0.1.11" "av>=14.0.0" "pybase64" "xxhash" "setproctitle" "tml-renderers==0.4.2" "meteorjson>=3.13.0,<4"; do
        "$PIP_PY" -m pip download -i "$PYPI_MIRROR_URL" --only-binary=:all: --platform manylinux2014_x86_64 \
          --python-version "$pyver" --implementation cp --no-deps -d "${OVERLAY_DIR}/wheels" "$pkg" || \
        "$PIP_PY" -m pip download -i "$PYPI_MIRROR_URL" --only-binary=:all: --platform manylinux_2_28_x86_64 \
          --python-version "$pyver" --implementation cp --no-deps -d "${OVERLAY_DIR}/wheels" "$pkg" || true
      done
    done

    pack_overlay_bundle "$SRC_DIR"
    ;;

  apply-in-place)
    # DTK 26.10 COV6 protection: unset any legacy COV5 clang wrapper before Python/Triton touches environment
    unset TRITON_HIP_CLANG_PATH || true

    if [[ -f "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz" && ! -d "${OVERLAY_DIR}/sglang-pr${PR_NUMBER}" ]]; then
      echo "[engine] Extracting ${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz ..."
      tar -C "$OVERLAY_DIR" -xzf "${OVERLAY_DIR}/sglang_pr${PR_NUMBER}_overlay.tar.gz"
    fi
    SRC_DIR="${OVERLAY_DIR}/sglang-pr${PR_NUMBER}"
    if [[ ! -d "${SRC_DIR}/python" ]]; then
      echo "[engine] ERROR: Missing ${SRC_DIR}/python. Run fetch-online first." >&2
      exit 1
    fi

    ensure_bw1100_p0_patch_applied "$SRC_DIR"

    echo "[engine] Inspecting container DTK / Python / Torch / NumPy ABI baseline ..."
    python3 - <<'PY'
import os, sys
print(f"[dtk-probe] python={sys.version.split()[0]} executable={sys.executable}")
try:
    import numpy as np
    print(f"[dtk-probe] numpy={np.__version__}")
    if int(np.__version__.split(".")[0]) >= 2:
        print("[dtk-probe] WARN: numpy>=2 detected; Hygon torch+dtk requires numpy<2 (1.26.x)!", file=sys.stderr)
except Exception as e:
    print(f"[dtk-probe] numpy probe: {e}")
try:
    import torch
    print(f"[dtk-probe] torch={torch.__version__} hip={getattr(torch.version, 'hip', None)}")
except Exception as e:
    print(f"[dtk-probe] torch probe: {e}")
for p in ("/opt/dtk", "/opt/hyhal"):
    if os.path.exists(p):
        print(f"[dtk-probe] path {p} -> {os.path.realpath(p)}")
PY

    echo "[engine] Installing offline sglang-router & missing-only auxiliary wheels (zero DTK binary overwrites) ..."
    if [[ -d "${OVERLAY_DIR}/wheels" ]]; then
      python3 - "${OVERLAY_DIR}/wheels" <<'PY'
import importlib, subprocess, sys
from pathlib import Path

wheels_dir = Path(sys.argv[1])
if not any(wheels_dir.glob("*.whl")):
    print("[wheels] No offline wheels directory entries found; skipping.")
    raise SystemExit(0)

def pip_install_offline(pkg_name: str, required: bool = False) -> None:
    cmd = [
        sys.executable, "-m", "pip", "install",
        "--no-index", "--find-links", str(wheels_dir),
        "--no-deps", "--ignore-requires-python",
        pkg_name,
    ]
    rc = subprocess.call(cmd)
    if rc != 0 and required:
        raise SystemExit(f"Required offline wheel install failed for {pkg_name}")

# 1. Always install/update sglang-router (--no-deps)
if any(wheels_dir.glob("sglang_router*.whl")):
    pip_install_offline("sglang-router", required=True)

# 2. Install auxiliary packages ONLY if currently missing in the container
aux_candidates = [
    ("blake3", "blake3", "blake3*.whl"),
    ("tvm_ffi", "apache-tvm-ffi", "apache_tvm_ffi*.whl"),
    ("compressed_tensors", "compressed-tensors", "compressed_tensors*.whl"),
    ("av", "av", "av-*.whl"),
    ("easydict", "easydict", "easydict*.whl"),
    ("pybase64", "pybase64", "pybase64*.whl"),
    ("xxhash", "xxhash", "xxhash*.whl"),
    ("setproctitle", "setproctitle", "setproctitle*.whl"),
    ("partial_json_parser", "partial-json-parser", "partial_json_parser*.whl"),
    ("interegular", "interegular", "interegular*.whl"),
    ("openai_harmony", "openai-harmony", "openai_harmony*.whl"),
    ("tml_renderers", "tml-renderers", "tml_renderers*.whl"),
    ("meteorjson", "meteorjson", "meteorjson*.whl"),
]
if sys.version_info < (3, 11):
    aux_candidates.insert(0, ("tomli", "tomli", "tomli*.whl"))

for mod_name, pkg_name, glob_pat in aux_candidates:
    try:
        importlib.import_module(mod_name)
    except ImportError:
        if any(wheels_dir.glob(glob_pat)):
            print(f"[wheels] Module '{mod_name}' missing in container -> installing offline '{pkg_name}' (--no-deps)...")
            pip_install_offline(pkg_name, required=False)
PY
    fi

    echo "[engine] Overlaying sglang PR #${PR_NUMBER} (--no-deps --no-build-isolation --ignore-requires-python, SGLANG_BUILD_RUST_EXTS=none) ..."
    SGLANG_BUILD_RUST_EXTS="${SGLANG_BUILD_RUST_EXTS:-none}" \
      python3 -m pip install --no-deps --no-build-isolation --ignore-requires-python -e "${SRC_DIR}/python"

    # Guarantee import precedence ahead of legacy /home/sglang/sglang-das/python
    python3 - "${SRC_DIR}/python" <<'PY'
import site, sys
from pathlib import Path

overlay_py = str(Path(sys.argv[1]).resolve())
site_dirs = [p for p in site.getsitepackages() if Path(p).is_dir()]
if site_dirs:
    pth = Path(site_dirs[0]) / "00_sglang_pr59492_overlay.pth"
    pth.write_text(f"import sys; sys.path.insert(0, {overlay_py!r})\n", encoding="utf-8")
    print(f"[engine] Wrote high-priority import hook: {pth} -> {overlay_py}")
PY

    PYTHONPATH="${SRC_DIR}/python${PYTHONPATH:+:${PYTHONPATH}}" python3 "$AUDIT_PY" --mode engine-only
    ;;

  build-container)
    RUNTIME="docker"
    if ! command -v docker >/dev/null 2>&1 && command -v nerdctl >/dev/null 2>&1; then
      RUNTIME="nerdctl"
    fi
    DEV_ARGS=()
    [[ -e /dev/kfd ]] && DEV_ARGS+=(--device=/dev/kfd)
    [[ -e /dev/mkfd ]] && DEV_ARGS+=(--device=/dev/mkfd)
    [[ -e /dev/dri ]] && DEV_ARGS+=(--device=/dev/dri)
    [[ -d /opt/hyhal ]] && DEV_ARGS+=(-v /opt/hyhal:/opt/hyhal:ro)
    [[ -d /usr/local/hyhal ]] && DEV_ARGS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)
    # CRITICAL: Never bind-mount host /opt/dtk so DTK 26.10 inside image is never shadowed by host DTK 26.04!

    echo "[engine] Building ${TARGET_DTK_IMAGE} from ${BASE_DTK_IMAGE} via ${RUNTIME} ..."
    "$RUNTIME" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    "$RUNTIME" run -d --name "$CONTAINER_NAME" \
      "${DEV_ARGS[@]:+${DEV_ARGS[@]}}" \
      -v "${KIT_ROOT}:/workspace/muse_kit" \
      "$BASE_DTK_IMAGE" sleep 600
    # Use `bash -lc` so /etc/profile.d/vendor.sh loads DTK dynamic library paths
    "$RUNTIME" exec "$CONTAINER_NAME" bash -lc \
      "bash /workspace/muse_kit/bin/02_prepare_sglang_dtk.sh apply-in-place --overlay-dir /workspace/muse_kit/engine_overlay"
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
