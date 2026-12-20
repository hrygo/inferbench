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
_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "s0_report.md.j2"


class S0Auditor:
    """Audits *_raw.tar.gz preflight archives for hardware redlines, IOMMU, DSpark AST & KV capacity."""

    def audit_preflight_tar(self, tar_path: Path) -> dict[str, Any]:
        redlines: list[str] = []
        warnings: list[str] = []
        files_checked: list[str] = []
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

        if saw_cmdline and not saw_iommu_pt:
            warnings.append("Kernel cmdline missing iommu=pt (check PCIe P2P performance)")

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
            return "\n".join(lines) + "\n"
