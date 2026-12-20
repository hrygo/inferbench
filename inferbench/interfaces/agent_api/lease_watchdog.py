"""Node Agent lease manager and orphan benchmark process-group watchdog."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from inferbench.domain.models import Lease

logger = logging.getLogger(__name__)


@dataclass
class _ActiveJob:
    job_id: str
    run_id: str
    stop_fn: Callable[[], bool]


class AgentLeaseWatchdog:
    """Enforces exclusive node lease and auto-kills orphan local bench jobs on TTL expiry."""

    def __init__(self, node_id: str) -> None:
        self._node_id = node_id
        self._lock = threading.RLock()
        self._lease: Lease | None = None
        self._lease_deadline_mono: float = 0.0
        self._active_jobs: dict[str, _ActiveJob] = {}
        self._expiry_timer: threading.Timer | None = None

    def _cancel_timer_locked(self) -> None:
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
            self._expiry_timer = None

    def _schedule_timer_locked(self, run_id: str, delay_sec: float) -> None:
        self._cancel_timer_locked()
        timer = threading.Timer(max(0.0, delay_sec), self._timer_expire, args=(run_id,))
        timer.daemon = True
        self._expiry_timer = timer
        timer.start()

    def _timer_expire(self, run_id: str) -> None:
        jobs_to_stop: list[_ActiveJob] = []
        with self._lock:
            if self._lease is None or self._lease.run_id != run_id:
                return
            remaining = self._lease_deadline_mono - time.monotonic()
            if remaining > 0:
                self._schedule_timer_locked(run_id, remaining)
                return
            jobs_to_stop = self._clear_expired_locked(run_id)
        self._invoke_stops(jobs_to_stop)

    def _clear_expired_locked(self, run_id: str) -> list[_ActiveJob]:
        if self._lease is None or self._lease.run_id != run_id:
            return []
        jobs_to_stop = self._pop_jobs_for_run_locked(run_id)
        self._lease = None
        self._lease_deadline_mono = 0.0
        self._cancel_timer_locked()
        return jobs_to_stop

    def _reap_due_locked(self) -> list[_ActiveJob]:
        if self._lease is None or time.monotonic() < self._lease_deadline_mono:
            return []
        return self._clear_expired_locked(self._lease.run_id)

    def acquire(self, *, run_id: str, idempotency_key: str, holder: str, ttl_sec: int) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                if self._lease is not None and self._lease.run_id != run_id:
                    raise RuntimeError(f"Node {self._node_id} already leased by {self._lease.run_id}")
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
                self._lease = lease
                self._lease_deadline_mono = time.monotonic() + effective_ttl
                self._schedule_timer_locked(run_id, effective_ttl)
                return lease
        finally:
            self._invoke_stops(expired_jobs)

    def renew(self, *, run_id: str, ttl_sec: int) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                if self._lease is None or self._lease.run_id != run_id:
                    raise KeyError(f"No active lease for run {run_id}")
                effective_ttl = max(5, int(ttl_sec))
                now_utc = datetime.now(timezone.utc)
                lease = Lease(
                    node_id=self._node_id,
                    run_id=run_id,
                    idempotency_key=self._lease.idempotency_key,
                    holder=self._lease.holder,
                    acquired_at=now_utc.isoformat(timespec="seconds"),
                    expires_at=(now_utc + timedelta(seconds=effective_ttl)).isoformat(timespec="seconds"),
                )
                self._lease = lease
                self._lease_deadline_mono = time.monotonic() + effective_ttl
                self._schedule_timer_locked(run_id, effective_ttl)
                return lease
        finally:
            self._invoke_stops(expired_jobs)

    def release(self, *, run_id: str) -> bool:
        jobs_to_stop: list[_ActiveJob] = []
        with self._lock:
            if self._lease is None or self._lease.run_id != run_id:
                return False
            jobs_to_stop = self._pop_jobs_for_run_locked(run_id)
            self._lease = None
            self._lease_deadline_mono = 0.0
            self._cancel_timer_locked()
        self._invoke_stops(jobs_to_stop)
        return True

    def current_lease(self) -> Lease | None:
        expired_jobs: list[_ActiveJob] = []
        with self._lock:
            expired_jobs = self._reap_due_locked()
            lease = self._lease
        self._invoke_stops(expired_jobs)
        return lease

    def require_active(self, *, run_id: str) -> Lease:
        expired_jobs: list[_ActiveJob] = []
        try:
            with self._lock:
                expired_jobs = self._reap_due_locked()
                if self._lease is None or self._lease.run_id != run_id:
                    raise RuntimeError(f"Node {self._node_id} has no active lease for run {run_id}")
                return self._lease
        finally:
            self._invoke_stops(expired_jobs)

    def register_job(self, *, job_id: str, run_id: str, stop_fn: Callable[[], bool]) -> None:
        with self._lock:
            self._active_jobs[job_id] = _ActiveJob(job_id=job_id, run_id=run_id, stop_fn=stop_fn)

    def unregister_job(self, job_id: str) -> None:
        with self._lock:
            self._active_jobs.pop(job_id, None)

    def reap_if_expired(self) -> list[str]:
        """Kill any orphan jobs if the active lease has expired."""
        with self._lock:
            jobs_to_stop = self._reap_due_locked()
        return self._invoke_stops(jobs_to_stop)

    def shutdown(self) -> list[str]:
        """Cancel timers and stop all active jobs cleanly outside the lock."""
        with self._lock:
            self._cancel_timer_locked()
            self._lease = None
            self._lease_deadline_mono = 0.0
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
