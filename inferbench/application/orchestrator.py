"""AutonomousRunUseCase: post-confirmation unattended multi-stage execution with retry, circuit breaker, 1Hz telemetry & lease renewal."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from inferbench.application.cache_cleanup import CacheCleanupService
from inferbench.application.insight_extractors import extract_atomic_insights
from inferbench.application.live_observer import LiveRunTracker
from inferbench.application.service_leases import (
    acquire_agent_leases_ordered,
    build_plan_lease_scopes,
    release_agent_leases_reverse,
)
from inferbench.application.service_telemetry import (
    check_service_hbm_abort,
    collect_node_metrics_with_fallback,
    collect_service_telemetry,
)
from inferbench.domain.cache_cleanup import (
    CACHE_CLEANUP_PROFILE,
    CacheCleanupFailurePolicy,
    CacheCleanupPolicy,
    CacheCleanupSummary,
    ColdVerificationPolicy,
    ColdVerificationStatus,
    is_cold_stage,
    is_stage_cold_ab_ineligible,
    should_run_cache_cleanup,
)
from inferbench.domain.env_snapshot import ENV_SNAPSHOT_FILENAME, build_environment_snapshot
from inferbench.domain.memory_policy import attribute_memory_pct, normalize_static_reserved_pct
from inferbench.domain.models import (
    ActorKind,
    AuditEvent,
    ErrorEnvelope,
    ErrorLayer,
    Experiment,
    ExperimentStatus,
    GateVerdict,
    Lease,
    LoadMode,
    NormalizedBenchResult,
    RequestTraceRecord,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
    TelemetrySample,
)
from inferbench.domain.observability import (
    CARD_IMBALANCE_ACTIVE_AVG_PCT,
    ObservabilityEvent,
    ObservabilitySeverity,
    RetractionDeltaTracker,
    RunProgressSample,
    compute_aligned_instance_counter_delta,
    evaluate_telemetry_alerts,
    merge_telemetry_counter_baseline,
)
from inferbench.domain.policies import (
    DEFAULT_MAX_STAGE_RETRIES,
    HBM_LIVE_ABORT_PCT,
    evaluate_safety_gates,
    models_probe_available,
)
from inferbench.domain.protocol import generate_id
from inferbench.domain.targeting import validate_service_stage_target, validate_stage_target_urls
from inferbench.ports.cache_cleanup import EngineCacheCleanerPort
from inferbench.ports.loadgen import LoadGenRouterPort
from inferbench.ports.services import InferenceServiceRepoPort
from inferbench.ports.storage import ArtifactStorePort, ExperimentRepoPort, TelemetryStorePort
from inferbench.ports.transport import NodeTransportError, NodeTransportPort

EventCallback = Callable[[dict[str, Any]], None]
logger = logging.getLogger(__name__)

_ACTIVE_STOP_ERROR_CODES: dict[str, tuple[ErrorLayer, str]] = {
    "ABORTED_BY_ACTOR": (ErrorLayer.CONTROL_PLANE, "ABORTED_BY_ACTOR"),
    "LEASE_RENEWAL_FAILED": (ErrorLayer.CONTROL_PLANE, "LEASE_RENEWAL_FAILED"),
}


def _stage_abort_envelope(reason: str, *, tripped: bool = True, detail: str = "") -> ErrorEnvelope:
    """Map an active stage stop reason to a non-retryable error envelope."""

    if not tripped:
        layer, code = ErrorLayer.CONTROL_PLANE, "STAGE_STOPPED"
    else:
        layer, code = _ACTIVE_STOP_ERROR_CODES.get(
            reason, (ErrorLayer.TARGET_LLM, "LIVE_SAFETY_GATE_TRIPPED")
        )
    message = f"Stage aborted mid-flight: {reason}" if reason else "Stage stopped mid-flight"
    hint = f"underlying error: {detail[:240]}" if detail else ""
    return ErrorEnvelope(layer=layer, code=code, message=message, retryable=False, hint=hint)


def _card_load_is_active(sample: TelemetrySample) -> bool:
    """Whether the sampled node shows an active workload window for card imbalance."""
    avg = sample.card_util_avg_pct
    if avg is not None and float(avg) >= CARD_IMBALANCE_ACTIVE_AVG_PCT:
        return True
    for field_name in ("engine_running_requests", "engine_queue_depth"):
        value = getattr(sample, field_name, None)
        if value is not None and int(value) > 0:
            return True
    return False


def _card_role_symmetric_for_stage(
    eff_nodes: list[Any],
    member_roles: Mapping[str, str] | None,
    member_devices: Mapping[str, tuple[int, ...]] | None,
    *,
    service_roles: Any = None,
    service_architecture: str = "",
) -> bool:
    """Symmetric-role proof for card-spread alerts on this stage's nodes.

    Mixed PD/disaggregated roles, heterogeneous vendors/card counts, or a partial
    device scope cannot be compared as one homogeneous symmetric role pool.
    """
    if "pd" in str(service_architecture or "").strip().lower():
        return False
    roles: set[str] = set()
    for raw_role in service_roles or ():
        role = str(raw_role or "unified").strip().lower()
        if role:
            roles.add(role)
    vendors: set[str] = set()
    card_counts: set[int] = set()
    roles_map = member_roles or {}
    devices_map = member_devices or {}
    for obj in eff_nodes:
        nid = str(getattr(obj, "node_id", "") or "")
        role = str(roles_map.get(nid) or "unified").strip().lower()
        roles.add(role)
        raw_vendor = getattr(obj, "vendor", None)
        if raw_vendor is not None:
            vendors.add(str(getattr(raw_vendor, "value", raw_vendor)).strip().lower())
        count = int(getattr(obj, "card_count", 0) or 0)
        if count > 0:
            card_counts.add(count)
        scoped = devices_map.get(nid)
        if scoped and count and len(tuple(scoped)) != count:
            return False
    return len(roles) <= 1 and len(vendors) <= 1 and len(card_counts) <= 1


def _with_memory_context(
    sample: TelemetrySample,
    *,
    hbm_baseline_pct: float | None = None,
    ram_baseline_pct: float | None = None,
    hbm_static_reserved_pct: float | None = None,
    ram_static_reserved_pct: float | None = None,
    card_role_symmetric: bool | None = None,
) -> TelemetrySample:
    updates: dict[str, Any] = {}
    if sample.hbm_baseline_pct is None and hbm_baseline_pct is not None:
        updates["hbm_baseline_pct"] = float(hbm_baseline_pct)
    if sample.ram_baseline_pct is None and ram_baseline_pct is not None:
        updates["ram_baseline_pct"] = float(ram_baseline_pct)
    if sample.hbm_static_reserved_pct is None and hbm_static_reserved_pct is not None:
        updates["hbm_static_reserved_pct"] = float(hbm_static_reserved_pct)
    if sample.ram_static_reserved_pct is None and ram_static_reserved_pct is not None:
        updates["ram_static_reserved_pct"] = float(ram_static_reserved_pct)
    if sample.card_role_symmetric is None and card_role_symmetric is not None:
        updates["card_role_symmetric"] = bool(card_role_symmetric)
        updates["card_load_active"] = _card_load_is_active(sample)
    return replace(sample, **updates) if updates else sample


def _attach_memory_result_context(
    normalized: NormalizedBenchResult,
    *,
    hbm_baseline_pct: float | None,
    ram_baseline_pct: float | None,
    hbm_static_reserved_pct: float | None,
    ram_static_reserved_pct: float | None,
) -> NormalizedBenchResult:
    hbm_base = hbm_baseline_pct if hbm_baseline_pct is not None else normalized.hbm_baseline_pct
    ram_base = ram_baseline_pct if ram_baseline_pct is not None else normalized.ram_baseline_pct
    hbm_static = hbm_static_reserved_pct if hbm_static_reserved_pct is not None else normalized.hbm_static_reserved_pct
    ram_static = ram_static_reserved_pct if ram_static_reserved_pct is not None else normalized.ram_static_reserved_pct
    hbm_attr = attribute_memory_pct(normalized.hbm_peak_pct, baseline_pct=hbm_base, static_reserved_pct=hbm_static)
    ram_attr = attribute_memory_pct(normalized.ram_peak_pct, baseline_pct=ram_base, static_reserved_pct=ram_static)
    return replace(
        normalized,
        hbm_baseline_pct=hbm_base,
        hbm_static_reserved_pct=hbm_static,
        hbm_live_pct=round(hbm_attr.live_pct, 2) if hbm_attr.live_pct is not None else None,
        ram_baseline_pct=ram_base,
        ram_static_reserved_pct=ram_static,
        ram_live_pct=round(ram_attr.live_pct, 2) if ram_attr.live_pct is not None else None,
    )


@dataclass(frozen=True)
class RunReservation:
    """Synchronously acquired target leases handed to the background run worker."""

    run_id: str
    lease_holder: str
    idempotency_key: str
    lease_ttl_sec: int
    target_node_ids: tuple[str, ...]
    device_scopes: dict[str, tuple[int, ...] | None] = field(default_factory=dict)


class _LeaseRenewalGuard:
    """Run-level lease renewal state shared with the currently active stage."""

    def __init__(self, *, ttl_sec: int) -> None:
        self.ttl_sec = max(1, int(ttl_sec))
        self.interval_sec = max(0.05, self.ttl_sec / 3.0)
        self.stop_event = threading.Event()
        self.lost_event = threading.Event()
        self.error = ""
        self._lock = threading.Lock()
        self._abort_callback: Callable[[str], None] | None = None

    def register_abort(self, callback: Callable[[str], None]) -> None:
        with self._lock:
            self._abort_callback = callback
            lost = self.lost_event.is_set()
            reason = self.error or "LEASE_RENEWAL_FAILED"
        if lost:
            callback(reason)

    def clear_abort(self, callback: Callable[[str], None] | None = None) -> None:
        with self._lock:
            if callback is None or self._abort_callback is callback:
                self._abort_callback = None

    def mark_lost(self, reason: str) -> None:
        with self._lock:
            if self.lost_event.is_set():
                return
            self.error = reason
            self.lost_event.set()
            callback = self._abort_callback
        if callback is not None:
            try:
                callback(reason)
            except Exception:
                logger.exception("Lease-lost abort callback failed")


def _make_run_obs_id(run_id: str, event_type: str, ts_ns: int) -> str:
    raw = f"{run_id}|{event_type}|{ts_ns}".encode("utf-8")
    return "obev_" + hashlib.sha256(raw).hexdigest()[:16]


class AutonomousRunUseCase:
    """Executes a CONFIRMED experiment unattended across stages, modes, and engines."""

    def __init__(
        self,
        *,
        repo: ExperimentRepoPort,
        artifacts: ArtifactStorePort,
        transport: NodeTransportPort,
        loadgen_router: LoadGenRouterPort,
        telemetry_store: TelemetryStorePort | None = None,
        service_repo: InferenceServiceRepoPort | None = None,
        cache_cleaner: EngineCacheCleanerPort | None = None,
        max_retries: int = DEFAULT_MAX_STAGE_RETRIES,
        retry_sleep_sec: float = 0.0,
        telemetry_interval_sec: float = 1.0,
        alert_cooldown_sec: float = 30.0,
        event_callback: EventCallback | None = None,
    ) -> None:
        self._repo = repo
        self._artifacts = artifacts
        self._transport = transport
        self._router = loadgen_router
        self._telemetry_store = telemetry_store
        self._service_repo = service_repo
        self._cache_cleanup_service = CacheCleanupService(
            node_repo=repo,
            lease_repo=repo,
            service_repo=service_repo,
            transport=transport,
            cleaner=cache_cleaner,
        )
        self._max_retries = max_retries
        self._retry_sleep_sec = retry_sleep_sec
        self._telemetry_interval_sec = max(0.05, float(telemetry_interval_sec))
        self._alert_cooldown_sec = max(0.0, float(alert_cooldown_sec))
        self._emit = event_callback or (lambda _ev: None)
        self._abort_lock = threading.Lock()
        self._aborted_experiments: set[str] = set()
        self._obs_lock = threading.Lock()
        self._last_obs_sample: dict[tuple[str, str], TelemetrySample] = {}
        self._last_obs_alert_mono: dict[tuple[str, str, str], float] = {}
        self._last_storage_warning_mono: dict[tuple[str, str], float] = {}
        self._live_observer = LiveRunTracker()

    def _report_storage_failure(
        self,
        *,
        component: str,
        run_id: str,
        experiment_id: str = "",
        stage_id: str = "",
        node_id: str = "",
        exc: Exception,
    ) -> None:
        logger.warning(
            "Control telemetry persistence failed (%s) for run=%s node=%s: %s",
            component,
            run_id,
            node_id,
            exc,
        )
        now = time.monotonic()
        key = (run_id or experiment_id, component)
        with self._obs_lock:
            previous = self._last_storage_warning_mono.get(key)
            if previous is not None and now - previous < self._alert_cooldown_sec:
                return
            self._last_storage_warning_mono[key] = now
        try:
            self._emit(
                {
                    "type": "telemetry_persistence_warning",
                    "component": component,
                    "experiment_id": experiment_id,
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "node_id": node_id,
                    "error": str(exc)[:200],
                }
            )
        except Exception:
            logger.exception("Failed to publish telemetry persistence warning for run=%s", run_id)

    def get_live_snapshot(self, run_id: str) -> dict[str, Any] | None:
        return self._live_observer.snapshot(run_id)

    def _record_lifecycle_event(
        self,
        *,
        severity: ObservabilitySeverity,
        event_type: str,
        title: str,
        node_id: str = "",
        experiment_id: str = "",
        run_id: str = "",
        stage_id: str = "",
        seq_no: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self._telemetry_store is None:
            return
        ts_ns = time.time_ns()
        ev = ObservabilityEvent(
            event_id=_make_run_obs_id(run_id or experiment_id, event_type, ts_ns),
            ts_ns=ts_ns,
            severity=severity,
            category="lifecycle",
            event_type=event_type,
            node_id=node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            stage_id=stage_id,
            seq_no=seq_no,
            title=title,
            detail=dict(detail or {}),
        )
        try:
            self._telemetry_store.append_observability_events([ev])
        except Exception as exc:
            logger.warning("Lifecycle event persistence failed for run=%s: %s", run_id, exc)

    def _persist_telemetry_sample(
        self,
        *,
        run_id: str,
        experiment_id: str,
        stage_id: str,
        seq_no: int,
        node_id: str,
        sample: TelemetrySample,
    ) -> None:
        sample_dict = sample.to_dict()
        self._live_observer.record_telemetry(run_id, sample_dict)
        if self._telemetry_store is None:
            return
        ts_ns = int(sample.ts_ns or 0) or time.time_ns()
        try:
            self._telemetry_store.insert_node_samples(
                [
                    (
                        sample,
                        {
                            "node_id": node_id,
                            "source_mode": "experiment",
                            "run_id": run_id,
                            "stage_id": stage_id,
                            "seq_no": seq_no,
                        },
                    )
                ]
            )
            with self._obs_lock:
                key = (run_id, node_id)
                prev = self._last_obs_sample.get(key)
                self._last_obs_sample[key] = merge_telemetry_counter_baseline(prev, sample)
            raw_alerts = evaluate_telemetry_alerts(
                sample,
                prev_sample=prev,
                node_id=node_id,
                experiment_id=experiment_id,
                run_id=run_id,
                stage_id=stage_id,
                seq_no=seq_no,
            )
            emitted: list[ObservabilityEvent] = []
            if raw_alerts:
                now_mono = time.monotonic()
                with self._obs_lock:
                    for ev in raw_alerts:
                        akey = (run_id, node_id, ev.event_type)
                        last_at = self._last_obs_alert_mono.get(akey)
                        if last_at is None or (now_mono - last_at) >= self._alert_cooldown_sec:
                            self._last_obs_alert_mono[akey] = now_mono
                            emitted.append(ev)
                if emitted:
                    self._telemetry_store.append_observability_events(emitted)
                    for ev in emitted:
                        self._emit({"type": "observability_alert", **ev.to_dict()})
            sevs = [a.severity for a in raw_alerts]
            level = (
                "critical"
                if ObservabilitySeverity.CRITICAL in sevs
                else ("warn" if ObservabilitySeverity.WARN in sevs else "ok")
            )
            self._telemetry_store.upsert_node_snapshot(
                node_id,
                ts_ns=ts_ns,
                source_mode="experiment",
                active_run_id=run_id,
                sample=sample_dict,
                health_summary={
                    "level": level,
                    "alert_count": len(raw_alerts),
                    "collector_status": sample.collector_status,
                    "hbm_peak_pct": sample.hbm_peak_pct,
                    "card_util_avg_pct": sample.card_util_avg_pct,
                    "card_temp_max_c": sample.card_temp_max_c,
                    "host_ram_pct": sample.host_ram_pct,
                    "cpu_util_pct": sample.cpu_util_pct,
                    "engine_kv_cache_usage_pct": sample.engine_kv_cache_usage_pct,
                    "engine_running_requests": sample.engine_running_requests,
                    "engine_queue_depth": sample.engine_queue_depth,
                },
            )
        except Exception as exc:
            self._report_storage_failure(
                component="telemetry_samples",
                run_id=run_id,
                experiment_id=experiment_id,
                stage_id=stage_id,
                node_id=node_id,
                exc=exc,
            )

    def _persist_progress_sample(
        self,
        *,
        run_id: str,
        experiment_id: str,
        stage_id: str,
        spec: StageSpec,
        prog: dict[str, Any],
    ) -> None:
        if self._telemetry_store is None:
            return
        try:
            self._telemetry_store.insert_run_progress(
                RunProgressSample(
                    run_id=run_id,
                    ts_ns=time.time_ns(),
                    experiment_id=experiment_id,
                    stage_id=stage_id,
                    seq_no=spec.seq_no,
                    stage_name=spec.stage_name,
                    node_id=spec.node_id,
                    load_mode=spec.load_mode.value,
                    engine=spec.engine.value,
                    completed=prog.get("completed"),
                    total=prog.get("total"),
                    ok_count=prog.get("ok_count"),
                    error_count=prog.get("error_count"),
                    in_flight=prog.get("in_flight"),
                    elapsed_sec=prog.get("elapsed_sec"),
                    eta_sec=prog.get("eta_sec"),
                    cum_rps=prog.get("current_rps"),
                    cum_tps=prog.get("current_tps"),
                    win_rps=prog.get("win_rps"),
                    win_tps=prog.get("win_tps"),
                    ttft_p50_ms=prog.get("ttft_p50_ms"),
                    ttft_p95_ms=prog.get("ttft_p95_ms"),
                    tpot_p95_ms=prog.get("tpot_p95_ms"),
                    itl_p95_ms=prog.get("itl_p95_ms"),
                    win_ttft_p95_ms=prog.get("win_ttft_p95_ms"),
                    win_tpot_p95_ms=prog.get("win_tpot_p95_ms"),
                    win_error_rate=prog.get("win_error_rate"),
                    phase=str(prog.get("phase") or "running"),
                )
            )
        except Exception as exc:
            self._report_storage_failure(
                component="run_progress",
                run_id=run_id,
                experiment_id=experiment_id,
                stage_id=stage_id,
                node_id=spec.node_id,
                exc=exc,
            )

    def _freeze_run_environment_snapshot(
        self,
        *,
        run_dir: Any,
        experiment_id: str,
        run_id: str,
        plan: Any,
        target_nodes: list[Any],
        captured_at: str,
    ) -> None:
        """Best-effort freeze of structured node/topology/service/launch-param/env snapshot at run start."""
        try:
            nodes_payload = [n.to_dict() for n in target_nodes]
            topos_payload: list[dict[str, Any]] = []
            get_topo = getattr(self._repo, "get_node_topology", None)
            if callable(get_topo):
                for n in target_nodes:
                    topo = get_topo(n.node_id)
                    if isinstance(topo, dict):
                        topos_payload.append(topo)
            service_ids = sorted({str(st.service_id) for st in plan.stages if getattr(st, "service_id", "")})
            services_payload: list[dict[str, Any]] = []
            if self._service_repo is not None:
                for sid in service_ids:
                    svc = self._service_repo.get_service(sid)
                    if svc is not None:
                        services_payload.append(svc.to_dict())
            target_urls: list[str] = []
            models: list[str] = []
            for st in plan.stages:
                for u in st.target_urls:
                    if u not in target_urls:
                        target_urls.append(str(u))
                if st.model and st.model not in models:
                    models.append(str(st.model))
            snap = build_environment_snapshot(
                experiment_id=experiment_id,
                run_id=run_id,
                capture_timing="at_run_start",
                nodes=nodes_payload,
                topologies=topos_payload,
                services=services_payload,
                plan_summary={
                    "node_ids": [n.node_id for n in target_nodes],
                    "service_ids": service_ids,
                    "target_urls": target_urls,
                    "models": models,
                },
                captured_at=captured_at,
            )
            self._artifacts.write_json(run_dir, ENV_SNAPSHOT_FILENAME, snap)
        except Exception as exc:
            logger.warning("Failed to freeze environment snapshot for run=%s: %s", run_id, exc)

    def request_abort(self, experiment_id: str) -> None:
        with self._abort_lock:
            self._aborted_experiments.add(experiment_id)

    def _is_aborted(self, experiment_id: str) -> bool:
        with self._abort_lock:
            return experiment_id in self._aborted_experiments

    def _release_run_leases(self, run_id: str, target_nodes: list[Any]) -> None:
        release_agent_leases_reverse(self._transport, target_nodes, run_id=run_id)
        if self._service_repo is not None:
            try:
                self._service_repo.release_lease_scopes(run_id)
            except Exception:
                pass
        for node in reversed(target_nodes):
            try:
                self._repo.release_lease(node.node_id, run_id=run_id)
            except Exception:
                pass

    def _release_reservation(self, reservation: RunReservation) -> None:
        nodes = []
        for node_id in reservation.target_node_ids:
            node = self._repo.get_node(node_id)
            if node is not None:
                nodes.append(node)
        self._release_run_leases(reservation.run_id, nodes)

    def _verify_run_leases(
        self,
        target_nodes: list[Any],
        run_id: str,
        *,
        device_scopes: dict[str, tuple[int, ...] | None] | None = None,
    ) -> None:
        scopes_map = device_scopes or {}
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for node in target_nodes:
            if self._service_repo is not None:
                active_scopes = self._service_repo.list_lease_scopes_for_node(node.node_id, now_iso=now_iso)
                if any(sc.run_id == run_id for sc in active_scopes):
                    continue
                if scopes_map.get(node.node_id) is not None:
                    raise RuntimeError(
                        f"Scoped lease for node {node.node_id} is no longer held by run {run_id}"
                    )
            lease = self._repo.get_lease(node.node_id)
            if lease is None or lease.run_id != run_id:
                owner = (lease.owner_name or lease.holder or lease.run_id) if lease is not None else "none"
                raise RuntimeError(
                    f"Lease for node {node.node_id} is no longer held by run {run_id} (current owner={owner})"
                )

    def _start_run_lease_renewer(
        self,
        *,
        experiment_id: str,
        run_id: str,
        target_nodes: list[Any],
        idempotency_key: str,
        lease_holder: str,
        guard: _LeaseRenewalGuard,
        device_scopes: dict[str, tuple[int, ...] | None] | None = None,
    ) -> threading.Thread:

        def _loop() -> None:
            had_warning = False
            while not guard.stop_event.wait(timeout=guard.interval_sec):
                last_err = ""
                renewed = False
                for attempt in range(3):
                    if guard.stop_event.is_set():
                        return
                    now_utc = datetime.now(timezone.utc)
                    new_exp = (now_utc + timedelta(seconds=guard.ttl_sec)).isoformat(timespec="seconds")
                    try:
                        for node in target_nodes:
                            self._transport.renew_lease(node, run_id=run_id, ttl_sec=guard.ttl_sec)
                        if self._service_repo is not None:
                            updated = self._service_repo.renew_lease_scopes(run_id, new_expires_at=new_exp)
                            if updated <= 0:
                                raise RuntimeError(f"Scoped lease for run {run_id} is no longer held")
                        else:
                            for node in target_nodes:
                                self._repo.acquire_lease(
                                    Lease(
                                        node_id=node.node_id,
                                        run_id=run_id,
                                        idempotency_key=idempotency_key,
                                        holder=lease_holder,
                                        acquired_at=now_utc.isoformat(timespec="seconds"),
                                        expires_at=new_exp,
                                        owner_name=lease_holder,
                                        experiment_id=experiment_id,
                                    )
                                )
                        renewed = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        if attempt < 2:
                            retry_wait = min(1.5 * (attempt + 1), max(0.05, guard.interval_sec / 2.0))
                            guard.stop_event.wait(timeout=retry_wait)
                if guard.stop_event.is_set():
                    return
                node_id = target_nodes[0].node_id if target_nodes else ""
                if renewed:
                    if had_warning:
                        had_warning = False
                        self._emit(
                            {
                                "type": "lease_renewed",
                                "experiment_id": experiment_id,
                                "run_id": run_id,
                                "node_id": node_id,
                            }
                        )
                    continue
                had_warning = True
                self._emit(
                    {
                        "type": "lease_renew_warning",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "node_id": node_id,
                        "error": last_err,
                    }
                )
                self._record_lifecycle_event(
                    severity=ObservabilitySeverity.CRITICAL,
                    event_type="safety_gate_tripped",
                    title="安全红线熔断: LEASE_RENEWAL_FAILED",
                    node_id=node_id,
                    experiment_id=experiment_id,
                    run_id=run_id,
                    detail={"reason": "LEASE_RENEWAL_FAILED", "error": last_err[:200]},
                )
                self._emit(
                    {
                        "type": "safety_gate_tripped",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "node_id": node_id,
                        "reason": "LEASE_RENEWAL_FAILED",
                    }
                )
                guard.mark_lost(f"Lease renewal failed for run {run_id}: {last_err}")
                return

        thread = threading.Thread(target=_loop, daemon=True, name=f"lease-{run_id[:8]}")
        thread.start()
        return thread

    def confirm_and_run(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        actor: ActorKind = ActorKind.HUMAN,
        lease_ttl_sec: int = 600,
        lease_holder: str = "",
        reservation: RunReservation | None = None,
        allow_terminal_existing: bool = False,
    ) -> Run:
        existing_run = self._repo.get_run_by_idempotency_key(idempotency_key)
        if existing_run is not None:
            if existing_run.experiment_id != experiment_id:
                raise ValueError("Idempotency-Key already belongs to another experiment; use a unique key")
            if reservation is not None:
                self._release_reservation(reservation)
            return existing_run

        plan = self._repo.get_latest_plan(experiment_id)
        if plan is None:
            if reservation is not None:
                self._release_reservation(reservation)
            raise RuntimeError(f"No plan found for experiment {experiment_id}")
        exp_snapshot = self._repo.get_experiment(experiment_id)
        if exp_snapshot is None:
            if reservation is not None:
                self._release_reservation(reservation)
            raise KeyError(f"Experiment not found: {experiment_id}")
        if exp_snapshot.resource_version != expected_version:
            if reservation is not None:
                self._release_reservation(reservation)
            raise ValueError(
                f"Version mismatch for {experiment_id}: expected {expected_version}, actual {exp_snapshot.resource_version}"
            )
        reopen_terminal = bool(
            allow_terminal_existing
            and exp_snapshot.status in (ExperimentStatus.COMPLETED, ExperimentStatus.FAILED)
        )
        if exp_snapshot.status != ExperimentStatus.DRAFT and not reopen_terminal:
            if reservation is not None:
                self._release_reservation(reservation)
            raise ValueError(
                f"Experiment {experiment_id} is not DRAFT (current={exp_snapshot.status.value})"
            )

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        target_node_ids = sorted({nid for stage in plan.stages for nid in stage.effective_node_ids()})
        target_nodes = []
        nodes_by_id: dict[str, Any] = {}
        for node_id in target_node_ids:
            node = self._repo.get_node(node_id)
            if node is None:
                if reservation is not None:
                    self._release_reservation(reservation)
                raise RuntimeError(f"Node missing during run: {node_id}")
            if node.draining_rollout_id:
                from inferbench.ports.errors import NodeDrainingError

                if reservation is not None:
                    self._release_reservation(reservation)
                raise NodeDrainingError(
                    f"Node {node_id} is draining for upgrade rollout "
                    f"{node.draining_rollout_id}; retry after the rollout finishes"
                )
            target_nodes.append(node)
            nodes_by_id[node.node_id] = node

        try:
            for stage in plan.stages:
                if stage.service_id and self._service_repo is not None:
                    svc = self._service_repo.get_service(stage.service_id)
                    if svc is None:
                        raise RuntimeError(f"Service missing during run: {stage.service_id}")
                    validate_service_stage_target(
                        service=svc,
                        locked_node_ids=set(target_node_ids),
                        target_urls=stage.target_urls,
                        stage_name=stage.stage_name,
                    )
                elif stage.node_id:
                    validate_stage_target_urls(
                        node=nodes_by_id[stage.node_id],
                        load_mode=stage.load_mode,
                        target_urls=stage.target_urls,
                        stage_name=stage.stage_name,
                    )
        except Exception:
            if reservation is not None:
                self._release_reservation(reservation)
            raise

        if reservation is not None:
            if tuple(sorted(reservation.target_node_ids)) != tuple(target_node_ids):
                self._release_reservation(reservation)
                raise ValueError("Run reservation does not match the experiment plan target nodes")
            run_id = reservation.run_id
            lease_holder = reservation.lease_holder or str(
                exp_snapshot.owner_name or actor.value or "control_plane"
            )
            lease_ttl_sec = int(reservation.lease_ttl_sec)
            idempotency_key = reservation.idempotency_key
            device_scopes: dict[str, tuple[int, ...] | None] = dict(reservation.device_scopes)
        else:
            run_id = generate_id("run")
            lease_holder = str(lease_holder or exp_snapshot.owner_name or actor.value or "control_plane")
            device_scopes = {}

        expires_iso = (datetime.now(timezone.utc) + timedelta(seconds=lease_ttl_sec)).isoformat(timespec="seconds")
        plan_scopes = build_plan_lease_scopes(
            plan.stages,
            run_id=run_id,
            experiment_id=experiment_id,
            idempotency_key=idempotency_key,
            holder=lease_holder,
            owner_name=lease_holder,
            acquired_at=now_iso,
            expires_at=expires_iso,
        )
        if not device_scopes:
            device_scopes = {sc.node_id: sc.device_scope for sc in plan_scopes}

        acquired_nodes: list[str] = []
        acquired_agent_nodes: list[Any] = []

        def _release_preflight_leases() -> None:
            release_agent_leases_reverse(self._transport, acquired_agent_nodes, run_id=run_id)
            if self._service_repo is not None:
                try:
                    self._service_repo.release_lease_scopes(run_id)
                except Exception:
                    pass
            for acquired_node_id in reversed(acquired_nodes):
                try:
                    self._repo.release_lease(acquired_node_id, run_id=run_id)
                except Exception:
                    pass

        # Lock every target object before changing the experiment to RUNNING. If any
        # node is busy, the draft stays intact and the caller can retry later.
        if reservation is None:
            try:
                if self._service_repo is not None and plan_scopes:
                    self._service_repo.acquire_lease_scopes(plan_scopes, now_iso=now_iso)
                    acquired_nodes = [sc.node_id for sc in plan_scopes]
                else:
                    for node in target_nodes:
                        self._repo.acquire_lease(
                            Lease(
                                node_id=node.node_id,
                                run_id=run_id,
                                idempotency_key=idempotency_key,
                                holder=lease_holder,
                                acquired_at=now_iso,
                                expires_at=expires_iso,
                                owner_name=lease_holder,
                                experiment_id=experiment_id,
                            )
                        )
                        acquired_nodes.append(node.node_id)
                acquired_agent_nodes = acquire_agent_leases_ordered(
                    self._transport,
                    target_nodes,
                    run_id=run_id,
                    idempotency_key=idempotency_key,
                    ttl_sec=lease_ttl_sec,
                    device_scopes=device_scopes,
                )
            except Exception:
                _release_preflight_leases()
                raise
        else:
            # Leases were synchronously acquired by the confirm request; verify they still
            # belong to this run before touching experiment state.
            acquired_nodes = list(target_node_ids)
            acquired_agent_nodes = list(target_nodes)
            try:
                self._verify_run_leases(target_nodes, run_id, device_scopes=device_scopes)
            except Exception:
                _release_preflight_leases()
                raise

        primary_stage = plan.stages[0]
        exp: Experiment | None = None
        try:
            if reopen_terminal:
                exp = self._repo.transition_experiment(
                    experiment_id,
                    expected_version=expected_version,
                    new_status=ExperimentStatus.RUNNING,
                )
            else:
                exp = self._repo.transition_experiment(
                    experiment_id,
                    expected_version=expected_version,
                    new_status=ExperimentStatus.CONFIRMED,
                    confirmed_at=now_iso,
                )
                exp = self._repo.transition_experiment(
                    experiment_id,
                    expected_version=exp.resource_version,
                    new_status=ExperimentStatus.RUNNING,
                )
            run_dir = self._artifacts.init_run_dir(experiment_id, run_id)
            self._artifacts.write_json(run_dir, "plan.json", plan.to_dict())
            self._freeze_run_environment_snapshot(
                run_dir=run_dir,
                experiment_id=experiment_id,
                run_id=run_id,
                plan=plan,
                target_nodes=target_nodes,
                captured_at=now_iso,
            )
            run = Run(
                run_id=run_id,
                experiment_id=experiment_id,
                plan_id=plan.plan_id,
                idempotency_key=idempotency_key,
                load_mode=primary_stage.load_mode,
                engine=primary_stage.engine,
                status=ExperimentStatus.RUNNING,
                artifact_dir=str(run_dir),
                started_at=now_iso,
            )
            self._repo.create_run(run)
        except Exception:
            _release_preflight_leases()
            release_plan_targets = getattr(self._repo, "release_plan_targets", None)
            if callable(release_plan_targets):
                release_plan_targets(experiment_id)
            if exp is not None:
                try:
                    self._repo.transition_experiment(
                        experiment_id,
                        expected_version=exp.resource_version,
                        new_status=ExperimentStatus.FAILED,
                        finished_at=now_iso,
                    )
                except Exception:
                    pass
            raise
        self._live_observer.init_run(run_id, experiment_id, plan.stages)
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=now_iso,
                actor=actor,
                action="confirm_and_start_run",
                target_type="run",
                target_id=run_id,
                idempotency_key=idempotency_key,
                detail={"experiment_id": experiment_id, "plan_id": plan.plan_id, "actor_name": lease_holder},
            )
        )
        self._record_lifecycle_event(
            severity=ObservabilitySeverity.INFO,
            event_type="run_started",
            title=f"实验运行启动 ({len(plan.stages)} 阶段)",
            node_id=primary_stage.node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            detail={"plan_id": plan.plan_id, "stage_count": len(plan.stages)},
        )
        self._emit({"type": "run_started", "run_id": run_id, "experiment_id": experiment_id})

        stage_summaries: list[dict[str, Any]] = []
        cache_cleanup_records: list[dict[str, Any]] = []
        overall_ok = True
        aborted = False
        run_error: Exception | None = None
        cleanup_error_msg = ""
        cleanup_error_code = ""
        last_cleanup_dict: dict[str, Any] | None = None

        run_policy = dict(
            plan.execution_policy
            or (primary_stage.extra_params or {}).get("execution_policy")
            or {}
        )
        failure_policy = str(run_policy.get("failure_policy") or "fail_fast").strip().lower()
        run_cleanup_policy = CacheCleanupPolicy.from_mapping(run_policy)
        ignore_acceptance_criteria = bool(run_policy.get("ignore_acceptance_criteria", False))
        stage_cooldown_sec = max(0.0, min(300.0, float(run_policy.get("stage_cooldown_sec", 0.0) or 0.0)))

        lease_guard = _LeaseRenewalGuard(ttl_sec=lease_ttl_sec)
        lease_thread = self._start_run_lease_renewer(
            experiment_id=experiment_id,
            run_id=run_id,
            target_nodes=target_nodes,
            idempotency_key=idempotency_key,
            lease_holder=lease_holder,
            guard=lease_guard,
            device_scopes=device_scopes,
        )
        lease_error = ""
        prev_st_spec: StageSpec | None = None
        try:
            for stage_idx, st_spec in enumerate(plan.stages):
                if stage_idx > 0 and stage_cooldown_sec > 0:
                    self._emit(
                        {
                            "type": "stage_cooldown",
                            "experiment_id": experiment_id,
                            "run_id": run_id,
                            "next_stage_name": st_spec.stage_name,
                            "cooldown_sec": stage_cooldown_sec,
                        }
                    )
                    cooldown_end = time.monotonic() + stage_cooldown_sec
                    while time.monotonic() < cooldown_end:
                        if self._is_aborted(experiment_id) or lease_guard.lost_event.is_set():
                            break
                        time.sleep(min(0.1, max(0.0, cooldown_end - time.monotonic())))
                if self._is_aborted(experiment_id):
                    aborted = True
                    overall_ok = False
                    break
                if lease_guard.lost_event.is_set():
                    lease_error = lease_guard.error or f"Lease lost before stage {st_spec.stage_name}"
                    overall_ok = False
                    break
                self._verify_run_leases(target_nodes, run_id, device_scopes=device_scopes)

                eff_nids = st_spec.effective_node_ids()
                stage_nodes = []
                for nid in eff_nids:
                    n_obj = nodes_by_id.get(nid)
                    if n_obj is None:
                        raise RuntimeError(f"Node missing during run: {nid}")
                    stage_nodes.append(n_obj)
                primary_nid = stage_nodes[0].node_id if stage_nodes else ""

                should_clean, clean_reason = should_run_cache_cleanup(
                    run_cleanup_policy,
                    prev_stage=prev_st_spec,
                    curr_stage=st_spec,
                )
                if should_clean:
                    cleanup_summary = self._execute_inter_stage_cache_cleanup(
                        experiment_id=experiment_id,
                        run_id=run_id,
                        spec=st_spec,
                        prev_spec=prev_st_spec,
                        node_id=primary_nid,
                        stage_nodes=stage_nodes,
                        policy=run_cleanup_policy,
                        reason=clean_reason,
                        lease_guard=lease_guard,
                    )
                    cleanup_dict = cleanup_summary.to_dict()
                    cache_cleanup_records.append(cleanup_dict)
                    last_cleanup_dict = cleanup_dict
                    try:
                        self._artifacts.write_json(
                            run_dir,
                            "checkpoint.json",
                            {
                                "run_id": run_id,
                                "experiment_id": experiment_id,
                                "completed_stage_count": len(stage_summaries),
                                "total_stage_count": len(plan.stages),
                                "stages": stage_summaries,
                                "cache_cleanups": cache_cleanup_records,
                                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            },
                        )
                    except Exception as exc:
                        logger.warning(
                            "Run monitor tick failed for run=%s node=%s: %s",
                            run_id,
                            primary_nid,
                            exc,
                        )
                        self._report_storage_failure(
                            component="run_monitor",
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id="",
                            node_id=primary_nid,
                            exc=exc,
                        )
                    if self._is_aborted(experiment_id):
                        aborted = True
                        overall_ok = False
                        break
                    if lease_guard.lost_event.is_set():
                        lease_error = lease_guard.error or f"Lease lost during cache cleanup before {st_spec.stage_name}"
                        overall_ok = False
                        break
                    if (
                        not cleanup_summary.overall_ok
                        and run_cleanup_policy.on_failure == CacheCleanupFailurePolicy.FAIL_FAST
                    ):
                        overall_ok = False
                        cleanup_error_code = "CACHE_CLEANUP_FAILED"
                        cleanup_error_msg = (
                            f"Cache cleanup before stage {st_spec.stage_name!r} ended with "
                            f"status={cleanup_summary.status.value} (on_failure=fail_fast)"
                        )
                        break

                cold_verification_meta: dict[str, Any] | None = None
                if st_spec.profile not in ("env_probe", CACHE_CLEANUP_PROFILE) and is_cold_stage(st_spec):
                    stage_cold_override = (st_spec.extra_params or {}).get("cache_cleanup_cold_verification")
                    eff_cold_policy = (
                        CacheCleanupPolicy.from_mapping(
                            {**run_policy, "cache_cleanup_cold_verification": stage_cold_override}
                        ).cold_verification
                        if stage_cold_override not in (None, "")
                        else run_cleanup_policy.cold_verification
                    )
                    if last_cleanup_dict is None:
                        cv_status = ColdVerificationStatus.UNVERIFIABLE.value
                        cv_flush = "skipped"
                        cv_basis = "none"
                        cv_reason = "NO_PRECEDING_CACHE_CLEANUP"
                        cv_detail = (
                            f"No cache cleanup executed immediately before cold stage {st_spec.stage_name!r}."
                        )
                    else:
                        cv_status = str(
                            last_cleanup_dict.get("cold_verification_status")
                            or ColdVerificationStatus.UNVERIFIABLE.value
                        )
                        cv_flush = str(
                            last_cleanup_dict.get("flush_status")
                            or last_cleanup_dict.get("status")
                            or "unknown"
                        )
                        cv_basis = str(last_cleanup_dict.get("verification_basis") or "none")
                        cv_reason = str(
                            last_cleanup_dict.get("verification_reason") or "COLD_STATE_UNVERIFIED"
                        )
                        cv_detail = str(last_cleanup_dict.get("verification_detail") or "")
                    is_verified_cold = cv_status == ColdVerificationStatus.VERIFIED.value

                    if eff_cold_policy == ColdVerificationPolicy.STRICT:
                        if not is_verified_cold:
                            block_detail = {
                                "stage_name": st_spec.stage_name,
                                "seq_no": st_spec.seq_no,
                                "policy": "strict",
                                "status": cv_status,
                                "flush_status": cv_flush,
                                "basis": cv_basis,
                                "reason": cv_reason,
                                "detail": cv_detail,
                            }
                            self._record_lifecycle_event(
                                severity=ObservabilitySeverity.CRITICAL,
                                event_type="cold_verification_blocked",
                                title=f"冷态严格门禁阻断: {st_spec.stage_name} ({cv_reason})",
                                node_id=primary_nid,
                                experiment_id=experiment_id,
                                run_id=run_id,
                                seq_no=st_spec.seq_no,
                                detail=block_detail,
                            )
                            self._emit(
                                {
                                    "type": "cold_verification_blocked",
                                    "experiment_id": experiment_id,
                                    "run_id": run_id,
                                    "node_id": primary_nid,
                                    "seq_no": st_spec.seq_no,
                                    "cold_verification": block_detail,
                                }
                            )
                            try:
                                self._artifacts.write_json(
                                    run_dir,
                                    "checkpoint.json",
                                    {
                                        "run_id": run_id,
                                        "experiment_id": experiment_id,
                                        "completed_stage_count": len(stage_summaries),
                                        "total_stage_count": len(plan.stages),
                                        "stages": stage_summaries,
                                        "cache_cleanups": cache_cleanup_records,
                                        "cold_verification_blocked": block_detail,
                                        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    },
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Failed to persist cold_verification_blocked checkpoint for run=%s node=%s: %s",
                                    run_id,
                                    primary_nid,
                                    exc,
                                )
                                self._report_storage_failure(
                                    component="run_monitor",
                                    run_id=run_id,
                                    experiment_id=experiment_id,
                                    stage_id="",
                                    node_id=primary_nid,
                                    exc=exc,
                                )
                            overall_ok = False
                            cleanup_error_code = "CACHE_COLD_STATE_UNVERIFIED"
                            cleanup_error_msg = (
                                f"Cold stage {st_spec.stage_name!r} blocked by strict cold verification: "
                                f"flush_status={cv_flush}, cold_verification_status={cv_status} ({cv_reason})"
                            )
                            break
                        cold_verification_meta = {
                            "policy": "strict",
                            "status": cv_status,
                            "flush_status": cv_flush,
                            "cold_ab_eligible": True,
                            "basis": cv_basis,
                            "reason": cv_reason,
                            "detail": cv_detail,
                        }
                    elif eff_cold_policy == ColdVerificationPolicy.LENIENT:
                        cold_verification_meta = {
                            "policy": "lenient",
                            "status": cv_status,
                            "flush_status": cv_flush,
                            "cold_ab_eligible": is_verified_cold,
                            "basis": cv_basis,
                            "reason": cv_reason,
                            "detail": cv_detail,
                        }
                        if not is_verified_cold:
                            self._record_lifecycle_event(
                                severity=ObservabilitySeverity.WARN,
                                event_type="cold_verification_excluded",
                                title=f"冷态未验证样本已排除冷态对比: {st_spec.stage_name} ({cv_reason})",
                                node_id=primary_nid,
                                experiment_id=experiment_id,
                                run_id=run_id,
                                seq_no=st_spec.seq_no,
                                detail=cold_verification_meta,
                            )
                            self._emit(
                                {
                                    "type": "cold_verification_excluded",
                                    "experiment_id": experiment_id,
                                    "run_id": run_id,
                                    "node_id": primary_nid,
                                    "seq_no": st_spec.seq_no,
                                    "stage_name": st_spec.stage_name,
                                    "cold_verification": cold_verification_meta,
                                }
                            )
                    elif last_cleanup_dict is not None:
                        cold_verification_meta = {
                            "policy": "off",
                            "status": cv_status,
                            "flush_status": cv_flush,
                            "cold_ab_eligible": True,
                            "basis": cv_basis,
                            "reason": cv_reason,
                            "detail": cv_detail,
                        }

                stage_rec = self._execute_stage_with_retry(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    run_dir=run_dir,
                    spec=st_spec,
                    node_id=primary_nid,
                    stage_nodes=stage_nodes,
                    lease_guard=lease_guard,
                    cold_verification_meta=cold_verification_meta,
                )
                stage_summaries.append(stage_rec.to_dict())
                if st_spec.profile == CACHE_CLEANUP_PROFILE:
                    stage_cc = ((stage_rec.metrics or {}).get("extra") or {}).get("cache_cleanup")
                    if isinstance(stage_cc, dict):
                        cache_cleanup_records.append(stage_cc)
                        last_cleanup_dict = stage_cc
                        if (
                            not stage_cc.get("overall_ok")
                            and str(stage_cc.get("on_failure") or "")
                            == CacheCleanupFailurePolicy.FAIL_FAST.value
                        ):
                            overall_ok = False
                            cleanup_error_code = "CACHE_CLEANUP_FAILED"
                            cleanup_error_msg = (
                                f"Explicit cache_cleanup stage {st_spec.stage_name!r} ended with "
                                f"status={stage_cc.get('status')} (on_failure=fail_fast)"
                            )
                elif st_spec.profile != "env_probe":
                    last_cleanup_dict = None
                prev_st_spec = st_spec
                try:
                    self._artifacts.write_json(
                        run_dir,
                        "checkpoint.json",
                        {
                            "run_id": run_id,
                            "experiment_id": experiment_id,
                            "completed_stage_count": len(stage_summaries),
                            "total_stage_count": len(plan.stages),
                            "stages": stage_summaries,
                            "cache_cleanups": cache_cleanup_records,
                            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        },
                    )
                except Exception as exc:
                    logger.warning("Run monitor tick failed for run=%s node=%s: %s", run_id, primary_nid, exc)
                    self._report_storage_failure(
                        component="run_monitor",
                        run_id=run_id,
                        experiment_id=experiment_id,
                        stage_id=stage_rec.stage_id,
                        node_id=primary_nid,
                        exc=exc,
                    )
                if self._is_aborted(experiment_id):
                    aborted = True
                    overall_ok = False
                    break
                if lease_guard.lost_event.is_set():
                    lease_error = lease_guard.error or "Lease renewal failed during run"
                    overall_ok = False
                    break
                if cleanup_error_msg:
                    overall_ok = False
                    break
                if stage_rec.status != StageStatus.COMPLETED:
                    overall_ok = False
                    if failure_policy != "continue_on_failure":
                        break
                elif stage_rec.gate_verdict == GateVerdict.FAIL:
                    if not ignore_acceptance_criteria:
                        overall_ok = False
                        if failure_policy != "continue_on_failure":
                            break
        except Exception as exc:
            run_error = exc
            overall_ok = False
        finally:
            lease_guard.stop_event.set()
            lease_thread.join(timeout=3.0)
            _release_preflight_leases()
            release_plan_targets = getattr(self._repo, "release_plan_targets", None)
            if callable(release_plan_targets):
                release_plan_targets(experiment_id)
            with self._abort_lock:
                self._aborted_experiments.discard(experiment_id)

        final_status = (
            ExperimentStatus.ABORTED
            if aborted
            else (ExperimentStatus.COMPLETED if overall_ok else ExperimentStatus.FAILED)
        )
        end_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        summary = self._build_run_summary(
            aborted=aborted,
            overall_ok=overall_ok,
            stage_summaries=stage_summaries,
            primary_stage=primary_stage,
            cache_cleanup_records=cache_cleanup_records,
            ignore_acceptance_criteria=ignore_acceptance_criteria,
        )
        if run_error is not None:
            summary["error"] = {"type": type(run_error).__name__, "message": str(run_error)}
        elif lease_error:
            summary["error"] = {"type": "LeaseRenewalError", "message": lease_error}
        elif cleanup_error_msg:
            err_payload: dict[str, Any] = {"type": "CacheCleanupError", "message": cleanup_error_msg}
            if cleanup_error_code:
                err_payload["code"] = cleanup_error_code
            summary["error"] = err_payload
        self._artifacts.write_json(run_dir, "result_summary.json", summary)
        finished_run = self._repo.finish_run(run_id, status=final_status, summary=summary, ended_at=end_iso)
        try:
            self._repo.transition_experiment(
                experiment_id,
                expected_version=exp.resource_version,
                new_status=final_status,
                finished_at=end_iso,
            )
        except Exception:
            pass
        self._live_observer.finish_run(run_id, final_status.value)
        self._record_lifecycle_event(
            severity=(
                ObservabilitySeverity.INFO
                if final_status == ExperimentStatus.COMPLETED
                else ObservabilitySeverity.WARN
            ),
            event_type="run_finished",
            title=f"实验运行结束: {final_status.value}",
            node_id=primary_stage.node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            detail={"status": final_status.value, "overall_verdict": summary.get("overall_verdict")},
        )
        self._emit({"type": "run_finished", "run_id": run_id, "experiment_id": experiment_id, "status": final_status.value})
        if run_error is not None:
            raise run_error
        return finished_run

    def _start_stage_background_monitors(
        self,
        *,
        experiment_id: str,
        node: Any,
        run_id: str,
        stage_id: str,
        seq_no: int,
        run_dir: Any,
        metrics_urls: tuple[str, ...],
        stage_nodes: list[Any] | None = None,
        service_id: str = "",
        member_devices: dict[str, tuple[int, ...]] | None = None,
        member_metrics_urls: dict[str, tuple[str, ...]] | None = None,
        member_roles: dict[str, str] | None = None,
        baseline_retracted: int | None = None,
        retraction_tracker: RetractionDeltaTracker | None = None,
        retracted_delta_abort_max: int | None = None,
        card_role_symmetric: bool | None = None,
        hbm_abort_pct: float | None = None,
        sample_interval_sec: float | None = None,
        on_trip: Callable[[str], None] | None = None,
        peak_state: dict[str, float] | None = None,
        hbm_baseline_pct: float | None = None,
        ram_baseline_pct: float | None = None,
        hbm_baseline_by_node: Mapping[str, float | None] | None = None,
        ram_baseline_by_node: Mapping[str, float | None] | None = None,
        hbm_static_reserved_pct: float | None = None,
        ram_static_reserved_pct: float | None = None,
        hbm_static_reserved_by_node: Mapping[str, float | None] | None = None,
    ) -> tuple[threading.Event, threading.Thread, list[str]]:
        stop_ev = threading.Event()
        tripped_reasons: list[str] = []
        eff_interval = max(0.05, float(sample_interval_sec if sample_interval_sec is not None else self._telemetry_interval_sec))
        eff_nodes = list(stage_nodes) if stage_nodes is not None else ([node] if node is not None else [])
        use_fanout = len(eff_nodes) > 1 or bool(member_devices)
        primary_node_id = node.node_id if node is not None else (eff_nodes[0].node_id if eff_nodes else "")

        def _record_peak(sample: Any, scoped_hbm: Any = None) -> None:
            if peak_state is None:
                return
            hbm_value = scoped_hbm if scoped_hbm is not None else sample.hbm_peak_pct
            for key, value in (("hbm_peak_pct", hbm_value), ("ram_peak_pct", sample.host_ram_pct)):
                if value is not None:
                    peak_state[key] = max(float(peak_state.get(key, 0.0)), float(value))

        def _trip(reason: str) -> None:
            if not tripped_reasons:
                tripped_reasons.append(reason)
                self._record_lifecycle_event(
                    severity=ObservabilitySeverity.CRITICAL,
                    event_type="safety_gate_tripped",
                    title=f"安全红线熔断: {reason}",
                    node_id=primary_node_id,
                    experiment_id=experiment_id,
                    run_id=run_id,
                    stage_id=stage_id,
                    seq_no=seq_no,
                    detail={"reason": reason},
                )
                self._emit(
                    {
                        "type": "safety_gate_tripped",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "node_id": primary_node_id,
                        "reason": reason,
                    }
                )
                if on_trip is not None:
                    try:
                        on_trip(reason)
                    except Exception:
                        pass
            stop_ev.set()

        def _warn_once(
            event_type: str,
            title: str,
            *,
            node_id: str,
            detail: dict[str, Any],
        ) -> None:
            self._record_lifecycle_event(
                severity=ObservabilitySeverity.WARN,
                event_type=event_type,
                title=title,
                node_id=node_id,
                experiment_id=experiment_id,
                run_id=run_id,
                stage_id=stage_id,
                seq_no=seq_no,
                detail=detail,
            )
            self._emit(
                {
                    "type": event_type,
                    "experiment_id": experiment_id,
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "seq_no": seq_no,
                    "node_id": node_id,
                    **detail,
                }
            )

        def _monitor_loop() -> None:
            last_tel_emit = 0.0
            hbm_warned = False
            retracted_warned = False
            while not stop_ev.wait(timeout=eff_interval):
                if experiment_id and self._is_aborted(experiment_id):
                    _trip("ABORTED_BY_ACTOR")
                    break
                if not eff_nodes:
                    continue
                try:
                    if use_fanout:
                        agg = collect_service_telemetry(
                            eff_nodes,
                            service_id=service_id or primary_node_id,
                            transport=self._transport,
                            member_devices=member_devices,
                            member_metrics_urls=member_metrics_urls,
                            member_roles=member_roles,
                        )
                        if agg.errors:
                            for failed_nid, err in sorted(agg.errors.items()):
                                self._report_storage_failure(
                                    component="run_monitor",
                                    run_id=run_id,
                                    experiment_id=experiment_id,
                                    stage_id=stage_id,
                                    node_id=failed_nid,
                                    exc=RuntimeError(err),
                                )
                            # Degrade gracefully: persist records from healthy members and keep stage running.
                        hbm_base_map = hbm_baseline_by_node or {}
                        ram_base_map = ram_baseline_by_node or {}
                        hbm_static_map = hbm_static_reserved_by_node or {}
                        for rec in agg.records:
                            _record_peak(rec.sample, rec.scoped_hbm_peak_pct)
                            enriched = _with_memory_context(
                                rec.sample,
                                hbm_baseline_pct=hbm_base_map.get(rec.node_id, hbm_baseline_pct),
                                ram_baseline_pct=ram_base_map.get(rec.node_id, ram_baseline_pct),
                                hbm_static_reserved_pct=hbm_static_map.get(rec.node_id, hbm_static_reserved_pct),
                                ram_static_reserved_pct=ram_static_reserved_pct,
                                card_role_symmetric=card_role_symmetric,
                            )
                            self._artifacts.append_telemetry(run_dir, [enriched])
                            self._persist_telemetry_sample(
                                run_id=run_id,
                                experiment_id=experiment_id,
                                stage_id=stage_id,
                                seq_no=seq_no,
                                node_id=rec.node_id,
                                sample=enriched,
                            )
                        if hbm_abort_pct is not None and hbm_abort_pct > 0:
                            should_abort, abort_reason = check_service_hbm_abort(
                                agg,
                                threshold_pct=hbm_abort_pct,
                                baseline_by_node=hbm_baseline_by_node,
                                static_reserved_by_node=hbm_static_reserved_by_node,
                                baseline_pct=hbm_baseline_pct,
                                static_reserved_pct=hbm_static_reserved_pct,
                            )
                            if should_abort:
                                _trip(abort_reason)
                                break
                        elif not hbm_warned:
                            warn_node_id = ""
                            warn_peak: float | None = None
                            warn_pressure: float | None = None
                            for rec in agg.records:
                                peak = rec.scoped_hbm_peak_pct if rec.scoped_hbm_peak_pct is not None else rec.sample.hbm_peak_pct
                                if peak is None:
                                    continue
                                nid = rec.node_id or rec.sample.node_id
                                baseline = hbm_base_map.get(nid)
                                if baseline is None:
                                    baseline = hbm_baseline_pct if hbm_baseline_pct is not None else rec.sample.hbm_baseline_pct
                                static_reserved = hbm_static_map.get(nid)
                                if static_reserved is None:
                                    static_reserved = (
                                        hbm_static_reserved_pct
                                        if hbm_static_reserved_pct is not None
                                        else rec.sample.hbm_static_reserved_pct
                                    )
                                attr = attribute_memory_pct(
                                    peak,
                                    baseline_pct=baseline,
                                    static_reserved_pct=static_reserved,
                                )
                                if attr.pressure_pct is None or float(attr.pressure_pct) < HBM_LIVE_ABORT_PCT:
                                    continue
                                warn_node_id = nid
                                warn_peak = float(peak)
                                warn_pressure = float(attr.pressure_pct)
                                break
                            if warn_peak is None and agg.hbm_peak_pct is not None:
                                fallback_node_id = agg.hbm_peak_node_id or primary_node_id
                                fallback_baseline = hbm_base_map.get(fallback_node_id)
                                if fallback_baseline is None:
                                    fallback_baseline = hbm_baseline_pct
                                fallback_static = hbm_static_map.get(fallback_node_id)
                                if fallback_static is None:
                                    fallback_static = hbm_static_reserved_pct
                                attr = attribute_memory_pct(
                                    agg.hbm_peak_pct,
                                    baseline_pct=fallback_baseline,
                                    static_reserved_pct=fallback_static,
                                )
                                if attr.pressure_pct is not None and float(attr.pressure_pct) >= HBM_LIVE_ABORT_PCT:
                                    warn_node_id = fallback_node_id
                                    warn_peak = float(agg.hbm_peak_pct)
                                    warn_pressure = float(attr.pressure_pct)
                            if warn_peak is not None and warn_pressure is not None:
                                hbm_warned = True
                                _warn_once(
                                    "hbm_high_water",
                                    f"HBM 动态压力告警（仅告警不阻断）: {warn_pressure:.1f}% (实测 {warn_peak:.1f}%)",
                                    node_id=warn_node_id or primary_node_id,
                                    detail={
                                        "hbm_peak_pct": round(warn_peak, 2),
                                        "pressure_pct": warn_pressure,
                                        "threshold_pct": HBM_LIVE_ABORT_PCT,
                                    },
                                )
                        delta = (
                            retraction_tracker.observe_aggregate(
                                service_id or primary_node_id,
                                agg.records,
                                agg.engine_retracted_total,
                            )
                            if retraction_tracker is not None
                            else (
                                max(0, int(agg.engine_retracted_total) - int(baseline_retracted))
                                if (baseline_retracted is not None and agg.engine_retracted_total is not None)
                                else None
                            )
                        )
                        if delta is not None:
                            if retracted_delta_abort_max is not None and delta > int(retracted_delta_abort_max):
                                _trip(f"RETRACTED_DELTA:{delta}")
                                break
                            if delta > 0 and not retracted_warned:
                                retracted_warned = True
                                _warn_once(
                                    "retracted_warn",
                                    f"KV 驱逐回退告警（仅告警不阻断）: +{delta}",
                                    node_id=primary_node_id,
                                    detail={"retracted_delta": delta},
                                )
                        now_emit = time.monotonic()
                        if now_emit - last_tel_emit >= 2.0:
                            last_tel_emit = now_emit
                            for rec in agg.records:
                                sample = rec.sample
                                self._emit(
                                    {
                                        "type": "telemetry_sample",
                                        "experiment_id": experiment_id,
                                        "run_id": run_id,
                                        "stage_id": stage_id,
                                        "seq_no": seq_no,
                                        "node_id": rec.node_id,
                                        "ts_ns": sample.ts_ns,
                                        "hbm_peak_pct": sample.hbm_peak_pct,
                                        "scoped_hbm_peak_pct": rec.scoped_hbm_peak_pct,
                                        "card_util_avg_pct": sample.card_util_avg_pct,
                                        "scoped_card_util_avg_pct": rec.scoped_card_util_avg_pct,
                                        "host_ram_pct": sample.host_ram_pct,
                                        "engine_kv_cache_usage_pct": sample.engine_kv_cache_usage_pct,
                                        "engine_cache_hit_rate": sample.engine_cache_hit_rate,
                                        "engine_running_requests": sample.engine_running_requests,
                                        "engine_queue_depth": sample.engine_queue_depth,
                                        "engine_retracted_total": sample.engine_retracted_total,
                                    }
                                )
                        continue

                    sample, _ = collect_node_metrics_with_fallback(
                        node,
                        transport=self._transport,
                        explicit_urls=metrics_urls,
                        service_id=service_id,
                    )
                    _record_peak(sample)
                    enriched = _with_memory_context(
                        sample,
                        hbm_baseline_pct=hbm_baseline_pct,
                        ram_baseline_pct=ram_baseline_pct,
                        hbm_static_reserved_pct=hbm_static_reserved_pct,
                        ram_static_reserved_pct=ram_static_reserved_pct,
                        card_role_symmetric=card_role_symmetric,
                    )
                    self._artifacts.append_telemetry(run_dir, [enriched])
                    self._persist_telemetry_sample(
                        run_id=run_id,
                        experiment_id=experiment_id,
                        stage_id=stage_id,
                        seq_no=seq_no,
                        node_id=node.node_id,
                        sample=enriched,
                    )
                    now_emit = time.monotonic()
                    if now_emit - last_tel_emit >= 2.0:
                        last_tel_emit = now_emit
                        self._emit(
                            {
                                "type": "telemetry_sample",
                                "experiment_id": experiment_id,
                                "run_id": run_id,
                                "stage_id": stage_id,
                                "seq_no": seq_no,
                                "node_id": node.node_id,
                                "ts_ns": sample.ts_ns,
                                "hbm_peak_pct": sample.hbm_peak_pct,
                                "card_util_avg_pct": sample.card_util_avg_pct,
                                "card_util_imbalance_pct": sample.card_util_imbalance_pct,
                                "card_temp_max_c": sample.card_temp_max_c,
                                "card_power_total_w": sample.card_power_total_w,
                                "host_ram_pct": sample.host_ram_pct,
                                "cpu_util_pct": sample.cpu_util_pct,
                                "engine_kv_cache_usage_pct": sample.engine_kv_cache_usage_pct,
                                "engine_cache_hit_rate": sample.engine_cache_hit_rate,
                                "engine_running_requests": sample.engine_running_requests,
                                "engine_queue_depth": sample.engine_queue_depth,
                                "engine_retracted_total": sample.engine_retracted_total,
                            }
                        )
                    hbm_pct = sample.hbm_peak_pct
                    hbm_attr = attribute_memory_pct(
                        hbm_pct,
                        baseline_pct=enriched.hbm_baseline_pct,
                        static_reserved_pct=enriched.hbm_static_reserved_pct,
                    )
                    if hbm_abort_pct is not None and hbm_abort_pct > 0:
                        if hbm_attr.pressure_pct is not None and hbm_attr.pressure_pct >= hbm_abort_pct:
                            _trip(f"HBM_REDLINE:{float(hbm_pct):.1f}%")
                            break
                    elif (
                        not hbm_warned
                        and hbm_pct is not None
                        and hbm_attr.pressure_pct is not None
                        and float(hbm_attr.pressure_pct) >= HBM_LIVE_ABORT_PCT
                    ):
                        hbm_warned = True
                        warn_pressure = float(hbm_attr.pressure_pct)
                        _warn_once(
                            "hbm_high_water",
                            f"HBM 动态压力告警（仅告警不阻断）: {warn_pressure:.1f}% (实测 {float(hbm_pct):.1f}%)",
                            node_id=node.node_id,
                            detail={
                                "hbm_peak_pct": round(float(hbm_pct), 2),
                                "pressure_pct": warn_pressure,
                                "threshold_pct": HBM_LIVE_ABORT_PCT,
                            },
                        )
                    delta = (
                        retraction_tracker.observe_sample(node.node_id, sample)
                        if retraction_tracker is not None
                        else (
                            max(0, int(sample.engine_retracted_total) - int(baseline_retracted))
                            if (baseline_retracted is not None and sample.engine_retracted_total is not None)
                            else None
                        )
                    )
                    if delta is not None:
                        if retracted_delta_abort_max is not None and delta > int(retracted_delta_abort_max):
                            _trip(f"RETRACTED_DELTA:{delta}")
                            break
                        if delta > 0 and not retracted_warned:
                            retracted_warned = True
                            _warn_once(
                                "retracted_warn",
                                f"KV 驱逐回退告警（仅告警不阻断）: +{delta}",
                                node_id=node.node_id,
                                detail={"retracted_delta": delta},
                            )
                except Exception as exc:
                    self._report_storage_failure(
                        component="run_monitor",
                        run_id=run_id,
                        experiment_id=experiment_id,
                        stage_id=stage_id,
                        node_id=primary_node_id,
                        exc=exc,
                    )

        t = threading.Thread(target=_monitor_loop, daemon=True, name=f"mon-{run_id[:8]}")
        t.start()
        return stop_ev, t, tripped_reasons

    def _stage_stop_error(
        self,
        *,
        tripped_reasons: list[str],
        stop_reasons: list[str],
        aborted: bool,
        detail: str = "",
    ) -> ErrorEnvelope | None:
        """Return the active-stop envelope when this stage was stopped rather than self-failed."""

        if tripped_reasons:
            return _stage_abort_envelope(tripped_reasons[0], detail=detail)
        if stop_reasons:
            return _stage_abort_envelope(stop_reasons[0], tripped=False, detail=detail)
        if aborted:
            return _stage_abort_envelope("ABORTED_BY_ACTOR", detail=detail)
        return None

    def _execute_stage_with_retry(
        self,
        *,
        experiment_id: str = "",
        run_id: str,
        run_dir: Any,
        spec: StageSpec,
        node_id: str,
        stage_nodes: list[Any] | None = None,
        lease_guard: _LeaseRenewalGuard | None = None,
        cold_verification_meta: dict[str, Any] | None = None,
    ) -> RunStage:
        stage_id = generate_id("stg")
        node = self._repo.get_node(node_id) if node_id else None
        eff_nodes = list(stage_nodes) if stage_nodes is not None else ([node] if node is not None else [])
        if node is None and eff_nodes:
            node = eff_nodes[0]
        metrics_urls = self._metrics_urls(spec)
        member_devices = dict(spec.member_devices or {})
        raw_roles = spec.extra_params.get("service_member_roles")
        member_roles = {str(k): str(v) for k, v in raw_roles.items()} if isinstance(raw_roles, dict) else {}
        raw_murls = spec.extra_params.get("service_member_metrics_urls")
        member_metrics_urls: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_murls, dict):
            for k, v in raw_murls.items():
                if isinstance(v, (list, tuple)):
                    member_metrics_urls[str(k)] = tuple(str(u) for u in v if str(u).strip())
        if metrics_urls:
            for n_obj in eff_nodes:
                member_metrics_urls.setdefault(n_obj.node_id, metrics_urls)
        use_fanout = len(eff_nodes) > 1 or bool(member_devices)

        stage_policy = dict((spec.extra_params or {}).get("execution_policy") or {})
        max_retries = int(stage_policy.get("max_stage_retries", self._max_retries))
        raw_hbm_abort = (
            spec.extra_params.get("hbm_abort_pct")
            if "hbm_abort_pct" in spec.extra_params
            else stage_policy.get("hbm_abort_pct")
        )
        hbm_abort: float | None = None
        if raw_hbm_abort is not None and str(raw_hbm_abort).strip() != "":
            try:
                hbm_abort_val = float(raw_hbm_abort)
            except (TypeError, ValueError):
                hbm_abort_val = 0.0
            if hbm_abort_val > 0:
                hbm_abort = max(70.0, min(99.9, hbm_abort_val))
        retracted_delta_abort_max: int | None = None
        raw_retracted_abort: Any = None
        for src_map in (spec.extra_params or {}, stage_policy):
            if src_map.get("retracted_delta_abort_max") is not None and str(src_map.get("retracted_delta_abort_max")).strip() != "":
                raw_retracted_abort = src_map.get("retracted_delta_abort_max")
                break
            if src_map.get("retracted_abort_delta") is not None and str(src_map.get("retracted_abort_delta")).strip() != "":
                raw_retracted_abort = src_map.get("retracted_abort_delta")
                break
        if raw_retracted_abort is not None:
            try:
                retracted_delta_abort_max = max(0, min(100_000, int(raw_retracted_abort)))
            except (TypeError, ValueError):
                retracted_delta_abort_max = None
        dur_hint = float(spec.extra_params.get("duration_sec", 0.0) or 0.0)
        eff_sample_interval = max(self._telemetry_interval_sec, 5.0) if dur_hint >= 3600 else self._telemetry_interval_sec
        hbm_static_reserved_pct = normalize_static_reserved_pct(spec.extra_params.get("hbm_static_reserved_pct"))
        ram_static_reserved_pct = normalize_static_reserved_pct(spec.extra_params.get("ram_static_reserved_pct"))
        hbm_static_by_node: dict[str, float] = {}
        svc: Any = None
        if spec.service_id and self._service_repo is not None:
            try:
                svc = self._service_repo.get_service(spec.service_id)
            except Exception:
                svc = None
            snapshot = dict(getattr(svc, "discovered_snapshot", {}) or {}) if svc is not None else {}
            snap_static = normalize_static_reserved_pct(snapshot.get("hbm_static_reserved_pct"))
            if snap_static is not None:
                hbm_static_reserved_pct = max(hbm_static_reserved_pct or 0.0, snap_static)
            for raw_static_map in (
                spec.extra_params.get("member_hbm_static_reserved_pct"),
                snapshot.get("member_hbm_static_reserved_pct"),
            ):
                if isinstance(raw_static_map, Mapping):
                    for raw_nid, raw_pct in raw_static_map.items():
                        pct = normalize_static_reserved_pct(raw_pct)
                        if pct is not None:
                            nid = str(raw_nid)
                            hbm_static_by_node[nid] = max(hbm_static_by_node.get(nid, 0.0), pct)
        service_roles = [getattr(member, "role", "") for member in getattr(svc, "members", ()) or ()] if svc is not None else None
        card_role_symmetric = _card_role_symmetric_for_stage(
            eff_nodes,
            member_roles,
            member_devices,
            service_roles=service_roles,
            service_architecture=str(getattr(svc, "architecture", "") or "") if svc is not None else "",
        )

        last_err: ErrorEnvelope | None = None
        last_failure_metrics: dict[str, Any] = {}
        for attempt in range(max_retries + 1):
            if lease_guard is not None and lease_guard.lost_event.is_set():
                last_err = ErrorEnvelope(
                    layer=ErrorLayer.CONTROL_PLANE,
                    code="LEASE_RENEWAL_FAILED",
                    message=lease_guard.error or "Lease lost before stage started",
                    retryable=False,
                )
                break
            start_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            running_rec = RunStage(
                stage_id=stage_id,
                run_id=run_id,
                seq_no=spec.seq_no,
                stage_name=spec.stage_name,
                node_id=node_id,
                status=StageStatus.RUNNING,
                retry_count=attempt,
                started_at=start_iso,
            )
            self._repo.upsert_run_stage(running_rec)
            self._live_observer.mark_stage_running(run_id, spec.seq_no, spec.stage_name, attempt=attempt)
            self._record_lifecycle_event(
                severity=ObservabilitySeverity.INFO,
                event_type="stage_retry" if attempt > 0 else "stage_started",
                title=(
                    f"阶段重试 #{attempt}: {spec.stage_name}"
                    if attempt > 0
                    else f"阶段启动: {spec.stage_name}"
                ),
                node_id=node_id,
                experiment_id=experiment_id,
                run_id=run_id,
                stage_id=stage_id,
                seq_no=spec.seq_no,
                detail={"stage_name": spec.stage_name, "attempt": attempt, "profile": spec.profile, "engine": spec.engine.value, "load_mode": spec.load_mode.value},
            )
            atom_id = str((spec.extra_params or {}).get("atom_id") or "")
            self._emit({"type": "stage_running", "experiment_id": experiment_id, "run_id": run_id, "stage_name": spec.stage_name, "seq_no": spec.seq_no, "attempt": attempt, "atom_id": atom_id})

            stop_mon: threading.Event | None = None
            mon_thread: threading.Thread | None = None
            tripped_reasons: list[str] = []
            stop_reasons: list[str] = []
            lease_abort_cb: Callable[[str], None] | None = None
            stage_job_id = f"{run_id}_{spec.seq_no}_{attempt}"
            last_failure_metrics = {}
            peak_state: dict[str, float] = {}
            hbm_baseline_by_node: dict[str, float | None] = {}
            ram_baseline_by_node: dict[str, float | None] = {}
            hbm_baseline_pct: float | None = None
            ram_baseline_pct: float | None = None
            try:
                sample_before: Any = None
                agg_before: Any = None
                baseline_retracted: int | None = None
                retraction_tracker = RetractionDeltaTracker()
                if use_fanout and eff_nodes:
                    agg_before = collect_service_telemetry(
                        eff_nodes,
                        service_id=spec.service_id or node_id,
                        transport=self._transport,
                        member_devices=member_devices,
                        member_metrics_urls=member_metrics_urls,
                        member_roles=member_roles,
                    )
                    if agg_before.errors:
                        for failed_nid, err in sorted(agg_before.errors.items()):
                            self._report_storage_failure(
                                component="telemetry_pre_stage",
                                run_id=run_id,
                                experiment_id=experiment_id,
                                stage_id=stage_id,
                                node_id=failed_nid,
                                exc=RuntimeError(err),
                            )
                    for rec in agg_before.records:
                        scoped_hbm = rec.scoped_hbm_peak_pct if rec.scoped_hbm_peak_pct is not None else rec.sample.hbm_peak_pct
                        for key, value in (("hbm_peak_pct", scoped_hbm), ("ram_peak_pct", rec.sample.host_ram_pct)):
                            if value is not None:
                                peak_state[key] = max(float(peak_state.get(key, 0.0)), float(value))
                        rec_hbm_base = float(scoped_hbm) if scoped_hbm is not None else None
                        rec_ram_base = float(rec.sample.host_ram_pct) if rec.sample.host_ram_pct is not None else None
                        hbm_baseline_by_node[rec.node_id] = rec_hbm_base
                        ram_baseline_by_node[rec.node_id] = rec_ram_base
                        enriched = _with_memory_context(
                            rec.sample,
                            hbm_baseline_pct=rec_hbm_base,
                            ram_baseline_pct=rec_ram_base,
                            hbm_static_reserved_pct=hbm_static_by_node.get(rec.node_id, hbm_static_reserved_pct),
                            ram_static_reserved_pct=ram_static_reserved_pct,
                            card_role_symmetric=card_role_symmetric,
                        )
                        self._artifacts.append_telemetry(run_dir, [enriched])
                        self._persist_telemetry_sample(
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            seq_no=spec.seq_no,
                            node_id=rec.node_id,
                            sample=enriched,
                        )
                    hbm_base_vals = [v for v in hbm_baseline_by_node.values() if v is not None]
                    ram_base_vals = [v for v in ram_baseline_by_node.values() if v is not None]
                    hbm_baseline_pct = max(hbm_base_vals) if hbm_base_vals else None
                    ram_baseline_pct = max(ram_base_vals) if ram_base_vals else None
                    baseline_retracted = agg_before.engine_retracted_total
                    retraction_tracker.observe_aggregate(
                        spec.service_id or node_id,
                        agg_before.records,
                        agg_before.engine_retracted_total,
                    )
                    if agg_before.records:
                        sample_before = agg_before.records[0].sample
                elif node is not None:
                    try:
                        sample_before, _ = collect_node_metrics_with_fallback(
                            node,
                            transport=self._transport,
                            explicit_urls=metrics_urls,
                            service_id=spec.service_id,
                        )
                    except Exception as exc:
                        self._report_storage_failure(
                            component="telemetry_pre_stage",
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            node_id=node_id,
                            exc=exc,
                        )
                        sample_before = None
                    if sample_before is not None:
                        for key, value in (("hbm_peak_pct", sample_before.hbm_peak_pct), ("ram_peak_pct", sample_before.host_ram_pct)):
                            if value is not None:
                                peak_state[key] = max(float(peak_state.get(key, 0.0)), float(value))
                        hbm_baseline_pct = float(sample_before.hbm_peak_pct) if sample_before.hbm_peak_pct is not None else None
                        ram_baseline_pct = float(sample_before.host_ram_pct) if sample_before.host_ram_pct is not None else None
                        enriched = _with_memory_context(
                            sample_before,
                            hbm_baseline_pct=hbm_baseline_pct,
                            ram_baseline_pct=ram_baseline_pct,
                            hbm_static_reserved_pct=hbm_static_reserved_pct,
                            ram_static_reserved_pct=ram_static_reserved_pct,
                            card_role_symmetric=card_role_symmetric,
                        )
                        self._artifacts.append_telemetry(run_dir, [enriched])
                        self._persist_telemetry_sample(
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            seq_no=spec.seq_no,
                            node_id=node_id,
                            sample=enriched,
                        )
                        baseline_retracted = sample_before.engine_retracted_total
                        retraction_tracker.observe_sample(node_id, sample_before)

                def _stop_active_stage(
                    _reason: str,
                    _job_id: str = stage_job_id,
                    _stop_reasons: list[str] = stop_reasons,
                ) -> None:
                    if _reason and _reason not in _stop_reasons:
                        _stop_reasons.append(_reason)
                    if spec.load_mode == LoadMode.LOCAL_AGENT and node is not None:
                        self._transport.stop_local_bench(node, job_id=_job_id)
                    else:
                        self._router.stop(spec.engine, _job_id)

                last_prog_emit = [0.0]
                last_prog_persist = [0.0]

                def _on_progress(
                    prog: dict[str, Any],
                    _last_emit: list[float] = last_prog_emit,
                    _last_persist: list[float] = last_prog_persist,
                ) -> None:
                    self._live_observer.update_stage_progress(run_id, spec.seq_no, prog)
                    now_p = time.monotonic()
                    if now_p - _last_persist[0] >= 1.0:
                        _last_persist[0] = now_p
                        self._persist_progress_sample(
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            spec=spec,
                            prog=prog,
                        )
                    if now_p - _last_emit[0] >= 1.5:
                        _last_emit[0] = now_p
                        atom_id = str((spec.extra_params or {}).get("atom_id") or "")
                        self._emit(
                            {
                                "type": "stage_progress",
                                "experiment_id": experiment_id,
                                "run_id": run_id,
                                "stage_id": stage_id,
                                "stage_name": spec.stage_name,
                                "seq_no": spec.seq_no,
                                "atom_id": atom_id,
                                "completed": prog.get("completed"),
                                "total": prog.get("total"),
                                "duration_sec": prog.get("duration_sec"),
                                "ok_count": prog.get("ok_count"),
                                "error_count": prog.get("error_count"),
                                "in_flight": prog.get("in_flight"),
                                "elapsed_sec": prog.get("elapsed_sec"),
                                "current_rps": prog.get("current_rps"),
                                "current_tps": prog.get("current_tps"),
                                "win_rps": prog.get("win_rps"),
                                "win_tps": prog.get("win_tps"),
                                "win_error_rate": prog.get("win_error_rate"),
                                "ttft_p50_ms": prog.get("ttft_p50_ms"),
                                "ttft_p95_ms": prog.get("ttft_p95_ms"),
                                "tpot_p95_ms": prog.get("tpot_p95_ms"),
                                "itl_p95_ms": prog.get("itl_p95_ms"),
                                "win_ttft_p95_ms": prog.get("win_ttft_p95_ms"),
                                "win_tpot_p95_ms": prog.get("win_tpot_p95_ms"),
                                "eta_sec": prog.get("eta_sec"),
                                "phase": prog.get("phase") or "running",
                            }
                        )

                stop_mon, mon_thread, tripped_reasons = self._start_stage_background_monitors(
                    experiment_id=experiment_id,
                    node=node,
                    run_id=run_id,
                    stage_id=stage_id,
                    seq_no=spec.seq_no,
                    run_dir=run_dir,
                    metrics_urls=metrics_urls,
                    stage_nodes=eff_nodes,
                    service_id=spec.service_id,
                    member_devices=member_devices,
                    member_metrics_urls=member_metrics_urls,
                    member_roles=member_roles,
                    baseline_retracted=baseline_retracted,
                    retraction_tracker=retraction_tracker,
                    retracted_delta_abort_max=retracted_delta_abort_max,
                    card_role_symmetric=card_role_symmetric,
                    hbm_abort_pct=hbm_abort,
                    sample_interval_sec=eff_sample_interval,
                    on_trip=_stop_active_stage,
                    peak_state=peak_state,
                    hbm_baseline_pct=hbm_baseline_pct,
                    ram_baseline_pct=ram_baseline_pct,
                    hbm_baseline_by_node=hbm_baseline_by_node,
                    ram_baseline_by_node=ram_baseline_by_node,
                    hbm_static_reserved_pct=hbm_static_reserved_pct,
                    ram_static_reserved_pct=ram_static_reserved_pct,
                    hbm_static_reserved_by_node=hbm_static_by_node,
                )

                if lease_guard is not None:
                    def _on_lease_lost(
                        _reason: str,
                        _tripped: list[str] = tripped_reasons,
                        _stop_mon: threading.Event | None = stop_mon,
                        _stop_stage: Callable[[str], None] = _stop_active_stage,
                    ) -> None:
                        if "LEASE_RENEWAL_FAILED" not in _tripped:
                            _tripped.append("LEASE_RENEWAL_FAILED")
                        _stop_stage(_reason)
                        if _stop_mon is not None:
                            _stop_mon.set()

                    lease_abort_cb = _on_lease_lost
                    lease_guard.register_abort(lease_abort_cb)
                    if lease_guard.lost_event.is_set():
                        last_err = ErrorEnvelope(
                            layer=ErrorLayer.CONTROL_PLANE,
                            code="LEASE_RENEWAL_FAILED",
                            message=lease_guard.error or "Lease lost before stage started",
                            retryable=False,
                        )
                        break

                if spec.profile == "env_probe":
                    if node is None:
                        raise RuntimeError("env_probe requires at least one registered member node")
                    normalized, traces = self._run_env_probe_stage(
                        node=node,
                        spec=spec,
                        sample_before=sample_before,
                    )
                elif spec.profile == CACHE_CLEANUP_PROFILE:
                    normalized, traces = self._run_cache_cleanup_stage(
                        experiment_id=experiment_id,
                        run_id=run_id,
                        spec=spec,
                        node_id=node_id,
                        stage_nodes=eff_nodes,
                        sample_before=sample_before,
                        lease_guard=lease_guard,
                    )
                elif spec.load_mode == LoadMode.LOCAL_AGENT:
                    if node is None:
                        raise RuntimeError("local_agent mode requires a registered member node")
                    self._transport.start_local_bench(node, job_id=stage_job_id, run_id=run_id, spec=spec)
                    normalized, traces = self._poll_local_bench(
                        node,
                        job_id=stage_job_id,
                        spec=spec,
                        experiment_id=experiment_id,
                        on_progress=_on_progress,
                    )
                else:
                    res = self._router.run(spec, work_dir=run_dir, job_id=stage_job_id, progress_cb=_on_progress)
                    normalized = res.normalized
                    traces = res.traces

                if stop_mon is not None:
                    stop_mon.set()
                if mon_thread is not None:
                    mon_thread.join(timeout=2.0)

                sample_after: Any = None
                agg_after: Any = None
                if use_fanout and eff_nodes:
                    agg_after = collect_service_telemetry(
                        eff_nodes,
                        service_id=spec.service_id or node_id,
                        transport=self._transport,
                        member_devices=member_devices,
                        member_metrics_urls=member_metrics_urls,
                        member_roles=member_roles,
                    )
                    if agg_after.errors:
                        for failed_nid, err in sorted(agg_after.errors.items()):
                            self._report_storage_failure(
                                component="telemetry_post_stage",
                                run_id=run_id,
                                experiment_id=experiment_id,
                                stage_id=stage_id,
                                node_id=failed_nid,
                                exc=RuntimeError(err),
                            )
                    for rec in agg_after.records:
                        scoped_hbm = rec.scoped_hbm_peak_pct if rec.scoped_hbm_peak_pct is not None else rec.sample.hbm_peak_pct
                        for key, value in (("hbm_peak_pct", scoped_hbm), ("ram_peak_pct", rec.sample.host_ram_pct)):
                            if value is not None:
                                peak_state[key] = max(float(peak_state.get(key, 0.0)), float(value))
                        enriched = _with_memory_context(
                            rec.sample,
                            hbm_baseline_pct=hbm_baseline_by_node.get(rec.node_id, hbm_baseline_pct),
                            ram_baseline_pct=ram_baseline_by_node.get(rec.node_id, ram_baseline_pct),
                            hbm_static_reserved_pct=hbm_static_by_node.get(rec.node_id, hbm_static_reserved_pct),
                            ram_static_reserved_pct=ram_static_reserved_pct,
                            card_role_symmetric=card_role_symmetric,
                        )
                        self._artifacts.append_telemetry(run_dir, [enriched])
                        self._persist_telemetry_sample(
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            seq_no=spec.seq_no,
                            node_id=rec.node_id,
                            sample=enriched,
                        )
                    if agg_after.records:
                        sample_after = agg_after.records[0].sample
                elif node is not None:
                    try:
                        sample_after, _ = collect_node_metrics_with_fallback(
                            node,
                            transport=self._transport,
                            explicit_urls=metrics_urls,
                            service_id=spec.service_id,
                        )
                    except Exception as exc:
                        self._report_storage_failure(
                            component="telemetry_post_stage",
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            node_id=node_id,
                            exc=exc,
                        )
                        sample_after = None
                    if sample_after is not None:
                        for key, value in (("hbm_peak_pct", sample_after.hbm_peak_pct), ("ram_peak_pct", sample_after.host_ram_pct)):
                            if value is not None:
                                peak_state[key] = max(float(peak_state.get(key, 0.0)), float(value))
                        enriched = _with_memory_context(
                            sample_after,
                            hbm_baseline_pct=hbm_baseline_pct,
                            ram_baseline_pct=ram_baseline_pct,
                            hbm_static_reserved_pct=hbm_static_reserved_pct,
                            ram_static_reserved_pct=ram_static_reserved_pct,
                            card_role_symmetric=card_role_symmetric,
                        )
                        self._artifacts.append_telemetry(run_dir, [enriched])
                        self._persist_telemetry_sample(
                            run_id=run_id,
                            experiment_id=experiment_id,
                            stage_id=stage_id,
                            seq_no=spec.seq_no,
                            node_id=node_id,
                            sample=enriched,
                        )
                if agg_after is not None:
                    svc_updates: dict[str, Any] = {}
                    delta = retraction_tracker.observe_aggregate(
                        spec.service_id or node_id,
                        agg_after.records,
                        agg_after.engine_retracted_total,
                    )
                    if delta is not None:
                        svc_updates["retracted_delta"] = max(int(normalized.retracted_delta or 0), delta)
                    if agg_after.hbm_peak_pct is not None:
                        cur_hbm = normalized.hbm_peak_pct
                        svc_updates["hbm_peak_pct"] = max(float(cur_hbm), float(agg_after.hbm_peak_pct)) if cur_hbm is not None else float(agg_after.hbm_peak_pct)
                    if peak_state.get("hbm_peak_pct") is not None:
                        cur_hbm = svc_updates.get("hbm_peak_pct", normalized.hbm_peak_pct)
                        svc_updates["hbm_peak_pct"] = max(float(cur_hbm), peak_state["hbm_peak_pct"]) if cur_hbm is not None else peak_state["hbm_peak_pct"]
                    if peak_state.get("ram_peak_pct") is not None:
                        cur_ram = normalized.ram_peak_pct
                        svc_updates["ram_peak_pct"] = max(float(cur_ram), peak_state["ram_peak_pct"]) if cur_ram is not None else peak_state["ram_peak_pct"]
                    svc_updates["extra"] = {**normalized.extra, "service_telemetry": agg_after.to_dict()}
                    normalized = replace(normalized, **svc_updates)
                elif sample_before is not None or sample_after is not None:
                    tracked_ret_delta = (
                        retraction_tracker.observe_sample(node_id, sample_after)
                        if sample_after is not None
                        else retraction_tracker.delta
                    )
                    normalized = self._merge_engine_metrics(
                        normalized,
                        sample_before,
                        sample_after,
                        peak_state,
                        tracked_retracted_delta=tracked_ret_delta,
                    )
                normalized = _attach_memory_result_context(
                    normalized,
                    hbm_baseline_pct=hbm_baseline_pct,
                    ram_baseline_pct=ram_baseline_pct,
                    hbm_static_reserved_pct=hbm_static_reserved_pct,
                    ram_static_reserved_pct=ram_static_reserved_pct,
                )
                stage_extra_meta: dict[str, Any] = {}
                for meta_key in ("semantic_scope", "engine_selection_reason", "telemetry_level"):
                    if meta_key in spec.extra_params and meta_key not in normalized.extra:
                        stage_extra_meta[meta_key] = spec.extra_params[meta_key]
                if cold_verification_meta:
                    stage_extra_meta["cold_verification"] = dict(cold_verification_meta)
                if stage_extra_meta:
                    normalized = replace(normalized, extra={**normalized.extra, **stage_extra_meta})
                if traces:
                    self._artifacts.append_request_traces(run_dir, traces)

                if tripped_reasons:
                    last_err = _stage_abort_envelope(tripped_reasons[0])
                    break

                stage_criteria = (spec.extra_params or {}).get("acceptance_criteria")
                gate_eval = evaluate_safety_gates(normalized, criteria=stage_criteria)
                metrics_dict = normalized.to_dict()
                metrics_dict["gate_checks"] = [c.to_dict() for c in gate_eval.checks]
                if gate_eval.criteria:
                    metrics_dict["acceptance_criteria"] = dict(gate_eval.criteria)
                    metrics_dict["acceptance_criteria_mode"] = "custom"
                else:
                    metrics_dict["acceptance_criteria_mode"] = "standard"
                done_rec = RunStage(
                    stage_id=stage_id,
                    run_id=run_id,
                    seq_no=spec.seq_no,
                    stage_name=spec.stage_name,
                    node_id=node_id,
                    status=StageStatus.COMPLETED,
                    retry_count=attempt,
                    gate_verdict=gate_eval.verdict,
                    metrics=metrics_dict,
                    started_at=start_iso,
                    ended_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                self._repo.upsert_run_stage(done_rec)
                self._live_observer.mark_stage_finished(run_id, spec.seq_no, done_rec.status.value, gate_eval.verdict.value, metrics_dict)
                self._record_lifecycle_event(
                    severity=(
                        ObservabilitySeverity.INFO
                        if gate_eval.verdict == GateVerdict.PASS
                        else ObservabilitySeverity.WARN
                    ),
                    event_type="stage_completed",
                    title=f"阶段完成: {spec.stage_name} ({gate_eval.verdict.value})",
                    node_id=node_id,
                    experiment_id=experiment_id,
                    run_id=run_id,
                    stage_id=stage_id,
                    seq_no=spec.seq_no,
                    detail={"verdict": gate_eval.verdict.value, "ttft_p95_ms": metrics_dict.get("ttft_p95_ms"), "agg_output_tps": metrics_dict.get("agg_output_tps")},
                )
                atom_id = str((spec.extra_params or {}).get("atom_id") or "")
                self._emit(
                    {
                        "type": "stage_completed",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "stage_name": spec.stage_name,
                        "atom_id": atom_id,
                        "gate_verdict": gate_eval.verdict.value,
                        "ttft_p95_ms": metrics_dict.get("ttft_p95_ms"),
                        "agg_output_tps": metrics_dict.get("agg_output_tps"),
                    }
                )
                return done_rec
            except NodeTransportError as exc:
                stop_err = self._stage_stop_error(
                    tripped_reasons=tripped_reasons,
                    stop_reasons=stop_reasons,
                    aborted=bool(experiment_id and self._is_aborted(experiment_id)),
                    detail=str(exc),
                )
                if stop_err is not None:
                    logger.warning(
                        "Stage %s aborted by platform stop (%s); underlying error: %s",
                        spec.stage_name,
                        stop_err.message,
                        str(exc)[:500],
                    )
                    last_err = stop_err
                else:
                    last_err = exc.envelope
            except Exception as exc:
                stop_err = self._stage_stop_error(
                    tripped_reasons=tripped_reasons,
                    stop_reasons=stop_reasons,
                    aborted=bool(experiment_id and self._is_aborted(experiment_id)),
                    detail=str(exc),
                )
                shard_metrics = getattr(exc, "shard_metrics", None)
                if stop_err is not None:
                    logger.warning(
                        "Stage %s aborted by platform stop (%s); underlying error: %s",
                        spec.stage_name,
                        stop_err.message,
                        str(exc)[:500],
                    )
                    last_err = stop_err
                elif isinstance(shard_metrics, dict) and (
                    shard_metrics.get("aborted") or shard_metrics.get("tainted")
                ):
                    # Strict DP routing rejection reached its abort threshold: the
                    # parent stops remaining shards and marks this stage failed+tainted.
                    last_failure_metrics = dict(shard_metrics)
                    last_failure_metrics["tainted"] = True
                    last_err = ErrorEnvelope(
                        layer=ErrorLayer.CONTROL_PLANE,
                        code="DP_ROUTING_ABORTED",
                        message=str(exc),
                        retryable=False,
                        hint=(
                            "Strict DP routing rejection aborted the stage; "
                            "do not treat its metrics as a clean benchmark result."
                        ),
                    )
                else:
                    last_err = ErrorEnvelope(
                        layer=ErrorLayer.CONTROL_PLANE,
                        code="STAGE_EXECUTION_ERROR",
                        message=str(exc),
                        retryable=False,
                    )
            finally:
                if lease_guard is not None and lease_abort_cb is not None:
                    lease_guard.clear_abort(lease_abort_cb)
                if stop_mon is not None:
                    stop_mon.set()
                if mon_thread is not None:
                    mon_thread.join(timeout=2.0)

            if lease_guard is not None and lease_guard.lost_event.is_set():
                break
            if last_err.retryable and attempt < max_retries:
                if self._retry_sleep_sec > 0:
                    time.sleep(self._retry_sleep_sec)
                continue
            break

        failed_rec = RunStage(
            stage_id=stage_id,
            run_id=run_id,
            seq_no=spec.seq_no,
            stage_name=spec.stage_name,
            node_id=node_id,
            status=StageStatus.FAILED,
            retry_count=max_retries,
            gate_verdict=GateVerdict.FAIL,
            metrics=dict(last_failure_metrics),
            error=last_err,
            ended_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self._repo.upsert_run_stage(failed_rec)
        self._live_observer.mark_stage_finished(run_id, spec.seq_no, failed_rec.status.value, GateVerdict.FAIL.value)
        self._record_lifecycle_event(
            severity=ObservabilitySeverity.CRITICAL,
            event_type="stage_failed",
            title=f"阶段失败: {spec.stage_name} ({last_err.code if last_err else 'UNKNOWN'})",
            node_id=node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            stage_id=stage_id,
            seq_no=spec.seq_no,
            detail={"error_code": last_err.code if last_err else "UNKNOWN", "message": last_err.message if last_err else ""},
        )
        atom_id = str((spec.extra_params or {}).get("atom_id") or "")
        self._emit(
            {
                "type": "stage_failed",
                "experiment_id": experiment_id,
                "run_id": run_id,
                "stage_name": spec.stage_name,
                "atom_id": atom_id,
                "error_code": last_err.code if last_err else "UNKNOWN",
            }
        )
        return failed_rec

    def _run_env_probe_stage(
        self,
        *,
        node: Any,
        spec: StageSpec,
        sample_before: Any,
    ) -> tuple[NormalizedBenchResult, tuple[RequestTraceRecord, ...]]:
        t0 = time.monotonic()
        extra_out: dict[str, Any] = {"probe_type": "env_probe"}
        probe_ok = True

        try:
            health_res = self._transport.health(node)
            extra_out["agent_health"] = health_res
            if isinstance(health_res, dict):
                raw_status = health_res.get("status")
                status_ok = raw_status is None or raw_status is True or str(raw_status).strip().lower() in ("ok", "healthy")
                if health_res.get("ok") is False or not status_ok:
                    probe_ok = False
        except Exception as exc:
            extra_out["agent_health_error"] = str(exc)
            probe_ok = False

        if spec.extra_params.get("probe_models", True):
            ports: tuple[int, ...] = ()
            raw_port = spec.extra_params.get("target_port")
            if raw_port is not None:
                try:
                    ports = (int(raw_port),)
                except (TypeError, ValueError):
                    ports = ()
            try:
                models_res = self._transport.probe_models(node, ports=ports)
                extra_out["models_probe"] = models_res
                if not models_probe_available(models_res):
                    probe_ok = False
                elif spec.extra_params.get("require_model_loaded") and spec.model:
                    loaded: list[str] = []
                    if isinstance(models_res, dict):
                        eps = models_res.get("endpoints")
                        if isinstance(eps, list):
                            for ep in eps:
                                if isinstance(ep, dict) and ep.get("ok") is not False:
                                    for m_name in ep.get("models") or ():
                                        if m_name and str(m_name) not in loaded:
                                            loaded.append(str(m_name))
                        for m_name in models_res.get("models") or ():
                            if m_name and str(m_name) not in loaded:
                                loaded.append(str(m_name))
                    target_loaded = spec.model in loaded
                    extra_out["require_model_loaded"] = True
                    extra_out["target_model"] = spec.model
                    extra_out["loaded_models"] = loaded
                    extra_out["target_model_loaded"] = target_loaded
                    if not target_loaded:
                        probe_ok = False
            except Exception as exc:
                extra_out["models_probe_error"] = str(exc)
                probe_ok = False

        if spec.extra_params.get("collect_preflight", False):
            try:
                raw_pf = self._transport.collect_preflight(node)
                extra_out["preflight_bytes"] = len(raw_pf) if isinstance(raw_pf, (bytes, bytearray)) else 0
            except Exception as exc:
                extra_out["preflight_error"] = str(exc)

        collector_status = str(getattr(sample_before, "collector_status", "") or "").strip().lower()
        extra_out["collector_status"] = collector_status or "unavailable"
        raw_collector_error = str(getattr(sample_before, "collector_error", "") or "").strip()
        if raw_collector_error:
            extra_out["collector_error"] = raw_collector_error
        if collector_status not in ("ok", "healthy"):
            probe_ok = False

        wall_sec = round(max(0.001, time.monotonic() - t0), 3)
        hbm_pct = sample_before.hbm_peak_pct if sample_before is not None else None
        ram_pct = sample_before.host_ram_pct if sample_before is not None else None
        norm = NormalizedBenchResult(
            engine=spec.engine,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=1,
            total_requests=1,
            ok_count=1 if probe_ok else 0,
            error_count=0 if probe_ok else 1,
            wall_sec=wall_sec,
            hbm_peak_pct=float(hbm_pct) if hbm_pct is not None else None,
            ram_peak_pct=float(ram_pct) if ram_pct is not None else None,
            extra=extra_out,
        )
        return norm, ()

    def _emit_cache_cleanup_outcome(
        self,
        *,
        experiment_id: str,
        run_id: str,
        node_id: str,
        seq_no: int | None,
        summary: CacheCleanupSummary,
    ) -> None:
        if summary.overall_ok:
            ev_type = "cache_cleanup_completed"
            severity = ObservabilitySeverity.INFO
            title = f"缓存清理完成 ({summary.trigger})"
        elif summary.on_failure == CacheCleanupFailurePolicy.WARN_AND_CONTINUE:
            ev_type = "cache_cleanup_warning"
            severity = ObservabilitySeverity.WARN
            title = f"缓存清理降级告警 ({summary.status.value})"
        else:
            ev_type = "cache_cleanup_failed"
            severity = ObservabilitySeverity.CRITICAL
            title = f"缓存清理失败阻断 ({summary.status.value})"
        payload = summary.to_dict()
        self._record_lifecycle_event(
            severity=severity,
            event_type=ev_type,
            title=title,
            node_id=node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            seq_no=seq_no,
            detail=payload,
        )
        self._emit(
            {
                "type": ev_type,
                "experiment_id": experiment_id,
                "run_id": run_id,
                "node_id": node_id,
                "seq_no": seq_no,
                "cache_cleanup": payload,
            }
        )

    def _execute_inter_stage_cache_cleanup(
        self,
        *,
        experiment_id: str,
        run_id: str,
        spec: StageSpec,
        prev_spec: StageSpec | None,
        node_id: str,
        stage_nodes: list[Any],
        policy: CacheCleanupPolicy,
        reason: str,
        lease_guard: _LeaseRenewalGuard | None = None,
    ) -> CacheCleanupSummary:
        self._record_lifecycle_event(
            severity=ObservabilitySeverity.INFO,
            event_type="cache_cleanup_started",
            title=f"阶段前缓存清理启动: {spec.stage_name}",
            node_id=node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            seq_no=spec.seq_no,
            detail={
                "trigger": policy.mode.value,
                "before_stage": spec.stage_name,
                "after_stage": prev_spec.stage_name if prev_spec is not None else "",
                "reason": reason,
                "policy": policy.to_dict(),
            },
        )
        self._emit(
            {
                "type": "cache_cleanup_started",
                "experiment_id": experiment_id,
                "run_id": run_id,
                "node_id": node_id,
                "seq_no": spec.seq_no,
                "before_stage": spec.stage_name,
                "after_stage": prev_spec.stage_name if prev_spec is not None else "",
                "trigger": policy.mode.value,
                "reason": reason,
            }
        )
        summary = self._cache_cleanup_service.flush_for_stage(
            spec,
            nodes=stage_nodes,
            trigger=policy.mode.value,
            policy=policy,
            before_stage=spec.stage_name,
            after_stage=prev_spec.stage_name if prev_spec is not None else "",
            reason=reason,
            abort_check=lambda: self._is_aborted(experiment_id),
            lease_lost_event=lease_guard.lost_event if lease_guard is not None else None,
        )
        self._emit_cache_cleanup_outcome(
            experiment_id=experiment_id,
            run_id=run_id,
            node_id=node_id,
            seq_no=spec.seq_no,
            summary=summary,
        )
        return summary

    def _run_cache_cleanup_stage(
        self,
        *,
        experiment_id: str,
        run_id: str,
        spec: StageSpec,
        node_id: str,
        stage_nodes: list[Any],
        sample_before: Any,
        lease_guard: _LeaseRenewalGuard | None = None,
    ) -> tuple[NormalizedBenchResult, tuple[RequestTraceRecord, ...]]:
        merged_policy_raw: dict[str, Any] = dict((spec.extra_params or {}).get("execution_policy") or {})
        for k in (
            "cache_cleanup_mode",
            "cache_cleanup_on_failure",
            "cache_cleanup_verify_metrics",
            "cache_cleanup_cold_verification",
            "cache_cleanup_cooldown_sec",
            "cache_cleanup_timeout_sec",
        ):
            if k in (spec.extra_params or {}):
                merged_policy_raw[k] = spec.extra_params[k]
        policy = CacheCleanupPolicy.from_mapping(merged_policy_raw)
        self._record_lifecycle_event(
            severity=ObservabilitySeverity.INFO,
            event_type="cache_cleanup_started",
            title=f"显式缓存清理启动: {spec.stage_name}",
            node_id=node_id,
            experiment_id=experiment_id,
            run_id=run_id,
            seq_no=spec.seq_no,
            detail={
                "trigger": "stage_atom",
                "before_stage": spec.stage_name,
                "after_stage": "",
                "reason": f"stage_atom:{spec.stage_name}",
                "policy": policy.to_dict(),
            },
        )
        self._emit(
            {
                "type": "cache_cleanup_started",
                "experiment_id": experiment_id,
                "run_id": run_id,
                "node_id": node_id,
                "seq_no": spec.seq_no,
                "before_stage": spec.stage_name,
                "after_stage": "",
                "trigger": "stage_atom",
                "reason": f"stage_atom:{spec.stage_name}",
            }
        )
        summary = self._cache_cleanup_service.flush_for_stage(
            spec,
            nodes=stage_nodes,
            trigger="stage_atom",
            policy=policy,
            before_stage=spec.stage_name,
            reason=f"stage_atom:{spec.stage_name}",
            abort_check=lambda: self._is_aborted(experiment_id),
            lease_lost_event=lease_guard.lost_event if lease_guard is not None else None,
        )
        self._emit_cache_cleanup_outcome(
            experiment_id=experiment_id,
            run_id=run_id,
            node_id=node_id,
            seq_no=spec.seq_no,
            summary=summary,
        )
        stage_ok = summary.overall_ok or policy.on_failure == CacheCleanupFailurePolicy.WARN_AND_CONTINUE
        hbm_pct = sample_before.hbm_peak_pct if sample_before is not None else None
        ram_pct = sample_before.host_ram_pct if sample_before is not None else None
        norm = NormalizedBenchResult(
            engine=spec.engine,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=1,
            total_requests=1,
            ok_count=1 if stage_ok else 0,
            error_count=0 if stage_ok else 1,
            wall_sec=summary.total_duration_sec,
            hbm_peak_pct=float(hbm_pct) if hbm_pct is not None else None,
            ram_peak_pct=float(ram_pct) if ram_pct is not None else None,
            extra={
                "probe_type": CACHE_CLEANUP_PROFILE,
                "cache_cleanup": summary.to_dict(),
                "cache_cleanup_degraded": (
                    not summary.overall_ok
                    and policy.on_failure == CacheCleanupFailurePolicy.WARN_AND_CONTINUE
                ),
                "cache_cleanup_fail_fast": (
                    not summary.overall_ok
                    and policy.on_failure == CacheCleanupFailurePolicy.FAIL_FAST
                ),
            },
        )
        return norm, ()

    def _poll_local_bench(
        self,
        node: Any,
        *,
        job_id: str,
        spec: StageSpec,
        experiment_id: str = "",
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[NormalizedBenchResult, tuple[RequestTraceRecord, ...]]:
        dur_sec = float(spec.extra_params.get("duration_sec", 0.0) or 0.0)
        dyn_timeout = max(
            300.0,
            dur_sec * 1.5 + 600.0 if dur_sec > 0 else 0.0,
            float(spec.estimated_duration_sec) * 3.0 + 300.0,
        )
        timeout_sec = max(1.0, float(spec.extra_params.get("local_bench_timeout_sec", dyn_timeout)))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if experiment_id and self._is_aborted(experiment_id):
                self._transport.stop_local_bench(node, job_id=job_id)
                raise RuntimeError(f"Local bench {job_id} aborted by actor")
            st = self._transport.get_local_bench_status(node, job_id=job_id)
            prog = st.get("progress")
            if on_progress is not None and isinstance(prog, dict) and prog:
                on_progress(prog)
            if st.get("status") == "completed":
                r = st["result"]
                r_payload = dict(r) if isinstance(r, Mapping) else {}
                if not r_payload.get("model"):
                    r_payload.pop("model", None)
                for fallback_key in ("concurrency", "total_requests", "ok_count", "error_count", "wall_sec"):
                    if r_payload.get(fallback_key) is None:
                        r_payload.pop(fallback_key, None)
                r_payload["engine"] = spec.engine.value
                r_payload["profile"] = spec.profile
                r_payload["load_mode"] = LoadMode.LOCAL_AGENT.value
                norm = NormalizedBenchResult.from_dict(
                    r_payload,
                    defaults={
                        "model": spec.model,
                        "concurrency": spec.concurrency,
                        "total_requests": spec.num_requests,
                        "ok_count": 0,
                        "error_count": 0,
                        "wall_sec": 0.0,
                    },
                )
                raw_traces = st.get("traces") or ()
                parsed_traces = tuple(
                    RequestTraceRecord.from_dict(t)
                    for t in raw_traces
                    if isinstance(t, Mapping)
                )
                return norm, parsed_traces
            if st.get("status") in ("failed", "aborted"):
                raise RuntimeError(f"Local bench {job_id} ended with {st.get('status')}: {st.get('error')}")
            time.sleep(0.1)
        raise TimeoutError(f"Local bench {job_id} polling timed out")

    @staticmethod
    def _build_run_summary(
        *,
        aborted: bool,
        overall_ok: bool,
        stage_summaries: list[dict[str, Any]],
        primary_stage: StageSpec,
        cache_cleanup_records: list[dict[str, Any]] | None = None,
        ignore_acceptance_criteria: bool = False,
    ) -> dict[str, Any]:
        has_stage_fail = any(
            isinstance(s, dict) and s.get("gate_verdict") == GateVerdict.FAIL.value
            for s in stage_summaries
        )
        has_ignored_gate_fail = ignore_acceptance_criteria and has_stage_fail
        has_generic_scope = any(
            (isinstance(s, dict) and s.get("gate_verdict") == GateVerdict.WARN.value)
            or (
                isinstance(s, dict)
                and isinstance(s.get("metrics"), dict)
                and isinstance(s["metrics"].get("extra"), dict)
                and s["metrics"]["extra"].get("semantic_scope") == "generic"
            )
            for s in stage_summaries
        )
        if aborted:
            overall_verdict = "ABORTED"
        elif not overall_ok or (has_stage_fail and not ignore_acceptance_criteria):
            overall_verdict = "FAIL"
        elif has_generic_scope or has_ignored_gate_fail:
            overall_verdict = "WARN"
        else:
            overall_verdict = "PASS"
        has_custom_criteria = any(
            isinstance(s, dict)
            and isinstance(s.get("metrics"), dict)
            and s["metrics"].get("acceptance_criteria_mode") == "custom"
            for s in stage_summaries
        )
        summary: dict[str, Any] = {
            "overall_verdict": overall_verdict,
            "ignore_acceptance_criteria": bool(ignore_acceptance_criteria),
            "semantic_scope": "generic" if has_generic_scope else "full",
            "atomic_semantic_passed": (overall_verdict == "PASS"),
            "stage_count": len(stage_summaries),
            "engine": primary_stage.engine.value,
            "profile": primary_stage.profile,
            "load_mode": primary_stage.load_mode.value,
            "model": primary_stage.model,
            "stages": stage_summaries,
        }
        if cache_cleanup_records:
            summary["cache_cleanups"] = list(cache_cleanup_records)
        excluded_cold_stages: list[dict[str, Any]] = []
        for s in stage_summaries:
            if not isinstance(s, Mapping):
                continue
            ineligible, cv = is_stage_cold_ab_ineligible(s)
            if ineligible:
                excluded_cold_stages.append(
                    {
                        "stage_name": str(s.get("stage_name") or ""),
                        "seq_no": s.get("seq_no"),
                        "policy": str(cv.get("policy") or "lenient"),
                        "status": str(cv.get("status") or "unverifiable"),
                        "flush_status": str(cv.get("flush_status") or "unknown"),
                        "basis": str(cv.get("basis") or "none"),
                        "reason": str(cv.get("reason") or "COLD_STATE_UNVERIFIED"),
                        "detail": str(cv.get("detail") or ""),
                    }
                )
        if excluded_cold_stages:
            summary["cold_ab_excluded_stages"] = excluded_cold_stages
        if ignore_acceptance_criteria:
            summary["ignore_acceptance_criteria"] = True
        if has_custom_criteria:
            summary["acceptance_criteria_mode"] = "custom"
            for s in stage_summaries:
                m = s.get("metrics") if isinstance(s, dict) else None
                if isinstance(m, dict) and isinstance(m.get("acceptance_criteria"), dict):
                    summary["acceptance_criteria"] = dict(m["acceptance_criteria"])
                    break
        stage_metrics = [
            s.get("metrics")
            for s in stage_summaries
            if isinstance(s, dict) and isinstance(s.get("metrics"), dict) and s.get("metrics")
        ]
        telemetry_levels: set[str] = set()
        for m in stage_metrics:
            ex = m.get("extra") if isinstance(m.get("extra"), dict) else {}
            lvl = str(ex.get("telemetry_level") or "").strip().lower()
            if not lvl:
                eng = str(m.get("engine") or primary_stage.engine.value).strip().lower()
                lvl = "per_request" if eng == "httpx" else "aggregate"
            telemetry_levels.add(lvl)
        if not telemetry_levels:
            summary["telemetry_level"] = "per_request" if primary_stage.engine.value == "httpx" else "aggregate"
        elif len(telemetry_levels) == 1:
            summary["telemetry_level"] = next(iter(telemetry_levels))
        else:
            summary["telemetry_level"] = "mixed"

        merged_unsupported: dict[str, dict[str, str]] = {}
        for m in stage_metrics:
            ex = m.get("extra") if isinstance(m.get("extra"), dict) else {}
            unsup = ex.get("unsupported_metrics")
            if isinstance(unsup, dict):
                for k, v in unsup.items():
                    if isinstance(v, dict):
                        merged_unsupported.setdefault(str(k), {str(ik): str(iv) for ik, iv in v.items()})
        if merged_unsupported:
            summary["unsupported_metrics"] = merged_unsupported

        if stage_metrics:
            ttft_p50s = [float(m["ttft_p50_ms"]) for m in stage_metrics if m.get("ttft_p50_ms") is not None]
            ttft_p95s = [float(m["ttft_p95_ms"]) for m in stage_metrics if m.get("ttft_p95_ms") is not None]
            tpot_p95s = [float(m["tpot_p95_ms"]) for m in stage_metrics if m.get("tpot_p95_ms") is not None]
            tps_vals = [float(m["agg_output_tps"]) for m in stage_metrics if m.get("agg_output_tps") is not None]
            hbm_vals = [float(m["hbm_peak_pct"]) for m in stage_metrics if m.get("hbm_peak_pct") is not None]
            ram_vals = [float(m["ram_peak_pct"]) for m in stage_metrics if m.get("ram_peak_pct") is not None]
            hbm_peak_stage = max(
                (m for m in stage_metrics if m.get("hbm_peak_pct") is not None),
                key=lambda m: float(m["hbm_peak_pct"]),
                default={},
            )
            ram_peak_stage = max(
                (m for m in stage_metrics if m.get("ram_peak_pct") is not None),
                key=lambda m: float(m["ram_peak_pct"]),
                default={},
            )
            all_retracted = all(m.get("retracted_delta") is not None for m in stage_metrics)
            all_ttft_120s = all(m.get("ttft_gt_120s_count") is not None for m in stage_metrics)
            summary.update(
                {
                    "concurrency": max(int(m.get("concurrency", 1)) for m in stage_metrics),
                    "total_requests": sum(int(m.get("total_requests", m.get("ok_count", 0))) for m in stage_metrics),
                    "ok_count": sum(int(m.get("ok_count", 0)) for m in stage_metrics),
                    "error_count": sum(int(m.get("error_count", 0)) for m in stage_metrics),
                    "wall_sec": round(sum(float(m.get("wall_sec", 0.0)) for m in stage_metrics), 3),
                    "ttft_p50_ms": max(ttft_p50s) if ttft_p50s else None,
                    "ttft_p95_ms": max(ttft_p95s) if ttft_p95s else None,
                    "tpot_p95_ms": max(tpot_p95s) if tpot_p95s else None,
                    "agg_output_tps": round(sum(tps_vals) / len(tps_vals), 3) if tps_vals else None,
                    "hbm_peak_pct": max(hbm_vals) if hbm_vals else None,
                    "hbm_baseline_pct": hbm_peak_stage.get("hbm_baseline_pct"),
                    "hbm_static_reserved_pct": hbm_peak_stage.get("hbm_static_reserved_pct"),
                    "hbm_live_pct": hbm_peak_stage.get("hbm_live_pct"),
                    "ram_peak_pct": max(ram_vals) if ram_vals else None,
                    "ram_baseline_pct": ram_peak_stage.get("ram_baseline_pct"),
                    "ram_static_reserved_pct": ram_peak_stage.get("ram_static_reserved_pct"),
                    "ram_live_pct": ram_peak_stage.get("ram_live_pct"),
                    "retracted_delta": sum(int(m["retracted_delta"]) for m in stage_metrics) if all_retracted else None,
                    "ttft_gt_120s_count": sum(int(m["ttft_gt_120s_count"]) for m in stage_metrics) if all_ttft_120s else None,
                }
            )
            atomic_insights = extract_atomic_insights(stage_summaries)
            if atomic_insights:
                summary["atomic_insights"] = atomic_insights
        return summary

    @staticmethod
    def _metrics_urls(spec: StageSpec) -> tuple[str, ...]:
        raw = spec.extra_params.get("metrics_urls") or ()
        if isinstance(raw, str):
            raw = (raw,)
        if not isinstance(raw, (list, tuple)):
            raise ValueError("extra_params.metrics_urls must be a list of URLs")
        urls = tuple(str(item).strip() for item in raw if str(item).strip())
        if len(urls) > 64:
            raise ValueError("extra_params.metrics_urls supports at most 64 URLs")
        return urls

    @staticmethod
    def _merge_engine_metrics(
        normalized: NormalizedBenchResult,
        sample_before: Any,
        sample_after: Any,
        peak_state: Mapping[str, float] | None = None,
        *,
        tracked_retracted_delta: int | None = None,
    ) -> NormalizedBenchResult:
        updates: dict[str, Any] = {}
        engine_delta = (
            tracked_retracted_delta
            if tracked_retracted_delta is not None
            else compute_aligned_instance_counter_delta(
                getattr(sample_before, "per_instance", ()) or (),
                getattr(sample_after, "per_instance", ()) or (),
                counter_keys=("retracted_total", "engine_retracted_total"),
                fallback_prev=getattr(sample_before, "engine_retracted_total", None),
                fallback_curr=getattr(sample_after, "engine_retracted_total", None),
            )
        )
        if engine_delta is not None:
            updates["retracted_delta"] = max(int(normalized.retracted_delta or 0), engine_delta)
        cache_hit = getattr(sample_after, "engine_cache_hit_rate", None)
        extra_updates: dict[str, Any] = {}
        if cache_hit is not None:
            extra_updates["engine_cache_hit_rate"] = float(cache_hit)
            if normalized.cache_hit_rate is None:
                updates["cache_hit_rate"] = float(cache_hit)
        hbm_values = [normalized.hbm_peak_pct, getattr(sample_before, "hbm_peak_pct", None), getattr(sample_after, "hbm_peak_pct", None), (peak_state or {}).get("hbm_peak_pct")]
        hbm_values = [float(value) for value in hbm_values if value is not None]
        if hbm_values:
            updates["hbm_peak_pct"] = max(hbm_values)
        ram_values = [normalized.ram_peak_pct, getattr(sample_before, "host_ram_pct", None), getattr(sample_after, "host_ram_pct", None), (peak_state or {}).get("ram_peak_pct")]
        ram_values = [float(value) for value in ram_values if value is not None]
        if ram_values:
            updates["ram_peak_pct"] = max(ram_values)
        spec_len = getattr(sample_after, "engine_spec_accept_length", None)
        spec_rate = getattr(sample_after, "engine_spec_accept_rate", None)
        if spec_len is not None:
            extra_updates["spec_accept_length"] = float(spec_len)
        if spec_rate is not None:
            extra_updates["spec_accept_rate"] = float(spec_rate)
        if extra_updates:
            updates["extra"] = {**normalized.extra, **extra_updates}
        return replace(normalized, **updates) if updates else normalized
