"""Managed background polling for Study gate readiness (pure application orchestration)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from inferbench.domain.study import PendingGateKind, StudyStatus


def runtime_fingerprint_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class StudyGateWatcher:
    """Polls WAITING_GATE arms with bounded backoff and optional idle auto-resume."""

    def __init__(
        self, repo: Any, orchestrator: Any, *, resolve_target: Callable[[Any, Any], Any],
        probe_fingerprint: Callable[[str, Any], Any], interval_sec: float = 10.0, timeout_sec: float = 14400.0,
        stable_match_count: int = 2, max_backoff_sec: float = 300.0, event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_wake: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.repo = repo
        self.orchestrator = orchestrator
        self.resolve_target = resolve_target
        self.probe_fingerprint = probe_fingerprint
        self.interval_sec = max(0.01, float(interval_sec))
        self.timeout_sec = max(self.interval_sec, float(timeout_sec))
        self.stable_match_count = max(1, int(stable_match_count))
        self.max_backoff_sec = max(self.interval_sec, float(max_backoff_sec))
        self.event_callback = event_callback
        self._clock = clock
        self._on_wake = on_wake
        self._auto_resume: set[str] = set()
        self._paused: set[str] = set()
        self._first_seen: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._next_attempt: dict[str, float] = {}
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback is not None:
            self.event_callback(event, data)

    def set_auto_resume(self, study_id: str, enabled: bool) -> None:
        if enabled:
            self._auto_resume.add(study_id)
        else:
            self._auto_resume.discard(study_id)

    def resume_polling(self, study_id: str) -> None:
        self._paused.discard(study_id)
        self._next_attempt.pop(study_id, None)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="inferbench-study-gate-watcher", daemon=True)
        self._thread.start()

    def stop(self, *, join_timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
        self._thread = None

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                self._emit("study.gate.watcher_error", {"error": f"{type(exc).__name__}: {exc}"})
            self._stop.wait(self.interval_sec)

    def run_once(self) -> list[dict[str, Any]]:
        with self._run_lock:
            now = float(self._clock())
            rows = self.orchestrator.scan_waiting_gates()
            active_ids = {str(row.get("study_id") or "") for row in rows}
            self._paused.intersection_update(active_ids)
            for key in list(self._first_seen):
                if key not in active_ids:
                    self._first_seen.pop(key, None)
                    self._failures.pop(key, None)
                    self._next_attempt.pop(key, None)
                    self._auto_resume.discard(key)
            results: list[dict[str, Any]] = []
            for row in rows:
                study_id = str(row.get("study_id") or "")
                if not study_id or study_id in self._paused:
                    continue
                self._first_seen.setdefault(study_id, now)
                elapsed = now - self._first_seen[study_id]
                opened_at = str(row.get("gate_opened_at") or "")
                if opened_at:
                    try:
                        from datetime import datetime, timezone
                        ts = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                        wall_elapsed = (datetime.now(timezone.utc) - ts).total_seconds()
                        elapsed = max(elapsed, wall_elapsed)
                    except Exception:
                        pass
                if elapsed >= self.timeout_sec:
                    results.append(self._timeout(study_id, row))
                    continue
                if row.get("pending_gate_kind") != PendingGateKind.ARM_SWITCH.value:
                    results.append({"study_id": study_id, "status": "notification_only", "ready": False})
                    continue
                next_at = self._next_attempt.get(study_id, 0.0)
                if now < next_at:
                    continue
                results.append(self._poll_one(study_id, row, now))
            if self._on_wake is not None:
                for st in self.repo.list_studies(status=StudyStatus.RUNNING):
                    try:
                        b = self.repo.get_study(st.study_id)
                        if any(a.status.value == "PENDING" and str(a.service_id or "").strip() for a in b.arms):
                            self._on_wake(st.study_id, "lease_released")
                    except Exception:
                        pass
            return results

    def _timeout(self, study_id: str, row: Mapping[str, Any]) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if study.status == StudyStatus.WAITING_GATE:
            study = self.repo.transition_study(
                study_id, expected_version=study.resource_version, new_status=StudyStatus.FAILED,
                updates={"gate_token_hash": None},
            )
        self._emit("study.gate.timed_out", {"study_id": study_id, "pending_gate_kind": row.get("pending_gate_kind")})
        return {"study_id": study_id, "status": "timed_out", "ready": False, "resource_version": study.resource_version}

    def _probe_failed(self, study_id: str, now: float, message: str) -> dict[str, Any]:
        count = self._failures.get(study_id, 0) + 1
        self._failures[study_id] = count
        delay = min(self.max_backoff_sec, self.interval_sec * (2 ** (count - 1)))
        self._next_attempt[study_id] = now + delay
        self._emit("study.gate.poll_failed", {"study_id": study_id, "attempt": count, "retry_in_sec": delay, "error": message})
        return {"study_id": study_id, "status": "probe_failed", "ready": False, "attempt": count}

    def _poll_one(self, study_id: str, row: Mapping[str, Any], now: float) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        arm = bundle.find_arm(str(row.get("pending_target_id") or ""))
        if arm is None:
            return self._probe_failed(study_id, now, "pending arm is missing")
        try:
            target = self.resolve_target(bundle, arm)
        except Exception as exc:
            return self._probe_failed(study_id, now, f"target resolution failed: {type(exc).__name__}: {exc}")
        node_id = str(target.get("node_id") or "") if isinstance(target, Mapping) else str(target[0] if target else "")
        endpoint = str(target.get("endpoint") or "") if isinstance(target, Mapping) else str(target[1] if target else "")
        if not node_id or not endpoint:
            return self._probe_failed(study_id, now, "gate target has no node endpoint")
        try:
            observed = self.probe_fingerprint(endpoint, arm)
        except Exception as exc:
            return self._probe_failed(study_id, now, f"fingerprint probe failed: {type(exc).__name__}: {exc}")
        if observed is None or (isinstance(observed, Mapping) and observed.get("_reachable") is False):
            return self._probe_failed(study_id, now, "fingerprint probe unavailable")
        fingerprint = observed if isinstance(observed, str) else runtime_fingerprint_hash(observed)
        auto = (study_id in self._auto_resume) or bool(getattr(bundle.study, "auto_resume_if_idle", False))
        result = self.orchestrator.poll_gate_ready(study_id, node_id=node_id, current_fingerprint_hash=fingerprint, auto_resume_if_idle=auto)
        if result.get("reason") == "lease_conflict":
            if auto:
                self._paused.add(study_id)
                self._emit("study.gate.lease_conflict", {"study_id": study_id, "arm_id": arm.arm_id, "node_id": node_id})
            return {"study_id": study_id, "status": "lease_conflict", "ready": False}
        if result.get("ready") and result.get("auto_resumed"):
            self._auto_resume.discard(study_id)
            self._emit("study.gate.auto_resumed", {"study_id": study_id, "arm_id": arm.arm_id})
            if self._on_wake is not None:
                try:
                    self._on_wake(study_id, "gate_auto_resumed")
                except Exception:
                    pass
        elif result.get("ready"):
            self._emit("study.gate.ready_to_resume", {"study_id": study_id, "arm_id": arm.arm_id, "node_id": node_id})
        return {"study_id": study_id, **result}


__all__ = ["StudyGateWatcher", "runtime_fingerprint_hash"]
