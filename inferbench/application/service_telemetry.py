"""Fan-out multi-node telemetry collection and dual-caliber (service-scoped + whole-node) attribution."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from inferbench.domain.memory_policy import attribute_memory_pct
from inferbench.domain.models import Node, TelemetrySample
from inferbench.domain.policies import HBM_LIVE_ABORT_PCT
from inferbench.ports.transport import NodeTelemetryTransportPort, NodeTransportError

logger = logging.getLogger(__name__)

_REJECTED_METRICS_URL_COOLDOWN_SEC = 60.0
_rejected_urls_lock = threading.Lock()
_rejected_urls_until: dict[tuple[str, str, tuple[str, ...]], float] = {}


def _is_metrics_url_rejected(exc: Exception) -> bool:
    """Return True only when a node agent explicitly rejected metrics_urls with HTTP 400."""
    return isinstance(exc, NodeTransportError) and exc.envelope.code == "AGENT_HTTP_400"


def _clear_rejected_metrics_url_cache() -> None:
    """Clear the explicit metrics_url rejection cooldown cache (intended for tests)."""
    with _rejected_urls_lock:
        _rejected_urls_until.clear()


@dataclass(frozen=True)
class MemberTelemetryRecord:
    """Single member node telemetry snapshot with both service-scoped and whole-node audit views."""

    node_id: str
    role: str
    sample: TelemetrySample
    scoped_device_indices: tuple[int, ...] = ()
    scoped_hbm_peak_pct: float | None = None
    scoped_card_util_avg_pct: float | None = None
    audit_cards: tuple[dict[str, Any], ...] = ()
    error: str = ""
    metrics_fallback: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "node_id": self.node_id,
            "role": self.role,
            "scoped_device_indices": list(self.scoped_device_indices),
            "scoped_hbm_peak_pct": self.scoped_hbm_peak_pct,
            "scoped_card_util_avg_pct": self.scoped_card_util_avg_pct,
            "engine_retracted_total": self.sample.engine_retracted_total,
            "engine_kv_cache_usage_pct": self.sample.engine_kv_cache_usage_pct,
            "engine_cache_hit_rate": self.sample.engine_cache_hit_rate,
            "engine_running_requests": self.sample.engine_running_requests,
            "engine_queue_depth": self.sample.engine_queue_depth,
            "audit_cards": list(self.audit_cards),
            "error": self.error,
        }
        if self.metrics_fallback:
            out["metrics_fallback"] = self.metrics_fallback
        return out


@dataclass(frozen=True)
class ServiceTelemetryAggregate:
    """Aggregated telemetry across all member nodes of a logical InferenceService."""

    service_id: str
    records: tuple[MemberTelemetryRecord, ...] = ()
    hbm_peak_pct: float | None = None
    hbm_peak_node_id: str = ""
    card_util_avg_pct: float | None = None
    engine_retracted_total: int | None = None
    role_breakdown: dict[str, dict[str, Any]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_id": self.service_id,
            "hbm_peak_pct": self.hbm_peak_pct,
            "hbm_peak_node_id": self.hbm_peak_node_id,
            "card_util_avg_pct": self.card_util_avg_pct,
            "engine_retracted_total": self.engine_retracted_total,
            "role_breakdown": dict(self.role_breakdown),
            "errors": dict(self.errors),
            "members": [r.to_dict() for r in self.records],
        }


def slice_sample_for_devices(
    sample: TelemetrySample,
    *,
    device_indices: tuple[int, ...] = (),
) -> tuple[float | None, float | None, tuple[dict[str, Any], ...]]:
    """Compute service-scoped HBM peak / util avg while annotating all cards for whole-node audit."""
    scope_set = set(device_indices)
    audit_cards: list[dict[str, Any]] = []
    scoped_hbms: list[float] = []
    scoped_utils: list[float] = []

    for card in sample.cards:
        in_scope = (not scope_set) or (card.card_index in scope_set)
        card_dict = card.to_dict()
        card_dict["in_service_scope"] = in_scope
        audit_cards.append(card_dict)
        if in_scope:
            if card.hbm_pct is not None:
                scoped_hbms.append(float(card.hbm_pct))
            if card.util_pct is not None:
                scoped_utils.append(float(card.util_pct))

    if scoped_hbms:
        scoped_hbm_peak: float | None = round(max(scoped_hbms), 2)
    elif not scope_set:
        scoped_hbm_peak = float(sample.hbm_peak_pct) if sample.hbm_peak_pct is not None else None
    else:
        # Never substitute the whole-node peak for an explicit device scope: other
        # tenants may be driving cards outside this service's scope.
        scoped_hbm_peak = None

    if scoped_utils:
        scoped_util_avg: float | None = round(sum(scoped_utils) / len(scoped_utils), 2)
    elif not scope_set:
        scoped_util_avg = float(sample.card_util_avg_pct) if sample.card_util_avg_pct is not None else None
    else:
        scoped_util_avg = None

    return scoped_hbm_peak, scoped_util_avg, tuple(audit_cards)


def aggregate_member_samples(
    *,
    service_id: str,
    samples_by_node: Mapping[str, TelemetrySample],
    member_devices: Mapping[str, tuple[int, ...]] | None = None,
    member_roles: Mapping[str, str] | None = None,
    errors_by_node: Mapping[str, str] | None = None,
    fallback_by_node: Mapping[str, str] | None = None,
) -> ServiceTelemetryAggregate:
    """Aggregate per-node TelemetrySamples into dual-caliber service telemetry."""
    dev_map = member_devices or {}
    role_map = member_roles or {}
    err_map = errors_by_node or {}
    fb_map = fallback_by_node or {}

    records: list[MemberTelemetryRecord] = []
    peak_hbm: float | None = None
    peak_node = ""
    util_vals: list[float] = []
    retracted_sum = 0
    has_retracted = False
    by_role: dict[str, list[MemberTelemetryRecord]] = {}

    for node_id in sorted(samples_by_node):
        sample = samples_by_node[node_id]
        devs = tuple(sorted({int(x) for x in dev_map.get(node_id, ())}))
        role = str(role_map.get(node_id) or "unified").strip().lower()
        s_hbm, s_util, audit_cards = slice_sample_for_devices(sample, device_indices=devs)
        rec = MemberTelemetryRecord(
            node_id=node_id,
            role=role,
            sample=sample,
            scoped_device_indices=devs,
            scoped_hbm_peak_pct=s_hbm,
            scoped_card_util_avg_pct=s_util,
            audit_cards=audit_cards,
            error=str(err_map.get(node_id) or ""),
            metrics_fallback=str(fb_map.get(node_id) or ""),
        )
        records.append(rec)
        by_role.setdefault(role, []).append(rec)
        if s_hbm is not None and (peak_hbm is None or s_hbm > peak_hbm):
            peak_hbm = s_hbm
            peak_node = node_id
        if s_util is not None:
            util_vals.append(s_util)
        if sample.engine_retracted_total is not None:
            retracted_sum += int(sample.engine_retracted_total)
            has_retracted = True

    role_breakdown: dict[str, dict[str, Any]] = {}
    for role, role_recs in sorted(by_role.items()):
        r_hbms = [r.scoped_hbm_peak_pct for r in role_recs if r.scoped_hbm_peak_pct is not None]
        r_utils = [r.scoped_card_util_avg_pct for r in role_recs if r.scoped_card_util_avg_pct is not None]
        r_retr = [int(r.sample.engine_retracted_total) for r in role_recs if r.sample.engine_retracted_total is not None]
        role_breakdown[role] = {
            "node_ids": [r.node_id for r in role_recs],
            "hbm_peak_pct": round(max(r_hbms), 2) if r_hbms else None,
            "card_util_avg_pct": round(sum(r_utils) / len(r_utils), 2) if r_utils else None,
            "engine_retracted_total": sum(r_retr) if r_retr else None,
        }

    return ServiceTelemetryAggregate(
        service_id=service_id,
        records=tuple(records),
        hbm_peak_pct=round(peak_hbm, 2) if peak_hbm is not None else None,
        hbm_peak_node_id=peak_node,
        card_util_avg_pct=round(sum(util_vals) / len(util_vals), 2) if util_vals else None,
        engine_retracted_total=retracted_sum if has_retracted else None,
        role_breakdown=role_breakdown,
        errors=dict(err_map),
    )


def collect_node_metrics_with_fallback(
    node: Node,
    *,
    transport: NodeTelemetryTransportPort,
    explicit_urls: tuple[str, ...] = (),
    service_id: str = "",
) -> tuple[TelemetrySample, str]:
    """Collect metrics from one node, retrying with local auto-discovery on AGENT_HTTP_400."""
    urls = tuple(explicit_urls)
    if not urls:
        return transport.collect_metrics(node, metrics_urls=()), ""
    cache_key = (service_id or node.node_id, node.node_id, tuple(sorted(set(urls))))
    now_mono = time.monotonic()
    with _rejected_urls_lock:
        skip_explicit = _rejected_urls_until.get(cache_key, 0.0) > now_mono
    if skip_explicit:
        return transport.collect_metrics(node, metrics_urls=()), "auto_discovery"
    try:
        sample = transport.collect_metrics(node, metrics_urls=urls)
        with _rejected_urls_lock:
            _rejected_urls_until.pop(cache_key, None)
        return sample, ""
    except Exception as exc:
        if _is_metrics_url_rejected(exc):
            with _rejected_urls_lock:
                expired = [k for k, until in _rejected_urls_until.items() if until <= now_mono]
                for k in expired:
                    _rejected_urls_until.pop(k, None)
                _rejected_urls_until[cache_key] = now_mono + _REJECTED_METRICS_URL_COOLDOWN_SEC
            logger.warning(
                "Node %s rejected explicit metrics_urls=%s (%s); retrying with local auto-discovery (cooldown %.0fs)",
                node.node_id,
                urls,
                exc,
                _REJECTED_METRICS_URL_COOLDOWN_SEC,
            )
            try:
                sample = transport.collect_metrics(node, metrics_urls=())
                return sample, "auto_discovery"
            except Exception as fallback_exc:
                raise RuntimeError(f"{exc}; fallback auto-discovery failed: {fallback_exc}") from fallback_exc
        raise


def collect_service_telemetry(
    nodes: Sequence[Node],
    *,
    service_id: str,
    transport: NodeTelemetryTransportPort,
    member_devices: Mapping[str, tuple[int, ...]] | None = None,
    member_metrics_urls: Mapping[str, tuple[str, ...]] | None = None,
    member_roles: Mapping[str, str] | None = None,
) -> ServiceTelemetryAggregate:
    """Concurrently collect telemetry across all member nodes of a logical service."""
    if not nodes:
        return ServiceTelemetryAggregate(service_id=service_id)
    urls_map = member_metrics_urls or {}

    def _collect_one(node: Node) -> tuple[str, TelemetrySample | None, str, str]:
        try:
            sample, fallback_mode = collect_node_metrics_with_fallback(
                node,
                transport=transport,
                explicit_urls=tuple(urls_map.get(node.node_id, ())),
                service_id=service_id,
            )
            return node.node_id, sample, "", fallback_mode
        except Exception as exc:
            return node.node_id, None, str(exc), ""

    if len(nodes) == 1:
        results = [_collect_one(nodes[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            results = list(pool.map(_collect_one, nodes))

    samples_by_node: dict[str, TelemetrySample] = {}
    errors_by_node: dict[str, str] = {}
    fallback_by_node: dict[str, str] = {}
    for nid, sample, err, fallback_mode in results:
        if sample is not None:
            samples_by_node[nid] = sample
        if err:
            errors_by_node[nid] = err
        if fallback_mode:
            fallback_by_node[nid] = fallback_mode

    return aggregate_member_samples(
        service_id=service_id,
        samples_by_node=samples_by_node,
        member_devices=member_devices,
        member_roles=member_roles,
        errors_by_node=errors_by_node,
        fallback_by_node=fallback_by_node,
    )


def check_service_hbm_abort(
    aggregate: ServiceTelemetryAggregate,
    *,
    threshold_pct: float | None = HBM_LIVE_ABORT_PCT,
    baseline_by_node: Mapping[str, float | None] | None = None,
    static_reserved_by_node: Mapping[str, float | None] | None = None,
    baseline_pct: float | None = None,
    static_reserved_pct: float | None = None,
) -> tuple[bool, str]:
    """Return ``(should_abort, reason)`` if any member's live attributable HBM exceeds threshold.

    Passing ``threshold_pct=None`` or ``<= 0`` disables live abort checks.
    Pre-stage baseline and declared static reservations form the floor; static occupancy
    itself is never treated as live benchmark usage. Without reservation context the
    measured peak is compared directly (legacy behavior).
    """
    if threshold_pct is None or float(threshold_pct) <= 0:
        return False, ""
    base_map = baseline_by_node or {}
    static_map = static_reserved_by_node or {}

    def _breached(peak: float | None, baseline: float | None, static_reserved: float | None) -> bool:
        if peak is None:
            return False
        attr = attribute_memory_pct(peak, baseline_pct=baseline, static_reserved_pct=static_reserved)
        return attr.pressure_pct is not None and attr.pressure_pct >= float(threshold_pct)

    any_member_peak = False
    for rec in aggregate.records:
        peak = rec.scoped_hbm_peak_pct if rec.scoped_hbm_peak_pct is not None else rec.sample.hbm_peak_pct
        if peak is None:
            continue
        any_member_peak = True
        node_id = rec.node_id or rec.sample.node_id
        baseline = base_map.get(node_id)
        if baseline is None:
            baseline = baseline_pct if baseline_pct is not None else rec.sample.hbm_baseline_pct
        static_reserved = static_map.get(node_id)
        if static_reserved is None:
            static_reserved = (
                static_reserved_pct
                if static_reserved_pct is not None
                else rec.sample.hbm_static_reserved_pct
            )
        if _breached(peak, baseline, static_reserved):
            node_tag = "@" + node_id if node_id else ""
            return True, f"HBM_REDLINE:{float(peak):.1f}%{node_tag}"
    if not any_member_peak:
        node_id = aggregate.hbm_peak_node_id
        baseline = base_map.get(node_id) if node_id is not None else None
        if baseline is None:
            baseline = baseline_pct
        static_reserved = static_map.get(node_id) if node_id is not None else None
        if static_reserved is None:
            static_reserved = static_reserved_pct
        if _breached(aggregate.hbm_peak_pct, baseline, static_reserved):
            node_tag = f"@{node_id}" if node_id else ""
            return True, f"HBM_REDLINE:{float(aggregate.hbm_peak_pct):.1f}%{node_tag}"
    return False, ""
