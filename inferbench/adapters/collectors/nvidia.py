"""NVIDIA GPU CollectorPort adapter powered by nvidia-smi + psutil + Prometheus."""

from __future__ import annotations

import csv
import io
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics
from inferbench.adapters.collectors.host_psutil import collect_host_metrics
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.collectors.smi_resolver import (
    NVIDIA_SMI_NAME,
    nvidia_smi_missing_message,
    resolve_nvidia_smi_bin,
)
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.calculators import compute_hbm_utilization_pct, mib_to_gib
from inferbench.domain.models import Arch, CardTelemetry, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandRunnerPort

_NVIDIA_QUERY_FIELDS = (
    "index",
    "name",
    "memory.used",
    "memory.total",
    "utilization.gpu",
    "temperature.gpu",
    "power.draw",
    "clocks.current.graphics",
)
_NVIDIA_QUERY_ARGS = (
    f"--query-gpu={','.join(_NVIDIA_QUERY_FIELDS)}",
    "--format=csv,noheader,nounits",
)
_NA_TOKENS = frozenset({"", "n/a", "[n/a]", "[not supported]", "not supported", "[unknown error]"})
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


@dataclass(frozen=True)
class _NvidiaCardReading:
    index: int
    name: str
    used_mib: float | None = None
    total_mib: float | None = None
    util_pct: float | None = None
    temp_c: float | None = None
    power_w: float | None = None
    clock_mhz: float | None = None


