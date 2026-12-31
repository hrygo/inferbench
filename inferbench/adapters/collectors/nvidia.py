"""NVIDIA GPU CollectorPort adapter powered by nvidia-smi + psutil + Prometheus."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.collectors.smi_resolver import (
    NVIDIA_SMI_NAME,
    nvidia_smi_missing_message,
    resolve_nvidia_smi_bin,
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

_NVIDIA_QUERY_FIELDS = (
    "index",
    "name",
    "memory.used",
    "memory.total",
    "utilization.gpu",
    "temperature.gpu",
    "power.draw",
    "clocks.current.graphics",
    "ecc.errors.uncorrected.volatile.total",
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
    ecc_uncorrected: float | None = None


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
        res = self._runner.run((self._smi_bin(), *_NVIDIA_QUERY_ARGS), timeout_sec=self._timeout)
        readings = parse_nvidia_smi_csv(res.stdout) if res.ok else []
        card_model = next((item.name for item in readings if item.name), "NVIDIA GPU")
        first_total = next((item.total_mib for item in readings if item.total_mib is not None), None)
        hbm_per_card = round(mib_to_gib(first_total), 2) if first_total is not None else 0.0
        return build_node_capabilities(
            arch=detect_host_arch(),
            vendor=Vendor.NVIDIA,
            card_model=card_model,
            card_count=len(readings),
            hbm_per_card_gib=hbm_per_card,
            driver_cli=NVIDIA_SMI_NAME,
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
        res = self._runner.run((driver, *_NVIDIA_QUERY_ARGS), timeout_sec=self._timeout)

        status = "ok"
        err_msg = ""
        hw_health_ok: bool | None = None
        cards: tuple[CardTelemetry, ...] = ()

        failure = classify_smi_failure(
            res, smi_name=NVIDIA_SMI_NAME, driver=driver, missing_msg_fn=nvidia_smi_missing_message
        )
        if failure is not None:
            status, err_msg = failure
        else:
            readings = parse_nvidia_smi_csv(res.stdout)
            if not readings:
                status = "error"
                err_msg = "nvidia-smi 未返回可识别的加速卡指标；请检查驱动状态、容器权限或 GPU 可见性。"
            else:
                card_objs: list[CardTelemetry] = []
                for r in readings:
                    u_gib = mib_to_gib(r.used_mib) if r.used_mib is not None else None
                    t_gib = mib_to_gib(r.total_mib) if r.total_mib is not None else None
                    pct = (
                        compute_hbm_utilization_pct(u_gib, t_gib)
                        if u_gib is not None and t_gib is not None
                        else None
                    )
                    card_health = None if r.ecc_uncorrected is None else (r.ecc_uncorrected <= 0)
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
                            health_ok=card_health,
                        )
                    )
                cards = tuple(card_objs)
                health_flags = [c.health_ok for c in cards if c.health_ok is not None]
                if any(flag is False for flag in health_flags):
                    hw_health_ok = False
                elif health_flags:
                    hw_health_ok = True

        return build_telemetry_sample(
            node_id=node_id,
            vendor=Vendor.NVIDIA,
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
        readings.append(
            _NvidiaCardReading(
                index=int(idx_raw),
                name=row[1].strip(),
                used_mib=_parse_optional_float(row[2]),
                total_mib=_parse_optional_float(row[3]),
                util_pct=_parse_optional_float(row[4]),
                temp_c=_parse_optional_float(row[5]),
                power_w=_parse_optional_float(row[6]) if len(row) > 6 else None,
                clock_mhz=_parse_optional_float(row[7]) if len(row) > 7 else None,
                ecc_uncorrected=_parse_optional_float(row[8]) if len(row) > 8 else None,
            )
        )
    return readings
