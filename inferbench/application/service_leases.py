"""Multi-node atomic lease scope construction and ordered Agent acquire/rollback helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from inferbench.domain.inference_service import IsolationPolicy, LeaseScope
from inferbench.domain.models import StageSpec


def build_plan_lease_scopes(
    stages: Sequence[StageSpec],
    *,
    run_id: str,
    experiment_id: str,
    idempotency_key: str,
    holder: str,
    owner_name: str,
    acquired_at: str,
    expires_at: str,
) -> list[LeaseScope]:
    """Compute merged per-node LeaseScope objects across all stages of an ExperimentPlan.

    If any stage touching a node requires ``exclusive_nodes`` (or lacks scoped devices),
    the merged scope for that node is ``device_scope=None`` (whole-node exclusive lock).
    """
    merged_devices: dict[str, set[int] | None] = {}
    service_by_node: dict[str, str] = {}

    for st in stages:
        node_ids = st.effective_node_ids()
        for nid in node_ids:
            if st.service_id and nid not in service_by_node:
                service_by_node[nid] = st.service_id
            raw_devs = st.member_devices.get(nid, ())
            is_scoped = (
                st.isolation_policy == IsolationPolicy.DEVICE_SCOPED.value
                and bool(raw_devs)
            )
            if not is_scoped:
                merged_devices[nid] = None
                continue
            existing = merged_devices.get(nid, set())
            if existing is None:
                continue
            existing.update(int(x) for x in raw_devs)
            merged_devices[nid] = existing

    out: list[LeaseScope] = []
    for nid in sorted(merged_devices):
        devs = merged_devices[nid]
        out.append(
            LeaseScope(
                node_id=nid,
                service_id=service_by_node.get(nid, ""),
                run_id=run_id,
                experiment_id=experiment_id,
                idempotency_key=idempotency_key,
                holder=holder,
                owner_name=owner_name,
                device_scope=None if devs is None else tuple(sorted(devs)),
                acquired_at=acquired_at,
                expires_at=expires_at,
            )
        )
    return out


def acquire_agent_lease_compat(
    transport: Any,
    node: Any,
    *,
    run_id: str,
    idempotency_key: str,
    ttl_sec: int,
    device_scope: tuple[int, ...] | None = None,
) -> Any:
    """Call ``transport.acquire_lease`` without breaking legacy mocks that omit ``device_scope``."""
    if device_scope is not None:
        return transport.acquire_lease(
            node,
            run_id=run_id,
            idempotency_key=idempotency_key,
            ttl_sec=ttl_sec,
            device_scope=device_scope,
        )
    return transport.acquire_lease(
        node,
        run_id=run_id,
        idempotency_key=idempotency_key,
        ttl_sec=ttl_sec,
    )


def release_agent_leases_reverse(transport: Any, nodes: Sequence[Any], *, run_id: str) -> None:
    """Best-effort reverse-order Agent lease release."""
    for node in reversed(nodes):
        try:
            transport.release_lease(node, run_id=run_id)
        except Exception:
            pass


def acquire_agent_leases_ordered(
    transport: Any,
    nodes: Sequence[Any],
    *,
    run_id: str,
    idempotency_key: str,
    ttl_sec: int,
    device_scopes: Mapping[str, tuple[int, ...] | None] | None = None,
) -> list[Any]:
    """Acquire Agent leases in deterministic ``node_id`` order with full reverse rollback on failure."""
    ordered = sorted(nodes, key=lambda n: str(getattr(n, "node_id", "")))
    scopes = device_scopes or {}
    acquired: list[Any] = []
    try:
        for node in ordered:
            acquire_agent_lease_compat(
                transport,
                node,
                run_id=run_id,
                idempotency_key=idempotency_key,
                ttl_sec=ttl_sec,
                device_scope=scopes.get(str(node.node_id)),
            )
            acquired.append(node)
        return acquired
    except Exception:
        release_agent_leases_reverse(transport, acquired, run_id=run_id)
        raise
