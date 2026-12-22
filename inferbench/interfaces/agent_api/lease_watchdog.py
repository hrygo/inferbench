"""Node Agent lease manager and orphan benchmark process-group watchdog.

Supports both whole-node exclusive leases (``device_scope=None``) and concurrent
disjoint ``device_scope`` leases on the same physical node.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from inferbench.domain.inference_service import LeaseScope
from inferbench.domain.models import Lease

logger = logging.getLogger(__name__)


@dataclass
class _ActiveJob:
    job_id: str
    run_id: str
    stop_fn: Callable[[], bool]


@dataclass
class _LeaseEntry:
    lease: Lease
    device_scope: tuple[int, ...] | None
    deadline_mono: float
    timer: threading.Timer | None = None


class AgentLeaseWatchdog:
    """Enforces node/device-scoped leases and auto-kills orphan local bench jobs on TTL expiry."""

    def __init__(self, node_id: str) -> None:
        self._node_id = node_id
        self._lock = threading.RLock()
        self._leases: dict[str, _LeaseEntry] = {}
        self._active_jobs: dict[str, _ActiveJob] = {}

    @property
    def _lease_deadline_mono(self) -> float:
        with self._lock:
            first = next(iter(self._leases.values()), None)
            return first.deadline_mono if first is not None else 0.0

    @_lease_deadline_mono.setter
    def _lease_deadline_mono(self, value: float) -> None:
        with self._lock:
            for entry in self._leases.values():
                entry.deadline_mono = float(value)

    @staticmethod
    def _cancel_entry_timer(entry: _LeaseEntry) -> None:
        if entry.timer is not None:
            entry.timer.cancel()
            entry.timer = None

    def _schedule_timer_locked(self, run_id: str, delay_sec: float) -> None:
        entry = self._leases.get(run_id)
        if entry is None:
            return
        self._cancel_entry_timer(entry)
        timer = threading.Timer(max(0.0, delay_sec), self._timer_expire, args=(run_id,))
        timer.daemon = True
        entry.timer = timer
        timer.start()

    def _timer_expire(self, run_id: str) -> None:
        jobs_to_stop: list[_ActiveJob] = []
        with self._lock:
            entry = self._leases.get(run_id)
            if entry is None:
                return
            remaining = entry.deadline_mono - time.monotonic()
            if remaining > 0:
                self._schedule_timer_locked(run_id, remaining)
                return
            jobs_to_stop = self._clear_expired_locked(run_id)
        self._invoke_stops(jobs_to_stop)

    def _clear_expired_locked(self, run_id: str) -> list[_ActiveJob]:
        entry = self._leases.pop(run_id, None)
        if entry is None:
            return []
        self._cancel_entry_timer(entry)
        return self._pop_jobs_for_run_locked(run_id)

    def _reap_due_locked(self) -> list[_ActiveJob]:
        now_mono = time.monotonic()
        expired_runs = [rid for rid, entry in self._leases.items() if now_mono >= entry.deadline_mono]
        jobs_to_stop: list[_ActiveJob] = []
        for rid in expired_runs:
            jobs_to_stop.extend(self._clear_expired_locked(rid))
        return jobs_to_stop

    def acquire(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        holder: str,
        ttl_sec: int,
        device_scope: tuple[int, ...] | None = None,
    ) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        norm_scope = (
            tuple(sorted({int(x) for x in device_scope}))
            if device_scope is not None
            else None
        )
        req_scope = LeaseScope(node_id=self._node_id, device_scope=norm_scope, run_id=run_id)
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                for existing_rid, entry in self._leases.items():
                    if existing_rid == run_id:
                        continue
                    existing_scope = LeaseScope(
                        node_id=self._node_id,
                        device_scope=entry.device_scope,
                        run_id=existing_rid,
                    )
                    if req_scope.conflicts_with(existing_scope):
                        raise RuntimeError(
                            f"Node {self._node_id} already leased by {existing_rid} "
                            f"(scope={entry.device_scope if entry.device_scope is not None else 'exclusive'})"
                        )
                effective_ttl = max(5, int(ttl_sec))
                now_utc = datetime.now(timezone.utc)
                exp_utc = now_utc + timedelta(seconds=effective_ttl)
                lease = Lease(
                    node_id=self._node_id,
                    run_id=run_id,
                    idempotency_key=idempotency_key,
                    holder=holder,
                    acquired_at=now_utc.isoformat(timespec="seconds"),
                    expires_at=exp_utc.isoformat(timespec="seconds"),
                )
                prev = self._leases.get(run_id)
                if prev is not None:
                    self._cancel_entry_timer(prev)
                self._leases[run_id] = _LeaseEntry(
                    lease=lease,
                    device_scope=norm_scope,
                    deadline_mono=time.monotonic() + effective_ttl,
                )
                self._schedule_timer_locked(run_id, effective_ttl)
                return lease
        finally:
            self._invoke_stops(expired_jobs)

    def renew(self, *, run_id: str, ttl_sec: int) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                entry = self._leases.get(run_id)
                if entry is None:
                    raise KeyError(f"No active lease for run {run_id}")
                effective_ttl = max(5, int(ttl_sec))
                now_utc = datetime.now(timezone.utc)
                lease = Lease(
                    node_id=self._node_id,
                    run_id=run_id,
                    idempotency_key=entry.lease.idempotency_key,
                    holder=entry.lease.holder,
                    acquired_at=now_utc.isoformat(timespec="seconds"),
                    expires_at=(now_utc + timedelta(seconds=effective_ttl)).isoformat(timespec="seconds"),
                )
                entry.lease = lease
                entry.deadline_mono = time.monotonic() + effective_ttl
                self._schedule_timer_locked(run_id, effective_ttl)
                return lease
        finally:
            self._invoke_stops(expired_jobs)

    def release(self, *, run_id: str) -> bool:
        jobs_to_stop: list[_ActiveJob] = []
        with self._lock:
            entry = self._leases.pop(run_id, None)
            if entry is None:
                return False
            self._cancel_entry_timer(entry)
            jobs_to_stop = self._pop_jobs_for_run_locked(run_id)
        self._invoke_stops(jobs_to_stop)
        return True

    def current_lease(self) -> Lease | None:
        expired_jobs: list[_ActiveJob] = []
        with self._lock:
            expired_jobs = self._reap_due_locked()
            first = next(iter(self._leases.values()), None)
            lease = first.lease if first is not None else None
        self._invoke_stops(expired_jobs)
        return lease

    def active_leases(self) -> list[dict[str, object]]:
        expired_jobs: list[_ActiveJob] = []
        with self._lock:
            expired_jobs = self._reap_due_locked()
            out = [
                {
                    **entry.lease.to_dict(),
                    "device_scope": list(entry.device_scope) if entry.device_scope is not None else None,
                }
                for entry in self._leases.values()
            ]
        self._invoke_stops(expired_jobs)
        return out

    def require_active(self, *, run_id: str) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                entry = self._leases.get(run_id)
                if entry is None:
                    raise RuntimeError(f"Node {self._node_id} has no active lease for run {run_id}")
                return entry.lease
        finally:
            self._invoke_stops(expired_jobs)

    def register_job(self, *, job_id: str, run_id: str, stop_fn: Callable[[], bool]) -> None:
        with self._lock:
            self._active_jobs[job_id] = _ActiveJob(job_id=job_id, run_id=run_id, stop_fn=stop_fn)

    def unregister_job(self, job_id: str) -> None:
        with self._lock:
            self._active_jobs.pop(job_id, None)

    def reap_if_expired(self) -> list[str]:
        """Kill any orphan jobs whose lease has expired."""
        with self._lock:
            jobs_to_stop = self._reap_due_locked()
        return self._invoke_stops(jobs_to_stop)

    def shutdown(self) -> list[str]:
        """Cancel timers and stop all active jobs cleanly outside the lock."""
        with self._lock:
            for entry in self._leases.values():
                self._cancel_entry_timer(entry)
            self._leases.clear()
            jobs_to_stop = list(self._active_jobs.values())
            self._active_jobs.clear()
        return self._invoke_stops(jobs_to_stop)

    def _pop_jobs_for_run_locked(self, run_id: str) -> list[_ActiveJob]:
        matched: list[_ActiveJob] = []
        for jid, job in list(self._active_jobs.items()):
            if job.run_id == run_id:
                matched.append(self._active_jobs.pop(jid))
        return matched

    @staticmethod
    def _invoke_stops(jobs: list[_ActiveJob]) -> list[str]:
        killed: list[str] = []
        for job in jobs:
            try:
                job.stop_fn()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.warning("Failed to stop leased job %s: %s", job.job_id, exc)
            finally:
                killed.append(job.job_id)
        return killed
