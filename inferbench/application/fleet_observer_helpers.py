"""Pure payload & summary helpers for FleetObservabilityService."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.memory_policy import attribute_memory_pct
from inferbench.domain.models import TelemetrySample
from inferbench.domain.observability import ObservabilityEvent, ObservabilitySeverity

_MAX_FUTURE_SKEW_SEC = 5.0


@dataclass(frozen=True)
class NodePullResult:
    """Pure network payload fetched for a single node without touching SQLite."""

    node_id: str
    parsed_samples: tuple[TelemetrySample, ...]
    max_ts: int
    sampler_status: Mapping[str, Any] | None
    processes: list[Mapping[str, Any]] | None
    models: list[Mapping[str, Any]] | None
    refreshed_metadata: bool


def make_observability_event_id(scope: str, event_type: str, ts_ns: int) -> str:
    raw = f"{scope}|{event_type}|{ts_ns}".encode("utf-8")
    return "obev_" + hashlib.sha256(raw).hexdigest()[:16]


def is_recent_iso(raw_iso: Any, *, now_epoch_s: float, max_age_sec: float) -> bool:
    if not raw_iso or not isinstance(raw_iso, str):
        return False
    try:
        dt = datetime.fromisoformat(raw_iso.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_sec = now_epoch_s - dt.timestamp()
        return -_MAX_FUTURE_SKEW_SEC <= age_sec <= max_age_sec
    except ValueError:
        return False


def summarize_sample_health(sample: TelemetrySample, alerts: list[ObservabilityEvent]) -> dict[str, Any]:
    severities = [a.severity for a in alerts]
    if ObservabilitySeverity.CRITICAL in severities:
        level = "critical"
    elif ObservabilitySeverity.WARN in severities:
        level = "warn"
    else:
        level = "ok"
    hbm_attr = attribute_memory_pct(
        sample.hbm_peak_pct,
        baseline_pct=sample.hbm_baseline_pct,
        static_reserved_pct=sample.hbm_static_reserved_pct,
    )
    ram_attr = attribute_memory_pct(
        sample.host_ram_pct,
        baseline_pct=sample.ram_baseline_pct,
        static_reserved_pct=sample.ram_static_reserved_pct,
    )
    return {
        "level": level,
        "alert_count": len(alerts),
        "critical_count": sum(1 for s in severities if s == ObservabilitySeverity.CRITICAL),
        "warn_count": sum(1 for s in severities if s == ObservabilitySeverity.WARN),
        "collector_status": sample.collector_status,
        "hbm_peak_pct": sample.hbm_peak_pct,
        "hbm_baseline_pct": sample.hbm_baseline_pct,
        "hbm_static_reserved_pct": sample.hbm_static_reserved_pct,
        "hbm_live_pct": round(hbm_attr.live_pct, 2) if hbm_attr.live_pct is not None else None,
        "card_util_avg_pct": sample.card_util_avg_pct,
        "card_temp_max_c": sample.card_temp_max_c,
        "host_ram_pct": sample.host_ram_pct,
        "ram_baseline_pct": sample.ram_baseline_pct,
        "ram_static_reserved_pct": sample.ram_static_reserved_pct,
        "ram_live_pct": round(ram_attr.live_pct, 2) if ram_attr.live_pct is not None else None,
        "cpu_util_pct": sample.cpu_util_pct,
        "engine_kv_cache_usage_pct": sample.engine_kv_cache_usage_pct,
        "engine_running_requests": sample.engine_running_requests,
        "engine_queue_depth": sample.engine_queue_depth,
    }


def build_node_summary_dict(snap: Mapping[str, Any], *, active_run_id: str = "") -> dict[str, Any]:
    sample = snap.get("sample") if isinstance(snap.get("sample"), Mapping) else {}
    models = snap.get("models") if isinstance(snap.get("models"), list) else []
    online_models = sum(1 for m in models if isinstance(m, Mapping) and m.get("ok"))
    health = snap.get("health_summary") if isinstance(snap.get("health_summary"), Mapping) else {}
    return {
        "node_id": snap.get("node_id", ""),
        "ts_ns": int(snap.get("ts_ns") or 0),
        "updated_at": snap.get("updated_at", ""),
        "source_mode": "experiment" if active_run_id else str(snap.get("source_mode") or "idle"),
        "active_run_id": active_run_id or str(snap.get("active_run_id") or ""),
        "hbm_peak_pct": sample.get("hbm_peak_pct"),
        "hbm_baseline_pct": sample.get("hbm_baseline_pct"),
        "hbm_static_reserved_pct": sample.get("hbm_static_reserved_pct"),
        "hbm_live_pct": health.get("hbm_live_pct"),
        "hbm_used_gib": sample.get("hbm_used_gib"),
        "hbm_total_gib": sample.get("hbm_total_gib"),
        "card_util_avg_pct": sample.get("card_util_avg_pct"),
        "card_util_imbalance_pct": sample.get("card_util_imbalance_pct"),
        "card_temp_max_c": sample.get("card_temp_max_c"),
        "card_power_total_w": sample.get("card_power_total_w"),
        "host_ram_pct": sample.get("host_ram_pct"),
        "ram_baseline_pct": sample.get("ram_baseline_pct"),
        "ram_static_reserved_pct": sample.get("ram_static_reserved_pct"),
        "ram_live_pct": health.get("ram_live_pct"),
        "cpu_util_pct": sample.get("cpu_util_pct"),
        "engine_kv_cache_usage_pct": sample.get("engine_kv_cache_usage_pct"),
        "engine_cache_hit_rate": sample.get("engine_cache_hit_rate"),
        "engine_running_requests": sample.get("engine_running_requests"),
        "engine_queue_depth": sample.get("engine_queue_depth"),
        "engine_retracted_total": sample.get("engine_retracted_total"),
        "collector_status": sample.get("collector_status", ""),
        "collector_error": sample.get("collector_error", ""),
        "model_endpoint_count": online_models,
        "health_level": health.get("level", "unknown"),
        "alert_count": int(health.get("alert_count") or 0),
    }


def build_node_telemetry_sse_event(
    node_id: str,
    source_mode: str,
    active_run_id: str,
    sample_dict: Mapping[str, Any],
    health_summary: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "type": "node_telemetry",
        "node_id": node_id,
        "source_mode": source_mode,
        "run_id": active_run_id,
        "ts_ns": sample_dict.get("ts_ns"),
        "hbm_peak_pct": sample_dict.get("hbm_peak_pct"),
        "hbm_baseline_pct": sample_dict.get("hbm_baseline_pct"),
        "hbm_static_reserved_pct": sample_dict.get("hbm_static_reserved_pct"),
        "hbm_live_pct": health_summary.get("hbm_live_pct"),
        "card_util_avg_pct": sample_dict.get("card_util_avg_pct"),
        "card_util_imbalance_pct": sample_dict.get("card_util_imbalance_pct"),
        "card_temp_max_c": sample_dict.get("card_temp_max_c"),
        "card_power_total_w": sample_dict.get("card_power_total_w"),
        "host_ram_pct": sample_dict.get("host_ram_pct"),
        "ram_baseline_pct": sample_dict.get("ram_baseline_pct"),
        "ram_static_reserved_pct": sample_dict.get("ram_static_reserved_pct"),
        "ram_live_pct": health_summary.get("ram_live_pct"),
        "cpu_util_pct": sample_dict.get("cpu_util_pct"),
        "engine_kv_cache_usage_pct": sample_dict.get("engine_kv_cache_usage_pct"),
        "engine_cache_hit_rate": sample_dict.get("engine_cache_hit_rate"),
        "engine_running_requests": sample_dict.get("engine_running_requests"),
        "engine_queue_depth": sample_dict.get("engine_queue_depth"),
        "health_level": health_summary.get("level", "ok"),
        "alert_count": health_summary.get("alert_count", 0),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
