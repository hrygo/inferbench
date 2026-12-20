"""Host CPU/RAM/port collector powered by psutil (with stdlib fallback)."""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from typing import Any

from inferbench.domain.calculators import bytes_to_gib

try:
    import psutil  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - fallback for stdlib-only test envs
    psutil = None


@dataclass(frozen=True)
class HostMetricsSnapshot:
    arch: str
    cpu_cores: int
    cpu_util_pct: float | None
    ram_used_gib: float | None
    ram_total_gib: float | None
    ram_pct: float | None
    listening_ports: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "arch": self.arch,
            "cpu_cores": self.cpu_cores,
            "cpu_util_pct": self.cpu_util_pct,
            "ram_used_gib": self.ram_used_gib,
            "ram_total_gib": self.ram_total_gib,
            "ram_pct": self.ram_pct,
            "listening_ports": list(self.listening_ports),
        }


def collect_host_metrics(*, watch_ports: tuple[int, ...] = (30000, 30001, 30002)) -> HostMetricsSnapshot:
    machine = platform.machine().lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    cpu_cores = os.cpu_count() or 1

    if psutil is not None:
        vm = psutil.virtual_memory()
        ram_total_gib = round(bytes_to_gib(vm.total), 2)
        ram_used_gib = round(bytes_to_gib(vm.used), 2)
        ram_pct = round(float(vm.percent), 2)
        cpu_pct = round(float(psutil.cpu_percent(interval=None)), 2)
        found_ports: list[int] = []
        try:
            for conn in psutil.net_connections(kind="inet"):
                if conn.status == "LISTEN" and conn.laddr and conn.laddr.port in watch_ports:
                    if conn.laddr.port not in found_ports:
                        found_ports.append(int(conn.laddr.port))
        except Exception:
            found_ports = []
        return HostMetricsSnapshot(
            arch=arch,
            cpu_cores=cpu_cores,
            cpu_util_pct=cpu_pct,
            ram_used_gib=ram_used_gib,
            ram_total_gib=ram_total_gib,
            ram_pct=ram_pct,
            listening_ports=tuple(sorted(found_ports)),
        )

    return HostMetricsSnapshot(
        arch=arch,
        cpu_cores=cpu_cores,
        cpu_util_pct=None,
        ram_used_gib=None,
        ram_total_gib=None,
        ram_pct=None,
        listening_ports=(),
    )
