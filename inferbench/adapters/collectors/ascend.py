"""Huawei Ascend 910B3 CollectorPort adapter powered by npu-smi + psutil + Prometheus."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.collectors.smi_resolver import (
    NPU_SMI_NAME,
    npu_smi_missing_message,
    resolve_npu_smi_bin,
)
from inferbench.adapters.collectors.telemetry_assembly import (
    build_node_capabilities,
    build_telemetry_sample,
    classify_smi_failure,
    detect_host_arch,
)
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.calculators import compute_hbm_utilization_pct, mib_to_gib
from inferbench.domain.models import CardTelemetry, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandRunnerPort

# Matches typical `npu-smi info` HBM column like `45120 / 65536` or `32484/ 65536` (MB/MiB)
_NPU_HBM_INLINE_RE = re.compile(r"\b(\d{1,6})\s*/\s*(\d{4,6})\b")
# Legacy single-row compact format: `| 0 910B3 | OK | 45 110.2 | 0000:C1:00.0 | 85 1200 / 15000 52428 / 65536 |`
_NPU_AICORE_SINGLE_RE = re.compile(r"\|\s*(\d{1,3})\s+\d+\s*/\s*\d+\s+(\d{1,6})\s*/\s*(\d{4,6})")
# Real two-row `npu-smi info` (25.x / 26.x) chip row: `| 0 | 0000:C1:00.0 | 0 0 / 0 32484/ 65536 |`
_NPU_CHIP_ROW_RE = re.compile(
    r"^\|\s*\d+\s*\|\s*[0-9a-fA-F]{4,}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]\s*\|\s*"
    r"(\d{1,3})\s+\d+\s*/\s*\d+\s+(\d{1,6})\s*/\s*(\d{4,6})"
)
_NPU_CARD_MODEL_RE = re.compile(r"^\|\s*\d+\s+([A-Za-z0-9._-]+)\s*\|")
_NPU_HEALTH_POWER_TEMP_RE = re.compile(
    r"\|\s*(OK|Warning|Alarm|Critical|Error)\s*\|\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


class AscendCollector:
    """CollectorPort implementation for Huawei Ascend 910B3 (aarch64) hosts."""

    def __init__(
        self,
        runner: CommandRunnerPort,
        *,
        timeout_sec: float = 5.0,
        toolchain: ExternalToolchain | None = None,
        driver_bin: str | None = None,
    ) -> None:
        self._runner = runner
        self._timeout = timeout_sec
        self._toolchain = toolchain or ExternalToolchain.default()
        self._driver_bin = driver_bin

    def _smi_bin(self) -> str:
        return self._driver_bin or resolve_npu_smi_bin()

    def probe(self) -> bool:
        res = self._runner.run((self._smi_bin(), "info", "-l"), timeout_sec=self._timeout)
        return res.ok

    def capabilities(self) -> NodeCapabilities:
        res = self._runner.run((self._smi_bin(), "info"), timeout_sec=self._timeout)
        pairs = _extract_npu_hbm_pairs(res.stdout) if res.ok else []
        card_count = len(pairs)
        hbm_per_card = round(mib_to_gib(pairs[0][1]), 2) if pairs else 64.0 if card_count else 0.0
        card_model = _extract_npu_card_model(res.stdout) if res.ok else "Ascend 910B3"
        return build_node_capabilities(
            arch=detect_host_arch(),
            vendor=Vendor.ASCEND,
            card_model=card_model,
            card_count=card_count,
            hbm_per_card_gib=hbm_per_card,
            driver_cli=NPU_SMI_NAME,
            runner=self._runner,
            toolchain=self._toolchain,
        )

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        netns_pid_by_url: Mapping[str, int] | None = None,
        endpoint_identities: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> TelemetrySample:
        driver = self._smi_bin()
        res = self._runner.run((driver, "info"), timeout_sec=self._timeout)

        status = "ok"
        err_msg = ""
        hw_health_ok: bool | None = None
        cards: tuple[CardTelemetry, ...] = ()

        failure = classify_smi_failure(
            res, smi_name=NPU_SMI_NAME, driver=driver, missing_msg_fn=npu_smi_missing_message
        )
        if failure is not None:
            status, err_msg = failure
        else:
            pairs, utils = _extract_npu_hbm_and_aicore(res.stdout)
            used_g = [mib_to_gib(u) for u, _ in pairs]
            tot_g = [mib_to_gib(t) for _, t in pairs]
            pcts = [compute_hbm_utilization_pct(u, t) or 0.0 for u, t in zip(used_g, tot_g, strict=True)]
            health_ok, temps, powers, per_card_health = _extract_npu_health_sensors_detail(res.stdout)
            if health_ok is not None:
                hw_health_ok = health_ok

            n_cards = max(len(pairs), len(utils), len(temps), len(powers), len(per_card_health))
            if n_cards == 0:
                status = "error"
                err_msg = "npu-smi 未返回可识别的加速卡指标；请检查昇腾驱动状态、HwHiAiUser 权限或容器挂载。"
            else:
                cards = tuple(
                    CardTelemetry(
                        card_index=i,
                        hbm_used_gib=round(used_g[i], 2) if i < len(used_g) else None,
                        hbm_total_gib=round(tot_g[i], 2) if i < len(tot_g) else None,
                        hbm_pct=round(pcts[i], 2) if i < len(pcts) else None,
                        util_pct=round(utils[i], 2) if i < len(utils) else None,
                        temp_c=round(temps[i], 1) if i < len(temps) else None,
                        power_w=round(powers[i], 1) if i < len(powers) else None,
                        health_ok=per_card_health[i] if i < len(per_card_health) else hw_health_ok,
                    )
                    for i in range(n_cards)
                )

        return build_telemetry_sample(
            node_id=node_id,
            vendor=Vendor.ASCEND,
            cards=cards,
            hw_health_ok=hw_health_ok,
            status=status,
            error=err_msg,
            metrics_urls=metrics_urls,
            netns_pid_by_url=netns_pid_by_url,
            endpoint_identities=endpoint_identities,
        )

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        return build_readonly_preflight_tar(
            node_id=node_id,
            vendor=Vendor.ASCEND.value,
            runner=self._runner,
            output_dir=output_dir,
            timeout_sec=self._timeout,
        )


def _extract_npu_card_model(stdout: str) -> str:
    """Extract NPU chip name from `npu-smi info` header rows, defaulting to Ascend 910B3."""
    for line in stdout.splitlines():
        m = _NPU_CARD_MODEL_RE.match(line.strip())
        if m:
            raw = m.group(1)
            if raw.lower().startswith("ascend"):
                return raw
            if any(ch.isdigit() for ch in raw):
                return f"Ascend {raw}"
    return "Ascend 910B3"


def _extract_npu_hbm_and_aicore(stdout: str) -> tuple[list[tuple[float, float]], list[float]]:
    """Extract (used_mib, total_mib) pairs and AICore(%) list from `npu-smi info`."""
    pairs: list[tuple[float, float]] = []
    utils: list[float] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        m_chip = _NPU_CHIP_ROW_RE.match(stripped)
        if m_chip:
            utils.append(float(m_chip.group(1)))
            pairs.append((float(m_chip.group(2)), float(m_chip.group(3))))
            continue
        m_single = _NPU_AICORE_SINGLE_RE.search(stripped)
        if m_single:
            utils.append(float(m_single.group(1)))
            pairs.append((float(m_single.group(2)), float(m_single.group(3))))
            continue
        if "910B" in stripped or "HBM" in stripped:
            matches = _NPU_HBM_INLINE_RE.findall(stripped)
            if matches:
                u, t = matches[-1]
                if float(t) >= 16384:
                    pairs.append((float(u), float(t)))
    return pairs, utils


def _extract_npu_hbm_pairs(stdout: str) -> list[tuple[float, float]]:
    """Extract (used_mib, total_mib) pairs from `npu-smi info` output."""
    pairs, _utils = _extract_npu_hbm_and_aicore(stdout)
    return pairs


def _extract_npu_health_sensors(stdout: str) -> tuple[bool | None, list[float], list[float]]:
    """Extract (all_ok, temps_c, powers_w) from `npu-smi info` card rows."""
    all_ok, temps, powers, _per_card = _extract_npu_health_sensors_detail(stdout)
    return all_ok, temps, powers


def _extract_npu_health_sensors_detail(
    stdout: str,
) -> tuple[bool | None, list[float], list[float], list[bool]]:
    """Extract (all_ok, temps_c, powers_w, per_card_ok) from `npu-smi info` card rows."""
    statuses: list[str] = []
    temps: list[float] = []
    powers: list[float] = []
    for m in _NPU_HEALTH_POWER_TEMP_RE.finditer(stdout):
        statuses.append(m.group(1).upper())
        raw_a, raw_b = m.group(2), m.group(3)
        val_a, val_b = float(raw_a), float(raw_b)
        if "." in raw_b and "." not in raw_a and val_a <= 125.0:
            temps.append(val_a)
            powers.append(val_b)
        else:
            powers.append(val_a)
            temps.append(val_b)
    if not statuses:
        return None, [], [], []
    per_card_ok = [s == "OK" for s in statuses]
    return all(per_card_ok), temps, powers, per_card_ok
