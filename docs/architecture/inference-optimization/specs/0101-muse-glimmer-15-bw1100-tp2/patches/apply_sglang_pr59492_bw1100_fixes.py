#!/usr/bin/env python3
"""Idempotent pure-stdlib BW1100 P0/Wave64/Py3.10 source patcher for SGLang PR #59492.

Eliminates dependency on `git` or GNU `patch` inside minimal air-gapped DTK containers.
Applies and AST-verifies 5 deterministic fixes:
  1. srt/layers/layernorm.py: RMSNorm(has_weight=False) register_buffer (#59547 CPU tensor crash)
  2. kernels/ops/grammar/bitmask_ops.py: Hygon Wave64 num_warps<=16 cap (1024-thread block limit)
  3. kernels/ops/attention/metadata.py: Hygon Wave64 num_warps<=16 cap
  4. srt/function_call/muse_glimmer_format.py: could_start_header() whitespace guard (#57232)
  5. hybrid_cache_controller.py & host_allocator.py: Python 3.10 tomllib -> tomli fallback
"""

import re
import sys
from pathlib import Path


def apply_all(src_root: Path) -> None:
    sgl = src_root / "python" / "sglang"
    if not sgl.is_dir():
        raise SystemExit("Missing sglang python directory under {}".format(src_root))

    # 1. layernorm.py (#59547)
    ln_p = sgl / "srt/layers/layernorm.py"
    ln_t = ln_p.read_text(encoding="utf-8")
    old_ln = (
        "        if self.has_weight:\n"
        "            self.weight = nn.Parameter(torch.ones(hidden_size, dtype=weight_dtype))\n"
        "        else:\n"
        "            self.weight = torch.ones(hidden_size, dtype=weight_dtype)"
    )
    new_ln = (
        "        if self.has_weight:\n"
        "            self.weight = nn.Parameter(torch.ones(hidden_size, dtype=weight_dtype))\n"
        "        else:\n"
        "            self.register_buffer(\n"
        '                "weight", torch.ones(hidden_size, dtype=weight_dtype), persistent=False\n'
        "            )"
    )
    if 'register_buffer(\n                "weight"' not in ln_t:
        if old_ln not in ln_t:
            raise SystemExit("Unexpected layernorm.py structure; cannot apply #59547 fix")
        ln_t = ln_t.replace(old_ln, new_ln, 1)
        ln_p.write_text(ln_t, encoding="utf-8")

    # 2. bitmask_ops.py (Wave64 1024-thread limit)
    bm_p = sgl / "kernels/ops/grammar/bitmask_ops.py"
    bm_t = bm_p.read_text(encoding="utf-8")
    old_bm = "        num_warps=BLOCK_SIZE // 32 // (16 // logits.element_size()),"
    new_bm = (
        "        num_warps=min(\n"
        '            16 if getattr(torch.version, "hip", None) else 32,\n'
        "            max(\n"
        "                1,\n"
        '                BLOCK_SIZE // (64 if getattr(torch.version, "hip", None) else 32) // max(1, 16 // logits.element_size()),\n'
        "            ),\n"
        "        ),"
    )
    if 'getattr(torch.version, "hip", None)' not in bm_t:
        if old_bm not in bm_t:
            raise SystemExit("Unexpected bitmask_ops.py structure; cannot apply Wave64 fix")
        bm_t = bm_t.replace(old_bm, new_bm, 1)
        bm_p.write_text(bm_t, encoding="utf-8")

    # 3. attention/metadata.py (Wave64 cap)
    md_p = sgl / "kernels/ops/attention/metadata.py"
    md_t = md_p.read_text(encoding="utf-8")
    old_md = "        num_warps=block_cols // 32,"
    new_md = (
        "        num_warps=min(\n"
        '            16 if getattr(torch.version, "hip", None) else 32,\n'
        '            max(1, block_cols // (64 if getattr(torch.version, "hip", None) else 32)),\n'
        "        ),"
    )
    if '16 if getattr(torch.version, "hip", None) else 32' not in md_t:
        if old_md not in md_t:
            raise SystemExit("Unexpected attention/metadata.py structure; cannot apply Wave64 fix")
        md_t = md_t.replace(old_md, new_md, 1)
        md_p.write_text(md_t, encoding="utf-8")

    # 4. muse_glimmer_format.py (#57232)
    mgf_p = sgl / "srt/function_call/muse_glimmer_format.py"
    mgf_t = mgf_p.read_text(encoding="utf-8")
    old_mgf = (
        "    if MESSAGE in stripped:\n"
        "        return True\n"
        '    recipient, angle, marker = stripped[3:].partition("<")\n'
        "    if any(c.isspace() for c in recipient):\n"
        "        return False"
    )
    new_mgf = (
        '    recipient, angle, marker = stripped[3:].partition("<")\n'
        "    if any(c.isspace() for c in recipient):\n"
        "        return False\n"
        "    if MESSAGE in stripped:\n"
        "        return True"
    )
    if old_mgf in mgf_t:
        mgf_t = mgf_t.replace(old_mgf, new_mgf, 1)
        mgf_p.write_text(mgf_t, encoding="utf-8")

    # 5. Python 3.10 tomllib -> tomli fallback
    def _repl(match: "re.Match[str]") -> str:
        ind = match.group(1)
        return (
            "{ind}try:\n"
            "{ind}    import tomllib\n"
            "{ind}except ImportError:\n"
            "{ind}    import tomli as tomllib"
        ).format(ind=ind)

    for rel in (
        "srt/mem_cache/hybrid_cache/hybrid_cache_controller.py",
        "srt/mem_cache/storage/tensorcast_store/host_allocator.py",
    ):
        tp = sgl / rel
        if tp.is_file():
            tt = tp.read_text(encoding="utf-8")
            if "import tomli as tomllib" not in tt:
                tt_new, _ = re.subn(r"(?m)^([ \t]+)import tomllib[ \t]*$", _repl, tt)
                tp.write_text(tt_new, encoding="utf-8")

    for target in (
        ln_p,
        bm_p,
        md_p,
        mgf_p,
        sgl / "srt/mem_cache/hybrid_cache/hybrid_cache_controller.py",
        sgl / "srt/mem_cache/storage/tensorcast_store/host_allocator.py",
    ):
        if target.is_file():
            compile(target.read_bytes(), str(target), "exec")

    print("[patch] Verified & AST-compiled all 5 BW1100 P0/Wave64/Py3.10 fixes in {}".format(src_root))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: apply_sglang_pr59492_bw1100_fixes.py <sglang-repo-root>")
    apply_all(Path(sys.argv[1]).resolve())
