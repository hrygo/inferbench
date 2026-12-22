"""Hardware and engine telemetry collectors."""

from inferbench.adapters.collectors.ascend import AscendCollector
from inferbench.adapters.collectors.engine_prom import (
    EngineMetricsSnapshot,
    aggregate_engine_metrics,
    fetch_engine_metrics,
    parse_prometheus_text,
)
from inferbench.adapters.collectors.host_psutil import (
    DEFAULT_WATCH_PORTS,
    HostMetricsSnapshot,
    ProcessFingerprint,
    collect_host_metrics,
    collect_listening_process_fingerprints,
    extract_inference_flags,
    redact_cmdline,
)
from inferbench.adapters.collectors.hygon import HygonCollector
from inferbench.adapters.collectors.nvidia import NvidiaCollector
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.ports.collector import CollectorPort
from inferbench.ports.runner import CommandRunnerPort

_COLLECTOR_REGISTRY: dict[str, type[CollectorPort]] = {
    "hygon": HygonCollector,
    "ascend": AscendCollector,
    "nvidia": NvidiaCollector,
}


def build_collector(vendor: str, runner: CommandRunnerPort) -> CollectorPort:
    """Instantiate the hardware collector matching *vendor* (defaults to Hygon)."""

    collector_cls = _COLLECTOR_REGISTRY.get(str(vendor or "").strip().lower(), HygonCollector)
    return collector_cls(runner)


__all__ = [
    "AscendCollector",
    "DEFAULT_WATCH_PORTS",
    "EngineMetricsSnapshot",
    "HostMetricsSnapshot",
    "HygonCollector",
    "NvidiaCollector",
    "ProcessFingerprint",
    "aggregate_engine_metrics",
    "build_collector",
    "build_readonly_preflight_tar",
    "collect_host_metrics",
    "collect_listening_process_fingerprints",
    "extract_inference_flags",
    "fetch_engine_metrics",
    "parse_prometheus_text",
    "redact_cmdline",
]
