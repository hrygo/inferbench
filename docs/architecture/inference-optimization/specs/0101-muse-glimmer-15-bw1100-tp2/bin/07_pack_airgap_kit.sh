#!/usr/bin/env bash
# 07_pack_airgap_kit.sh — Audit redlines (zero internal IPs/tokens, LF line endings) and package air-gap tarball.
# Includes scripts, studies, plan docs, and engine_overlay/sglang_pr59492_overlay.tar.gz (+ linux wheels),
# while keeping 60+ GiB model weights separate for `01_prepare_weights.sh --mode pack` 16 GiB chunked transfer.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${KIT_ROOT}/dist"
mkdir -p "$DIST_DIR"

echo "[pack] Auditing kit files for forbidden private LAN IP literals or leaked tokens ..."
python3 - "$KIT_ROOT" <<'PY'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
for cand in root.resolve().parents:
    if (cand / "inferbench" / "__init__.py").is_file():
        sys.path.insert(0, str(cand))
        break
try:
    from inferbench.domain.policies import scan_text_for_secrets
except Exception:
    scan_text_for_secrets = None

# Allow 127.0.0.1, 0.0.0.0, and RFC 5737 TEST-NET-1/2/3; block private LAN literals 10.x / 172.16-31.x / 192.168.x
lan_ip_re = re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")
secret_fallback_re = re.compile(r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA|EC|OPENSSH) PRIVATE KEY-----)")

checked = 0
for p in sorted(root.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(root).as_posix()
    if (
        rel.startswith((
            "dist/",
            "var/",
            "logs_",
            "rendered_studies/",
            "scorecards/",
            "intel_500_results/",
            "weights/",
            "weights_relay_chunks/",
            "engine_overlay/sglang-pr",
        ))
        or "/__pycache__/" in f"/{rel}"
        or p.name.startswith("._")
        or p.name == ".DS_Store"
        or rel.endswith((".tar.gz", "env.bw1100.local", ".pyc", ".whl", ".safetensors", ".bin", ".db", ".db-shm", ".db-wal"))
    ):
        continue
    raw = p.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise SystemExit(f"UTF-8 BOM detected in {rel}")
    if b"\r\n" in raw:
        raise SystemExit(f"CRLF line ending detected in {rel}")
    txt = raw.decode("utf-8")
    m = lan_ip_re.search(txt)
    if m:
        raise SystemExit(f"Private LAN IP literal {m.group(0)} found in {rel}")
    if scan_text_for_secrets is not None:
        hits = scan_text_for_secrets(txt)
        if hits:
            raise SystemExit(f"Secret pattern {hits} detected in {rel}")
    elif secret_fallback_re.search(txt):
        raise SystemExit(f"Secret token/private-key pattern detected in {rel}")
    checked += 1

print(f"[pack] Security & encoding audit PASSED across {checked} files.")
PY

ARCHIVE="${DIST_DIR}/muse-glimmer-15-bw1100-tp2-kit.tar.gz"
MANIFEST="${DIST_DIR}/SHA256SUMS"

export COPYFILE_DISABLE=1
rm -rf "${KIT_ROOT}/var"
find "$KIT_ROOT" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
find "$KIT_ROOT" \( -name ".DS_Store" -o -name "._*" \) -type f -delete 2>/dev/null || true

KIT_NAME="$(basename "$KIT_ROOT")"
tar -C "$(dirname "$KIT_ROOT")" \
  --exclude="${KIT_NAME}/dist" \
  --exclude="${KIT_NAME}/var" \
  --exclude="${KIT_NAME}/weights" \
  --exclude="${KIT_NAME}/weights_relay_chunks" \
  --exclude="${KIT_NAME}/logs_*" \
  --exclude="${KIT_NAME}/env.bw1100.local" \
  --exclude="${KIT_NAME}/intel_500_results" \
  --exclude="${KIT_NAME}/rendered_studies" \
  --exclude="${KIT_NAME}/scorecards" \
  --exclude="${KIT_NAME}/engine_overlay/sglang-pr*" \
  --exclude="__pycache__" \
  --exclude=".DS_Store" \
  --exclude="._*" \
  -czf "$ARCHIVE" "$KIT_NAME"

(
  cd "$DIST_DIR"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$(basename "$ARCHIVE")" > "$MANIFEST"
  else
    shasum -a 256 "$(basename "$ARCHIVE")" > "$MANIFEST"
  fi
)

ls -lh "$ARCHIVE" "$MANIFEST"
cat "$MANIFEST"
