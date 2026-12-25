"""Pure immutable domain models & alert evaluation for control-plane observability."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from inferbench.domain.memory_policy import attribute_memory_pct
from inferbench.domain.models import TelemetrySample


class ObservabilitySeverity(StrEnum):
    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"


@dataclass(frozen=True)
class RunProgressSample:
    """Point-in-time load generator progress sample persisted for live & post-run views."""

    run_id: str
    ts_ns: int
    experiment_id: str = ""
    stage_id: str = ""
    seq_no: int | None = None
    stage_name: str = ""
    node_id: str = ""
    load_mode: str = ""
    engine: str = ""
    completed: int | None = None
    total: int | None = None
    ok_count: int | None = None
    error_count: int | None = None
    in_flight: int | None = None
    elapsed_sec: float | None = None
    eta_sec: float | None = None
    cum_rps: float | None = None
    cum_tps: float | None = None
    win_rps: float | None = None
    win_tps: float | None = None
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    tpot_p95_ms: float | None = None
    itl_p95_ms: float | None = None
    win_ttft_p95_ms: float | None = None
    win_tpot_p95_ms: float | None = None
    win_error_rate: float | None = None
    phase: str = "running"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ObservabilityEvent:
    """Unified timeline annotation / alert event spanning idle nodes and active experiments."""

    event_id: str
    ts_ns: int
    severity: ObservabilitySeverity
    category: str
    event_type: str
    node_id: str = ""
    experiment_id: str = ""
    run_id: str = ""
    stage_id: str = ""
    seq_no: int | None = None
    title: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["severity"] = self.severity.value
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ObservabilityEvent:
        raw_sev = str(data.get("severity") or ObservabilitySeverity.INFO.value).lower()
        try:
            sev = ObservabilitySeverity(raw_sev)
        except ValueError:
            sev = ObservabilitySeverity.INFO
        raw_seq = data.get("seq_no")
        return cls(
            event_id=str(data.get("event_id") or ""),
            ts_ns=int(data.get("ts_ns") or 0),
            severity=sev,
            category=str(data.get("category") or "telemetry"),
            event_type=str(data.get("event_type") or "unknown"),
            node_id=str(data.get("node_id") or ""),
            experiment_id=str(data.get("experiment_id") or ""),
            run_id=str(data.get("run_id") or ""),
            stage_id=str(data.get("stage_id") or ""),
            seq_no=int(raw_seq) if raw_seq is not None else None,
            title=str(data.get("title") or ""),
            detail=dict(data.get("detail") or {}),
        )


@dataclass(frozen=True)
class NodeRuntimeSnapshot:
    """Hot single-row runtime state snapshot for a fleet compute node."""

    node_id: str
    ts_ns: int = 0
    updated_at: str = ""
    source_mode: str = "idle"
    active_run_id: str = ""
    sample: dict[str, Any] = field(default_factory=dict)
    processes: tuple[dict[str, Any], ...] = ()
    models: tuple[dict[str, Any], ...] = ()
    sampler_status: dict[str, Any] = field(default_factory=dict)
    last_synced_ts_ns: int = 0
    health_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "ts_ns": self.ts_ns,
            "updated_at": self.updated_at,
            "source_mode": self.source_mode,
            "active_run_id": self.active_run_id,
            "sample": dict(self.sample),
            "processes": [dict(p) for p in self.processes],
            "models": [dict(m) for m in self.models],
            "sampler_status": dict(self.sampler_status),
            "last_synced_ts_ns": self.last_synced_ts_ns,
            "health_summary": dict(self.health_summary),
        }


# Default observability alert thresholds (kept separate from hard experiment gate constants).
HBM_WARN_PCT = 85.0
HBM_CRITICAL_PCT = 92.0
KV_CACHE_WARN_PCT = 80.0
KV_CACHE_CRITICAL_PCT = 92.0
HOST_RAM_WARN_PCT = 85.0
CARD_IMBALANCE_WARN_PCT = 25.0
# A utilization spread on an idle (or near-idle) node is not actionable imbalance.
CARD_IMBALANCE_ACTIVE_AVG_PCT = 20.0
CARD_TEMP_WARN_C = 80.0
CARD_TEMP_CRITICAL_C = 88.0


def _make_alert_event_id(node_id: str, run_id: str, event_type: str, ts_ns: int) -> str:
    raw = f"{node_id}|{run_id}|{event_type}|{ts_ns}".encode("utf-8")
    return "obev_" + hashlib.sha256(raw).hexdigest()[:16]


def evaluate_telemetry_alerts(
    sample: TelemetrySample,
    *,
    prev_sample: TelemetrySample | None = None,
    node_id: str = "",
    experiment_id: str = "",
    run_id: str = "",
    stage_id: str = "",
    seq_no: int | None = None,
    card_role_symmetric: bool | None = None,
    card_load_active: bool | None = None,
) -> list[ObservabilityEvent]:
    """Deterministically evaluate a TelemetrySample into structured alert events (pure, zero I/O)."""
    nid = node_id or sample.node_id
    ts_ns = int(sample.ts_ns or 0)
    events: list[ObservabilityEvent] = []

    def _add(
        severity: ObservabilitySeverity,
        event_type: str,
        title: str,
        detail: dict[str, Any],
        category: str = "alert",
    ) -> None:
        events.append(
            ObservabilityEvent(
                event_id=_make_alert_event_id(nid, run_id, event_type, ts_ns),
                ts_ns=ts_ns,
                severity=severity,
                category=category,
                event_type=event_type,
                node_id=nid,
                experiment_id=experiment_id,
                run_id=run_id,
                stage_id=stage_id,
                seq_no=seq_no,
                title=title,
                detail=detail,
            )
        )

    # HBM/RAM alerts judge live growth above the reserved floor (explicit baseline/static
    # reservation, else previous sample), never the raw absolute pre-reserved level.
    if sample.hbm_peak_pct is not None:
        hbm = float(sample.hbm_peak_pct)
        hbm_prev = prev_sample.hbm_peak_pct if prev_sample is not None else None
        hbm_attr = attribute_memory_pct(
            hbm,
            baseline_pct=sample.hbm_baseline_pct if sample.hbm_baseline_pct is not None else hbm_prev,
            static_reserved_pct=sample.hbm_static_reserved_pct,
        )
        if hbm_attr.pressure_pct is not None and hbm_attr.has_reservation_context:
            detail = {**hbm_attr.to_dict(), "value": hbm}
            if hbm_attr.pressure_pct >= HBM_CRITICAL_PCT:
                _add(
                    ObservabilitySeverity.CRITICAL,
                    "hbm_critical",
                    f"HBM 动态占用红线 (原始 {hbm:.1f}%, 动态压力 {hbm_attr.pressure_pct:.1f}%)",
                    {**detail, "threshold": HBM_CRITICAL_PCT},
                )
            elif hbm_attr.pressure_pct >= HBM_WARN_PCT:
                _add(
                    ObservabilitySeverity.WARN,
                    "hbm_high",
                    f"HBM 动态占用偏高 (原始 {hbm:.1f}%, 动态压力 {hbm_attr.pressure_pct:.1f}%)",
                    {**detail, "threshold": HBM_WARN_PCT},
                )

    # High KV occupancy is expected under static reservation/capacity; alert only when
    # paired with actual queue backpressure (requests waiting behind a saturated cache).
    if sample.engine_kv_cache_usage_pct is not None:
        kv = float(sample.engine_kv_cache_usage_pct)
        queue_depth = sample.engine_queue_depth
        if queue_depth is not None and int(queue_depth) > 0:
            kv_detail = {"value": kv, "queue_depth": int(queue_depth)}
            if kv >= KV_CACHE_CRITICAL_PCT:
                _add(
                    ObservabilitySeverity.CRITICAL,
                    "kv_cache_critical",
                    f"KV Cache 饱和且排队 ({kv:.1f}%, queue={int(queue_depth)})",
                    {**kv_detail, "threshold": KV_CACHE_CRITICAL_PCT},
                )
            elif kv >= KV_CACHE_WARN_PCT:
                _add(
                    ObservabilitySeverity.WARN,
                    "kv_cache_high",
                    f"KV Cache 高位且排队 ({kv:.1f}%, queue={int(queue_depth)})",
                    {**kv_detail, "threshold": KV_CACHE_WARN_PCT},
                )

    if sample.host_ram_pct is not None:
        ram = float(sample.host_ram_pct)
        ram_prev = prev_sample.host_ram_pct if prev_sample is not None else None
        ram_attr = attribute_memory_pct(
            ram,
            baseline_pct=sample.ram_baseline_pct if sample.ram_baseline_pct is not None else ram_prev,
            static_reserved_pct=sample.ram_static_reserved_pct,
        )
        if (
            ram_attr.pressure_pct is not None
            and ram_attr.has_reservation_context
            and ram_attr.pressure_pct >= HOST_RAM_WARN_PCT
        ):
            _add(
                ObservabilitySeverity.WARN,
                "host_ram_high",
                f"主机内存动态占用偏高 (原始 {ram:.1f}%, 动态压力 {ram_attr.pressure_pct:.1f}%)",
                {**ram_attr.to_dict(), "value": ram, "threshold": HOST_RAM_WARN_PCT},
            )

    role_symmetric = card_role_symmetric if card_role_symmetric is not None else sample.card_role_symmetric
    load_active = card_load_active if card_load_active is not None else sample.card_load_active
    if sample.card_util_imbalance_pct is not None and role_symmetric is True and load_active is True:
        imb = float(sample.card_util_imbalance_pct)
        if imb >= CARD_IMBALANCE_WARN_PCT:
            _add(
                ObservabilitySeverity.WARN,
                "card_imbalance",
                f"卡间算力不均衡 ({imb:.1f}%)",
                {
                    "value": imb,
                    "threshold": CARD_IMBALANCE_WARN_PCT,
                    "util_min": sample.card_util_min_pct,
                    "util_max": sample.card_util_max_pct,
                    "role_symmetric": True,
                    "load_active": True,
                },
            )

    if sample.card_temp_max_c is not None:
        temp = float(sample.card_temp_max_c)
        if temp >= CARD_TEMP_CRITICAL_C:
            _add(
                ObservabilitySeverity.CRITICAL,
                "card_temp_critical",
                f"加速卡温度过高 ({temp:.1f}°C)",
                {"value": temp, "threshold": CARD_TEMP_CRITICAL_C},
            )
        elif temp >= CARD_TEMP_WARN_C:
            _add(
                ObservabilitySeverity.WARN,
                "card_temp_high",
                f"加速卡温度偏高 ({temp:.1f}°C)",
                {"value": temp, "threshold": CARD_TEMP_WARN_C},
            )

    if sample.hw_health_ok is False:
        _add(
            ObservabilitySeverity.CRITICAL,
            "hw_health_fault",
            "检测到加速卡硬件健康异常",
            {"hw_health_ok": False},
        )

    if sample.collector_status and sample.collector_status.lower() != "ok":
        _add(
            ObservabilitySeverity.WARN,
            "collector_degraded",
            f"节点采集器异常 ({sample.collector_status})",
            {"collector_status": sample.collector_status, "collector_error": sample.collector_error},
        )

    if (
        prev_sample is not None
        and prev_sample.engine_retracted_total is not None
        and sample.engine_retracted_total is not None
    ):
        delta = int(sample.engine_retracted_total) - int(prev_sample.engine_retracted_total)
        if delta > 0:
            _add(
                ObservabilitySeverity.CRITICAL,
                "engine_retracted_spike",
                f"引擎触发请求回退/抢占 (+{delta})",
                {
                    "delta": delta,
                    "prev_total": int(prev_sample.engine_retracted_total),
                    "current_total": int(sample.engine_retracted_total),
                },
            )

    return events
