"""Real StudyArm execution adapter backed by existing Experiment planner and async runs."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.domain.models import ActorKind
from inferbench.domain.study import ArmRole, ArmStatus, ArmVerdict, StudyArm, StudyArmRun, utc_now
from inferbench.ports.errors import OptimisticLockError

S4_ATOM_IDS = ("soak_endurance_stability", "coding_multiturn_session")
S4_OVERRIDES = {
    "soak_endurance_stability": {
        "concurrency": 8, "num_requests": 120, "max_tokens": 256,
        "extra_params": {"duration_sec": 1800, "window_sec": 120, "request_rate": 1.5},
    },
    "coding_multiturn_session": {
        "prompt_tokens": 180000, "concurrency": 1, "num_requests": 4, "max_tokens": 256,
        "extra_params": {"turns_per_user": 4, "tool_pause_ms": 0},
    },
}


class ExperimentStudyRunner:
    """Create one real Experiment per arm, attach its Run, and reconcile terminal results."""

    def __init__(self, repo: Any, *, plan: Callable[..., dict[str, Any]], confirm: Callable[..., dict[str, Any]],
                 get_job: Callable[[str], dict[str, Any]], lease_ttl_sec: int = 7200, poll_interval_sec: float = 0.05,
                 max_wait_sec: float = 14400.0, event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
                 list_jobs: Callable[[], list[dict[str, Any]]] | None = None, arm_metadata: Callable[[StudyArm], Mapping[str, Any]] | None = None,
                 verdict_evaluator: Callable[[Any, StudyArm, Mapping[str, Any]], str] | None = None):
        self.repo = repo
        self._plan = plan
        self._confirm = confirm
        self._get_job = get_job
        self.lease_ttl_sec = max(1, int(lease_ttl_sec))
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.max_wait_sec = max(0.1, float(max_wait_sec))
        self.event_callback = event_callback
        self._list_jobs = list_jobs
        self._arm_metadata = arm_metadata
        self._verdict_evaluator = verdict_evaluator
        self._stop = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self.last_errors: list[str] = []

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback is not None:
            try:
                self.event_callback(event, data)
            except Exception:
                pass

    def _current(self, study_id: str, arm_id: str) -> tuple[Any, StudyArm]:
        bundle = self.repo.get_study(study_id)
        arm = bundle.find_arm(arm_id)
        if arm is None:
            raise KeyError(arm_id)
        return bundle, arm

    def _update_latest(self, study_id: str, arm_id: str, updates: dict[str, Any]) -> StudyArm:
        last: Exception | None = None
        for _ in range(6):
            bundle, _arm = self._current(study_id, arm_id)
            try:
                return self.repo.update_arm(study_id, arm_id, expected_study_version=bundle.study.resource_version, updates=updates)
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not persist arm dispatch after concurrent updates: {last}")

    def _attach(self, study_id: str, arm_id: str, run_id: str, *, run_kind: str = "primary") -> StudyArmRun:
        last: Exception | None = None
        for _ in range(6):
            bundle, _arm = self._current(study_id, arm_id)
            existing = next((r for r in bundle.arm_runs if r.arm_id == arm_id and r.run_id == run_id), None)
            if existing is not None:
                return existing
            try:
                return self.repo.attach_arm_run(StudyArmRun(arm_id=arm_id, run_id=run_id, run_kind=run_kind, status="RUNNING", is_active=True), expected_study_version=bundle.study.resource_version)
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not attach StudyArmRun after concurrent updates: {last}")

    def launch(self, arm: StudyArm) -> dict[str, Any]:
        bundle, current = self._current(arm.study_id, arm.arm_id)
        study = bundle.study
        if not arm.service_id:
            raise ValueError("Study arm execution requires service_id")
        if not study.suite_spec.atoms:
            raise ValueError("Study suite has no executable atoms")
        retry_count = int(current.retry_count or 0)
        run_kind = "retry" if retry_count > 0 else "primary"
        idempotency_key = f"study:{study.study_id}:{arm.arm_id}:retry:{retry_count}" if run_kind == "retry" else f"study:{study.study_id}:{arm.arm_id}:primary"
        experiment_id = str(current.experiment_id or "")
        if not experiment_id:
            spec = compose_experiment_spec(node_id="", service_id=arm.service_id, atom_ids=list(study.suite_spec.atoms),
                engine="auto", load_mode="remote", name=f"{study.name} / {arm.label}",
                description=f"Study {study.study_id} arm {arm.arm_id} suite execution")
            planned = self._plan(spec, actor=ActorKind.DSH_AGENT, owner_name=study.owner_name or "study")
            experiment_id = str(planned["experiment"]["experiment_id"])
            self._update_latest(study.study_id, arm.arm_id, {"experiment_id": experiment_id, "started_at": current.started_at or utc_now()})
        confirm_kwargs: dict[str, Any] = {}
        if run_kind == "retry":
            confirm_kwargs["allow_terminal_existing"] = True
        job = self._confirm(experiment_id, expected_version=1, idempotency_key=idempotency_key, actor=ActorKind.DSH_AGENT, lease_ttl_sec=self.lease_ttl_sec, **confirm_kwargs)
        run_id = str(job.get("run_id") or (job.get("run") or {}).get("run_id") or "")
        job_id = str(job.get("job_id") or "")
        if not run_id or not job_id:
            raise RuntimeError("Experiment confirmation returned no durable job/run identity")
        self._attach(study.study_id, arm.arm_id, run_id, run_kind=run_kind)
        self._start_reconciler(study.study_id, arm.arm_id, experiment_id, run_id, job_id)
        self._emit("study.arm.execution_started", {"study_id": study.study_id, "arm_id": arm.arm_id, "experiment_id": experiment_id, "run_id": run_id, "run_kind": run_kind})
        return {"ok": True, "experiment_id": experiment_id, "run_id": run_id, "job_id": job_id}

    def __call__(self, arm: StudyArm) -> dict[str, Any]:
        return self.launch(arm)

    def launch_s4(self, study_id: str, arm_id: str) -> dict[str, Any]:
        """Start the design-mandated S4 verification on the arm's existing Experiment."""
        bundle, arm = self._current(study_id, arm_id)
        if not arm.service_id or not arm.experiment_id:
            raise ValueError("S4 requires the winner arm's real Experiment")
        attempt = sum(1 for run in bundle.arm_runs if run.run_kind == "s4_verification" and run.arm_id == arm_id) + 1
        spec = compose_experiment_spec(
            node_id="", service_id=arm.service_id, atom_ids=list(S4_ATOM_IDS), overrides=S4_OVERRIDES,
            engine="auto", load_mode="remote", name=f"{bundle.study.name} / {arm.label} / S4 verification",
            description="S4: 1800s soak at concurrency 8 plus 180K-token long-context coding verification",
        )
        planned = self._plan(spec, actor=ActorKind.DSH_AGENT, owner_name=bundle.study.owner_name or "study", experiment_id=arm.experiment_id)
        if str((planned.get("experiment") or {}).get("experiment_id") or "") != arm.experiment_id:
            raise RuntimeError("S4 verification plan was not appended to the arm's existing Experiment")
        job = self._confirm(
            arm.experiment_id, expected_version=1, idempotency_key=f"study:{study_id}:{arm_id}:s4:{attempt}",
            actor=ActorKind.DSH_AGENT, lease_ttl_sec=self.lease_ttl_sec, allow_terminal_existing=True,
        )
        run_id = str(job.get("run_id") or (job.get("run") or {}).get("run_id") or "")
        job_id = str(job.get("job_id") or "")
        if not run_id or not job_id:
            raise RuntimeError("S4 confirmation returned no durable job/run identity")
        self._attach(study_id, arm_id, run_id, run_kind="s4_verification")
        self._start_reconciler(study_id, arm_id, arm.experiment_id, run_id, job_id, s4=True)
        self._emit("study.s4.execution_started", {"study_id": study_id, "arm_id": arm_id, "experiment_id": arm.experiment_id, "run_id": run_id, "job_id": job_id})
        return {"ok": True, "experiment_id": arm.experiment_id, "run_id": run_id, "job_id": job_id}

    def _start_reconciler(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job_id: str, *, s4: bool = False) -> None:
        with self._lock:
            previous = self._threads.get(run_id)
            if previous is not None and previous.is_alive():
                return
            target = self._reconcile_s4 if s4 else self._reconcile
            thread = threading.Thread(target=target, args=(study_id, arm_id, experiment_id, run_id, job_id), daemon=True, name=f"study-arm-{run_id}")
            self._threads[run_id] = thread
        thread.start()

    @staticmethod
    def _mapped_outcome(job: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
        status = str(job.get("status") or "")
        if status == "aborted":
            return ArmStatus.ABORTED.value, ArmVerdict.PENDING.value, {"job_status": status}
        if status != "completed":
            return ArmStatus.FAILED.value, ArmVerdict.PENDING.value, {"job_status": status, "error": job.get("error")}
        run = job.get("run") if isinstance(job.get("run"), Mapping) else {}
        summary = run.get("summary") if isinstance(run, Mapping) else None
        if not isinstance(summary, Mapping) or not summary:
            return ArmStatus.FAILED.value, ArmVerdict.PENDING.value, {"job_status": status, "error": "completed experiment has no run summary"}
        overall = str(summary.get("overall_verdict") or "").upper()
        detail = {"job_status": status, "summary": dict(summary)}
        if overall == "PASS":
            return ArmStatus.COMPLETED.value, ArmVerdict.PASS_GREEN.value, detail
        if overall == "WARN":
            return ArmStatus.COMPLETED.value, ArmVerdict.PASS_YELLOW.value, detail
        if overall == "FAIL":
            return ArmStatus.COMPLETED.value, ArmVerdict.DISQUALIFIED.value, detail
        return ArmStatus.FAILED.value, ArmVerdict.PENDING.value, {"job_status": status, "error": f"unsupported run verdict: {overall!r}"}

    def _enrich_summary(self, summary: Mapping[str, Any], study: Any, arm: StudyArm) -> dict[str, Any]:
        enriched = dict(summary)
        subset = arm.role == ArmRole.QUALITY_ANCHOR and bool(arm.lightweight_atoms)
        enriched.setdefault("suite_checksum", study.suite_spec.subset_checksum(list(arm.lightweight_atoms)) if subset else study.suite_spec.suite_checksum)
        extra = dict(enriched.get("extra") or {})
        for stage in summary.get("stages") or []:
            metrics = stage.get("metrics") if isinstance(stage, Mapping) else None
            stage_extra = metrics.get("extra") if isinstance(metrics, Mapping) else None
            if not isinstance(stage_extra, Mapping):
                continue
            for key in ("s2b_tpot_p95_ms", "s2b_hot_cache_hit_rate", "s3_short_ttft_p95_regression_pct"):
                value = stage_extra.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    extra.setdefault(key, value)
        if extra:
            enriched["extra"] = extra
        if self._arm_metadata is not None:
            try:
                metadata = self._arm_metadata(arm)
            except Exception:
                metadata = {}
            for key, value in metadata.items():
                if value is not None and key in {"hardware_class_fingerprint", "node_identity"}:
                    enriched.setdefault(key, value)
        return enriched

    def _finish(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job: Mapping[str, Any]) -> None:
        arm_status, verdict, detail = self._mapped_outcome(job)
        bundle, arm = self._current(study_id, arm_id)
        if isinstance(detail.get("summary"), Mapping):
            detail["summary"] = self._enrich_summary(detail["summary"], bundle.study, arm)
            if arm_status == ArmStatus.COMPLETED.value and self._verdict_evaluator is not None:
                try:
                    verdict = str(ArmVerdict(self._verdict_evaluator(bundle.study, arm, detail["summary"])).value)
                except Exception as exc:
                    verdict = ArmVerdict.PENDING.value
                    detail["verdict_evaluation_error"] = f"{type(exc).__name__}: {exc}"
        detail = {**detail, "experiment_id": experiment_id, "run_id": run_id, "job_id": str(job.get("job_id") or "")}
        run_status = "COMPLETED" if arm_status == ArmStatus.COMPLETED.value else ("ABORTED" if arm_status == ArmStatus.ABORTED.value else "FAILED")
        last: Exception | None = None
        for _ in range(6):
            bundle, arm = self._current(study_id, arm_id)
            if arm.status != ArmStatus.EXECUTING:
                return
            try:
                self.repo.complete_arm_execution(study_id, arm_id, run_id, expected_study_version=bundle.study.resource_version, arm_status=arm_status, verdict=verdict, verdict_detail=detail, run_status=run_status)
                self._emit("study.arm.execution_finished", {"study_id": study_id, "arm_id": arm_id, "experiment_id": experiment_id, "run_id": run_id, "status": run_status, "verdict": verdict})
                return
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not reconcile arm result after concurrent updates: {last}")

    def _reconcile(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job_id: str) -> None:
        deadline = time.monotonic() + self.max_wait_sec
        try:
            while not self._stop.is_set():
                job = self._get_job(job_id)
                if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                    self._finish(study_id, arm_id, experiment_id, run_id, job)
                    return
                if time.monotonic() >= deadline:
                    self._finish(study_id, arm_id, experiment_id, run_id, {"job_id": job_id, "status": "failed", "error": "Study arm execution timed out"})
                    return
                self._stop.wait(self.poll_interval_sec)
        except Exception as exc:
            self.last_errors.append(f"{type(exc).__name__}: {exc}")
            self._emit("study.arm.execution_reconcile_failed", {"study_id": study_id, "arm_id": arm_id, "run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})

    def _finish_s4(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job: Mapping[str, Any]) -> None:
        status = str(job.get("status") or "")
        run = job.get("run") if isinstance(job.get("run"), Mapping) else {}
        summary = run.get("summary") if isinstance(run, Mapping) else None
        passed = status == "completed" and isinstance(summary, Mapping) and str(summary.get("overall_verdict") or "").upper() == "PASS"
        detail: dict[str, Any] = {"job_status": status, "job_id": str(job.get("job_id") or "")}
        if isinstance(summary, Mapping):
            detail["summary"] = dict(summary)
        if job.get("error"):
            detail["error"] = str(job["error"])[:1000]
        last: Exception | None = None
        for _ in range(6):
            bundle, _arm = self._current(study_id, arm_id)
            if bundle.study.status.value != "RUNNING" or bundle.study.s4_verification_status.value != "PENDING":
                return
            if not any(run.run_id == run_id and run.run_kind == "s4_verification" and run.is_active for run in bundle.arm_runs):
                return
            winner_ids = set(bundle.study.winner_arm_ids)
            fallback = None if passed else next((a.arm_id for a in bundle.arms if a.arm_id not in winner_ids and a.verdict in (ArmVerdict.PASS_GREEN, ArmVerdict.PASS_YELLOW)), None)
            try:
                self.repo.complete_s4_execution(study_id, arm_id, run_id, expected_study_version=bundle.study.resource_version, passed=passed, detail=detail, fallback_target_id=fallback)
                self._emit("study.s4.execution_finished", {"study_id": study_id, "arm_id": arm_id, "experiment_id": experiment_id, "run_id": run_id, "passed": passed})
                return
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not reconcile S4 result after concurrent updates: {last}")

    def _reconcile_s4(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job_id: str) -> None:
        deadline = time.monotonic() + self.max_wait_sec
        try:
            while not self._stop.is_set():
                job = self._get_job(job_id)
                if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                    self._finish_s4(study_id, arm_id, experiment_id, run_id, job)
                    return
                if time.monotonic() >= deadline:
                    self._finish_s4(study_id, arm_id, experiment_id, run_id, {"job_id": job_id, "status": "failed", "error": "S4 verification timed out"})
                    return
                self._stop.wait(self.poll_interval_sec)
        except Exception as exc:
            self.last_errors.append(f"{type(exc).__name__}: {exc}")
            self._emit("study.s4.execution_reconcile_failed", {"study_id": study_id, "arm_id": arm_id, "run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})

    def close(self, timeout_sec: float = 2.0) -> None:
        self._stop.set()
        deadline = time.monotonic() + timeout_sec
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive():
                thread.join(remaining)

    @staticmethod
    def _study_job_identity(job: Mapping[str, Any]) -> tuple[str, str] | None:
        prefix = "study:"
        key = str(job.get("idempotency_key") or "")
        if not key.startswith(prefix):
            return None
        parts = key.split(":")
        if len(parts) == 4 and parts[3] == "primary":
            return parts[1], parts[2]
        if len(parts) == 5 and parts[3] == "retry" and parts[4].isdigit():
            return parts[1], parts[2]
        return None

    @staticmethod
    def _study_s4_job_identity(job: Mapping[str, Any]) -> tuple[str, str] | None:
        key = str(job.get("idempotency_key") or "")
        parts = key.split(":")
        if len(parts) == 5 and parts[0] == "study" and parts[3] == "s4" and parts[4].isdigit():
            return parts[1], parts[2]
        return None

    def recover(self) -> int:
        """Resume reconciliation for real Study jobs after control-plane startup/restart."""
        if self._list_jobs is None:
            return 0
        recovered = 0
        for job in self._list_jobs():
            s4_identity = self._study_s4_job_identity(job)
            if s4_identity is not None:
                study_id, arm_id = s4_identity
                run_id = str(job.get("run_id") or "")
                job_id = str(job.get("job_id") or "")
                experiment_id = str(job.get("experiment_id") or "")
                bundle = self.repo.get_study(study_id)
                if run_id and job_id and experiment_id and bundle.study.s4_verification_status.value == "PENDING" and any(run.run_id == run_id and run.run_kind == "s4_verification" and run.is_active for run in bundle.arm_runs):
                    if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                        self._finish_s4(study_id, arm_id, experiment_id, run_id, job)
                    else:
                        self._start_reconciler(study_id, arm_id, experiment_id, run_id, job_id, s4=True)
                    recovered += 1
                continue
            identity = self._study_job_identity(job)
            if identity is None:
                continue
            study_id, arm_id = identity
            run_id = str(job.get("run_id") or "")
            job_id = str(job.get("job_id") or "")
            experiment_id = str(job.get("experiment_id") or "")
            if not run_id or not job_id or not experiment_id:
                continue
            bundle = self.repo.get_study(study_id)
            if not any(run.run_id == run_id and run.is_active for run in bundle.arm_runs):
                continue
            if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                self._finish(study_id, arm_id, experiment_id, run_id, job)
            else:
                self._start_reconciler(study_id, arm_id, experiment_id, run_id, job_id)
            recovered += 1
        return recovered


__all__ = ["ExperimentStudyRunner"]