class NvidiaCollector:
    """CollectorPort implementation for NVIDIA GPU (x86_64 / aarch64) hosts."""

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
        return self._driver_bin or resolve_nvidia_smi_bin()

    def probe(self) -> bool:
        res = self._runner.run((self._smi_bin(), "-L"), timeout_sec=self._timeout)
        return res.ok

    def capabilities(self) -> NodeCapabilities:
        host = collect_host_metrics()
        driver = self._smi_bin()
        res = self._runner.run((driver, *_NVIDIA_QUERY_ARGS), timeout_sec=self._timeout)
        readings = parse_nvidia_smi_csv(res.stdout) if res.ok else []
        card_count = len(readings)
        card_model = next((item.name for item in readings if item.name), "NVIDIA GPU")
        first_total = next((item.total_mib for item in readings if item.total_mib is not None), None)
        hbm_per_card = round(mib_to_gib(first_total), 2) if first_total is not None else 0.0
        detected = self._toolchain.detect(self._runner)
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.NVIDIA,
            card_model=card_model,
            card_count=card_count,
            hbm_per_card_gib=hbm_per_card,
            host_ram_gib=host.ram_total_gib or 0.0,
            cpu_cores=host.cpu_cores,
            driver_cli=NVIDIA_SMI_NAME,
            external_runners=tuple(engine.value for engine, item in detected.items() if item.available),
            external_runner_versions={
                engine.value: item.version for engine, item in detected.items() if item.available
            },
            listening_ports=host.listening_ports,
        )

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        netns_pid_by_url: Mapping[str, int] | None = None,
    ) -> TelemetrySample:
        ts_ns = time.time_ns()
        host = collect_host_metrics()
        driver = self._smi_bin()
        res = self._runner.run((driver, *_NVIDIA_QUERY_ARGS), timeout_sec=self._timeout)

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
            err_msg = res.error or "nvidia-smi 采集超时"
        elif res.returncode == 127 or "no such file" in (res.error or "").lower() or "not found" in (res.stderr or "").lower():
            status = "error"
            err_msg = nvidia_smi_missing_message(driver)
        elif not res.ok:
            status = "error"
            err_msg = res.error or res.stderr.strip() or f"nvidia-smi 退出码 {res.returncode}"
        else:
            readings = parse_nvidia_smi_csv(res.stdout)
            if not readings:
                status = "error"
                err_msg = "nvidia-smi 未返回可识别的加速卡指标；请检查驱动状态、容器权限或 GPU 可见性。"
            else:
                used_g = [mib_to_gib(r.used_mib) for r in readings if r.used_mib is not None]
                tot_g = [mib_to_gib(r.total_mib) for r in readings if r.total_mib is not None]
                if used_g:
                    hbm_used_gib = round(sum(used_g), 2)
                if tot_g:
                    hbm_total_gib = round(sum(tot_g), 2)

                card_pcts: list[float | None] = []
                card_objs: list[CardTelemetry] = []
                for r in readings:
                    u_gib = mib_to_gib(r.used_mib) if r.used_mib is not None else None
                    t_gib = mib_to_gib(r.total_mib) if r.total_mib is not None else None
                    pct = (
                        compute_hbm_utilization_pct(u_gib, t_gib)
                        if u_gib is not None and t_gib is not None
                        else None
                    )
                    card_pcts.append(pct)
                    card_objs.append(
                        CardTelemetry(
                            card_index=r.index,
                            hbm_used_gib=round(u_gib, 2) if u_gib is not None else None,
                            hbm_total_gib=round(t_gib, 2) if t_gib is not None else None,
                            hbm_pct=round(pct, 2) if pct is not None else None,
                            util_pct=round(r.util_pct, 2) if r.util_pct is not None else None,
                            temp_c=round(r.temp_c, 1) if r.temp_c is not None else None,
                            power_w=round(r.power_w, 1) if r.power_w is not None else None,
                            clock_mhz=round(r.clock_mhz, 1) if r.clock_mhz is not None else None,
                            health_ok=True,
                        )
                    )
                cards = tuple(card_objs)
                valid_pcts = [p for p in card_pcts if p is not None]
                if valid_pcts:
                    hbm_peak_pct = round(max(valid_pcts), 2)

                utils = [r.util_pct for r in readings if r.util_pct is not None]
                if utils:
                    util_avg = round(sum(utils) / len(utils), 2)
                    util_min = round(min(utils), 2)
                    util_max = round(max(utils), 2)
                temps = [r.temp_c for r in readings if r.temp_c is not None]
                if temps:
                    temp_max_c = round(max(temps), 1)
                powers = [r.power_w for r in readings if r.power_w is not None]
                if powers:
                    power_total_w = round(sum(powers), 1)
                clocks = [r.clock_mhz for r in readings if r.clock_mhz is not None]
                if clocks:
                    clock_avg_mhz = round(sum(clocks) / len(clocks), 1)
                hw_health_ok = True

        util_imbalance = (
            round(util_max - util_min, 2) if util_max is not None and util_min is not None else None
        )
        em = aggregate_engine_metrics(metrics_urls, netns_pid_by_url=netns_pid_by_url)

        return TelemetrySample(
            ts_ns=ts_ns,
            node_id=node_id,
            vendor=Vendor.NVIDIA,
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
            collector_error=err_msg if status != "ok" else "",
            cards=cards,
        )

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        return build_readonly_preflight_tar(
            node_id=node_id,
            vendor=Vendor.NVIDIA.value,
            runner=self._runner,
            output_dir=output_dir,
            timeout_sec=self._timeout,
        )


def _parse_optional_float(raw: str) -> float | None:
    token = raw.strip()
    if token.lower() in _NA_TOKENS:
        return None
    if _NUM_RE.match(token):
        return float(token)
    return None


def parse_nvidia_smi_csv(stdout: str) -> list[_NvidiaCardReading]:
    """Parse ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits`` lines."""
    readings: list[_NvidiaCardReading] = []
    reader = csv.reader(io.StringIO(stdout))
    for row in reader:
        if len(row) < 6:
            continue
        idx_raw = row[0].strip()
        if not idx_raw.isdigit():
            continue
        name = row[1].strip()
        used_mib = _parse_optional_float(row[2])
        total_mib = _parse_optional_float(row[3])
        util_pct = _parse_optional_float(row[4])
        temp_c = _parse_optional_float(row[5])
        power_w = _parse_optional_float(row[6]) if len(row) > 6 else None
        clock_mhz = _parse_optional_float(row[7]) if len(row) > 7 else None
        readings.append(
            _NvidiaCardReading(
                index=int(idx_raw),
                name=name,
                used_mib=used_mib,
                total_mib=total_mib,
                util_pct=util_pct,
                temp_c=temp_c,
                power_w=power_w,
                clock_mhz=clock_mhz,
            )
        )
    return readings
