"""Huawei Ascend 910B3 CollectorPort adapter powered by npu-smi + psutil + Prometheus."""

from __future__ import annotations

import re
import time
from pathlib import Path

from inferbench.adapters.collectors.engine_prom import fetch_engine_metrics
from inferbench.adapters.collectors.host_psutil import collect_host_metrics
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.calculators import compute_hbm_utilization_pct, mib_to_gib
from inferbench.domain.models import Arch, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandRunnerPort

# Matches typical `npu-smi info` HBM column like `45120 / 65536` (MB/MiB) and AICore util
_NPU_HBM_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s*\|?\s*$")
_NPU_HBM_INLINE_RE = re.compile(r"\b(\d{3,6})\s*/\s*(\d{4,6})\b")
_NPU_AICORE_RE = re.compile(r"\|\s*(\d{1,3})\s+\d+\s*/\s*\d+\s+(\d{1,6})\s*/\s*(\d{4,6})")


class AscendCollector:
    """CollectorPort implementation for Huawei Ascend 910B3 (aarch64) hosts."""

    def __init__(
        self,
        runner: CommandRunnerPort,
        *,
        timeout_sec: float = 5.0,
        toolchain: ExternalToolchain | None = None,
    ) -> None:
        self._runner = runner
        self._timeout = timeout_sec
        self._toolchain = toolchain or ExternalToolchain.default()

    def probe(self) -> bool:
        res = self._runner.run(("npu-smi", "info", "-l"), timeout_sec=self._timeout)
        return res.ok

    def capabilities(self) -> NodeCapabilities:
        host = collect_host_metrics()
        res = self._runner.run(("npu-smi", "info"), timeout_sec=self._timeout)
        pairs = _extract_npu_hbm_pairs(res.stdout) if res.ok else []
        card_count = len(pairs)
        hbm_per_card = round(mib_to_gib(pairs[0][1]), 2) if pairs else 64.0 if card_count else 0.0
        detected = self._toolchain.detect(self._runner)
        return NodeCapabilities(
            arch=Arch.AARCH64,
            vendor=Vendor.ASCEND,
            card_model="Ascend 910B3",
            card_count=card_count,
            hbm_per_card_gib=hbm_per_card,
            host_ram_gib=host.ram_total_gib or 0.0,
            cpu_cores=host.cpu_cores,
            driver_cli="npu-smi",
            external_runners=tuple(engine.value for engine, item in detected.items() if item.available),
            external_runner_versions={
                engine.value: item.version for engine, item in detected.items() if item.available
            },
            listening_ports=host.listening_ports,
        )

    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        ts_ns = time.time_ns()
        host = collect_host_metrics()
        res = self._runner.run(("npu-smi", "info"), timeout_sec=self._timeout)

        status = "ok"
        err_msg = ""
        hbm_used_gib: float | None = None
        hbm_total_gib: float | None = None
        hbm_peak_pct: float | None = None
        util_avg: float | None = None

        if res.timed_out:
            status = "timeout"
            err_msg = res.error or "npu-smi timed out"
        elif not res.ok:
            status = "error"
            err_msg = res.error or res.stderr.strip() or f"npu-smi exit {res.returncode}"
        else:
            pairs = _extract_npu_hbm_pairs(res.stdout)
            if pairs:
                used_g = [mib_to_gib(u) for u, _ in pairs]
                tot_g = [mib_to_gib(t) for _, t in pairs]
                hbm_used_gib = round(sum(used_g), 2)
                hbm_total_gib = round(sum(tot_g), 2)
                pcts = [compute_hbm_utilization_pct(u, t) or 0.0 for u, t in zip(used_g, tot_g, strict=True)]
                hbm_peak_pct = max(pcts) if pcts else None
            utils = [float(m.group(1)) for m in _NPU_AICORE_RE.finditer(res.stdout)]
            if utils:
                util_avg = round(sum(utils) / len(utils), 2)

        retracted_total: int | None = None
        cache_hit: float | None = None
        queue_depth: int | None = None
        for murl in metrics_urls:
            try:
                em = fetch_engine_metrics(murl)
                if em.retracted_total is not None:
                    retracted_total = (retracted_total or 0) + em.retracted_total
                if em.cache_hit_rate is not None:
                    cache_hit = em.cache_hit_rate
                if em.queue_depth is not None:
                    queue_depth = (queue_depth or 0) + em.queue_depth
            except Exception:
                continue

        return TelemetrySample(
            ts_ns=ts_ns,
            node_id=node_id,
            vendor=Vendor.ASCEND,
            hbm_used_gib=hbm_used_gib,
            hbm_total_gib=hbm_total_gib,
            hbm_peak_pct=hbm_peak_pct,
            card_util_avg_pct=util_avg,
            host_ram_used_gib=host.ram_used_gib,
            host_ram_total_gib=host.ram_total_gib,
            host_ram_pct=host.ram_pct,
            cpu_util_pct=host.cpu_util_pct,
            engine_retracted_total=retracted_total,
            engine_cache_hit_rate=cache_hit,
            engine_queue_depth=queue_depth,
            collector_status=status,
            collector_error=err_msg,
        )

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        return build_readonly_preflight_tar(
            node_id=node_id,
            vendor=Vendor.ASCEND.value,
            runner=self._runner,
            output_dir=output_dir,
            timeout_sec=self._timeout,
        )


def _extract_npu_hbm_pairs(stdout: str) -> list[tuple[float, float]]:
    """Extract (used_mib, total_mib) pairs from `npu-smi info` output."""
    pairs: list[tuple[float, float]] = []
    for line in stdout.splitlines():
        m_full = _NPU_AICORE_RE.search(line)
        if m_full:
            pairs.append((float(m_full.group(2)), float(m_full.group(3))))
            continue
        if "910B" in line or "HBM" in line:
            matches = _NPU_HBM_INLINE_RE.findall(line)
            if matches:
                u, t = matches[-1]
                if float(t) >= 16384:
                    pairs.append((float(u), float(t)))
    return pairs
