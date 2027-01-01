"""S0 read-only hardware/parameter auditor (clean refactor of bw1100_analyze.py)."""

from __future__ import annotations

import ast
import json
import re
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.hygon_driver_probe import (
    has_hygon_driver_signal,
    parse_hygon_driver_artifacts,
)
from inferbench.domain.calculators import estimate_kv_gib_per_request

_ACS_ENABLED_RE = re.compile(r"ACSCtl:.*SrcValid\+", re.IGNORECASE)
_P2P_DISABLE_RE = re.compile(r"(?:NCCL|RCCL|HCCL)_P2P_DISABLE\s*=\s*1", re.IGNORECASE)
_KV_BYTES_RE = re.compile(r"(?:kv_bytes_per_token|bytes_per_token_per_rank)\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_DSPARK_UNSAFE_RE = re.compile(r"--speculative-eagle-topk\s+([3-9]|\d{2,})", re.IGNORECASE)
_KERNEL_OOM_RE = re.compile(
    r"\b(?:out of memory|memory cgroup out of memory|oom-killer|killed process)\b",
    re.IGNORECASE,
)
_KERNEL_KFD_RE = re.compile(r"\b(?:kfd|amdgpu|hycu|hydcu)\b", re.IGNORECASE)
_OPEN_MKFD_FAIL_RE = re.compile(r"open\s+mkfd\s+failed", re.IGNORECASE)
_UNAME_KERNEL_RE = re.compile(r"(?m)^(?:uname=)?Linux\s+\S+\s+(\S+)")
_MAX_KERNEL_SAMPLES = 5
_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "s0_report.md.j2"


class S0Auditor:
    """Audits *_raw.tar.gz preflight archives for hardware redlines, IOMMU, driver/mkfd, DSpark AST & KV capacity."""

    def audit_preflight_tar(self, tar_path: Path) -> dict[str, Any]:
        redlines: list[str] = []
        warnings: list[str] = []
        files_checked: list[str] = []
        oom_lines: list[str] = []
        kfd_lines: list[str] = []
        kv_bytes_per_token = 3514.0
        saw_iommu_pt = False
        saw_cmdline = False
        running_kernel = ""
        saw_open_mkfd_fail = False

        drv_json_payload: dict[str, Any] = {}
        raw_driver_texts: dict[str, str] = {}

        with tarfile.open(tar_path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                files_checked.append(member.name)
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                text = fh.read().decode("utf-8", errors="replace")
                stdout_only = text.split("\n--- STDERR ---\n", 1)[0]
                base_lower = Path(member.name).name.lower()

                if _ACS_ENABLED_RE.search(text):
                    redlines.append(f"PCIe ACS SrcValid+ enabled in {member.name}")
                if _P2P_DISABLE_RE.search(text):
                    redlines.append(f"P2P disabled (*_P2P_DISABLE=1) in {member.name}")
                if "cmdline" in member.name.lower():
                    saw_cmdline = True
                    if "iommu=pt" in text:
                        saw_iommu_pt = True
                if base_lower in ("uname.txt", "01_host_os.txt") and not running_kernel:
                    m_kern = _UNAME_KERNEL_RE.search(stdout_only)
                    if m_kern:
                        running_kernel = m_kern.group(1).strip()
                if base_lower in (
                    "hygon_packages.txt",
                    "hy_smi_driver.txt",
                    "hy_smi_firmware.txt",
                    "hygon_modinfo.txt",
                    "hy_smi.txt",
                    "04_dcu_hysmi.txt",
                ):
                    raw_driver_texts[base_lower] = stdout_only
                    if _OPEN_MKFD_FAIL_RE.search(text):
                        saw_open_mkfd_fail = True
                elif base_lower == "hygon_host_driver.json":
                    try:
                        parsed_json = json.loads(stdout_only)
                        if isinstance(parsed_json, Mapping):
                            drv_json_payload = dict(parsed_json)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass

                m_kv = _KV_BYTES_RE.search(text)
                if m_kv:
                    kv_bytes_per_token = float(m_kv.group(1))
                m_ds = _DSPARK_UNSAFE_RE.search(text)
                if m_ds:
                    warnings.append(f"DSpark depth/topk={m_ds.group(1)} detected in {member.name}; verify >=0.5.19 + parity")
                if member.name.endswith("dspark_tp.py"):
                    warnings.extend(self._audit_dspark_ast(text, member.name))
                if base_lower == "kernel_hw_errors.txt" or "dmesg" in base_lower:
                    for raw_line in stdout_only.splitlines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        if _KERNEL_OOM_RE.search(line):
                            oom_lines.append(line[:240])
                        if _KERNEL_KFD_RE.search(line):
                            kfd_lines.append(line[:240])

        driver_audit: dict[str, Any] = {}
        if drv_json_payload and has_hygon_driver_signal(drv_json_payload):
            driver_audit = drv_json_payload
        elif raw_driver_texts:
            fallback_drv = parse_hygon_driver_artifacts(
                packages_out=raw_driver_texts.get("hygon_packages.txt", ""),
                hy_smi_driver_out=(
                    raw_driver_texts.get("hy_smi_driver.txt")
                    or raw_driver_texts.get("hy_smi.txt")
                    or raw_driver_texts.get("04_dcu_hysmi.txt", "")
                ),
                used_showdriver_flag="hy_smi_driver.txt" in raw_driver_texts,
                hy_smi_fw_out=(
                    raw_driver_texts.get("hy_smi_firmware.txt")
                    or raw_driver_texts.get("hy_smi.txt")
                    or raw_driver_texts.get("04_dcu_hysmi.txt", "")
                ),
                modinfo_out=raw_driver_texts.get("hygon_modinfo.txt", ""),
            )
            if has_hygon_driver_signal(fallback_drv):
                driver_audit = fallback_drv

        if saw_open_mkfd_fail:
            if driver_audit:
                driver_audit["mkfd_char_dev"] = False
                driver_audit["dtk2610_ready"] = False
            warnings.append(
                "Hygon /dev/mkfd open failure detected in hy-smi; telemetry & DTK 26.10 runtime degraded"
            )
        elif driver_audit.get("kfd_present") and not driver_audit.get("mkfd_char_dev"):
            warnings.append(
                "Hygon /dev/mkfd character device missing or invalid (while /dev/kfd is present); "
                "hy-smi power/perf telemetry & DTK 26.10 containers require /dev/mkfd"
            )

        vermagic = str(driver_audit.get("vermagic") or "").strip()
        if vermagic and running_kernel:
            mod_kern = vermagic.split()[0]
            if mod_kern and mod_kern != running_kernel:
                redlines.append(
                    f"Hygon kernel module vermagic ({mod_kern}) mismatches running kernel ({running_kernel})"
                )

        if saw_cmdline and not saw_iommu_pt:
            warnings.append("Kernel cmdline missing iommu=pt (check PCIe P2P performance)")
        if oom_lines:
            warnings.append(
                f"Kernel OOM/Killed process detected ({len(oom_lines)} lines); "
                "correlate with Pod OOMKilled & memory limits"
            )
        if kfd_lines:
            warnings.append(
                f"Hygon/KFD driver events detected ({len(kfd_lines)} lines); "
                "align timestamps with Pod restarts & HBM/RAM telemetry"
            )

        kv_256k_gib = round(
            estimate_kv_gib_per_request(bytes_per_token_per_rank=kv_bytes_per_token, context_tokens=262144), 3
        )
        return {
            "archive": tar_path.name,
            "files_checked": len(files_checked),
            "redlines": redlines,
            "warnings": warnings,
            "status": "FAIL" if redlines else "PASS",
            "kv_bytes_per_token": kv_bytes_per_token,
            "kv_256k_theoretical_gib": kv_256k_gib,
            "driver_audit": driver_audit,
            "kernel_events": {
                "oom_count": len(oom_lines),
                "kfd_driver_count": len(kfd_lines),
                "oom_samples": oom_lines[-_MAX_KERNEL_SAMPLES:],
                "kfd_samples": kfd_lines[-_MAX_KERNEL_SAMPLES:],
            },
        }

    @staticmethod
    def _audit_dspark_ast(source: str, filename: str) -> list[str]:
        issues: list[str] = []
        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError:
            return [f"AST parse failed for {filename}"]
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("depth", "speculative_eagle_topk"):
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int) and node.value.value >= 3:
                            issues.append(f"dspark_tp AST: {target.id}={node.value.value} >= 3 in {filename} (bug #33800 risk)")
        return issues

    @staticmethod
    def emit_ab_plan(audit: dict[str, Any], *, model: str = "DeepSeek-V4-Flash") -> dict[str, Any]:
        """Generate structured S1 (2xTP4 vs 1xTP8) candidate launch matrix grounded in audited KV capacity."""
        kv_gib = float(audit.get("kv_256k_theoretical_gib") or 0.86)
        return {
            "gate": "S1_TOPOLOGY_AB",
            "model": model,
            "kv_256k_theoretical_gib": kv_gib,
            "baseline_2xtp4": {
                "tp_size": 4,
                "instances": 2,
                "max_running_requests_per_instance": 5,
                "total_concurrency": 10,
                "speculative_enabled": False,
                "chunked_prefill_size": 4096,
            },
            "candidate_1xtp8": {
                "tp_size": 8,
                "instances": 1,
                "max_running_requests_per_instance": 10,
                "total_concurrency": 10,
                "speculative_enabled": False,
                "chunked_prefill_size": 4096,
            },
        }

    def render_markdown(self, audit: dict[str, Any]) -> str:
        try:
            from jinja2 import Template  # type: ignore[import-not-found]

            return Template(_TEMPLATE_PATH.read_text(encoding="utf-8")).render(**audit)
        except ImportError:
            lines = [
                f"# S0 只读硬件与参数审计报告 — {audit.get('archive', '')}",
                "",
                f"- **状态**: `{audit.get('status', 'UNKNOWN')}`",
                f"- **已检文件数**: `{audit.get('files_checked', 0)}`",
                f"- **KV 字节/token/rank**: `{audit.get('kv_bytes_per_token', 3514.0)}`",
                f"- **256K 理论 KV 占用/路**: `{audit.get('kv_256k_theoretical_gib', 0.0)} GiB`",
            ]
            if audit.get("redlines"):
                lines.append("\n## 红线检查（Redlines）")
                lines.extend(f"- {r}" for r in audit["redlines"])
            if audit.get("warnings"):
                lines.append("\n## 风险提示（Warnings）")
                lines.extend(f"- {w}" for w in audit["warnings"])
            da = audit.get("driver_audit") or {}
            if da:
                lines.append("\n## 海光驱动与 DTK 兼容性审计")
                lines.append(f"- **驱动版本**: `{da.get('driver_version') or 'unknown'}`")
                lines.append(f"- **固件 / VBIOS**: `{da.get('firmware_version') or 'unknown'}`")
                lines.append(f"- **内核模块 / vermagic**: `{da.get('kernel_module') or 'unknown'}` / `{da.get('vermagic') or 'unknown'}`")
                lines.append(f"- **/dev/kfd / /dev/mkfd**: `{da.get('kfd_char_dev')}` / `{da.get('mkfd_char_dev')}`")
                lines.append(f"- **DTK 26.04 / DTK 26.10 就绪**: `{da.get('dtk2604_ready')}` / `{da.get('dtk2610_ready')}`")
            ke = audit.get("kernel_events") or {}
            if ke.get("oom_count") or ke.get("kfd_driver_count"):
                lines.append("\n## 内核 OOM / KFD 日志摘录")
                lines.append(f"- **OOM / Killed process 命中行数**: `{ke.get('oom_count', 0)}`")
                lines.append(f"- **KFD / 驱动事件命中行数**: `{ke.get('kfd_driver_count', 0)}`")
                for sample in ke.get("oom_samples") or []:
                    lines.append(f"- [OOM] `{sample}`")
                for sample in ke.get("kfd_samples") or []:
                    lines.append(f"- [KFD] `{sample}`")
            return "\n".join(lines) + "\n"
