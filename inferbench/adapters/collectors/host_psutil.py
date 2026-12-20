"""Host CPU/RAM/port and read-only inference process fingerprint collector."""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field
from typing import Any

from inferbench.domain.calculators import bytes_to_gib
from inferbench.domain.policies import redact_text

try:
    import psutil  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - fallback for stdlib-only test envs
    psutil = None

DEFAULT_WATCH_PORTS: tuple[int, ...] = (8000, 8001, 30000, 30001, 30002)

if psutil is not None:
    try:
        # Warm up non-blocking CPU percent baseline so the first sample is meaningful.
        psutil.cpu_percent(interval=None)
    except Exception:  # pragma: no cover
        pass

_SENSITIVE_FLAGS = frozenset(
    {
        "--api-key",
        "--hf-token",
        "--token",
        "--password",
        "--secret",
        "--cluster-token",
        "--auth-token",
    }
)

_RECOGNIZED_INFERENCE_FLAGS = frozenset(
    {
        "--model-path",
        "--model",
        "--served-model-name",
        "--tp-size",
        "--tp",
        "--tensor-parallel-size",
        "--dp-size",
        "--dp",
        "--data-parallel-size",
        "--ep-size",
        "--pp-size",
        "--pipeline-parallel-size",
        "--mem-fraction-static",
        "--gpu-memory-utilization",
        "--max-model-len",
        "--context-length",
        "--max-num-seqs",
        "--max-running-requests",
        "--quantization",
        "--kv-cache-dtype",
        "--dtype",
        "--chunked-prefill-size",
        "--max-num-batched-tokens",
        "--enable-radix-cache",
        "--disable-radix-cache",
        "--enable-prefix-caching",
        "--enable-hierarchical-cache",
        "--hicache-ratio",
        "--speculative-algorithm",
        "--speculative-draft-model-path",
        "--enable-metrics",
        "--port",
    }
)


def _resolve_watch_ports(watch_ports: tuple[int, ...] | None) -> tuple[int, ...]:
    if watch_ports is not None:
        return watch_ports
    raw = os.environ.get("INFERBENCH_WATCH_PORTS", "").strip()
    if raw:
        parsed = tuple(
            int(p.strip())
            for p in raw.split(",")
            if p.strip().isdigit() and 1 <= int(p.strip()) <= 65535
        )
        if parsed:
            return parsed
    return DEFAULT_WATCH_PORTS


@dataclass(frozen=True)
class HostMetricsSnapshot:
    arch: str
    cpu_cores: int
    cpu_util_pct: float | None
    ram_used_gib: float | None
    ram_total_gib: float | None
    ram_pct: float | None
    listening_ports: tuple[int, ...] = ()
    net_err_total: int | None = None
    net_drop_total: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arch": self.arch,
            "cpu_cores": self.cpu_cores,
            "cpu_util_pct": self.cpu_util_pct,
            "ram_used_gib": self.ram_used_gib,
            "ram_total_gib": self.ram_total_gib,
            "ram_pct": self.ram_pct,
            "listening_ports": list(self.listening_ports),
            "net_err_total": self.net_err_total,
            "net_drop_total": self.net_drop_total,
        }


@dataclass(frozen=True)
class ProcessFingerprint:
    """Read-only redacted runtime fingerprint for an inference server bound to a listening port."""

    port: int
    pid: int
    process_name: str
    engine_hint: str = "unknown"
    cmdline_redacted: tuple[str, ...] = ()
    key_flags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "port": self.port,
            "pid": self.pid,
            "process_name": self.process_name,
            "engine_hint": self.engine_hint,
            "cmdline_redacted": list(self.cmdline_redacted),
            "key_flags": dict(self.key_flags),
        }


