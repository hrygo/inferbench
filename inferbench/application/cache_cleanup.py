"""Application service orchestrating manual and inter-stage inference engine cache cleanup."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from inferbench.domain.cache_cleanup import (
    CacheCleanupEndpointResult,
    CacheCleanupFailurePolicy,
    CacheCleanupPolicy,
    CacheCleanupStatus,
    CacheCleanupSummary,
    aggregate_cleanup_status,
)
from inferbench.domain.inference_service import InferenceService
from inferbench.domain.models import ErrorEnvelope, ErrorLayer, Lease, LoadMode, Node, StageSpec
from inferbench.domain.protocol import generate_id
from inferbench.domain.targeting import (
    normalize_endpoint_origin,
    validate_service_stage_target,
    validate_stage_target_urls,
)
from inferbench.ports.cache_cleanup import EngineCacheCleanerPort
from inferbench.ports.errors import LeaseConflictError
from inferbench.ports.services import InferenceServiceRepoPort
from inferbench.ports.storage import LeaseRepoPort, NodeRepoPort
from inferbench.ports.transport import NodeExecutionTransportPort, NodeTransportError

__all__ = ["CacheCleanupLeaseConflictError", "CacheCleanupService"]


class CacheCleanupLeaseConflictError(RuntimeError):
    """Raised when a manual cache cleanup targets a node/service held by an active lease."""

    def __init__(
        self,
        message: str,
        *,
        node_id: str = "",
        holder: str = "",
        run_id: str = "",
        expires_at: str = "",
    ) -> None:
        super().__init__(message)
        self.node_id = node_id
        self.holder = holder
        self.run_id = run_id
        self.expires_at = expires_at


def _is_lease_active(lease: Lease | None, now: datetime) -> bool:
    if lease is None or not str(lease.expires_at or "").strip():
        return False
    raw = str(lease.expires_at).strip().replace("Z", "+00:00")
    try:
        exp = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp > now


def _infer_service_engine(service: InferenceService) -> str:
    for member in service.members:
        eng = str(getattr(member, "engine", "") or "").strip().lower()
        if eng and eng != "unknown":
            return eng
    snap = service.discovered_snapshot if isinstance(service.discovered_snapshot, dict) else {}
    for key in ("engine", "framework"):
        val = str(snap.get(key) or "").strip().lower()
        if val and val != "unknown":
            return val
    return ""


def _infer_node_default_urls(node: Node, *, target_port: int | None = None, load_mode: LoadMode) -> tuple[str, ...]:
    host = "127.0.0.1" if load_mode == LoadMode.LOCAL_AGENT else (node.host_ip or node.hostname)
    if target_port is not None and int(target_port) > 0:
        return (f"http://{host}:{int(target_port)}",)
    ports: list[int] = []
    if node.capabilities is not None and node.capabilities.listening_ports:
        ports = [int(p) for p in node.capabilities.listening_ports if int(p) > 0]
    if not ports:
        ports = [8000]
    return tuple(f"http://{host}:{p}" for p in ports)


def _sleep_interruptible(
    cooldown_sec: int,
    *,
    abort_check: Callable[[], bool] | None = None,
    lease_lost_event: threading.Event | None = None,
) -> float:
    total = max(0, int(cooldown_sec))
    if total <= 0:
        return 0.0
    t0 = time.monotonic()
    deadline = t0 + float(total)
    while True:
        if abort_check is not None and abort_check():
            break
        if lease_lost_event is not None and lease_lost_event.is_set():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.2, remaining))
    return round(max(0.0, time.monotonic() - t0), 3)


def _parse_agent_results(
    payload: dict[str, Any],
    *,
    fallback_urls: Sequence[str],
    engine_hint: str,
) -> list[CacheCleanupEndpointResult]:
    raw_items = payload.get("results")
    if isinstance(raw_items, list) and raw_items:
        return [
            CacheCleanupEndpointResult.from_dict(item)
            for item in raw_items
            if isinstance(item, dict)
        ]
    return [
        CacheCleanupEndpointResult(
            target_url=str(u),
            engine=engine_hint or "unknown",
            status=CacheCleanupStatus.FAILED,
            error=ErrorEnvelope(
                layer=ErrorLayer.NODE_AGENT,
                code="AGENT_EMPTY_FLUSH_RESPONSE",
                message="Node Agent returned an empty cache cleanup payload.",
                retryable=True,
            ),
        )
        for u in fallback_urls
    ]


class CacheCleanupService:
    """Unified use case for manual and run-time inference engine cache cleanup."""

    def __init__(
        self,
        *,
        node_repo: NodeRepoPort,
        lease_repo: LeaseRepoPort | None = None,
        service_repo: InferenceServiceRepoPort | None = None,
        transport: NodeExecutionTransportPort | None = None,
        cleaner: EngineCacheCleanerPort | None = None,
    ) -> None:
        self._node_repo = node_repo
        self._lease_repo = lease_repo
        self._service_repo = service_repo
        self._transport = transport
        self._cleaner = cleaner

    @contextmanager
    def _hold_manual_flush_leases(
        self,
        node_ids: Sequence[str],
        *,
        policy: CacheCleanupPolicy,
        endpoint_count: int,
        holder: str = "manual_cache_cleanup",
    ) -> Iterator[None]:
        ordered_ids = sorted({str(n).strip() for n in node_ids if str(n).strip()})
        if self._lease_repo is None or not ordered_ids:
            yield
            return
        ttl_sec = max(
            30,
            min(600, int(math.ceil(policy.timeout_sec * max(1, endpoint_count) + policy.cooldown_sec + 30))),
        )
        flush_run_id = generate_id("flush")
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat(timespec="seconds")
        exp_iso = (now + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds")
        leases = [
            Lease(
                node_id=nid,
                run_id=flush_run_id,
                idempotency_key=flush_run_id,
                holder=holder,
                owner_name=holder,
                experiment_id="flush_cache",
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
            for nid in ordered_ids
        ]
        acquired_ids: list[str] = []
        acquire_atomic = getattr(self._lease_repo, "acquire_leases_atomic", None)
        try:
            if callable(acquire_atomic):
                acquire_atomic(leases)
                acquired_ids = list(ordered_ids)
            else:
                for lease in leases:
                    self._lease_repo.acquire_lease(lease)
                    acquired_ids.append(lease.node_id)
        except LeaseConflictError as exc:
            for nid in acquired_ids:
                try:
                    self._lease_repo.release_lease(nid, run_id=flush_run_id)
                except Exception:
                    pass
            conflict_node = ordered_ids[0]
            conflict_holder = ""
            conflict_run = ""
            conflict_exp = ""
            for nid in ordered_ids:
                existing = self._lease_repo.get_lease(nid)
                if _is_lease_active(existing, now):
                    assert existing is not None
                    conflict_node = nid
                    conflict_holder = existing.holder
                    conflict_run = existing.run_id
                    conflict_exp = existing.expires_at
                    break
            raise CacheCleanupLeaseConflictError(
                str(exc),
                node_id=conflict_node,
                holder=conflict_holder,
                run_id=conflict_run,
                expires_at=conflict_exp,
            ) from exc
        try:
            yield
        finally:
            for nid in acquired_ids:
                try:
                    self._lease_repo.release_lease(nid, run_id=flush_run_id)
                except Exception:
                    pass

    def _execute_targets(
        self,
        *,
        target_urls: tuple[str, ...],
        load_mode: LoadMode,
        nodes: Sequence[Node],
        engine_hint: str,
        policy: CacheCleanupPolicy,
    ) -> list[CacheCleanupEndpointResult]:
        if not target_urls:
            return []

        if load_mode == LoadMode.LOCAL_AGENT:
            if not nodes:
                raise ValueError("local_agent cache cleanup requires at least one registered target node")
            if self._transport is None:
                raise RuntimeError("NodeTransportPort is required for local_agent cache cleanup")
            if len(nodes) == 1:
                return self._flush_via_agent(
                    nodes[0],
                    target_urls=target_urls,
                    engine_hint=engine_hint,
                    policy=policy,
                )
            # Multi-node service: route each URL to its owning member node when host matches;
            # fall back to the primary node for shared/router URLs.
            by_node: dict[str, list[str]] = {n.node_id: [] for n in nodes}
            node_map = {n.node_id: n for n in nodes}
            for url in target_urls:
                origin = normalize_endpoint_origin(url)
                host = origin[1] if origin is not None else ""
                matched_id = ""
                for n in nodes:
                    if host and host in {str(n.host_ip).lower(), str(n.hostname).lower()}:
                        matched_id = n.node_id
                        break
                by_node[matched_id or nodes[0].node_id].append(url)
            results: list[CacheCleanupEndpointResult] = []
            for nid, urls in by_node.items():
                if not urls:
                    continue
                results.extend(
                    self._flush_via_agent(
                        node_map[nid],
                        target_urls=tuple(urls),
                        engine_hint=engine_hint,
                        policy=policy,
                    )
                )
            return results

        if self._cleaner is None:
            raise RuntimeError("EngineCacheCleanerPort is not configured on Control Plane")
        return self._cleaner.flush_targets(
            target_urls,
            engine_hint=engine_hint,
            verify_metrics=policy.verify_metrics,
            timeout_sec=policy.timeout_sec,
        )

    def _flush_via_agent(
        self,
        node: Node,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str,
        policy: CacheCleanupPolicy,
    ) -> list[CacheCleanupEndpointResult]:
        assert self._transport is not None
        try:
            resp = self._transport.flush_engine_cache(
                node,
                target_urls=target_urls,
                engine_hint=engine_hint,
                verify_metrics=policy.verify_metrics,
                timeout_sec=policy.timeout_sec,
            )
            return _parse_agent_results(resp, fallback_urls=target_urls, engine_hint=engine_hint)
        except NodeTransportError as exc:
            return [
                CacheCleanupEndpointResult(
                    target_url=str(u),
                    engine=engine_hint or "unknown",
                    status=CacheCleanupStatus.FAILED,
                    error=exc.envelope,
                )
                for u in target_urls
            ]
        except Exception as exc:
            env = ErrorEnvelope(
                layer=ErrorLayer.NODE_AGENT,
                code="AGENT_FLUSH_FAILED",
                message=f"Agent {node.node_id} cache cleanup error: {exc}",
                retryable=True,
                hint="Inspect inferbench-agent logs and endpoint reachability.",
            )
            return [
                CacheCleanupEndpointResult(
                    target_url=str(u),
                    engine=engine_hint or "unknown",
                    status=CacheCleanupStatus.FAILED,
                    error=env,
                )
                for u in target_urls
            ]

    def flush_for_service(
        self,
        service_id: str,
        *,
        target_urls: Sequence[str] = (),
        engine_hint: str = "",
        load_mode: str = "remote",
        policy: CacheCleanupPolicy | None = None,
        check_lease: bool = True,
    ) -> CacheCleanupSummary:
        if self._service_repo is None:
            raise RuntimeError("InferenceServiceRepoPort is not configured")
        svc = self._service_repo.get_service(service_id)
        if svc is None:
            raise KeyError(f"Service not found: {service_id}")
        member_ids = svc.member_node_ids()
        nodes = [n for nid in member_ids if (n := self._node_repo.get_node(nid)) is not None]
        mode = LoadMode(str(load_mode or LoadMode.REMOTE.value).strip().lower())
        if mode == LoadMode.LOCAL_AGENT and not nodes:
            raise ValueError(
                f"Service {service_id!r} has no registered member nodes for local_agent cache cleanup; "
                "use load_mode='remote'"
            )
        eff_urls = (
            tuple(str(u).strip() for u in target_urls if str(u).strip())
            if target_urls
            else svc.effective_entry_urls()
        )
        if not eff_urls:
            raise ValueError(f"Service {service_id!r} has no target URLs for cache cleanup")
        validate_service_stage_target(
            service=svc,
            locked_node_ids=set(member_ids),
            target_urls=eff_urls,
            stage_name=f"flush_cache:{service_id}",
        )
        eff_policy = policy or CacheCleanupPolicy()
        eff_engine = str(engine_hint or "").strip() or _infer_service_engine(svc)

        t0 = time.monotonic()
        lease_ctx = (
            self._hold_manual_flush_leases(
                member_ids,
                policy=eff_policy,
                endpoint_count=len(eff_urls),
            )
            if check_lease
            else None
        )
        if lease_ctx is not None:
            with lease_ctx:
                results = tuple(
                    self._execute_targets(
                        target_urls=eff_urls,
                        load_mode=mode,
                        nodes=nodes,
                        engine_hint=eff_engine,
                        policy=eff_policy,
                    )
                )
                status, overall_ok = aggregate_cleanup_status(results)
                cooldown_applied = (
                    _sleep_interruptible(eff_policy.cooldown_sec)
                    if overall_ok and eff_policy.cooldown_sec > 0
                    else 0.0
                )
        else:
            results = tuple(
                self._execute_targets(
                    target_urls=eff_urls,
                    load_mode=mode,
                    nodes=nodes,
                    engine_hint=eff_engine,
                    policy=eff_policy,
                )
            )
            status, overall_ok = aggregate_cleanup_status(results)
            cooldown_applied = (
                _sleep_interruptible(eff_policy.cooldown_sec)
                if overall_ok and eff_policy.cooldown_sec > 0
                else 0.0
            )
        return CacheCleanupSummary(
            trigger="manual_service",
            status=status,
            overall_ok=overall_ok,
            on_failure=eff_policy.on_failure,
            verify_metrics=eff_policy.verify_metrics,
            cold_verification_policy=eff_policy.cold_verification,
            cooldown_sec=eff_policy.cooldown_sec,
            cooldown_applied_sec=cooldown_applied,
            total_duration_sec=round(max(0.001, time.monotonic() - t0), 3),
            load_mode=mode.value,
            reason=f"service:{service_id}",
            results=results,
        )

    def flush_for_node(
        self,
        node_id: str,
        *,
        target_urls: Sequence[str] = (),
        target_port: int | None = None,
        engine_hint: str = "",
        load_mode: str = "remote",
        policy: CacheCleanupPolicy | None = None,
        check_lease: bool = True,
    ) -> CacheCleanupSummary:
        node = self._node_repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        mode = LoadMode(str(load_mode or LoadMode.REMOTE.value).strip().lower())
        eff_urls = (
            tuple(str(u).strip() for u in target_urls if str(u).strip())
            if target_urls
            else _infer_node_default_urls(node, target_port=target_port, load_mode=mode)
        )
        validate_stage_target_urls(
            node=node,
            load_mode=mode,
            target_urls=eff_urls,
            stage_name=f"flush_cache:{node_id}",
        )
        eff_policy = policy or CacheCleanupPolicy()

        t0 = time.monotonic()
        if check_lease:
            with self._hold_manual_flush_leases(
                (node.node_id,),
                policy=eff_policy,
                endpoint_count=len(eff_urls),
            ):
                results = tuple(
                    self._execute_targets(
                        target_urls=eff_urls,
                        load_mode=mode,
                        nodes=(node,),
                        engine_hint=str(engine_hint or "").strip(),
                        policy=eff_policy,
                    )
                )
                status, overall_ok = aggregate_cleanup_status(results)
                cooldown_applied = (
                    _sleep_interruptible(eff_policy.cooldown_sec)
                    if overall_ok and eff_policy.cooldown_sec > 0
                    else 0.0
                )
        else:
            results = tuple(
                self._execute_targets(
                    target_urls=eff_urls,
                    load_mode=mode,
                    nodes=(node,),
                    engine_hint=str(engine_hint or "").strip(),
                    policy=eff_policy,
                )
            )
            status, overall_ok = aggregate_cleanup_status(results)
            cooldown_applied = (
                _sleep_interruptible(eff_policy.cooldown_sec)
                if overall_ok and eff_policy.cooldown_sec > 0
                else 0.0
            )
        return CacheCleanupSummary(
            trigger="manual_node",
            status=status,
            overall_ok=overall_ok,
            on_failure=eff_policy.on_failure,
            verify_metrics=eff_policy.verify_metrics,
            cold_verification_policy=eff_policy.cold_verification,
            cooldown_sec=eff_policy.cooldown_sec,
            cooldown_applied_sec=cooldown_applied,
            total_duration_sec=round(max(0.001, time.monotonic() - t0), 3),
            load_mode=mode.value,
            reason=f"node:{node_id}",
            results=results,
        )

    def flush_for_stage(
        self,
        spec: StageSpec,
        *,
        nodes: Sequence[Node],
        trigger: str,
        policy: CacheCleanupPolicy,
        before_stage: str = "",
        after_stage: str = "",
        reason: str = "",
        abort_check: Callable[[], bool] | None = None,
        lease_lost_event: threading.Event | None = None,
    ) -> CacheCleanupSummary:
        """Run cache cleanup inside an active Run whose leases are already held."""
        extra = spec.extra_params or {}
        engine_hint = str(extra.get("cache_cleanup_engine_hint") or extra.get("inference_engine") or "").strip()
        if not engine_hint and spec.service_id and self._service_repo is not None:
            svc = self._service_repo.get_service(spec.service_id)
            if svc is not None:
                engine_hint = _infer_service_engine(svc)

        eff_urls = tuple(str(u).strip() for u in spec.target_urls if str(u).strip())
        if not eff_urls and nodes:
            raw_port = extra.get("target_port")
            port_val = int(raw_port) if raw_port is not None and str(raw_port).strip() else None
            eff_urls = _infer_node_default_urls(nodes[0], target_port=port_val, load_mode=spec.load_mode)

        t0 = time.monotonic()
        results = tuple(
            self._execute_targets(
                target_urls=eff_urls,
                load_mode=spec.load_mode,
                nodes=nodes,
                engine_hint=engine_hint,
                policy=policy,
            )
        )
        status, overall_ok = aggregate_cleanup_status(results)
        should_cool = policy.cooldown_sec > 0 and (
            overall_ok or policy.on_failure == CacheCleanupFailurePolicy.WARN_AND_CONTINUE
        )
        cooldown_applied = (
            _sleep_interruptible(
                policy.cooldown_sec,
                abort_check=abort_check,
                lease_lost_event=lease_lost_event,
            )
            if should_cool
            else 0.0
        )
        return CacheCleanupSummary(
            trigger=trigger,
            status=status,
            overall_ok=overall_ok,
            on_failure=policy.on_failure,
            verify_metrics=policy.verify_metrics,
            cold_verification_policy=policy.cold_verification,
            cooldown_sec=policy.cooldown_sec,
            cooldown_applied_sec=cooldown_applied,
            total_duration_sec=round(max(0.001, time.monotonic() - t0), 3),
            load_mode=spec.load_mode.value,
            before_stage=before_stage,
            after_stage=after_stage,
            seq_no=spec.seq_no,
            reason=reason,
            results=results,
        )
