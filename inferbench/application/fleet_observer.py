"""FleetObservabilityService: always-on non-experiment node telemetry sync, snapshots & alerting."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from inferbench.application.fleet import reconcile_stale_node_statuses
from inferbench.domain.memory_policy import attribute_memory_pct
from inferbench.domain.models import Node, NodeStatus, TelemetrySample
from inferbench.domain.observability import (
    ObservabilityEvent,
    ObservabilitySeverity,
    evaluate_telemetry_alerts,
)
from inferbench.ports.storage import (
    LeaseRepoPort,
    NodeRepoPort,
    NodeTelemetryRepoPort,
    ObservabilityEventRepoPort,
)
from inferbench.ports.transport import NodeLifecycleTransportPort, NodeTelemetryTransportPort

logger = logging.getLogger(__name__)

_NS_PER_SEC = 1_000_000_000
_WINDOW_SECONDS: dict[str, int] = {
    "15m": 15 * 60,
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}

EventCallback = Callable[[dict[str, Any]], None]


def _make_event_id(scope: str, event_type: str, ts_ns: int) -> str:
    raw = f"{scope}|{event_type}|{ts_ns}".encode("utf-8")
    return "obev_" + hashlib.sha256(raw).hexdigest()[:16]


def _summarize_sample_health(sample: TelemetrySample, alerts: list[ObservabilityEvent]) -> dict[str, Any]:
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


class FleetObservabilityService:
    """Coordinates continuous fleet telemetry sync, heartbeat ingestion, snapshots & retention."""

    def __init__(
        self,
        *,
        node_repo: NodeRepoPort,
        lease_repo: LeaseRepoPort,
        telemetry_repo: NodeTelemetryRepoPort,
        event_repo: ObservabilityEventRepoPort,
        lifecycle_transport: NodeLifecycleTransportPort,
        telemetry_transport: NodeTelemetryTransportPort,
        sync_interval_sec: float = 15.0,
        metadata_interval_sec: float = 60.0,
        maintenance_interval_sec: float = 300.0,
        alert_cooldown_sec: float = 60.0,
        event_callback: EventCallback | None = None,
    ) -> None:
        self._node_repo = node_repo
        self._lease_repo = lease_repo
        self._telemetry_repo = telemetry_repo
        self._event_repo = event_repo
        self._lifecycle_transport = lifecycle_transport
        self._telemetry_transport = telemetry_transport
        self._sync_interval_sec = max(1.0, float(sync_interval_sec))
        self._metadata_interval_sec = max(5.0, float(metadata_interval_sec))
        self._maintenance_interval_sec = max(30.0, float(maintenance_interval_sec))
        self._alert_cooldown_sec = max(0.0, float(alert_cooldown_sec))
        self._emit = event_callback or (lambda _ev: None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_samples: dict[str, TelemetrySample] = {}
        self._last_alert_mono: dict[tuple[str, str], float] = {}
        self._last_node_status: dict[str, NodeStatus] = {
            node.node_id: node.status for node in node_repo.list_nodes()
        }
        self._last_metadata_mono: dict[str, float] = {}
        self._last_maintenance_mono: float = 0.0

    # --- Background Lifecycle ---

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(
                target=self._run_loop,
                name="inferbench-fleet-observer",
                daemon=True,
            )
            self._thread = t
            t.start()

    def stop(self, timeout_sec: float = 3.0) -> None:
        with self._lock:
            t = self._thread
            self._stop_event.set()
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_sec)))
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.sync_once()
            except Exception as exc:
                logger.warning("Fleet telemetry sync tick failed: %s", exc)
            self._stop_event.wait(timeout=self._sync_interval_sec)

    # --- Heartbeat Piggyback Ingestion ---

    def ingest_heartbeat_telemetry(
        self,
        node: Node,
        *,
        latest_telemetry: Mapping[str, Any] | None = None,
        sampler_status: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        self._record_status_transition(node)
        if latest_telemetry is None and sampler_status is None:
            return None

        parsed: TelemetrySample | None = None
        if isinstance(latest_telemetry, Mapping) and latest_telemetry:
            try:
                parsed = TelemetrySample.from_dict(
                    latest_telemetry,
                    defaults={"node_id": node.node_id, "vendor": node.vendor.value},
                )
            except (TypeError, ValueError) as exc:
                logger.debug("Ignored invalid heartbeat telemetry for %s: %s", node.node_id, exc)
                parsed = None

        lease = self._lease_repo.get_lease(node.node_id)
        active_run_id = lease.run_id if lease is not None else ""
        source_mode = "experiment" if active_run_id else "idle"

        if parsed is None:
            self._telemetry_repo.upsert_node_snapshot(
                node.node_id,
                source_mode=source_mode,
                active_run_id=active_run_id,
                sampler_status=sampler_status,
            )
            return None

        ts_ns = int(parsed.ts_ns or 0) or time.time_ns()
        if ts_ns != parsed.ts_ns:
            parsed = TelemetrySample.from_dict({**parsed.to_dict(), "ts_ns": ts_ns})

        self._telemetry_repo.insert_node_samples(
            [(parsed, {"node_id": node.node_id, "source_mode": source_mode, "run_id": active_run_id or None})]
        )
        alerts = self._evaluate_and_persist_alerts(
            node_id=node.node_id,
            sample=parsed,
            run_id=active_run_id,
        )
        sample_dict = parsed.to_dict()
        health_summary = _summarize_sample_health(parsed, alerts)
        self._telemetry_repo.upsert_node_snapshot(
            node.node_id,
            ts_ns=ts_ns,
            source_mode=source_mode,
            active_run_id=active_run_id,
            sample=sample_dict,
            sampler_status=sampler_status,
            health_summary=health_summary,
        )
        self._emit_node_telemetry(node.node_id, source_mode, active_run_id, sample_dict, health_summary)
        return sample_dict

    # --- Incremental Cursor Pull Sync ---

    def _reconciled_nodes(self) -> list[Node]:
        nodes = reconcile_stale_node_statuses(self._node_repo)
        for node in nodes:
            self._record_status_transition(node)
        return nodes

    def sync_once(self) -> dict[str, Any]:
        nodes = self._reconciled_nodes()
        now_mono = time.monotonic()
        synced_nodes = 0
        ingested_samples = 0
        errors: dict[str, str] = {}

        for node in nodes:
            self._record_status_transition(node)
            if node.status == NodeStatus.OFFLINE:
                continue
            try:
                count = self.sync_node(node.node_id, refresh_metadata=self._metadata_due(node.node_id, now_mono))
                synced_nodes += 1
                ingested_samples += count
            except Exception as exc:
                errors[node.node_id] = str(exc)
                logger.debug("Telemetry sync failed for node %s: %s", node.node_id, exc)

        maintenance: dict[str, int] = {}
        if now_mono - self._last_maintenance_mono >= self._maintenance_interval_sec:
            self._last_maintenance_mono = now_mono
            maintenance = self._telemetry_repo.run_rollup_and_retention()

        return {
            "synced_nodes": synced_nodes,
            "ingested_samples": ingested_samples,
            "errors": errors,
            "maintenance": maintenance,
        }

    def sync_node(self, node_id: str, *, refresh_metadata: bool = False) -> int:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")

        snap = self._telemetry_repo.get_node_snapshot(node_id)
        last_synced = int((snap or {}).get("last_synced_ts_ns") or 0)
        since_cursor = last_synced + 1 if last_synced > 0 else 0

        hist = self._telemetry_transport.telemetry_history(node, since_ts_ns=since_cursor, limit=500)
        raw_samples = list(hist.get("samples") or ())
        parsed_samples: list[TelemetrySample] = []
        for item in raw_samples:
            if not isinstance(item, Mapping):
                continue
            try:
                parsed_samples.append(
                    TelemetrySample.from_dict(
                        item,
                        defaults={"node_id": node.node_id, "vendor": node.vendor.value},
                    )
                )
            except (TypeError, ValueError):
                continue

        if not parsed_samples:
            last_snap_ts = int((snap or {}).get("ts_ns") or 0)
            if last_snap_ts <= 0 or (time.time_ns() - last_snap_ts) > int(self._sync_interval_sec * 2 * _NS_PER_SEC):
                parsed_samples.append(self._telemetry_transport.collect_metrics(node))

        lease = self._lease_repo.get_lease(node_id)
        active_run_id = lease.run_id if lease is not None else ""
        source_mode = "experiment" if active_run_id else "idle"

        inserted = 0
        latest_sample: TelemetrySample | None = None
        latest_alerts: list[ObservabilityEvent] = []
        max_ts = last_synced
        if parsed_samples:
            parsed_samples.sort(key=lambda s: int(s.ts_ns or 0))
            batch = [
                (s, {"node_id": node_id, "source_mode": source_mode, "run_id": active_run_id or None})
                for s in parsed_samples
            ]
            inserted = self._telemetry_repo.insert_node_samples(batch)
            for s in parsed_samples:
                max_ts = max(max_ts, int(s.ts_ns or 0))
                latest_alerts = self._evaluate_and_persist_alerts(
                    node_id=node_id,
                    sample=s,
                    run_id=active_run_id,
                )
                latest_sample = s

        sampler_status: Mapping[str, Any] | None = None
        try:
            sampler_status = self._telemetry_transport.telemetry_status(node)
        except Exception:
            sampler_status = None

        processes: list[Mapping[str, Any]] | None = None
        models: list[Mapping[str, Any]] | None = None
        if refresh_metadata:
            self._last_metadata_mono[node_id] = time.monotonic()
            try:
                proc_res = self._lifecycle_transport.probe_processes(node)
                raw_procs = proc_res.get("processes")
                if isinstance(raw_procs, list):
                    processes = [p for p in raw_procs if isinstance(p, Mapping)]
            except Exception:
                pass
            try:
                mod_res = self._lifecycle_transport.probe_models(node)
                raw_mods = mod_res.get("endpoints")
                if isinstance(raw_mods, list):
                    models = [m for m in raw_mods if isinstance(m, Mapping)]
            except Exception:
                pass

        if latest_sample is not None:
            sample_dict = latest_sample.to_dict()
            health_summary = _summarize_sample_health(latest_sample, latest_alerts)
            self._telemetry_repo.upsert_node_snapshot(
                node_id,
                ts_ns=int(latest_sample.ts_ns or 0),
                source_mode=source_mode,
                active_run_id=active_run_id,
                sample=sample_dict,
                processes=processes,
                models=models,
                sampler_status=sampler_status,
                last_synced_ts_ns=max_ts,
                health_summary=health_summary,
            )
            self._emit_node_telemetry(node_id, source_mode, active_run_id, sample_dict, health_summary)
        elif sampler_status is not None or processes is not None or models is not None:
            self._telemetry_repo.upsert_node_snapshot(
                node_id,
                source_mode=source_mode,
                active_run_id=active_run_id,
                processes=processes,
                models=models,
                sampler_status=sampler_status,
            )
        return inserted

    # --- Queries & Sampler Proxy ---

    def get_cluster_overview(self) -> dict[str, Any]:
        nodes = self._reconciled_nodes()
        snapshots = {s["node_id"]: s for s in self._telemetry_repo.list_node_snapshots()}
        online = sum(1 for n in nodes if n.status == NodeStatus.ONLINE)
        degraded = sum(1 for n in nodes if n.status == NodeStatus.DEGRADED)
        offline = sum(1 for n in nodes if n.status == NodeStatus.OFFLINE)

        hbm_used_sum = 0.0
        hbm_total_sum = 0.0
        hbm_peaks: list[float] = []
        utils: list[float] = []
        kv_usages: list[float] = []
        active_runs: list[str] = []
        node_summaries: list[dict[str, Any]] = []

        for node in nodes:
            snap = snapshots.get(node.node_id) or {}
            sample = snap.get("sample") or {}
            lease = self._lease_repo.get_lease(node.node_id)
            if lease is not None and lease.run_id not in active_runs:
                active_runs.append(lease.run_id)
            if sample.get("hbm_used_gib") is not None:
                hbm_used_sum += float(sample["hbm_used_gib"])
            if sample.get("hbm_total_gib") is not None:
                hbm_total_sum += float(sample["hbm_total_gib"])
            if sample.get("hbm_peak_pct") is not None:
                hbm_peaks.append(float(sample["hbm_peak_pct"]))
            if sample.get("card_util_avg_pct") is not None:
                utils.append(float(sample["card_util_avg_pct"]))
            if sample.get("engine_kv_cache_usage_pct") is not None:
                kv_usages.append(float(sample["engine_kv_cache_usage_pct"]))
            node_summaries.append(self.build_node_summary(snap, active_run_id=lease.run_id if lease else ""))

        recent_alerts = self._event_repo.query_observability_events(
            since_ts_ns=time.time_ns() - 3600 * _NS_PER_SEC,
            limit=50,
        )
        critical_alerts = sum(1 for e in recent_alerts if e["severity"] == ObservabilitySeverity.CRITICAL.value)
        warn_alerts = sum(1 for e in recent_alerts if e["severity"] == ObservabilitySeverity.WARN.value)

        return {
            "node_counts": {
                "total": len(nodes),
                "online": online,
                "degraded": degraded,
                "offline": offline,
            },
            "hbm_used_gib": round(hbm_used_sum, 2) if hbm_total_sum > 0 else None,
            "hbm_total_gib": round(hbm_total_sum, 2) if hbm_total_sum > 0 else None,
            "hbm_peak_pct_max": round(max(hbm_peaks), 1) if hbm_peaks else None,
            "card_util_avg_pct": round(sum(utils) / len(utils), 1) if utils else None,
            "engine_kv_cache_usage_pct_avg": round(sum(kv_usages) / len(kv_usages), 1) if kv_usages else None,
            "active_run_ids": active_runs,
            "alerts_1h": {
                "critical": critical_alerts,
                "warn": warn_alerts,
                "total": critical_alerts + warn_alerts,
            },
            "recent_alerts": [e for e in recent_alerts if e["severity"] != ObservabilitySeverity.INFO.value][:12],
            "nodes": node_summaries,
        }

    @staticmethod
    def build_node_summary(snap: Mapping[str, Any], *, active_run_id: str = "") -> dict[str, Any]:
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

    def get_node_observability(self, node_id: str) -> dict[str, Any]:
        node = next((item for item in self._reconciled_nodes() if item.node_id == node_id), None)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        snap = self._telemetry_repo.get_node_snapshot(node_id) or {}
        lease = self._lease_repo.get_lease(node_id)
        events = self._event_repo.query_observability_events(node_id=node_id, limit=50)
        sample = snap.get("sample") or {}
        return {
            "node": node.to_dict(),
            "snapshot": snap,
            "cards": sample.get("cards") if isinstance(sample.get("cards"), list) else [],
            "processes": snap.get("processes") or [],
            "models": snap.get("models") or [],
            "sampler_status": snap.get("sampler_status") or {},
            "active_lease": lease.to_dict() if lease else None,
            "events": events,
        }

    def get_node_telemetry(
        self,
        node_id: str,
        *,
        window: str = "1h",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 240,
    ) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        eff_until = int(until_ts_ns) if until_ts_ns is not None else time.time_ns()
        win_key = str(window or "1h").strip().lower()
        win_sec = _WINDOW_SECONDS.get(win_key, 3600)
        eff_since = int(since_ts_ns) if since_ts_ns is not None else max(0, eff_until - win_sec * _NS_PER_SEC)
        series = self._telemetry_repo.query_node_telemetry(
            node_id,
            since_ts_ns=eff_since,
            until_ts_ns=eff_until,
            granularity=granularity,
            limit=limit,
        )
        annotations = self._event_repo.query_observability_events(
            node_id=node_id,
            since_ts_ns=eff_since,
            until_ts_ns=eff_until,
            limit=100,
        )
        return {
            **series,
            "window": win_key,
            "annotations": annotations,
        }

    def probe_node_processes(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        res = dict(self._lifecycle_transport.probe_processes(node, ports=ports))
        raw_procs = res.get("processes")
        if isinstance(raw_procs, list):
            self._telemetry_repo.upsert_node_snapshot(
                node_id,
                processes=[p for p in raw_procs if isinstance(p, Mapping)],
            )
        return res

    def start_node_sampler(
        self,
        node_id: str,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        status = dict(
            self._telemetry_transport.start_telemetry_sampler(
                node,
                interval_sec=interval_sec,
                metrics_urls=metrics_urls,
            )
        )
        self._telemetry_repo.upsert_node_snapshot(node_id, sampler_status=status)
        return status

    def stop_node_sampler(self, node_id: str) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        status = dict(self._telemetry_transport.stop_telemetry_sampler(node))
        self._telemetry_repo.upsert_node_snapshot(node_id, sampler_status=status)
        return status

    # --- Internal Helpers ---

    def _metadata_due(self, node_id: str, now_mono: float) -> bool:
        prev = self._last_metadata_mono.get(node_id, 0.0)
        return prev <= 0.0 or (now_mono - prev) >= self._metadata_interval_sec

    def _record_status_transition(self, node: Node) -> None:
        with self._lock:
            prev = self._last_node_status.get(node.node_id)
            self._last_node_status[node.node_id] = node.status
        if prev is None or prev == node.status:
            return
        ts_ns = time.time_ns()
        if node.status == NodeStatus.OFFLINE:
            sev = ObservabilitySeverity.CRITICAL
        elif node.status == NodeStatus.DEGRADED:
            sev = ObservabilitySeverity.WARN
        else:
            sev = ObservabilitySeverity.INFO
        ev = ObservabilityEvent(
            event_id=_make_event_id(node.node_id, f"node_status_{node.status.value}", ts_ns),
            ts_ns=ts_ns,
            severity=sev,
            category="lifecycle",
            event_type="node_status_changed",
            node_id=node.node_id,
            title=f"节点状态变更: {prev.value} → {node.status.value}",
            detail={"previous": prev.value, "current": node.status.value, "clock_skew_ms": node.clock_skew_ms},
        )
        self._event_repo.append_observability_events([ev])
        self._emit({"type": "observability_alert", **ev.to_dict()})

    def _evaluate_and_persist_alerts(
        self,
        *,
        node_id: str,
        sample: TelemetrySample,
        run_id: str,
    ) -> list[ObservabilityEvent]:
        with self._lock:
            prev = self._last_samples.get(node_id)
            self._last_samples[node_id] = sample
        raw_alerts = evaluate_telemetry_alerts(
            sample,
            prev_sample=prev,
            node_id=node_id,
            run_id=run_id,
        )
        if not raw_alerts:
            return []
        now_mono = time.monotonic()
        emitted: list[ObservabilityEvent] = []
        with self._lock:
            for ev in raw_alerts:
                key = (node_id, ev.event_type)
                last_at = self._last_alert_mono.get(key)
                if last_at is None or (now_mono - last_at) >= self._alert_cooldown_sec:
                    self._last_alert_mono[key] = now_mono
                    emitted.append(ev)
        if emitted:
            self._event_repo.append_observability_events(emitted)
            for ev in emitted:
                self._emit({"type": "observability_alert", **ev.to_dict()})
        return raw_alerts

    def _emit_node_telemetry(
        self,
        node_id: str,
        source_mode: str,
        active_run_id: str,
        sample_dict: Mapping[str, Any],
        health_summary: Mapping[str, Any],
    ) -> None:
        self._emit(
            {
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
        )
