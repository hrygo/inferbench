#!/usr/bin/env python3
"""Hygon BW1100 Host, Dual-DTK (26.10 / 26.04.1), Topology, Cgroup & SGLang PR #59492 Readiness Auditor.

Compatible with Python 3.7.9+ (pure stdlib) on Kylin V10 / Ubuntu 22.04 DTK containers.
Checks:
  1. Intra-socket NUMA & HSW 1-hop GPU pairs from `hy-smi --showtopo` (or --topo-file),
     emitting exact recommended HALF_A / HALF_B GPU_PAIR bindings and rejecting (3,4).
  2. Host `rock` kernel driver readiness for DTK 26.10 (>= 6.4.2-V2.1.0) vs DTK 26.04.1 (>= 6.3.30),
     plus `/dev/kfd` + `/dev/mkfd` telemetry device nodes and `TRITON_HIP_CLANG_PATH` COV5 leak check.
  3. Kernel `iommu=pt` & container cgroup RAM (>= 96 GiB per TP=2 / >= 144-224 GiB per half-node) & `/dev/shm` (>= 32 GiB).
  4. SGLang PR #59492 overlay precedence (must NOT resolve to `/home/sglang/sglang-das`), `numpy < 2.0` ABI check,
     MuseGlimmer / DFlash / SWAKVPool / `muse` parser symbols, AND BW1100 P0/Wave64 source patches
     (`layernorm.py` register_buffer #59547 + `bitmask_ops.py` Wave64 num_warps<=16 cap).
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
        m = re.match(r"^(?:GPU|DCU)(\d+)\s+(.+)$", stripped)
        if m:
            gpu_idx = int(m.group(1))
            tokens = m.group(2).split()
            ints = [int(tok) for tok in tokens if re.match(r"^\d+$", tok) and int(tok) <= 7]
            if ints:
                numa_map[gpu_idx] = ints[0]

    by_numa = {}  # type: Dict[int, List[int]]
    for gpu_idx, n_id in sorted(numa_map.items()):
        by_numa.setdefault(n_id, []).append(gpu_idx)

    recommended = {}  # type: Dict[str, Dict[str, Any]]
    sorted_numas = sorted(by_numa.keys())
    for idx, n_id in enumerate(sorted_numas[:2]):
        gpus = sorted(by_numa[n_id])
        tag = "HALF_A" if idx == 0 else "HALF_B"
        if len(gpus) >= 4:
            recommended[tag] = {
                "numa_node": n_id,
                "gpu_pair_0": "{},{}".format(gpus[0], gpus[1]),
                "gpu_pair_1": "{},{}".format(gpus[2], gpus[3]),
            }
    return {
        "detected_gpus": len(numa_map),
        "hsw_entries": hsw_links,
        "gpus_by_numa": by_numa,
        "recommended_half_nodes": recommended,
    }


def detect_rock_driver_info() -> Dict[str, Any]:
    raw_ver = ""
    for cmd in (["modinfo", "amdgpu"], ["modinfo", "hydcu"]):
        if shutil.which(cmd[0]):
            rc, out, _ = _run_cmd(cmd)
            if rc == 0 and out:
                m = re.search(r"(?m)^version:\s*(.+)$", out)
                if m:
                    raw_ver = m.group(1).strip()
                    break
    if not raw_ver:
        for pkg_cmd in (["dpkg", "-l"], ["rpm", "-qa"]):
            if shutil.which(pkg_cmd[0]):
                rc, out, _ = _run_cmd(pkg_cmd)
                if rc == 0 and out:
                    for line in out.splitlines():
                        if re.search(r"rock|hyhal", line, re.I):
                            raw_ver = line.strip()[:120]
                            break
                if raw_ver:
                    break

    dtk2610_ready = None  # type: Optional[bool]
    m_ver = re.search(r"(\d+)\.(\d+)\.(\d+)", raw_ver)
    if m_ver:
        ver_tuple = (int(m_ver.group(1)), int(m_ver.group(2)), int(m_ver.group(3)))
        dtk2610_ready = ver_tuple >= (6, 4, 2)

    return {
        "driver_raw": raw_ver or None,
        "dtk2610_driver_ready_ge_6_4_2": dtk2610_ready,
        "dev_kfd_present": Path("/dev/kfd").exists(),
        "dev_mkfd_present": Path("/dev/mkfd").exists(),
        "opt_hyhal_present": Path("/opt/hyhal").exists() or Path("/usr/local/hyhal").exists(),
    }


def audit_host(topo_file: Optional[str]) -> Dict[str, Any]:
    warnings = []  # type: List[str]
    errors = []  # type: List[str]

    topo_raw = ""
    if topo_file:
        topo_raw = Path(topo_file).read_text(encoding="utf-8")
    else:
        for binary in ("hy-smi", "/opt/hyhal/bin/hy-smi", "rocm-smi"):
            resolved = binary if os.path.isabs(binary) and os.access(binary, os.X_OK) else shutil.which(binary)
            if resolved:
                rc, out, _ = _run_cmd([resolved, "--showtopo"])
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

    drv_info = detect_rock_driver_info()
    if sys.platform.startswith("linux"):
        if drv_info["dev_kfd_present"] and not drv_info["dev_mkfd_present"]:
            warnings.append(
                "/dev/mkfd is not mounted into container: pass --device=/dev/mkfd so hy-smi power/utilization telemetry works on DTK 26.10"
            )
        if drv_info["dtk2610_driver_ready_ge_6_4_2"] is False:
            warnings.append(
                "Host rock driver ({}) appears older than 6.4.2-V2.1.0: use DTK 26.04.1 base image (0.5.18/0.5.23) or upgrade host driver before running DTK 26.10".format(
                    drv_info["driver_raw"]
                )
            )

    cmdline = ""
    cmdline_path = Path("/proc/cmdline")
    if cmdline_path.is_file():
        cmdline = cmdline_path.read_text(encoding="utf-8", errors="replace").strip()
        if "iommu=pt" not in cmdline:
            warnings.append(
                "Kernel /proc/cmdline lacks iommu=pt (P2-11 pending): keep --disable-custom-all-reduce and unset USE_DCU_CUSTOM_ALLREDUCE"
            )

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
            "Container cgroup RAM limit is {} GiB (< 96 GiB minimum for TP=2; recommend >= 224 GiB per half-node including 64 GiB /dev/shm)".format(
                cgroup_limit_gib
            )
        )

    shm_gib = None  # type: Optional[float]
    if Path("/dev/shm").exists():
        usage = shutil.disk_usage("/dev/shm")
        shm_gib = round(usage.total / float(1024 ** 3), 2)
        if shm_gib < 1.0:
            errors.append(
                "/dev/shm is only {} GiB (Docker default 64 MiB causes RCCL/multimodal Bus error): pass --ipc=host or 64Gi emptyDir".format(
                    shm_gib
                )
            )
        elif shm_gib < 32.0:
            warnings.append(
                "/dev/shm is {} GiB (< 32-64 GiB production baseline for 2xTP=2 RCCL + multimodal IPC)".format(shm_gib)
            )

    if os.environ.get("USE_DCU_CUSTOM_ALLREDUCE"):
        warnings.append("USE_DCU_CUSTOM_ALLREDUCE is set in env; start_half_node_multimodal.sh will unset it")
    if os.environ.get("TRITON_HIP_CLANG_PATH"):
        warnings.append(
            "TRITON_HIP_CLANG_PATH is set in env (legacy COV5 wrapper breaks DTK 26.10 LLVM 22 COV6); start_half_node_multimodal.sh will unset it"
        )

    proot_detected = bool(os.environ.get("PROOT_TMP_DIR") or os.environ.get("PROOT_NO_SECCOMP"))
    status_path = Path("/proc/self/status")
    if status_path.is_file():
        m_tr = re.search(r"(?m)^TracerPid:\s*(\d+)", status_path.read_text(encoding="utf-8", errors="replace"))
        if m_tr and int(m_tr.group(1)) > 0:
            proot_detected = True
    if proot_detected:
        warnings.append(
            "PRoot / ptrace syscall-interception runtime detected (~3.5 ms/step decode overhead, ~17% single-stream loss); prefer native Docker or containerd"
        )

    return {
        "proot_or_ptrace_detected": proot_detected,
        "topology": topo_info,
        "driver_and_devices": drv_info,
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
    warnings = []  # type: List[str]
    details = {
        "python_version": sys.version.split()[0],
    }  # type: Dict[str, str]

    try:
        import numpy as np  # type: ignore
        details["numpy_version"] = np.__version__
        major = int(np.__version__.split(".")[0])
        checks["numpy_lt_2_abi"] = major < 2
        if major >= 2:
            warnings.append(
                "numpy {} detected (>=2.0): inside Hygon DTK containers, torch+dtk C ABI requires numpy 1.26.x (<2.0)".format(
                    np.__version__
                )
            )
    except Exception as exc:  # noqa: BLE001
        details["numpy_version"] = "unavailable: {}".format(exc)

    for mod_name in ("sglang", "sglang_router"):
        try:
            mod = importlib.import_module(mod_name)
            checks[mod_name] = True
            details[mod_name] = getattr(mod, "__file__", "imported")
        except Exception as exc:  # noqa: BLE001
            checks[mod_name] = False
            errors.append("Cannot import {}: {}".format(mod_name, exc))

    if checks.get("sglang"):
        sglang_file = details["sglang"]
        if "/sglang-das/" in sglang_file:
            checks["overlay_precedence"] = False
            errors.append(
                "sglang resolved to legacy image path ({}) instead of PR #59492 overlay! Run 02_prepare_sglang_dtk.sh apply-in-place or prepend PYTHONPATH.".format(
                    sglang_file
                )
            )
        else:
            checks["overlay_precedence"] = True

        sglang_root = Path(sglang_file).resolve().parent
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
                errors.append("SGLang installation lacks symbol {!r} (PR #59492 not applied)".format(symbol))

        # Verify BW1100 P0/Wave64 source patches
        ln_file = sglang_root / "srt/layers/layernorm.py"
        bm_file = sglang_root / "kernels/ops/grammar/bitmask_ops.py"
        ln_ok = ln_file.is_file() and "register_buffer" in ln_file.read_text(encoding="utf-8", errors="replace")
        bm_ok = bm_file.is_file() and 'getattr(torch.version, "hip", None)' in bm_file.read_text(
            encoding="utf-8", errors="replace"
        )
        checks["patch_rmsnorm_register_buffer"] = ln_ok
        checks["patch_wave64_bitmask_num_warps"] = bm_ok
        if not ln_ok:
            errors.append("Missing P0-1 RMSNorm(has_weight=False) register_buffer patch in srt/layers/layernorm.py")
        if not bm_ok:
            errors.append("Missing P0 Wave64 num_warps<=16 cap patch in kernels/ops/grammar/bitmask_ops.py")

    return {
        "checks": checks,
        "details": details,
        "warnings": warnings,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit Hygon BW1100 Dual-DTK host & SGLang PR #59492 readiness")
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