def collect_host_metrics(*, watch_ports: tuple[int, ...] | None = None) -> HostMetricsSnapshot:
    ports_to_watch = _resolve_watch_ports(watch_ports)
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
                if conn.status == "LISTEN" and conn.laddr and conn.laddr.port in ports_to_watch:
                    if conn.laddr.port not in found_ports:
                        found_ports.append(int(conn.laddr.port))
        except Exception:
            found_ports = []
        net_err_total: int | None = None
        net_drop_total: int | None = None
        try:
            nio = psutil.net_io_counters()
            if nio is not None:
                net_err_total = int(nio.errin + nio.errout)
                net_drop_total = int(nio.dropin + nio.dropout)
        except Exception:
            net_err_total = None
            net_drop_total = None
        return HostMetricsSnapshot(
            arch=arch,
            cpu_cores=cpu_cores,
            cpu_util_pct=cpu_pct,
            ram_used_gib=ram_used_gib,
            ram_total_gib=ram_total_gib,
            ram_pct=ram_pct,
            listening_ports=tuple(sorted(found_ports)),
            net_err_total=net_err_total,
            net_drop_total=net_drop_total,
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


def redact_cmdline(argv: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Redact sensitive flag values and credential patterns from a process command line."""
    out: list[str] = []
    mask_next = False
    for raw_arg in argv:
        arg = str(raw_arg)
        if mask_next:
            out.append("***REDACTED***")
            mask_next = False
            continue
        low = arg.lower()
        if low in _SENSITIVE_FLAGS:
            out.append(arg)
            mask_next = True
            continue
        if "=" in arg:
            flag_part, _, _ = arg.partition("=")
            if flag_part.lower() in _SENSITIVE_FLAGS:
                out.append(f"{flag_part}=***REDACTED***")
                continue
        out.append(redact_text(arg))
    return tuple(out)


def extract_inference_flags(cmdline: list[str] | tuple[str, ...]) -> tuple[str, dict[str, str]]:
    """Infer engine type (sglang/vllm/unknown) and extract recognized tuning flags."""
    joined = " ".join(cmdline).lower()
    if "sglang" in joined:
        engine_hint = "sglang"
    elif "vllm" in joined:
        engine_hint = "vllm"
    else:
        engine_hint = "unknown"

    flags: dict[str, str] = {}
    items = list(cmdline)
    idx = 0
    while idx < len(items):
        token = items[idx]
        if token.startswith("--"):
            if "=" in token:
                key, _, val = token.partition("=")
                if key in _RECOGNIZED_INFERENCE_FLAGS:
                    flags[key] = val
            elif token in _RECOGNIZED_INFERENCE_FLAGS:
                if idx + 1 < len(items) and not items[idx + 1].startswith("--"):
                    flags[token] = items[idx + 1]
                    idx += 1
                else:
                    flags[token] = "true"
        idx += 1
    return engine_hint, flags


def collect_listening_process_fingerprints(
    *,
    ports: tuple[int, ...] | None = None,
) -> list[ProcessFingerprint]:
    """Read-only probe mapping listening ports to redacted inference process fingerprints."""
    resolved_ports = _resolve_watch_ports(ports)
    if psutil is None or not resolved_ports:
        return []

    target_set = {int(p) for p in resolved_ports if 1 <= int(p) <= 65535}
    port_to_pid: dict[int, int] = {}
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status == "LISTEN" and conn.laddr and conn.laddr.port in target_set and conn.pid:
                port_to_pid.setdefault(int(conn.laddr.port), int(conn.pid))
    except Exception:
        return []

    fingerprints: list[ProcessFingerprint] = []
    for port in sorted(port_to_pid):
        pid = port_to_pid[port]
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            raw_cmd = proc.cmdline()
        except Exception:
            continue
        redacted = redact_cmdline(raw_cmd)
        engine_hint, key_flags = extract_inference_flags(redacted)
        fingerprints.append(
            ProcessFingerprint(
                port=port,
                pid=pid,
                process_name=name,
                engine_hint=engine_hint,
                cmdline_redacted=redacted,
                key_flags=key_flags,
            )
        )
    return fingerprints
