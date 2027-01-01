"""S0 read-only hardware/parameter auditor (clean refactor of bw1100_analyze.py)."""

from __future__ import annotations

import ast
import re
import tarfile
from pathlib import Path
from typing import Any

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
_MAX_KERNEL_SAMPLES = 5
_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "s0_report.md.j2"


class S0Auditor:
    """Audits *_raw.tar.gz preflight archives for hardware redlines, IOMMU, DSpark AST & KV capacity."""

    def audit_preflight_tar(self, tar_path: Path) -> dict[str, Any]:
        redlines: list[str] = []
        warnings: list[str] = []
        files_checked: list[str] = []
        oom_lines: list[str] = []
        kfd_lines: list[str] = []
        kv_bytes_per_token = 3514.0
        saw_iommu_pt = False
        saw_cmdline = False

        with tarfile.open(tar_path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                files_checked.append(member.name)
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                text = fh.read().decode("utf-8", errors="replace")
                if _ACS_ENABLED_RE.search(text):
                    redlines.append(f"PCIe ACS SrcValid+ enabled in {member.name}")
                if _P2P_DISABLE_RE.search(text):
                    redlines.append(f"P2P disabled (*_P2P_DISABLE=1) in {member.name}")
                if "cmdline" in member.name.lower():
                    saw_cmdline = True
                    if "iommu=pt" in text:
                        saw_iommu_pt = True
                m_kv = _KV_BYTES_RE.search(text)
                if m_kv:
                    kv_bytes_per_token = float(m_kv.group(1))
                m_ds = _DSPARK_UNSAFE_RE.search(text)
                if m_ds:
                    warnings.append(f"DSpark depth/topk={m_ds.group(1)} detected in {member.name}; verify >=0.5.19 + parity")
                if member.name.endswith("dspark_tp.py"):
                    warnings.extend(self._audit_dspark_ast(text, member.name))
                base_lower = Path(member.name).name.lower()
                if base_lower == "kernel_hw_errors.txt" or "dmesg" in base_lower:
                    stdout_only = text.split("\n--- STDERR ---\n", 1)[0]
                    for raw_line in stdout_only.splitlines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        if _KERNEL_OOM_RE.search(line):
                            oom_lines.append(line[:240])
                        if _KERNEL_KFD_RE.search(line):
                            kfd_lines.append(line[:240])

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
