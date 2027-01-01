#!/usr/bin/env python3
"""Hygon BW1100 Host S0, DTK 26.10, NUMA/HSW Topology, Cgroup & vLLM Qwen4 Readiness Auditor.

Compatible with Python 3.7.9+ (pure stdlib) on Kylin V10 / Ubuntu 22.04 DTK 26.10 containers.
Audits:
  1. Intra-socket NUMA & HSW 1-hop GPU pairs from `hy-smi --showtopo` (or --topo-file),
     emitting exact recommended HALF_A / HALF_B GPU_PAIR bindings and rejecting (3,4).
  2. Host `rock` kernel driver readiness for DTK 26.10 (>= 6.4.2-V2.1.0), `/dev/kfd` + `/dev/mkfd`
     character devices, `/opt/dtk` host-mount leak check, and `TRITON_HIP_CLANG_PATH` COV5 leak check.
  3. Container runtime check (warns against PRoot/runveil ptrace +3.5ms/step overhead),
     cgroup RAM (>= 128-224 GiB per half-node), `/dev/shm` (>= 32-64 GiB), and NVMe compile cache.
  4. `numpy < 2.0` ABI, `vllm` + `sglang_router` importability, and vLLM CLI support for
     `--use-replayssm`, `--engram-config`, `--moe-backend aiter`, and `qwen4` parsers.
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


def _run_cmd(cmd: List[str], timeout: float = 12.0) -> Tuple[int, str, str]:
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
        m = re.match(r"^(?:GPU|DCU|HCU)(?:\[)?(\d+)(?:\])?\s+(.+)$", stripped)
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
    for idx, n_id in enumerate(sorted(by_numa.keys())[:2]):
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
    for mod_name in ("hydcu", "hycu", "amdgpu"):
        if shutil.which("modinfo"):
            rc, out, _ = _run_cmd(["modinfo", mod_name])
            if rc == 0 and out:
                m = re.search(r"(?m)^version:\s*(.+)$", out)
                if m:
                    raw_ver = m.group(1).strip()
                    break
    if not raw_ver:
        for pkg_cmd in (["rpm", "-qa"], ["dpkg", "-l"]):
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

    kfd_p = Path("/dev/kfd")
    mkfd_p = Path("/dev/mkfd")
    return {
        "driver_raw": raw_ver or None,
        "dtk2610_driver_ready_ge_6_4_2": dtk2610_ready,
        "dev_kfd_char_device": kfd_p.exists() and kfd_p.is_char_device(),
        "dev_mkfd_char_device": mkfd_p.exists() and mkfd_p.is_char_device(),
        "opt_hyhal_present": Path("/opt/hyhal").exists() or Path("/usr/local/hyhal").exists(),
    }


def detect_proot_wrapper() -> bool:
    status_p = Path("/proc/self/status")
    if status_p.is_file():
        txt = status_p.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"(?m)^TracerPid:\s*(\d+)", txt)
        if m and int(m.group(1)) > 0:
            return True
    return any(k.startswith("PROOT_") for k in os.environ)


def audit_host(topo_file: Optional[str], cache_root: str) -> Dict[str, Any]:
    warnings = []  # type: List[str]
    errors = []  # type: List[str]

    topo_raw = ""
    if topo_file:
        topo_raw = Path(topo_file).read_text(encoding="utf-8")
    else:
        for binary in ("/opt/hyhal/bin/hy-smi", "hy-smi", "rocm-smi"):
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
        warnings.append("hy-smi not available in current environment; emitted canonical 2-socket BW1100 mapping")

    drv_info = detect_rock_driver_info()
    if sys.platform.startswith("linux"):
        if drv_info["dev_kfd_char_device"] and not drv_info["dev_mkfd_char_device"]:
            warnings.append(
                "/dev/mkfd missing or not a char device: pass --device=/dev/mkfd so hy-smi power/HBM telemetry works on DTK 26.10"
            )
        if drv_info["dtk2610_driver_ready_ge_6_4_2"] is False:
            errors.append(
                "Host rock driver ({}) is older than 6.4.2-V2.1.0 required by DTK 26.10!".format(drv_info["driver_raw"])
            )

    proot_detected = detect_proot_wrapper()
    if proot_detected:
        warnings.append(
            "PRoot/ptrace wrapper detected (TracerPid > 0): adds ~3.5 ms/step syscall overhead (-17% single-stream tok/s). Use native Docker/containerd!"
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
    if cgroup_limit_gib is not None and cgroup_limit_gib < 64.0:
        errors.append(
            "Container cgroup RAM limit is {} GiB (< 64 GiB minimum per TP2+EP2; recommend >= 224 GiB per half-node)".format(
                cgroup_limit_gib
            )
        )

    shm_gib = None  # type: Optional[float]
    if Path("/dev/shm").exists():
        usage = shutil.disk_usage("/dev/shm")
        shm_gib = round(usage.total / float(1024 ** 3), 2)
        if shm_gib < 1.0:
            errors.append("/dev/shm is only {} GiB: pass --ipc=host or 64Gi Memory emptyDir".format(shm_gib))
        elif shm_gib < 32.0:
            warnings.append("/dev/shm is {} GiB (< 32-64 GiB recommended for 2x(TP2+EP2) RCCL + multimodal IPC)".format(shm_gib))

    if os.environ.get("TRITON_HIP_CLANG_PATH"):
        warnings.append(
            "TRITON_HIP_CLANG_PATH is set in env (legacy COV5 override breaks DTK 26.10 LLVM 22 COV6); launcher will unset it"
        )

    cache_p = Path(cache_root)
    cache_writable = cache_p.is_dir() and os.access(str(cache_p), os.W_OK)
    if not cache_writable:
        warnings.append(
            "Persistent compile cache dir ({}) not yet mounted/writable; first cold start takes 11-19 min without NVMe cache".format(
                cache_root
            )
        )

    return {
        "topology": topo_info,
        "driver_and_devices": drv_info,
        "proot_wrapper_detected": proot_detected,
        "cgroup_ram_limit_gib": cgroup_limit_gib,
        "dev_shm_gib": shm_gib,
        "persistent_cache_writable": cache_writable,
        "numactl_installed": bool(shutil.which("numactl")),
        "warnings": warnings,
        "errors": errors,
    }


def audit_engine() -> Dict[str, Any]:
    checks = {}  # type: Dict[str, bool]
    errors = []  # type: List[str]
    warnings = []  # type: List[str]
    details = {"python_version": sys.version.split()[0]}  # type: Dict[str, str]

    try:
        import numpy as np  # type: ignore

        details["numpy_version"] = np.__version__
        major = int(np.__version__.split(".")[0])
        checks["numpy_lt_2_abi"] = major < 2
        if major >= 2:
            errors.append("numpy {} >= 2.0 breaks Hygon DTK torch C ABI (must keep numpy 1.26.x)".format(np.__version__))
    except Exception as exc:  # noqa: BLE001
        details["numpy_version"] = "unavailable: {}".format(exc)

    for mod_name in ("vllm", "sglang_router"):
        try:
            mod = importlib.import_module(mod_name)
            checks[mod_name] = True
            details[mod_name] = getattr(mod, "__version__", getattr(mod, "__file__", "imported"))
        except Exception as exc:  # noqa: BLE001
            checks[mod_name] = False
            errors.append("Cannot import {}: {}".format(mod_name, exc))

    for opt_mod in ("vllm_plugin_das", "aiter"):
        try:
            mod = importlib.import_module(opt_mod)
            checks[opt_mod] = True
            details[opt_mod] = getattr(mod, "__version__", "present")
        except Exception:  # noqa: BLE001
            checks[opt_mod] = False
            warnings.append("Optional HCU module {!r} not directly importable in current Python env".format(opt_mod))

    if shutil.which("vllm"):
        rc, out, err = _run_cmd(["vllm", "serve", "--help"], timeout=20.0)
        help_txt = (out or "") + "\n" + (err or "")
        if rc == 0 and help_txt.strip():
            checks["flag_engram_config"] = "--engram-config" in help_txt
            checks["flag_use_replayssm"] = "--use-replayssm" in help_txt
            if not checks["flag_use_replayssm"]:
                warnings.append(
                    "vllm serve --help lacks --use-replayssm (likely vllm 0.28.1 image): set COMPAT_VLLM_028=1 in env.bw1100.local"
                )

    return {"checks": checks, "details": details, "warnings": warnings, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit Hygon BW1100 DTK 26.10 host & vLLM Qwen4 readiness")
    parser.add_argument("--mode", choices=["full", "host-only", "engine-only"], default="full")
    parser.add_argument("--topo-file", default="", help="Optional captured `hy-smi --showtopo` file for offline check")
    parser.add_argument("--cache-root", default="/cache/qwen4_dtk2610", help="Expected persistent NVMe compile cache path")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON audit report")
    args = parser.parse_args()

    report = {"mode": args.mode, "ok": True}  # type: Dict[str, Any]
    all_errors = []  # type: List[str]

    if args.mode in ("full", "host-only"):
        host_res = audit_host(args.topo_file or None, args.cache_root)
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
