"""Unidirectional Study scheduler facade: conflict-aware dispatch, replicates, waves and crash recovery."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    ArmVerdict,
    HardwareAlignmentMode,
    PendingGateKind,
    StudyArm,
    StudyBundle,
    StudyStatus,
    TrackStatus,
    WaveStatus,
    compute_projected_arm_fingerprint,
    utc_now,
)
from inferbench.ports.errors import LeaseConflictError, NodeDrainingError, OptimisticLockError

_CAS_BACKOFFS = (0.05, 0.1, 0.2)
_DISPATCHABLE_ARM_STATUSES = frozenset({ArmStatus.PENDING, ArmStatus.SWITCHING})
_IN_FLIGHT_ARM_STATUSES = frozenset({ArmStatus.PREFLIGHT, ArmStatus.EXECUTING})
_TERMINAL_ARM_STATUSES = frozenset({ArmStatus.COMPLETED, ArmStatus.FAILED, ArmStatus.SKIPPED, ArmStatus.ABORTED})


def compute_paused_reason(bundle: StudyBundle) -> str:
    """Derive non-persisted pause reason when a control baseline arm failed or was disqualified."""
    if bundle.study.status != StudyStatus.RUNNING:
        return ""
    for arm in bundle.arms:
        if arm.role == ArmRole.CONTROL and (
            arm.status == ArmStatus.FAILED or arm.verdict == ArmVerdict.DISQUALIFIED
        ):
            return "control_failed"
    return ""


class StudyScheduler:
    """Single idempotent facade advancing Study lifecycle outside per-study RLock network I/O."""

    def __init__(
        self,
        repo: Any,
        *,
        orchestrator: Any,
        runner: Any | None = None,
        study_service: Any | None = None,
        wave_promoter: Any | None = None,
        service_registry: Any | None = None,
        is_node_busy: Callable[[str], bool] | None = None,
        has_device_scoped_leases: bool = False,
        target_resolver: Callable[[StudyBundle, StudyArm], tuple[str, str] | None] | None = None,
        list_jobs: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        spawn_worker: Callable[[Callable[[], None], str], Any] | None = None,
    ) -> None:
        self.repo = repo
        self.orchestrator = orchestrator
        self.runner = runner
        self.study_service = study_service
        self.wave_promoter = wave_promoter
        self.service_registry = service_registry
        self.is_node_busy = is_node_busy or (lambda _node: False)
        self.has_device_scoped_leases = bool(has_device_scoped_leases)
        self.target_resolver = target_resolver
        self._list_jobs = list_jobs
        self.event_callback = event_callback
        self._spawn_worker = spawn_worker or self._default_spawn_worker
        self._study_locks_guard = threading.Lock()
        self._study_locks: dict[str, threading.RLock] = {}
        self._dispatching_arms: set[tuple[str, str]] = set()

    @staticmethod
    def _default_spawn_worker(fn: Callable[[], None], name: str) -> None:
        threading.Thread(target=fn, name=name, daemon=True).start()

    def _lock_for(self, study_id: str) -> threading.RLock:
        with self._study_locks_guard:
            lock = self._study_locks.get(study_id)
            if lock is None:
                lock = threading.RLock()
                self._study_locks[study_id] = lock
            return lock

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback is not None:
            try:
                self.event_callback(event, data)
            except Exception:
                pass

    def _cas_retry(self, fn: Callable[[], Any]) -> Any:
        last: Exception | None = None
        for delay in (*_CAS_BACKOFFS, None):
            try:
                return fn()
            except OptimisticLockError as exc:
                last = exc
                if delay is None:
                    raise
                time.sleep(delay)
        raise last or OptimisticLockError("study resource_version mismatch")

    def resolve_arm_resource_keys(self, arm: StudyArm) -> set[tuple[str, str]]:
        """Return physical resource lock keys for an arm, degrading to whole-node when unscoped."""
        service_id = str(arm.service_id or "").strip()
        if not service_id or self.service_registry is None:
            return set()
        try:
            svc = self.service_registry.get_service(service_id)
        except Exception:
            return set()
        keys: set[tuple[str, str]] = set()
        members = list(svc.get("members") or [])
        if members and self.has_device_scoped_leases:
            for member in members:
                if not isinstance(member, Mapping):
                    continue
                node_id = str(member.get("node_id") or "").strip()
                if not node_id:
                    continue
                dev_indices = member.get("device_indices") or []
                if dev_indices:
                    for idx in dev_indices:
                        keys.add((node_id, str(idx)))
                else:
                    keys.add((node_id, "*"))
        if not keys:
            for node_id in svc.get("member_node_ids") or []:
                nid = str(node_id).strip()
                if nid:
                    keys.add((nid, "*"))
        return keys

    @staticmethod
    def _keys_conflict(a: set[tuple[str, str]], b: set[tuple[str, str]]) -> bool:
        for na, da in a:
            for nb, db in b:
                if na == nb and (da == "*" or db == "*" or da == db):
                    return True
        return False

    def _active_wave_and_arms(self, bundle: StudyBundle) -> tuple[Any | None, Any | None, list[StudyArm]]:
        track_by_id = {t.track_id: t for t in bundle.tracks}
        waves = sorted(
            bundle.waves,
            key=lambda w: (
                getattr(track_by_id.get(w.track_id), "seq_no", 999),
                int(w.wave_no or 1),
            ),
        )
        for wave in waves:
            if wave.status in (WaveStatus.COMPLETED, WaveStatus.SKIPPED, WaveStatus.ABORTED, WaveStatus.FAILED):
                continue
            wave_arms = [a for a in bundle.arms if a.wave_id == wave.wave_id]
            if not wave_arms and wave.status == WaveStatus.PROPOSED:
                continue
            return track_by_id.get(wave.track_id), wave, wave_arms
        return None, None, []

    def confirm_and_start(
        self,
        study_id: str,
        *,
        expected_version: int,
        switch_mode_override: str | None = None,
        auto_resume_if_idle: bool = False,
        actor: str = "human",
        lease_ttl_sec: int | None = None,
    ) -> dict[str, Any]:
        with self._lock_for(study_id):
            bundle = self.repo.get_study(study_id)
            study = bundle.study
            from_status = study.status.value
            pending_gate_kind = study.pending_gate_kind.value
            if study.status == StudyStatus.RUNNING:
                if study.resource_version != expected_version:
                    raise OptimisticLockError("study resource_version mismatch")
                return {"study": study.to_dict(), "resource_version": study.resource_version, "status": "RUNNING"}
            updates: dict[str, Any] = {}
            if bool(auto_resume_if_idle) != bool(getattr(study, "auto_resume_if_idle", False)):
                updates["auto_resume_if_idle"] = bool(auto_resume_if_idle)
            if switch_mode_override:
                updates["default_switch_mode"] = switch_mode_override
            if updates:
                study = self.repo.update_study(study_id, expected_version=expected_version, updates=updates)
            elif study.resource_version != expected_version:
                raise OptimisticLockError("study resource_version mismatch")
            if study.status == StudyStatus.DRAFT:
                study = self.repo.transition_study(
                    study_id, expected_version=study.resource_version, new_status=StudyStatus.PREFLIGHT
                )
            if study.status == StudyStatus.PREFLIGHT:
                study = self.repo.transition_study(
                    study_id, expected_version=study.resource_version, new_status=StudyStatus.RUNNING
                )
            else:
                raise ValueError("confirm requires a DRAFT/PREFLIGHT study")
            self._emit(
                "study.status_changed",
                {
                    "study_id": study_id,
                    "from_status": from_status,
                    "pending_gate_kind": pending_gate_kind,
                    "to_status": "RUNNING",
                    "resource_version": study.resource_version,
                    "actor": actor,
                    "lease_ttl_sec": lease_ttl_sec,
                },
            )
        self.advance_study(study_id, trigger="confirm")
        latest = self.repo.get_study(study_id).study
        return {"study": latest.to_dict(), "resource_version": latest.resource_version, "status": latest.status.value}

    def resume_and_advance(self, study_id: str, **kwargs: Any) -> Any:
        study = self.orchestrator.resume(study_id, **kwargs)
        self.advance_study(study_id, trigger="resume")
        return self.repo.get_study(study_id).study if study is not None else None

    def retry_and_advance(self, study_id: str, arm_ref: str, *, expected_version: int, actor_name: str = "human") -> dict[str, Any]:
        result = self.orchestrator.retry_arm(study_id, arm_ref, expected_version=expected_version, actor_name=actor_name)
        if hasattr(self.repo, "complete_arm_run"):
            arm_dict = result.get("arm") if isinstance(result, Mapping) else None
            target_arm_id = str((arm_dict or {}).get("arm_id") or "")
            if target_arm_id:
                with self._lock_for(study_id):
                    bundle = self.repo.get_study(study_id)
                    stale = [
                        r.run_id for r in bundle.arm_runs_for(target_arm_id)
                        if r.is_active and r.status == "RUNNING"
                    ]
                    for rid in stale:
                        try:
                            self._cas_retry(
                                lambda _rid=rid, _aid=target_arm_id: self.repo.complete_arm_run(
                                    study_id,
                                    _aid,
                                    _rid,
                                    expected_study_version=self.repo.get_study(study_id).study.resource_version,
                                    run_status="FAILED",
                                    run_summary_meta={"reason": "superseded_by_retry"},
                                )
                            )
                        except ValueError:
                            continue
        self.advance_study(study_id, trigger="retry")
        return result

    def skip_and_advance(self, study_id: str, arm_ref: str, *, expected_version: int, reason: str = "", actor_name: str = "human") -> dict[str, Any]:
        result = self.orchestrator.skip_arm(study_id, arm_ref, expected_version=expected_version, reason=reason, actor_name=actor_name)
        self.advance_study(study_id, trigger="skip")
        return result

    def _service_already_ran(self, bundle: StudyBundle, arm: StudyArm) -> bool:
        if not arm.service_id:
            return False
        for other in bundle.arms:
            if other.arm_id == arm.arm_id or other.service_id != arm.service_id:
                continue
            if other.status in (ArmStatus.COMPLETED, ArmStatus.FAILED, ArmStatus.PREFLIGHT, ArmStatus.EXECUTING):
                return True
            if any(r.run_kind == "primary" for r in bundle.arm_runs_for(other.arm_id)):
                return True
        return False

    def _next_pending_replicate(self, bundle: StudyBundle, arm: StudyArm) -> int | None:
        target_reps = max(1, int(bundle.study.suite_spec.replicates or 1))
        done_reps = {
            int(r.replicate_idx)
            for r in bundle.arm_runs_for(arm.arm_id)
            if r.run_kind in ("primary", "retry") and r.status == "COMPLETED"
        }
        active_reps = {
            int(r.replicate_idx)
            for r in bundle.arm_runs_for(arm.arm_id)
            if r.run_kind in ("primary", "retry") and r.is_active
        }
        if active_reps:
            return None
        for idx in range(1, target_reps + 1):
            if idx not in done_reps and idx not in active_reps:
                return idx
        return None

    def advance_study(self, study_id: str, *, trigger: str = "event") -> dict[str, Any]:
        """Claim ready arms inside per-study RLock and dispatch preflight/runs outside the lock."""
        claims: list[tuple[str, int, bool]] = []  # (arm_id, replicate_idx, needs_preflight)
        gate_target: tuple[str, int] | None = None
        finalize_to_analyzing = False

        with self._lock_for(study_id):
            bundle = self.repo.get_study(study_id)
            study = bundle.study
            if study.status != StudyStatus.RUNNING:
                return {"study_id": study_id, "status": study.status.value, "trigger": trigger, "claimed": []}

            # Backwards compatibility: synthetic/manual-handoff studies whose arms have no service_id
            # are never auto-dispatched or mutated by the scheduler.
            if not any(bool(str(a.service_id or "").strip()) for a in bundle.arms):
                return {"study_id": study_id, "status": study.status.value, "trigger": trigger, "claimed": [], "skipped": "no_bound_service"}

            if compute_paused_reason(bundle) == "control_failed":
                self._emit("study.paused", {"study_id": study_id, "paused_reason": "control_failed", "trigger": trigger})
                return {"study_id": study_id, "status": study.status.value, "paused_reason": "control_failed", "claimed": []}

            # Check if any EXECUTING arm needs its next replicate dispatched.
            for arm in bundle.arms:
                if (
                    arm.status == ArmStatus.EXECUTING
                    and str(arm.service_id or "").strip()
                    and (study_id, arm.arm_id) not in self._dispatching_arms
                ):
                    next_rep = self._next_pending_replicate(bundle, arm)
                    if next_rep is not None:
                        self._dispatching_arms.add((study_id, arm.arm_id))
                        claims.append((arm.arm_id, next_rep, False))

            track, wave, wave_arms = self._active_wave_and_arms(bundle)
            if wave is None:
                has_finals = any(t.track_kind == "finals" for t in bundle.tracks)
                finals_done = any(t.track_kind == "finals" and t.status in (TrackStatus.COMPLETED, TrackStatus.SKIPPED) for t in bundle.tracks)
                if study.topology_mode.value == "multi_track_tournament" and has_finals and not finals_done:
                    finals_track = next(t for t in bundle.tracks if t.track_kind == "finals")
                    self._cas_retry(
                        lambda: self.repo.transition_study(
                            study_id,
                            expected_version=self.repo.get_study(study_id).study.resource_version,
                            new_status=StudyStatus.WAITING_GATE,
                            pending_gate_kind=PendingGateKind.TRACK_WINNER,
                            pending_target_id=finals_track.track_id,
                        )
                    )
                    return {"study_id": study_id, "status": "WAITING_GATE", "pending_gate_kind": "track_winner"}
                finalize_to_analyzing = True
            else:
                if wave_arms and all(a.status in _TERMINAL_ARM_STATUSES for a in wave_arms):
                    def _close_wave() -> None:
                        cur = self.repo.get_study(study_id)
                        cur_wave = next((w for w in cur.waves if w.wave_id == wave.wave_id), None)
                        if cur_wave is not None and cur_wave.status not in (WaveStatus.COMPLETED, WaveStatus.SKIPPED, WaveStatus.ABORTED, WaveStatus.FAILED):
                            self.repo.update_wave(study_id, wave.wave_id, expected_study_version=cur.study.resource_version, updates={"status": WaveStatus.COMPLETED})
                        if track is not None and track.track_kind == "exploration":
                            track_waves = [w for w in self.repo.get_study(study_id).waves if w.track_id == track.track_id]
                            if all(w.status in (WaveStatus.COMPLETED, WaveStatus.SKIPPED, WaveStatus.ABORTED, WaveStatus.FAILED) for w in track_waves):
                                cur2 = self.repo.get_study(study_id)
                                self.repo.update_track(study_id, track.track_id, expected_study_version=cur2.study.resource_version, updates={"status": TrackStatus.COMPLETED})

                    self._cas_retry(_close_wave)
                    if self.wave_promoter is not None and wave.spawn_rules:
                        try:
                            promo = self.wave_promoter.evaluate_and_propose(study_id, wave.wave_id)
                            if isinstance(promo, Mapping) and promo.get("proposed"):
                                return {"study_id": study_id, "status": "WAITING_GATE", "trigger": trigger, "wave_promoted": True}
                        except Exception:
                            pass
                    # Re-enter once to advance to next wave or completion.
                    return self.advance_study(study_id, trigger="wave_completed")

                # Collect resource keys currently held by in-flight arms.
                in_flight_keys: list[set[tuple[str, str]]] = []
                for a in bundle.arms:
                    if a.status in _IN_FLIGHT_ARM_STATUSES:
                        in_flight_keys.append(self.resolve_arm_resource_keys(a))

                strict_serial = study.hardware_alignment == HardwareAlignmentMode.SAME_HOST_SERIAL or (
                    track is not None and track.track_kind == "finals"
                    and study.hardware_alignment == HardwareAlignmentMode.PARALLEL_EXPLORE_SERIAL_FINALS
                )
                candidates = sorted(
                    [a for a in wave_arms if a.status in _DISPATCHABLE_ARM_STATUSES and str(a.service_id or "").strip()],
                    key=lambda a: (0 if a.role == ArmRole.CONTROL else 1, int(a.seq_no or 1)),
                )
                # Ensure control arm runs first if not yet completed.
                control_unfinished = any(
                    a.role == ArmRole.CONTROL and a.status not in _TERMINAL_ARM_STATUSES for a in wave_arms
                )
                for arm in candidates:
                    if control_unfinished and arm.role != ArmRole.CONTROL and strict_serial:
                        continue
                    if strict_serial and (in_flight_keys or claims):
                        break
                    if arm.status == ArmStatus.PENDING and self._service_already_ran(bundle, arm):
                        gate_target = (arm.arm_id, self.repo.get_study(study_id).study.resource_version)
                        break
                    arm_keys = self.resolve_arm_resource_keys(arm)
                    if arm_keys and any(self._keys_conflict(arm_keys, held) for held in in_flight_keys):
                        continue
                    if arm_keys and any(self.is_node_busy(nid) for nid, _ in arm_keys):
                        continue
                    if (study_id, arm.arm_id) in self._dispatching_arms:
                        continue
                    # Atomic claim inside lock -> release lock before network I/O.
                    def _claim(target_arm_id: str = arm.arm_id) -> None:
                        cur = self.repo.get_study(study_id)
                        cur_arm = cur.find_arm(target_arm_id)
                        if cur_arm is None or cur_arm.status not in _DISPATCHABLE_ARM_STATUSES:
                            return
                        if cur_arm.status == ArmStatus.PENDING and wave.status in (WaveStatus.DRAFT, WaveStatus.PROPOSED):
                            self.repo.update_wave(study_id, wave.wave_id, expected_study_version=cur.study.resource_version, updates={"status": WaveStatus.RUNNING})
                            cur = self.repo.get_study(study_id)
                        if track is not None and track.status == TrackStatus.DRAFT:
                            self.repo.update_track(study_id, track.track_id, expected_study_version=cur.study.resource_version, updates={"status": TrackStatus.RUNNING})
                            cur = self.repo.get_study(study_id)
                        self.repo.update_arm(
                            study_id,
                            target_arm_id,
                            expected_study_version=cur.study.resource_version,
                            updates={"status": ArmStatus.PREFLIGHT},
                        )

                    self._cas_retry(_claim)
                    in_flight_keys.append(arm_keys)
                    self._dispatching_arms.add((study_id, arm.arm_id))
                    next_rep = self._next_pending_replicate(bundle, arm) or 1
                    claims.append((arm.arm_id, next_rep, True))
                    if strict_serial:
                        break

        # Outside study_id lock: open arm_switch gate, launch workers, or finalize to ANALYZING -> COMPLETED.
        if gate_target is not None:
            arm_id, ver = gate_target
            bundle = self.repo.get_study(study_id)
            arm = bundle.find_arm(arm_id)
            fp_hash = ""
            if arm is not None:
                fp_hash = compute_projected_arm_fingerprint(
                    arm.effective_server_info or {}, arm, model_id=str((arm.cli_params or {}).get("model") or ""), engine=arm.engine
                )
            self.orchestrator.wait_at_arm_gate(
                study_id, arm_id, expected_version=ver, fingerprint_hash=fp_hash, auto_resume_if_idle=bundle.study.auto_resume_if_idle
            )
            return {"study_id": study_id, "status": "WAITING_GATE", "pending_target_id": arm_id, "trigger": trigger}

        if finalize_to_analyzing:
            self._finalize_study(study_id)
            return {"study_id": study_id, "status": self.repo.get_study(study_id).study.status.value, "trigger": trigger}

        for arm_id, rep_idx, needs_preflight in claims:
            self._spawn_worker(
                lambda aid=arm_id, ridx=rep_idx, np=needs_preflight: self._dispatch_claimed_arm(study_id, aid, ridx, needs_preflight=np),
                f"study-sched-{study_id}-{arm_id}-r{rep_idx}",
            )
        return {"study_id": study_id, "trigger": trigger, "claimed": [c[0] for c in claims]}

    def _dispatch_claimed_arm(self, study_id: str, arm_id: str, replicate_idx: int, *, needs_preflight: bool) -> None:
        try:
            bundle = self.repo.get_study(study_id)
            arm = bundle.find_arm(arm_id)
            if arm is None:
                return
            if needs_preflight:
                target = self.target_resolver(bundle, arm) if self.target_resolver else None
                node_ids = [target[0]] if target and target[0] else []
                endpoint = target[1] if target and target[1] else ""
                pf = self.orchestrator.preflight_arm(
                    study_id, arm_id, node_ids=node_ids, endpoint=endpoint, dry_run=False,
                    atoms=bundle.study.suite_spec.atoms, dispatch=False,
                )
                if not pf.get("passed"):
                    self._emit("study.arm.blocked", {"study_id": study_id, "arm_id": arm_id, "checks": pf.get("checks", [])})
                    return
                self._cas_retry(
                    lambda: self.repo.update_arm(
                        study_id, arm_id,
                        expected_study_version=self.repo.get_study(study_id).study.resource_version,
                        updates={"status": ArmStatus.EXECUTING, "started_at": arm.started_at or utc_now()},
                    )
                )
            if self.runner is None:
                raise RuntimeError("no Study arm runner configured")
            cur_arm = self.repo.get_study(study_id).find_arm(arm_id)
            if cur_arm is None or cur_arm.status != ArmStatus.EXECUTING:
                return
            try:
                self.runner.launch(cur_arm, replicate_idx=replicate_idx)
            except TypeError:
                self.runner(cur_arm)
        except (LeaseConflictError, NodeDrainingError):
            self._cas_retry(
                lambda: self.repo.update_arm(
                    study_id, arm_id,
                    expected_study_version=self.repo.get_study(study_id).study.resource_version,
                    updates={"status": ArmStatus.PENDING},
                )
            )
            self._emit("study.arm.queued", {"study_id": study_id, "arm_id": arm_id, "reason": "lease_conflict"})
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            def _mark_err(err: str = err_msg) -> None:
                cur_bundle = self.repo.get_study(study_id)
                cur_arm = cur_bundle.find_arm(arm_id)
                if cur_arm is None:
                    return
                if cur_arm.status == ArmStatus.PREFLIGHT:
                    self.repo.update_arm(
                        study_id, arm_id,
                        expected_study_version=cur_bundle.study.resource_version,
                        updates={
                            "status": ArmStatus.BLOCKED,
                            "preflight_report": {"passed": False, "checks": [{"name": "dispatch", "passed": False, "code": "DISPATCH_ERROR", "detail": err}]},
                        },
                    )
                elif cur_arm.status == ArmStatus.EXECUTING:
                    self.repo.update_arm(
                        study_id, arm_id,
                        expected_study_version=cur_bundle.study.resource_version,
                        updates={"status": ArmStatus.FAILED, "verdict_detail": {"execution_dispatch_error": err}},
                    )
            self._cas_retry(_mark_err)
            self._emit("study.arm.failed", {"study_id": study_id, "arm_id": arm_id, "error": err_msg})
        finally:
            with self._lock_for(study_id):
                self._dispatching_arms.discard((study_id, arm_id))

    def _finalize_study(self, study_id: str) -> None:
        with self._lock_for(study_id):
            cur = self.repo.get_study(study_id).study
            if cur.status == StudyStatus.RUNNING:
                self._cas_retry(
                    lambda: self.repo.transition_study(
                        study_id, expected_version=self.repo.get_study(study_id).study.resource_version, new_status=StudyStatus.ANALYZING
                    )
                )
        # Compute default scorecard outside lock so read queries stay unblocked.
        if self.study_service is not None:
            try:
                self.study_service.scorecard(study_id)
            except Exception:
                pass
        with self._lock_for(study_id):
            cur2 = self.repo.get_study(study_id).study
            if cur2.status == StudyStatus.ANALYZING:
                done = self._cas_retry(
                    lambda: self.repo.transition_study(
                        study_id, expected_version=self.repo.get_study(study_id).study.resource_version, new_status=StudyStatus.COMPLETED
                    )
                )
                self._emit("study.status_changed", {"study_id": study_id, "from_status": "ANALYZING", "to_status": "COMPLETED", "resource_version": done.resource_version})

    def recover_in_flight(self) -> dict[str, int]:
        """Reconcile PREFLIGHT/EXECUTING/ANALYZING studies after control-plane restart."""
        stats = {"preflight_reset": 0, "executing_recovered": 0, "analyzing_completed": 0}
        jobs = list(self._list_jobs()) if self._list_jobs is not None else []
        for study in self.repo.list_studies():
            if study.status == StudyStatus.ANALYZING:
                self._finalize_study(study.study_id)
                stats["analyzing_completed"] += 1
                continue
            if study.status != StudyStatus.RUNNING:
                continue
            bundle = self.repo.get_study(study.study_id)
            changed = False
            for arm in bundle.arms:
                if arm.status == ArmStatus.PREFLIGHT:
                    self._cas_retry(
                        lambda sid=study.study_id, aid=arm.arm_id: self.repo.update_arm(
                            sid, aid,
                            expected_study_version=self.repo.get_study(sid).study.resource_version,
                            updates={"status": ArmStatus.PENDING},
                        )
                    )
                    stats["preflight_reset"] += 1
                    changed = True
                elif arm.status == ArmStatus.EXECUTING:
                    has_active = any(r.is_active for r in bundle.arm_runs_for(arm.arm_id))
                    if not has_active:
                        matched_job = next(
                            (j for j in jobs if str(j.get("experiment_id") or "") == str(arm.experiment_id or "") and str(j.get("idempotency_key") or "").startswith(f"study:{study.study_id}:{arm.arm_id}:")),
                            None,
                        )
                        if matched_job is None:
                            self._cas_retry(
                                lambda sid=study.study_id, aid=arm.arm_id: self.repo.update_arm(
                                    sid, aid,
                                    expected_study_version=self.repo.get_study(sid).study.resource_version,
                                    updates={"status": ArmStatus.PENDING},
                                )
                            )
                            stats["executing_recovered"] += 1
                            changed = True
            if changed:
                self.advance_study(study.study_id, trigger="recover")
        return stats


__all__ = ["StudyScheduler", "compute_paused_reason"]
