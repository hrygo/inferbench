"""Hygon BW1100 CollectorPort adapter powered by hy-smi + psutil + Prometheus."""

from __future__ import annotations

import re
import time
from pathlib import Path

from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics
from inferbench.adapters.collectors.host_psutil import collect_host_metrics
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.calculators import compute_hbm_utilization_pct, mib_to_gib
from inferbench.domain.models import Arch, CardTelemetry, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandRunnerPort

_HY_MEM_RE = re.compile(r"VRAM\s+Total\s+Memory\s*\(B\)\s*:\s*(\d+)", re.IGNORECASE)
_HY_USED_RE = re.compile(r"VRAM\s+Total\s+Used\s+Memory\s*\(B\)\s*:\s*(\d+)", re.IGNORECASE)
_HY_MIB_ROW_RE = re.compile(r"(\d+(?:\.\d+)?)\s*MiB\s*/\s*(\d+(?:\.\d+)?)\s*MiB", re.IGNORECASE)
_HY_UTIL_RE = re.compile(r"DCU\s+use\s*\(%\)\s*:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_HY_TEMP_RE = re.compile(r"Temperature\s*(?:\([^)]*\))?\s*(?:\(C\))?\s*:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_HY_POWER_RE = re.compile(
    r"(?:Average\s+Graphics\s+Package\s+Power|Current\s+Socket\s+Graphics\s+Package\s+Power|Power)\s*\(W\)\s*:\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_CLOCK_RE = re.compile(r"(?:sclk|DCU\s+clock)[^\n]*?\(?(\d+(?:\.\d+)?)\s*MHz\)?", re.IGNORECASE)
_HY_HEALTH_FAULT_RE = re.compile(
    r"\b(?:uncorrectable|hardware\s+fault|ras\s+error|ecc\s+error\s*:\s*[1-9]\d*)\b",
    re.IGNORECASE,
)


class HygonCollector:
    """CollectorPort implementation for Hygon BW1100 (x86_64) hosts."""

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
        res = self._runner.run(("hy-smi", "--version"), timeout_sec=self._timeout)
        return res.ok

    def capabilities(self) -> NodeCapabilities:
        host = collect_host_metrics()
        res = self._runner.run(("hy-smi", "--showmeminfo", "vram"), timeout_sec=self._timeout)
        totals_b = [int(m) for m in _HY_MEM_RE.findall(res.stdout)] if res.ok else []
        card_count = len(totals_b) if totals_b else len(_HY_MIB_ROW_RE.findall(res.stdout)) if res.ok else 0
        hbm_per_card = round(totals_b[0] / (1024**3), 2) if totals_b else 144.0 if card_count else 0.0
        detected = self._toolchain.detect(self._runner)
        ext_runners = tuple(engine.value for engine, item in detected.items() if item.available)
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_model="Hygon BW1100",
            card_count=card_count,
            hbm_per_card_gib=hbm_per_card,
            host_ram_gib=host.ram_total_gib or 0.0,
            cpu_cores=host.cpu_cores,
            driver_cli="hy-smi",
            external_runners=ext_runners,
            external_runner_versions={
                engine.value: item.version for engine, item in detected.items() if item.available
            },
            listening_ports=host.listening_ports,
        )

    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        ts_ns = time.time_ns()
        host = collect_host_metrics()
        res = self._runner.run(("hy-smi", "--showmeminfo", "vram", "--showuse"), timeout_sec=self._timeout)

        status = "ok"
        err_msg = ""
        hbm_used_gib: float | None = None
        hbm_total_gib: float | None = None
        hbm_peak_pct: float | None = None
        util_avg: float | None = None
        util_min: float | None = None
        util_max: float | None = None
        temp_max_c: float | None = None
        power_total_w: float | None = None
        clock_avg_mhz: float | None = None
        hw_health_ok: bool | None = None
        cards: tuple[CardTelemetry, ...] = ()

        if res.timed_out:
            status = "timeout"
            err_msg = res.error or "hy-smi timed out"
        elif not res.ok:
            status = "error"
            err_msg = res.error or res.stderr.strip() or f"hy-smi exit {res.returncode}"
        else:
            totals_b = [int(m) for m in _HY_MEM_RE.findall(res.stdout)]
            useds_b = [int(m) for m in _HY_USED_RE.findall(res.stdout)]
            card_used_gib: list[float] = []
            card_tot_gib: list[float] = []
            card_pcts: list[float] = []
            if totals_b and len(totals_b) == len(useds_b):
                hbm_total_gib = round(sum(totals_b) / (1024**3), 2)
                hbm_used_gib = round(sum(useds_b) / (1024**3), 2)
                card_used_gib = [round(u / (1024**3), 2) for u in useds_b]
                card_tot_gib = [round(t / (1024**3), 2) for t in totals_b]
                card_pcts = [
                    compute_hbm_utilization_pct(u / (1024**3), t / (1024**3)) or 0.0
                    for u, t in zip(useds_b, totals_b, strict=True)
                ]
                hbm_peak_pct = max(card_pcts) if card_pcts else None
            else:
                rows = _HY_MIB_ROW_RE.findall(res.stdout)
                if rows:
                    used_list = [mib_to_gib(float(u)) for u, _ in rows]
                    tot_list = [mib_to_gib(float(t)) for _, t in rows]
                    card_used_gib = [round(u, 2) for u in used_list]
                    card_tot_gib = [round(t, 2) for t in tot_list]
                    hbm_used_gib = round(sum(used_list), 2)
                    hbm_total_gib = round(sum(tot_list), 2)
                    card_pcts = [
                        compute_hbm_utilization_pct(u, t) or 0.0 for u, t in zip(used_list, tot_list, strict=True)
                    ]
                    hbm_peak_pct = max(card_pcts) if card_pcts else None

            utils = [float(x) for x in _HY_UTIL_RE.findall(res.stdout)]
            if utils:
                util_avg = round(sum(utils) / len(utils), 2)
                util_min = round(min(utils), 2)
                util_max = round(max(utils), 2)

            sensor_text = res.stdout
            if not _HY_TEMP_RE.search(sensor_text) and not _HY_POWER_RE.search(sensor_text):
                sensor_res = self._runner.run(
                    ("hy-smi", "--showtemp", "--showpower", "--showclocks"),
                    timeout_sec=self._timeout,
                )
                if sensor_res.ok and sensor_res.stdout:
                    sensor_text = sensor_text + "\n" + sensor_res.stdout

            temps = [float(x) for x in _HY_TEMP_RE.findall(sensor_text)]
            if temps:
                temp_max_c = round(max(temps), 1)
            powers = [float(x) for x in _HY_POWER_RE.findall(sensor_text)]
            if powers:
                power_total_w = round(sum(powers), 1)
            clocks = [float(x) for x in _HY_CLOCK_RE.findall(sensor_text)]
            if clocks:
                clock_avg_mhz = round(sum(clocks) / len(clocks), 1)
            hw_health_ok = not bool(_HY_HEALTH_FAULT_RE.search(sensor_text))

            n_cards = max(len(card_tot_gib), len(utils), len(temps), len(powers), len(clocks))
            if n_cards > 0:
                cards = tuple(
                    CardTelemetry(
                        card_index=i,
                        hbm_used_gib=card_used_gib[i] if i < len(card_used_gib) else None,
                        hbm_total_gib=card_tot_gib[i] if i < len(card_tot_gib) else None,
                        hbm_pct=round(card_pcts[i], 2) if i < len(card_pcts) else None,
                        util_pct=round(utils[i], 2) if i < len(utils) else None,
                        temp_c=round(temps[i], 1) if i < len(temps) else None,
                        power_w=round(powers[i], 1) if i < len(powers) else None,
                        clock_mhz=round(clocks[i], 1) if i < len(clocks) else None,
                        health_ok=hw_health_ok,
                    )
                    for i in range(n_cards)
                )

        util_imbalance = (
            round(util_max - util_min, 2) if util_max is not None and util_min is not None else None
        )
        em = aggregate_engine_metrics(metrics_urls)

        return TelemetrySample(
            ts_ns=ts_ns,
            node_id=node_id,
            vendor=Vendor.HYGON,
            hbm_used_gib=hbm_used_gib,
            hbm_total_gib=hbm_total_gib,
            hbm_peak_pct=hbm_peak_pct,
            card_util_avg_pct=util_avg,
            card_util_min_pct=util_min,
            card_util_max_pct=util_max,
            card_util_imbalance_pct=util_imbalance,
            card_temp_max_c=temp_max_c,
            card_power_total_w=power_total_w,
            card_clock_avg_mhz=clock_avg_mhz,
            hw_health_ok=hw_health_ok,
            host_ram_used_gib=host.ram_used_gib,
            host_ram_total_gib=host.ram_total_gib,
            host_ram_pct=host.ram_pct,
            cpu_util_pct=host.cpu_util_pct,
            net_err_total=host.net_err_total,
            net_drop_total=host.net_drop_total,
            engine_retracted_total=em.retracted_total,
            engine_cache_hit_rate=em.cache_hit_rate,
            engine_queue_depth=em.queue_depth,
            engine_running_requests=em.running_requests,
            engine_kv_cache_usage_pct=em.kv_cache_usage_pct,
            engine_prompt_tokens_total=em.prompt_tokens_total,
            engine_cached_tokens_total=em.cached_tokens_total,
            engine_hicache_host_used_tokens=em.hicache_host_used_tokens,
            engine_hicache_load_back_tokens_total=em.hicache_load_back_tokens_total,
            engine_queue_time_avg_ms=em.queue_time_avg_ms,
            engine_prefill_time_avg_ms=em.prefill_time_avg_ms,
            engine_decode_time_avg_ms=em.decode_time_avg_ms,
            collector_status=status,
            collector_error=err_msg,
            cards=cards,
        )

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        return build_readonly_preflight_tar(
            node_id=node_id,
            vendor=Vendor.HYGON.value,
            runner=self._runner,
            output_dir=output_dir,
            timeout_sec=self._timeout,
        )

    def _detect_external_runners(self) -> tuple[str, ...]:
        """Backward-compatible capability-name helper used by older callers."""

        return tuple(
            engine.value
            for engine, item in self._toolchain.detect(self._runner).items()
            if item.available
        )
