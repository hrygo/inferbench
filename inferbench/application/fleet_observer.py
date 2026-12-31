"""FleetObservabilityService: always-on non-experiment node telemetry sync, snapshots & alerting."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from inferbench.application.fleet import reconcile_stale_node_statuses
from inferbench.application.fleet_observer_helpers import (
    NodePullResult,
    build_node_summary_dict,
    build_node_telemetry_sse_event,
    is_recent_iso,
    make_observability_event_id,
    summarize_sample_health,
)
from inferbench.domain.models import Node, NodeStatus, TelemetrySample
from inferbench.domain.observability import (
    ObservabilityEvent,
    ObservabilitySeverity,
    evaluate_telemetry_alerts,
    merge_telemetry_counter_baseline,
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
        sync_max_workers: int = 12,
        event_callback: EventCallback | None = None,
        storage_maintenance_fn: Callable[[], Mapping[str, Any]] | None = None,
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
        self._sync_max_workers = max(1, int(sync_max_workers))
        self._emit = event_callback or (lambda _ev: None)
        self._storage_maintenance_fn = storage_maintenance_fn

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
            t = threading.Thread(target=self._run_loop, name="inferbench-fleet-observer", daemon=True)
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

        snap = self._telemetry_repo.get_node_snapshot(node.node_id)
        if snap is not None:
            last_synced = int(snap.get("last_synced_ts_ns") or 0)
            snap_ts = int(snap.get("ts_ns") or 0)
            same_context = (
                str(snap.get("source_mode") or "idle") == source_mode
                and str(snap.get("active_run_id") or "") == active_run_id
            )
            if ts_ns <= last_synced or (ts_ns == snap_ts and same_context):
                sampler_changed = sampler_status is not None and dict(sampler_status) != dict(
                    snap.get("sampler_status") or {}
                )
                if sampler_changed or not same_context:
                    self._telemetry_repo.upsert_node_snapshot(
                        node.node_id,
                        source_mode=source_mode,
                        active_run_id=active_run_id,
                        sampler_status=sampler_status,
                    )
                cached_sample = snap.get("sample")
                return dict(cached_sample) if isinstance(cached_sample, Mapping) and cached_sample else parsed.to_dict()

        self._telemetry_repo.insert_node_samples(
            [(parsed, {"node_id": node.node_id, "source_mode": source_mode, "run_id": active_run_id or None})]
        )
        alerts = self._evaluate_and_persist_alerts(node_id=node.node_id, sample=parsed, run_id=active_run_id)
        sample_dict = parsed.to_dict()
        health_summary = summarize_sample_health(parsed, alerts)
        self._telemetry_repo.upsert_node_snapshot(
            node.node_id,
            ts_ns=ts_ns,
            source_mode=source_mode,
            active_run_id=active_run_id,
            sample=sample_dict,
            sampler_status=sampler_status,
            health_summary=health_summary,
        )
        self._emit(build_node_telemetry_sse_event(node.node_id, source_mode, active_run_id, sample_dict, health_summary))
        return sample_dict

    # --- Incremental Cursor Pull Sync (Bounded Parallel I/O + Single-Batch Commit) ---

    def _reconciled_nodes(self) -> list[Node]:
        nodes = reconcile_stale_node_statuses(self._node_repo)
        status_events = [ev for node in nodes if (ev := self._build_status_transition_event(node)) is not None]
        if status_events:
            self._event_repo.append_observability_events(status_events)
            for ev in status_events:
                self._emit({"type": "observability_alert", **ev.to_dict()})
        return nodes

    def _pull_node_payload(
        self,
        node: Node,
        *,
        snap: Mapping[str, Any] | None,
        refresh_metadata: bool,
        now_ns: int,
        now_epoch_s: float,
    ) -> NodePullResult:
        last_synced = int((snap or {}).get("last_synced_ts_ns") or 0)
        since_cursor = last_synced + 1 if last_synced > 0 else 0

        hist = self._telemetry_transport.telemetry_history(node, since_ts_ns=since_cursor, limit=500)
        parsed_samples: list[TelemetrySample] = []
        for item in list(hist.get("samples") or ()):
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
            if last_snap_ts <= 0 or (now_ns - last_snap_ts) > int(self._sync_interval_sec * 2 * _NS_PER_SEC):
                parsed_samples.append(self._telemetry_transport.collect_metrics(node))

        max_ts = last_synced
        if parsed_samples:
            parsed_samples.sort(key=lambda s: int(s.ts_ns or 0))
            for s in parsed_samples:
                max_ts = max(max_ts, int(s.ts_ns or 0))

        has_cached_sampler = bool(
            isinstance((snap or {}).get("sampler_status"), Mapping) and (snap or {}).get("sampler_status")
        )
        # Anchor freshness strictly to node.last_seen_at (actual heartbeat arrival) rather than
        # snap["updated_at"], which sync_once() refreshes on every pull round.
        heartbeat_fresh = is_recent_iso(
            node.last_seen_at or (snap or {}).get("updated_at"),
            now_epoch_s=now_epoch_s,
            max_age_sec=2.0 * self._sync_interval_sec,
        )
        sampler_status: Mapping[str, Any] | None = None
        if refresh_metadata or not (has_cached_sampler and heartbeat_fresh):
            try:
                sampler_status = self._telemetry_transport.telemetry_status(node)
            except Exception:
                sampler_status = None

        processes: list[Mapping[str, Any]] | None = None
        models: list[Mapping[str, Any]] | None = None
        if refresh_metadata:
            try:
                raw_procs = self._lifecycle_transport.probe_processes(node).get("processes")
                if isinstance(raw_procs, list):
                    processes = [p for p in raw_procs if isinstance(p, Mapping)]
            except Exception:
                pass
            try:
                raw_mods = self._lifecycle_transport.probe_models(node).get("endpoints")
                if isinstance(raw_mods, list):
                    models = [m for m in raw_mods if isinstance(m, Mapping)]
            except Exception:
                pass

        return NodePullResult(
            node_id=node.node_id,
            parsed_samples=tuple(parsed_samples),
            max_ts=max_ts,
            sampler_status=sampler_status,
            processes=processes,
            models=models,
            refreshed_metadata=refresh_metadata,
        )

    def sync_once(self) -> dict[str, Any]:
        nodes = self._reconciled_nodes()
        online_nodes = [node for node in nodes if node.status != NodeStatus.OFFLINE]
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        now_epoch_s = now_ns / _NS_PER_SEC
        synced_nodes = 0
        ingested_samples = 0
        errors: dict[str, str] = {}

        if online_nodes:
            snapshots_by_node = {str(s["node_id"]): s for s in self._telemetry_repo.list_node_snapshots()}
            active_run_by_node: dict[str, str] = {}
            refresh_by_node: dict[str, bool] = {}
            for node in online_nodes:
                lease = self._lease_repo.get_lease(node.node_id)
                active_run_by_node[node.node_id] = lease.run_id if lease is not None else ""
                refresh_by_node[node.node_id] = self._metadata_due(node.node_id, now_mono)

            pulled_results: list[NodePullResult] = []
            if len(online_nodes) == 1:
                only = online_nodes[0]
                try:
                    pulled_results.append(
                        self._pull_node_payload(
                            only,
                            snap=snapshots_by_node.get(only.node_id),
                            refresh_metadata=refresh_by_node[only.node_id],
                            now_ns=now_ns,
                            now_epoch_s=now_epoch_s,
                        )
                    )
                except Exception as exc:
                    errors[only.node_id] = str(exc)
                    logger.debug("Telemetry sync failed for node %s: %s", only.node_id, exc)
            else:
                workers = min(self._sync_max_workers, len(online_nodes))
                futures: list[tuple[Node, Future[NodePullResult]]] = []
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for node in online_nodes:
                        fut = pool.submit(
                            self._pull_node_payload,
                            node,
                            snap=snapshots_by_node.get(node.node_id),
                            refresh_metadata=refresh_by_node[node.node_id],
                            now_ns=now_ns,
                            now_epoch_s=now_epoch_s,
                        )
                        futures.append((node, fut))
                    for node, fut in futures:
                        try:
                            pulled_results.append(fut.result())
                        except Exception as exc:
                            errors[node.node_id] = str(exc)
                            logger.debug("Telemetry sync failed for node %s: %s", node.node_id, exc)

            all_sample_rows: list[tuple[TelemetrySample, Mapping[str, Any]]] = []
            all_emitted_alerts: list[ObservabilityEvent] = []
            snapshot_updates: list[dict[str, Any]] = []
            sse_node_events: list[dict[str, Any]] = []

            for res in pulled_results:
                synced_nodes += 1
                if res.refreshed_metadata:
                    self._mark_metadata_refreshed(res.node_id, now_mono)
                active_run_id = active_run_by_node.get(res.node_id, "")
                source_mode = "experiment" if active_run_id else "idle"

                latest_sample: TelemetrySample | None = None
                latest_alerts: list[ObservabilityEvent] = []
                for s in res.parsed_samples:
                    all_sample_rows.append(
                        (s, {"node_id": res.node_id, "source_mode": source_mode, "run_id": active_run_id or None})
                    )
                    raw_alerts, emitted = self._evaluate_alerts_in_memory(
                        node_id=res.node_id, sample=s, run_id=active_run_id, now_mono=now_mono
                    )
                    latest_alerts = raw_alerts
                    all_emitted_alerts.extend(emitted)
                    latest_sample = s

                if latest_sample is not None:
                    sample_dict = latest_sample.to_dict()
                    health_summary = summarize_sample_health(latest_sample, latest_alerts)
                    snapshot_updates.append({
                        "node_id": res.node_id, "ts_ns": int(latest_sample.ts_ns or 0),
                        "source_mode": source_mode, "active_run_id": active_run_id,
                        "sample": sample_dict, "processes": res.processes, "models": res.models,
                        "sampler_status": res.sampler_status, "last_synced_ts_ns": res.max_ts,
                        "health_summary": health_summary,
                    })
                    sse_node_events.append(
                        build_node_telemetry_sse_event(res.node_id, source_mode, active_run_id, sample_dict, health_summary)
                    )
                elif res.sampler_status is not None or res.processes is not None or res.models is not None:
                    snapshot_updates.append({
                        "node_id": res.node_id, "source_mode": source_mode, "active_run_id": active_run_id,
                        "processes": res.processes, "models": res.models, "sampler_status": res.sampler_status,
                    })

            if all_sample_rows:
                ingested_samples = self._telemetry_repo.insert_node_samples(all_sample_rows)
            if all_emitted_alerts:
                self._event_repo.append_observability_events(all_emitted_alerts)
            if snapshot_updates:
                self._persist_snapshots_batch(snapshot_updates)

            for ev in all_emitted_alerts:
                self._emit({"type": "observability_alert", **ev.to_dict()})
            for payload in sse_node_events:
                self._emit(payload)

        maintenance: dict[str, Any] = {}
        if self._claim_maintenance_due(now_mono):
            maintenance = dict(self._telemetry_repo.run_rollup_and_retention())
            if self._storage_maintenance_fn is not None:
                try:
                    gc_res = dict(self._storage_maintenance_fn() or {})
                    maintenance["storage_gc"] = gc_res
                    maintenance["storage_gc_reclaimed_bytes"] = int(
                        gc_res.get("total_reclaimed_bytes") or 0
                    )
                except Exception as exc:
                    logger.warning("Storage lifecycle maintenance failed: %s", exc)
                    maintenance["storage_gc_error"] = str(exc)

        return {
            "synced_nodes": synced_nodes,
            "ingested_samples": ingested_samples,
            "errors": errors,
            "maintenance": maintenance,
        }

    def _persist_snapshots_batch(self, snapshot_updates: list[dict[str, Any]]) -> None:
        batch_fn = getattr(self._telemetry_repo, "upsert_node_snapshots_batch", None)
        if callable(batch_fn):
            batch_fn(snapshot_updates)
            return
        for upd in snapshot_updates:
            item = dict(upd)
            self._telemetry_repo.upsert_node_snapshot(str(item.pop("node_id")), **item)

    def sync_node(self, node_id: str, *, refresh_metadata: bool = False) -> int:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        snap = self._telemetry_repo.get_node_snapshot(node_id)
        now_ns = time.time_ns()
        res = self._pull_node_payload(
            node, snap=snap, refresh_metadata=refresh_metadata, now_ns=now_ns, now_epoch_s=now_ns / _NS_PER_SEC
        )
        if res.refreshed_metadata:
            self._mark_metadata_refreshed(node_id, time.monotonic())

        lease = self._lease_repo.get_lease(node_id)
        active_run_id = lease.run_id if lease is not None else ""
        source_mode = "experiment" if active_run_id else "idle"

        inserted = 0
        latest_sample: TelemetrySample | None = None
        latest_alerts: list[ObservabilityEvent] = []
        if res.parsed_samples:
            batch = [
                (s, {"node_id": node_id, "source_mode": source_mode, "run_id": active_run_id or None})
                for s in res.parsed_samples
            ]
            inserted = self._telemetry_repo.insert_node_samples(batch)
            emitted_all: list[ObservabilityEvent] = []
            now_mono = time.monotonic()
            for s in res.parsed_samples:
                raw_alerts, emitted = self._evaluate_alerts_in_memory(
                    node_id=node_id, sample=s, run_id=active_run_id, now_mono=now_mono
                )
                latest_alerts = raw_alerts
                emitted_all.extend(emitted)
                latest_sample = s
            if emitted_all:
                self._event_repo.append_observability_events(emitted_all)
                for ev in emitted_all:
                    self._emit({"type": "observability_alert", **ev.to_dict()})

        if latest_sample is not None:
            sample_dict = latest_sample.to_dict()
            health_summary = summarize_sample_health(latest_sample, latest_alerts)
            self._telemetry_repo.upsert_node_snapshot(
                node_id, ts_ns=int(latest_sample.ts_ns or 0), source_mode=source_mode,
                active_run_id=active_run_id, sample=sample_dict, processes=res.processes,
                models=res.models, sampler_status=res.sampler_status,
                last_synced_ts_ns=res.max_ts, health_summary=health_summary,
            )
            self._emit(build_node_telemetry_sse_event(node_id, source_mode, active_run_id, sample_dict, health_summary))
        elif res.sampler_status is not None or res.processes is not None or res.models is not None:
            self._telemetry_repo.upsert_node_snapshot(
                node_id, source_mode=source_mode, active_run_id=active_run_id,
                processes=res.processes, models=res.models, sampler_status=res.sampler_status,
            )
        return inserted

    # --- Queries & Sampler Proxy ---

    def get_cluster_overview(self) -> dict[str, Any]:
        nodes = self._reconciled_nodes()
        snapshots = {s["node_id"]: s for s in self._telemetry_repo.list_node_snapshots()}
        online = sum(1 for n in nodes if n.status == NodeStatus.ONLINE)
        degraded = sum(1 for n in nodes if n.status == NodeStatus.DEGRADED)
        offline = sum(1 for n in nodes if n.status == NodeStatus.OFFLINE)

        hbm_used_sum, hbm_total_sum = 0.0, 0.0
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
            since_ts_ns=time.time_ns() - 3600 * _NS_PER_SEC, limit=50
        )
        critical_alerts = sum(1 for e in recent_alerts if e["severity"] == ObservabilitySeverity.CRITICAL.value)
        warn_alerts = sum(1 for e in recent_alerts if e["severity"] == ObservabilitySeverity.WARN.value)

        return {
            "node_counts": {"total": len(nodes), "online": online, "degraded": degraded, "offline": offline},
            "hbm_used_gib": round(hbm_used_sum, 2) if hbm_total_sum > 0 else None,
            "hbm_total_gib": round(hbm_total_sum, 2) if hbm_total_sum > 0 else None,
            "hbm_peak_pct_max": round(max(hbm_peaks), 1) if hbm_peaks else None,
            "card_util_avg_pct": round(sum(utils) / len(utils), 1) if utils else None,
            "engine_kv_cache_usage_pct_avg": round(sum(kv_usages) / len(kv_usages), 1) if kv_usages else None,
            "active_run_ids": active_runs,
            "alerts_1h": {"critical": critical_alerts, "warn": warn_alerts, "total": critical_alerts + warn_alerts},
            "recent_alerts": [e for e in recent_alerts if e["severity"] != ObservabilitySeverity.INFO.value][:12],
            "nodes": node_summaries,
        }

    @staticmethod
    def build_node_summary(snap: Mapping[str, Any], *, active_run_id: str = "") -> dict[str, Any]:
        return build_node_summary_dict(snap, active_run_id=active_run_id)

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
            node_id, since_ts_ns=eff_since, until_ts_ns=eff_until, granularity=granularity, limit=limit
        )
        annotations = self._event_repo.query_observability_events(
            node_id=node_id, since_ts_ns=eff_since, until_ts_ns=eff_until, limit=100
        )
        return {**series, "window": win_key, "annotations": annotations}

    def probe_node_processes(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        res = dict(self._lifecycle_transport.probe_processes(node, ports=ports))
        raw_procs = res.get("processes")
        if isinstance(raw_procs, list):
            self._telemetry_repo.upsert_node_snapshot(
                node_id, processes=[p for p in raw_procs if isinstance(p, Mapping)]
            )
        return res

    def start_node_sampler(
        self,
        node_id: str,
        *,
        interval_sec: float | None = None,
        idle_interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        kwargs: dict[str, Any] = {
            "interval_sec": interval_sec,
            "metrics_urls": metrics_urls,
        }
        if idle_interval_sec is not None:
            kwargs["idle_interval_sec"] = idle_interval_sec
        status = dict(self._telemetry_transport.start_telemetry_sampler(node, **kwargs))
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
        with self._lock:
            prev = self._last_metadata_mono.get(node_id, 0.0)
            return prev <= 0.0 or (now_mono - prev) >= self._metadata_interval_sec

    def _mark_metadata_refreshed(self, node_id: str, now_mono: float) -> None:
        with self._lock:
            prev = self._last_metadata_mono.get(node_id, 0.0)
            if now_mono > prev:
                self._last_metadata_mono[node_id] = now_mono

    def _claim_maintenance_due(self, now_mono: float) -> bool:
        with self._lock:
            if now_mono - self._last_maintenance_mono >= self._maintenance_interval_sec:
                self._last_maintenance_mono = now_mono
                return True
            return False

    def _build_status_transition_event(self, node: Node) -> ObservabilityEvent | None:
        with self._lock:
            prev = self._last_node_status.get(node.node_id)
            self._last_node_status[node.node_id] = node.status
        if prev is None or prev == node.status:
            return None
        ts_ns = time.time_ns()
        if node.status == NodeStatus.OFFLINE:
            sev = ObservabilitySeverity.CRITICAL
        elif node.status == NodeStatus.DEGRADED:
            sev = ObservabilitySeverity.WARN
        else:
            sev = ObservabilitySeverity.INFO
        return ObservabilityEvent(
            event_id=make_observability_event_id(node.node_id, f"node_status_{node.status.value}", ts_ns),
            ts_ns=ts_ns,
            severity=sev,
            category="lifecycle",
            event_type="node_status_changed",
            node_id=node.node_id,
            title=f"节点状态变更: {prev.value} → {node.status.value}",
            detail={"previous": prev.value, "current": node.status.value, "clock_skew_ms": node.clock_skew_ms},
        )

    def _record_status_transition(self, node: Node) -> None:
        ev = self._build_status_transition_event(node)
        if ev is None:
            return
        self._event_repo.append_observability_events([ev])
        self._emit({"type": "observability_alert", **ev.to_dict()})

    def _evaluate_alerts_in_memory(
        self,
        *,
        node_id: str,
        sample: TelemetrySample,
        run_id: str,
        now_mono: float,
    ) -> tuple[list[ObservabilityEvent], list[ObservabilityEvent]]:
        cur_ts = int(sample.ts_ns or 0)
        with self._lock:
            prev = self._last_samples.get(node_id)
            prev_ts = int(prev.ts_ns or 0) if prev is not None else 0
            if prev is not None and cur_ts > 0 and prev_ts > 0:
                if cur_ts == prev_ts:
                    # Exact frame already evaluated via heartbeat piggyback; preserve static health level
                    # without re-emitting duplicate events or computing zero-delta regressions.
                    return evaluate_telemetry_alerts(sample, prev_sample=None, node_id=node_id, run_id=run_id), []
                if cur_ts < prev_ts:
                    # Out-of-order historical frame pulled after a newer heartbeat: keep newer _last_samples
                    # and evaluate without backward time delta.
                    eff_prev = None
                else:
                    self._last_samples[node_id] = merge_telemetry_counter_baseline(prev, sample)
                    eff_prev = prev
            else:
                self._last_samples[node_id] = merge_telemetry_counter_baseline(prev, sample)
                eff_prev = prev
        raw_alerts = evaluate_telemetry_alerts(sample, prev_sample=eff_prev, node_id=node_id, run_id=run_id)
        if not raw_alerts:
            return [], []
        emitted: list[ObservabilityEvent] = []
        with self._lock:
            for ev in raw_alerts:
                key = (node_id, ev.event_type)
                last_at = self._last_alert_mono.get(key)
                if last_at is None or (now_mono - last_at) >= self._alert_cooldown_sec:
                    self._last_alert_mono[key] = now_mono
                    emitted.append(ev)
        return raw_alerts, emitted

    def _evaluate_and_persist_alerts(
        self,
        *,
        node_id: str,
        sample: TelemetrySample,
        run_id: str,
    ) -> list[ObservabilityEvent]:
        raw_alerts, emitted = self._evaluate_alerts_in_memory(
            node_id=node_id, sample=sample, run_id=run_id, now_mono=time.monotonic()
        )
        if emitted:
            self._event_repo.append_observability_events(emitted)
            for ev in emitted:
                self._emit({"type": "observability_alert", **ev.to_dict()})
        return raw_alerts
