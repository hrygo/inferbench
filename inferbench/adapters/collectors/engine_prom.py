"""Prometheus /metrics parser for SGLang and vLLM inference engines."""

from __future__ import annotations

import re
import urllib.request
from dataclasses import dataclass
from typing import Any

_PROM_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[Nn][Aa][Nn]|[+-]?[Ii][Nn][Ff])\s*$"
)


@dataclass(frozen=True)
class EngineMetricsSnapshot:
    retracted_total: int | None = None
    cache_hit_rate: float | None = None
    queue_depth: int | None = None
    running_requests: int | None = None
    raw_metrics: dict[str, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "retracted_total": self.retracted_total,
            "cache_hit_rate": self.cache_hit_rate,
            "queue_depth": self.queue_depth,
            "running_requests": self.running_requests,
        }


def parse_prometheus_text(text: str) -> EngineMetricsSnapshot:
    """Parse Prometheus exposition format accurately into key SGLang/vLLM gauges & counters."""
    agg: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        metric_name, raw_val = m.group(1), m.group(2)
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if val != val:  # NaN
            continue
        # Sum across series labels for counters/gauges, average handled below for rates
        agg[metric_name] = agg.get(metric_name, 0.0) + val

    retracted = _pick_int(
        agg,
        (
            "sglang:num_retracted_reqs",
            "sglang:retracted_reqs_total",
            "vllm:num_preemptions_total",
        ),
    )
    cache_hit = _pick_float(
        agg,
        (
            "sglang:cache_hit_rate",
            "vllm:gpu_prefix_cache_hit_rate",
            "vllm:prefix_cache_hit_rate",
        ),
    )
    queue_depth = _pick_int(
        agg,
        (
            "sglang:num_queue_reqs",
            "vllm:num_requests_waiting",
        ),
    )
    running = _pick_int(
        agg,
        (
            "sglang:num_running_reqs",
            "vllm:num_requests_running",
        ),
    )
    return EngineMetricsSnapshot(
        retracted_total=retracted,
        cache_hit_rate=round(cache_hit, 4) if cache_hit is not None else None,
        queue_depth=queue_depth,
        running_requests=running,
        raw_metrics=agg,
    )


def fetch_engine_metrics(metrics_url: str, *, timeout_sec: float = 3.0) -> EngineMetricsSnapshot:
    req = urllib.request.Request(metrics_url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:  # noqa: S310
        body = resp.read().decode("utf-8", errors="replace")
    return parse_prometheus_text(body)


def _pick_float(agg: dict[str, float], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in agg:
            return agg[k]
    return None


def _pick_int(agg: dict[str, float], keys: tuple[str, ...]) -> int | None:
    v = _pick_float(agg, keys)
    return int(round(v)) if v is not None else None
