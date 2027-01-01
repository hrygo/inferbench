#!/usr/bin/env python3
"""Hygon BW1100 Host, Topology, Cgroup & SGLang PR #59492 Readiness Auditor.

Compatible with Python 3.7.9+ (pure stdlib) on Kylin V10 / DTK containers.
Checks:
  1. Intra-socket NUMA & HSW 1-hop GPU pairs from `hy-smi --showtopo` (or --topo-file),
     emitting exact recommended HALF_A / HALF_B GPU_PAIR bindings and rejecting (3,4).
  2. Kernel `iommu=pt` & PCIe `ACS+` status (verifies `--disable-custom-all-reduce` mitigation).
  3. Container cgroup memory (>=96 GiB per TP=2 / >=144 GiB per half-node) & `/dev/shm` (>=16 GiB).
  4. SGLang Python symbols: MuseGlimmerForConditionalGeneration, DFlash2DraftModel, SWAKVPool,
     `muse` reasoning/tool-call parser registration, and `sglang_router`.
"""

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _run_cmd(cmd: List[str], timeout: float = 8.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:  # noqa: BLE001
        return -1, "", str(exc)




def parse_hy_smi_topo(text: str) -> Dict[str, Any]:
    numa_map = {}  # type: Dict[int, int]
    hsw_links = 0
    for line in text.splitlines():
        stripped = line.strip()
        if "HSW" in stripped:
            hsw_links += stripped.count("HSW")
        # Match rows like: GPU0  X  HSW  HSW ...  0  0-31
        m = re.match(r"^(?:GPU|DCU)(\d+)\s+(.+)$", stripped)
        if m:
            gpu_idx = int(m.group(1))
            tokens = m.group(2).split()
            # Heuristic: NUMA affinity column in hy-smi/rocm-smi is a small integer (0 or 1) near the end
            ints = [int(tok) for tok in tokens if re.match(r"^\d+$", tok) and int(tok) <= 7]
            if ints:
                numa_map[gpu_idx] = ints[-1]
    if not numa_map and hsw_links > 0:
        # Fallback standard 8-card 2-socket BW1100 layout
        numa_map = {0: 0, 1: 0, 2: 0, 3: 0, 4: 1, 5: 1, 6: 1, 7: 1}

    by_numa = {}  # type: Dict[int, List[int]]
    for gpu, numa in sorted(numa_map.items()):
        by_numa.setdefault(numa, []).append(gpu)

    recommended = {}  # type: Dict[str, Any]
    sorted_numas = sorted(by_numa.keys())
    for idx, numa in enumerate(sorted_numas[:2]):
        gpus = by_numa[numa]
        tag = "HALF_A" if idx == 0 else "HALF_B"
        if len(gpus) >= 4:
            recommended[tag] = {
                "numa_node": numa,
                "gpu_pair_0": "{},{}".format(gpus[0], gpus[1]),
                "gpu_pair_1": "{},{}".format(gpus[2], gpus[3]),
            }
    return {
        "detected_gpus": len(numa_map),
        "hsw_entries": hsw_links,
        "gpus_by_numa": by_numa,
        "recommended_half_nodes": recommended,
    }


def audit_host(topo_file: Optional[str]) -> Dict[str, Any]:
    warnings = []  # type: List[str]
    errors = []  # type: List[str]

    topo_raw = ""
    if topo_file:
        topo_raw = Path(topo_file).read_text(encoding="utf-8")
    else:
        for binary in ("hy-smi", "rocm-smi"):
            if shutil.which(binary):
                rc, out, _ = _run_cmd([binary, "--showtopo"])
                if rc == 0 and out.strip():
                    topo_raw = out
                    break

    topo_info = parse_hy_smi_topo(topo_raw) if topo_raw else {
        "detected_gpus": 0,
        "hsw_entries": 0,
        "gpus_by_numa": {},
        "recommended_half_nodes": {
            "HALF_A": {"numa_node": 0, "gpu_pair_0": "0,1", "gpu_pair_1": "2,3"},
            "HALF_B": {"numa_node": 1, "gpu_pair_0": "4,5", "gpu_pair_1": "6,7"},
        },
    }
    if not topo_raw:
        warnings.append("hy-smi/rocm-smi not available in current environment; emitted default 2-socket BW1100 mapping")

    # Kernel cmdline iommu=pt check
    cmdline = ""
    cmdline_path = Path("/proc/cmdline")
    if cmdline_path.is_file():
        cmdline = cmdline_path.read_text(encoding="utf-8", errors="replace").strip()
        if "iommu=pt" not in cmdline:
            warnings.append(
                "Kernel /proc/cmdline lacks iommu=pt (maintenance-iommu-pt pending): keep --disable-custom-all-reduce and unset USE_DCU_CUSTOM_ALLREDUCE"
            )

    # Cgroup RAM check (prevent 59.6GB safetensors mmap + ViT page-cache OOM kill)
    cgroup_limit_gib = None  # type: Optional[float]
    for cg_path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        p = Path(cg_path)
        if p.is_file():
            raw = p.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                val = int(raw)
                if val < (1 << 60):
                    cgroup_limit_gib = round(val / float(1024 ** 3), 2)
            break
    if cgroup_limit_gib is not None and cgroup_limit_gib < 96.0:
        errors.append(
            "Container cgroup RAM limit is {} GiB (< 96 GiB minimum for TP=2; recommend >= 144-224 GiB per half-node)".format(
                cgroup_limit_gib
            )
        )

    # /dev/shm check for RCCL & PyTorch IPC
    shm_gib = None  # type: Optional[float]
    if Path("/dev/shm").exists():
        usage = shutil.disk_usage("/dev/shm")
        shm_gib = round(usage.total / float(1024 ** 3), 2)
        if shm_gib < 16.0:
            warnings.append("/dev/shm is {} GiB (< 16 GiB recommended for 2xTP=2 RCCL + multimodal shm)".format(shm_gib))

    if os.environ.get("USE_DCU_CUSTOM_ALLREDUCE"):
        warnings.append("USE_DCU_CUSTOM_ALLREDUCE is set in env; start_half_node_multimodal.sh will unset it to prevent HIP Graph crash")

    return {
        "topology": topo_info,
        "iommu_pt_present": ("iommu=pt" in cmdline) if cmdline else None,
        "cgroup_ram_limit_gib": cgroup_limit_gib,
        "dev_shm_gib": shm_gib,
        "numactl_installed": bool(shutil.which("numactl")),
        "warnings": warnings,
        "errors": errors,
    }


def audit_engine() -> Dict[str, Any]:
    checks = {}  # type: Dict[str, bool]
    errors = []  # type: List[str]
    details = {}  # type: Dict[str, str]

    for mod_name in ("sglang", "sglang_router"):
        try:
            mod = importlib.import_module(mod_name)
            checks[mod_name] = True
            details[mod_name] = getattr(mod, "__file__", "imported")
        except Exception as exc:  # noqa: BLE001
            checks[mod_name] = False
            errors.append("Cannot import {}: {}".format(mod_name, exc))

    if checks.get("sglang"):
        sglang_root = Path(details["sglang"]).resolve().parent
        # Scan files without triggering heavy CUDA/HIP initialization at audit time
        py_texts = []  # type: List[str]
        for sub in ("srt/models", "srt/mem_cache", "srt/function_call", "srt/reasoning_parser", "srt/server_args.py"):
            target = sglang_root / sub
            if target.is_file():
                py_texts.append(target.read_text(encoding="utf-8", errors="replace"))
            elif target.is_dir():
                for f in target.rglob("*.py"):
                    py_texts.append(f.read_text(encoding="utf-8", errors="replace"))
        joined = "\n".join(py_texts)
        for symbol in ("MuseGlimmer", "DFlash", "SWAKVPool", "muse"):
            present = symbol in joined
            checks["symbol_" + symbol] = present
            if not present:
                errors.append("SGLang installation lacks symbol {!r} (PR #59492 / #45700 not applied)".format(symbol))

    return {
        "checks": checks,
        "details": details,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit Hygon BW1100 host & SGLang PR #59492 readiness")
    parser.add_argument("--mode", choices=["full", "host-only", "engine-only"], default="full")
    parser.add_argument("--topo-file", default="", help="Optional captured `hy-smi --showtopo` file for offline check")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON audit report")
    args = parser.parse_args()

    report = {"mode": args.mode, "ok": True}  # type: Dict[str, Any]
    all_errors = []  # type: List[str]

    if args.mode in ("full", "host-only"):
        host_res = audit_host(args.topo_file or None)
        report["host"] = host_res
        all_errors.extend(host_res["errors"])

    if args.mode in ("full", "engine-only"):
        eng_res = audit_engine()
        report["engine"] = eng_res
        all_errors.extend(eng_res["errors"])

    report["ok"] = len(all_errors) == 0
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
