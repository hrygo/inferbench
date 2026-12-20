"""Pure-Python read-only S0 preflight bundle builder with dual-pass redaction."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from inferbench.domain.policies import redact_text
from inferbench.ports.runner import CommandRunnerPort


def build_readonly_preflight_tar(
    *,
    node_id: str,
    vendor: str,
    runner: CommandRunnerPort,
    output_dir: Path,
    timeout_sec: float = 5.0,
) -> Path:
    """Collect read-only host/driver/PCIe/IOMMU/NUMA/cgroup diagnostics and pack a redacted *_raw.tar.gz."""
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
    }
    if vendor == "hygon":
        commands["hy_smi.txt"] = ("hy-smi",)
        commands["hy_smi_mem.txt"] = ("hy-smi", "--showmeminfo", "vram")
    elif vendor == "ascend":
        commands["npu_smi.txt"] = ("npu-smi", "info")

    meta = {
        "node_id": node_id,
        "vendor": vendor,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sections": {},
    }

    with tarfile.open(archive_path, "w:gz") as tar:
        for fname, argv in commands.items():
            res = runner.run(argv, timeout_sec=timeout_sec)
            raw_out = res.stdout or ""
            if fname == "env_comm.txt":
                # Keep only collective / inference runtime variables to minimize leakage surface.
                keep_prefixes = ("RCCL_", "NCCL_", "HCCL_", "HSA_", "HIP_", "ASCEND_", "SGLANG_", "VLLM_", "CUDA_")
                raw_out = "\n".join(
                    line for line in raw_out.splitlines() if line.startswith(keep_prefixes)
                )
            body = redact_text(raw_out)
            if res.stderr:
                body += "\n--- STDERR ---\n" + redact_text(res.stderr)
            meta["sections"][fname] = {
                "ok": res.ok,
                "returncode": res.returncode,
                "timed_out": res.timed_out,
                "error": redact_text(res.error),
            }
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
