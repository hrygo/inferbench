"""Pure-Python read-only S0 preflight bundle builder with dual-pass redaction."""

from __future__ import annotations

import io
import json
import re
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from inferbench.adapters.collectors.hygon_driver_probe import collect_hygon_preflight_sections
from inferbench.adapters.collectors.smi_resolver import (
    resolve_hy_smi_bin,
    resolve_npu_smi_bin,
    resolve_nvidia_smi_bin,
)
from inferbench.domain.policies import redact_text
from inferbench.ports.runner import CommandRunnerPort

_ENV_COMM_PREFIXES = (
    "RCCL_",
    "NCCL_",
    "HCCL_",
    "HSA_",
    "HIP_",
    "ASCEND_",
    "SGLANG_",
    "VLLM_",
    "CUDA_",
)
_KERNEL_HW_ERROR_RE = re.compile(
    r"\b(?:ecc|mce|ras|xid|sxid|hccs|roce|npu|dcu|kfd|amdgpu|hycu|hydcu|ttm|"
    r"oom|out of memory|oom-killer|memory cgroup|killed process|"
    r"evict(?:ing|ed)?|vm fault|page fault|gpu reset|ring(?:\s+\S+)?\s+timeout|"
    r"aer|pcie bus error|thermal|throttl|hardware error|corrected error|uncorrectable)\b",
    re.IGNORECASE,
)
_DMESG_FALLBACK_ARGV: tuple[str, ...] = ("dmesg", "--level=err,crit,alert,emerg")
_MAX_KERNEL_ERROR_LINES = 200


def _filter_comm_env(stdout: str) -> str:
    """Keep only collective / inference runtime variables to minimize leakage surface."""
    return "\n".join(line for line in stdout.splitlines() if line.startswith(_ENV_COMM_PREFIXES))


def _filter_kernel_hw_errors(stdout: str) -> str:
    """Keep only hardware/memory/interconnect/thermal error lines, capped to the latest entries."""
    matched = [line for line in stdout.splitlines() if _KERNEL_HW_ERROR_RE.search(line)]
    if len(matched) > _MAX_KERNEL_ERROR_LINES:
        matched = matched[-_MAX_KERNEL_ERROR_LINES:]
    return "\n".join(matched)


def _vendor_preflight_commands(vendor: str) -> dict[str, tuple[str, ...]]:
    """Return read-only vendor-specific diagnostic commands for S0 preflight bundles."""
    low = vendor.strip().lower()
    if low == "hygon":
        hy_smi = resolve_hy_smi_bin()
        return {
            "hy_smi.txt": (hy_smi,),
            "hy_smi_mem.txt": (hy_smi, "--showmeminfo", "vram"),
            "hy_smi_topo.txt": (hy_smi, "--showtopo"),
            "hy_smi_pids.txt": (hy_smi, "--showpids"),
        }
    if low == "ascend":
        npu_smi = resolve_npu_smi_bin()
        return {
            "npu_smi.txt": (npu_smi, "info"),
            "ascend_hccn.txt": ("hccn_tool", "-i", "0", "-link", "-g"),
            "ascend_board.txt": (npu_smi, "info", "-t", "board", "-i", "0"),
        }
    if low == "nvidia":
        nvidia_smi = resolve_nvidia_smi_bin()
        return {
            "nvidia_list.txt": (nvidia_smi, "-L"),
            "nvidia_smi.txt": (nvidia_smi, "-q"),
            "nvidia_topo.txt": (nvidia_smi, "topo", "-m"),
        }
    return {}


def build_readonly_preflight_tar(
    *,
    node_id: str,
    vendor: str,
    runner: CommandRunnerPort,
    output_dir: Path,
    timeout_sec: float = 5.0,
    fs_root: Path = Path("/"),
    hy_smi_bin: str | None = None,
) -> Path:
    """Collect read-only host/driver/PCIe/IOMMU/NUMA/cgroup/clock/network diagnostics into *_raw.tar.gz."""
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / f"{node_id}_raw.tar.gz"

    commands: dict[str, tuple[str, ...]] = {
        "uname.txt": ("uname", "-a"),
        "lscpu.txt": ("lscpu",),
        "numactl.txt": ("numactl", "--hardware"),
        "free_bytes.txt": ("free", "-b"),
        "cmdline.txt": ("cat", "/proc/cmdline"),
        "cgroup.txt": ("cat", "/proc/self/cgroup"),
        "lspci_acs.txt": ("lspci", "-vvv"),
        "env_comm.txt": ("env",),
        "chronyc.txt": ("chronyc", "tracking"),
        "timedatectl.txt": ("timedatectl", "status"),
        "kernel_hw_errors.txt": ("dmesg", "-T", "--level=warn,err,crit,alert,emerg"),
        "net_stats.txt": ("ip", "-s", "link"),
        "rdma_link.txt": ("rdma", "link"),
    }
    vendor_cmds = _vendor_preflight_commands(vendor)
    if vendor.strip().lower() == "hygon" and hy_smi_bin:
        vendor_cmds = {
            fname: (hy_smi_bin, *argv[1:]) for fname, argv in vendor_cmds.items()
        }
    commands.update(vendor_cmds)

    meta: dict[str, object] = {
        "node_id": node_id,
        "vendor": vendor,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sections": {},
    }
    sections = meta["sections"]
    assert isinstance(sections, dict)

    with tarfile.open(archive_path, "w:gz") as tar:
        for fname, argv in commands.items():
            res = runner.run(argv, timeout_sec=timeout_sec)
            if fname == "kernel_hw_errors.txt" and not res.ok:
                fallback_res = runner.run(_DMESG_FALLBACK_ARGV, timeout_sec=timeout_sec)
                if fallback_res.ok:
                    res = fallback_res
            raw_out = res.stdout or ""
            if fname == "env_comm.txt":
                raw_out = _filter_comm_env(raw_out)
            elif fname == "kernel_hw_errors.txt":
                raw_out = _filter_kernel_hw_errors(raw_out)
            body = redact_text(raw_out)
            if res.stderr:
                body += "\n--- STDERR ---\n" + redact_text(res.stderr)
            sections[fname] = {
                "ok": res.ok,
                "returncode": res.returncode,
                "timed_out": res.timed_out,
                "error": redact_text(res.error),
            }
            _write_tar_text(tar, f"{node_id}_raw/{fname}", body)

        if vendor.strip().lower() == "hygon":
            extra_sections, _ = collect_hygon_preflight_sections(
                runner,
                hy_smi_bin=hy_smi_bin or resolve_hy_smi_bin(),
                fs_root=fs_root,
                timeout_sec=timeout_sec,
            )
            for fname, (body, sec_meta) in extra_sections.items():
                sections[fname] = sec_meta
                _write_tar_text(tar, f"{node_id}_raw/{fname}", body)

        _write_tar_text(
            tar,
            f"{node_id}_raw/preflight_meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        )

    return archive_path


def _write_tar_text(tar: tarfile.TarFile, arcname: str, text: str) -> None:
    data = text.encode("utf-8")
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))
