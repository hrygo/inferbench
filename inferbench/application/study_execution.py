"""Real StudyArm execution adapter backed by existing Experiment planner and async runs."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from inferbench.application.atom_catalog import ATOM_CATALOG, compose_experiment_spec
from inferbench.domain.cache_cleanup import is_summary_stage_cold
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
                 get_job: Callable[[str], dict[str, Any]], lease_ttl_sec: int = 7200, poll_interval_sec: float = 1.0,
                 max_wait_sec: float = 14400.0, event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
                 list_jobs: Callable[[], list[dict[str, Any]]] | None = None, arm_metadata: Callable[[StudyArm], Mapping[str, Any]] | None = None,
                 verdict_evaluator: Callable[[Any, StudyArm, Mapping[str, Any]], str] | None = None,
                 get_experiment: Callable[[str], dict[str, Any]] | None = None,
                 abort_experiment: Callable[..., Any] | None = None,
                 on_arm_run_terminal: Callable[[str, str], Any] | None = None):
        self.repo = repo
        self._plan = plan
        self._confirm = confirm
        self._get_job = get_job
        self._get_experiment = get_experiment
        self._abort_experiment = abort_experiment
        self._on_arm_run_terminal = on_arm_run_terminal
        self.lease_ttl_sec = max(1, int(lease_ttl_sec))
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.max_wait_sec = max(0.1, float(max_wait_sec))
        self.event_callback = event_callback
        self._list_jobs = list_jobs
        self._arm_metadata = arm_metadata
        self._verdict_evaluator = verdict_evaluator
        self._stop = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._wake_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self.last_errors: list[str] = []

    def notify_job_terminal(self, job_id: str, _job: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            ev = self._wake_events.get(str(job_id))
        if ev is not None:
            ev.set()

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

    def _attach(self, study_id: str, arm_id: str, run_id: str, *, run_kind: str = "primary", replicate_idx: int = 1) -> StudyArmRun:
        last: Exception | None = None
        for _ in range(6):
            bundle, _arm = self._current(study_id, arm_id)
            existing = next((r for r in bundle.arm_runs if r.arm_id == arm_id and r.run_id == run_id), None)
            if existing is not None:
                return existing
            try:
                return self.repo.attach_arm_run(StudyArmRun(arm_id=arm_id, run_id=run_id, replicate_idx=int(replicate_idx), run_kind=run_kind, status="RUNNING", is_active=True), expected_study_version=bundle.study.resource_version)
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not attach StudyArmRun after concurrent updates: {last}")

    @staticmethod
    def _suite_has_cold_stage(atom_ids: list[str]) -> bool:
        for aid in atom_ids:
            atom = ATOM_CATALOG.get(aid)
            if atom is None:
                continue
            for tmpl in atom.stage_templates:
                if is_summary_stage_cold({"stage_name": tmpl.stage_suffix, "extra_params": tmpl.extra_params}):
                    return True
        return False

    def _build_compose_kwargs(self, study: Any, arm: StudyArm) -> dict[str, Any]:
        from inferbench.domain.study_suite_overrides import thaw_json_value

        suite = study.suite_spec
        subset = arm.role == ArmRole.QUALITY_ANCHOR and bool(arm.lightweight_atoms)
        atom_ids = list(arm.lightweight_atoms) if subset else list(suite.atoms)
        has_cold = self._suite_has_cold_stage(atom_ids)
        invariants = dict(study.common_invariants or {})
        suite_load_mode = str(getattr(suite, "load_mode", "remote") or "remote")
        load_mode = suite_load_mode if suite_load_mode != "remote" else str(invariants.get("load_mode") or "remote")
        engine = str(getattr(suite, "engine", "auto") or "auto")
        intensity = str(getattr(suite, "intensity", "standard") or "standard")
        suite_ep = thaw_json_value(getattr(suite, "execution_policy", None) or {})
        exec_policy: dict[str, Any] = dict(suite_ep) if isinstance(suite_ep, Mapping) else {}
        exec_policy.setdefault("ignore_eos", bool(suite.ignore_eos_perf))
        exec_policy.setdefault("warmup_requests", int(suite.warmup_requests))
        exec_policy.setdefault("seed", int(suite.prompt_seed))
        _SUITE_CONTROLLED_KEYS = frozenset(
            {
                "steady_state_window_mode",
                "steady_state_trim_pct",
                "open_loop_unbounded",
                "cache_cleanup_enabled",
                "input_range_ratio",
                "output_range_ratio",
                "prompt_length_calibration",
                "context_growth_mode",
                "scoring_metric_basis",
            }
        )
        for k, v in invariants.items():
            sk = str(k)
            if sk in _SUITE_CONTROLLED_KEYS or sk in exec_policy:
                continue
            if (
                sk in {"enable_soak_checkpoint", "chars_per_token_override"}
                or sk.startswith(("cache_cleanup_", "open_loop_"))
            ):
                exec_policy[sk] = v
        if "cache_cleanup_enabled" in invariants and "cache_cleanup_mode" not in suite_ep:
            raw_cc = invariants.get("cache_cleanup_enabled")
            cc_enabled = raw_cc if isinstance(raw_cc, bool) else str(raw_cc).strip().lower() in ("1", "true", "yes", "on")
            if cc_enabled:
                exec_policy.setdefault("cache_cleanup_mode", "before_cold_stage" if has_cold else "between_atoms")
                if has_cold and str(exec_policy.get("cache_cleanup_cold_verification") or "auto").strip().lower() == "auto":
                    exec_policy["cache_cleanup_cold_verification"] = "lenient"
            else:
                exec_policy.setdefault("cache_cleanup_mode", "off")
                exec_policy.setdefault("cache_cleanup_cold_verification", "off")
        if str(exec_policy.get("cache_cleanup_cold_verification") or "").strip().lower() == "auto":
            cc_on = str(exec_policy.get("cache_cleanup_mode") or "off").strip().lower() != "off"
            exec_policy["cache_cleanup_cold_verification"] = "lenient" if (has_cold and cc_on) else "off"
        ss_mode = getattr(suite, "steady_state_window_mode", "off")
        metric_basis = str(getattr(suite, "scoring_metric_basis", "full_span") or "full_span")
        if ss_mode != "off":
            exec_policy["steady_state_window_mode"] = ss_mode
            if float(getattr(suite, "steady_state_trim_pct", 0.0) or 0.0) > 0.0:
                exec_policy["steady_state_trim_pct"] = float(suite.steady_state_trim_pct)
        elif metric_basis == "steady_state":
            exec_policy["steady_state_window_mode"] = "full_concurrency"
            exec_policy["steady_state_trim_pct"] = 0.1
        if bool(getattr(suite, "open_loop_unbounded", False)):
            exec_policy["open_loop_unbounded"] = True
        if float(getattr(suite, "input_range_ratio", 0.0) or 0.0) > 0.0:
            exec_policy["input_range_ratio"] = float(suite.input_range_ratio)
        if float(getattr(suite, "output_range_ratio", 0.0) or 0.0) > 0.0:
            exec_policy["output_range_ratio"] = float(suite.output_range_ratio)
        cal_mode = str(getattr(suite, "prompt_length_calibration", "off") or "off")
        if cal_mode != "off":
            exec_policy["prompt_length_calibration"] = cal_mode
        growth_mode = str(getattr(suite, "context_growth_mode", "fixed_budget") or "fixed_budget")
        if growth_mode != "fixed_budget":
            exec_policy["context_growth_mode"] = growth_mode
        overrides: dict[str, dict[str, Any]] = {}
        atom_id_set = set(atom_ids)
        raw_atom_ov = thaw_json_value(getattr(suite, "atom_overrides", None) or {})
        if isinstance(raw_atom_ov, Mapping):
            for ov_key, ov_val in raw_atom_ov.items():
                base_aid = str(ov_key).split(".", 1)[0]
                if base_aid in atom_id_set and isinstance(ov_val, Mapping):
                    overrides[str(ov_key)] = dict(ov_val)
        from inferbench.domain.atom_registry import ATOM_DECLARATIONS

        for aid in atom_ids:
            ov = dict(overrides.get(aid) or {})
            has_custom_stages = isinstance(ov.get("stages"), list) and bool(ov.get("stages"))
            if not has_custom_stages:
                if aid in suite.max_tokens_by_atom and "max_tokens" not in ov:
                    ov["max_tokens"] = int(suite.max_tokens_by_atom[aid])
                if aid in suite.rounds_by_atom:
                    decl = ATOM_DECLARATIONS.get(aid)
                    is_multiturn = decl is not None and ("multiturn" in aid or "session" in aid or "conversation" in str(getattr(decl, "profile", "")))
                    if is_multiturn:
                        ep_map = dict(ov.get("extra_params") or {})
                        ep_map.setdefault("turns_per_user", int(suite.rounds_by_atom[aid]))
                        ov["extra_params"] = ep_map
                    elif "num_requests" not in ov:
                        ov["num_requests"] = int(suite.rounds_by_atom[aid])
            if ov:
                overrides[aid] = ov
        return {
            "node_id": "",
            "service_id": arm.service_id,
            "atom_ids": atom_ids,
            "engine": engine,
            "load_mode": load_mode,
            "intensity": intensity,
            "execution_policy": exec_policy,
            "overrides": overrides or None,
            "name": f"{study.name} / {arm.label}",
            "description": f"Study {study.study_id} arm {arm.arm_id} suite execution",
        }

    def _experiment_version(self, experiment_id: str) -> int:
        if self._get_experiment is None:
            return 1
        try:
            exp = self._get_experiment(experiment_id)
            if isinstance(exp, Mapping):
                inner = exp.get("experiment") if isinstance(exp.get("experiment"), Mapping) else exp
                return int(inner.get("resource_version") or 1)
        except Exception:
            pass
        return 1

    def launch(self, arm: StudyArm, *, replicate_idx: int = 1) -> dict[str, Any]:
        bundle, current = self._current(arm.study_id, arm.arm_id)
        study = bundle.study
        if not arm.service_id:
            raise ValueError("Study arm execution requires service_id")
        if not study.suite_spec.atoms:
            raise ValueError("Study suite has no executable atoms")
        retry_count = int(current.retry_count or 0)
        rep = max(1, int(replicate_idx))
        run_kind = "retry" if retry_count > 0 else "primary"
        attempt_no = sum(1 for r in bundle.arm_runs_for(arm.arm_id) if int(r.replicate_idx) == rep and r.run_kind in ("primary", "retry")) + 1
        idempotency_key = f"study:{study.study_id}:{arm.arm_id}:r{rep}:a{attempt_no}"
        experiment_id = str(current.experiment_id or "")
        if not experiment_id:
            spec = compose_experiment_spec(**self._build_compose_kwargs(study, arm))
            planned = self._plan(spec, actor=ActorKind.DSH_AGENT, owner_name=study.owner_name or "study")
            experiment_id = str(planned["experiment"]["experiment_id"])
            self._update_latest(study.study_id, arm.arm_id, {"experiment_id": experiment_id, "started_at": current.started_at or utc_now()})
        exp_ver = self._experiment_version(experiment_id)
        confirm_kwargs: dict[str, Any] = {}
        if run_kind == "retry" or rep > 1 or attempt_no > 1:
            confirm_kwargs["allow_terminal_existing"] = True
        job = self._confirm(experiment_id, expected_version=exp_ver, idempotency_key=idempotency_key, actor=ActorKind.DSH_AGENT, lease_ttl_sec=self.lease_ttl_sec, **confirm_kwargs)
        run_id = str(job.get("run_id") or (job.get("run") or {}).get("run_id") or "")
        job_id = str(job.get("job_id") or "")
        if not run_id or not job_id:
            raise RuntimeError("Experiment confirmation returned no durable job/run identity")
        try:
            self._attach(study.study_id, arm.arm_id, run_id, run_kind=run_kind, replicate_idx=rep)
        except Exception:
            if self._abort_experiment is not None:
                try:
                    self._abort_experiment(experiment_id, reason="attach_arm_run failed", actor=ActorKind.DSH_AGENT)
                except Exception:
                    pass
            raise
        self._start_reconciler(study.study_id, arm.arm_id, experiment_id, run_id, job_id)
        self._emit("study.arm.execution_started", {"study_id": study.study_id, "arm_id": arm.arm_id, "experiment_id": experiment_id, "run_id": run_id, "run_kind": run_kind, "replicate_idx": rep})
        return {"ok": True, "experiment_id": experiment_id, "run_id": run_id, "job_id": job_id, "replicate_idx": rep}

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
            engine="auto", load_mode="remote", name=f"{bundle.study.name} / {arm.label} / S4 满载复核",
            description="S4: 1800s soak at concurrency 8 plus 180K-token long-context coding verification",
        )
        planned = self._plan(spec, actor=ActorKind.DSH_AGENT, owner_name=bundle.study.owner_name or "study", experiment_id=arm.experiment_id)
        if str((planned.get("experiment") or {}).get("experiment_id") or "") != arm.experiment_id:
            raise RuntimeError("S4 verification plan was not appended to the arm's existing Experiment")
        job = self._confirm(
            arm.experiment_id, expected_version=self._experiment_version(arm.experiment_id),
            idempotency_key=f"study:{study_id}:{arm_id}:s4:{attempt}",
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
        cal_by_stage: dict[str, dict[str, Any]] = {}
        for idx, stage in enumerate(summary.get("stages") or []):
            if not isinstance(stage, Mapping):
                continue
            metrics = stage.get("metrics")
            stage_extra = metrics.get("extra") if isinstance(metrics, Mapping) else None
            if not isinstance(stage_extra, Mapping):
                continue
            for key in ("s2b_tpot_p95_ms", "s2b_hot_cache_hit_rate", "s3_short_ttft_p95_regression_pct"):
                value = stage_extra.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    extra.setdefault(key, value)
            tok_cal = stage_extra.get("token_calibration")
            if isinstance(tok_cal, Mapping) and tok_cal:
                cal_dict = dict(tok_cal)
                extra.setdefault("token_calibration", cal_dict)
                raw_name = stage.get("stage_name")
                raw_seq = stage.get("seq_no")
                base_key = (
                    str(raw_name)
                    if raw_name not in (None, "")
                    else (str(raw_seq) if raw_seq is not None and not isinstance(raw_seq, bool) else f"stage_{idx}")
                )
                stage_key = base_key if base_key not in cal_by_stage else f"{base_key}#{idx}"
                cal_by_stage[stage_key] = cal_dict
        if cal_by_stage:
            extra.setdefault("token_calibration_by_stage", cal_by_stage)
        if extra:
            enriched["extra"] = extra
        if self._arm_metadata is not None:
            try:
                metadata = self._arm_metadata(arm)
            except Exception:
                metadata = {}
            for key, value in metadata.items():
                if value is not None and key in {"hardware_class_fingerprint", "node_identity", "total_allocated_gpus"}:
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
        target_reps = max(1, int(bundle.study.suite_spec.replicates or 1))
        done_reps_before = {
            int(r.replicate_idx) for r in bundle.arm_runs_for(arm_id)
            if r.run_kind in ("primary", "retry") and r.status == "COMPLETED"
        }
        cur_run_rec = next((r for r in bundle.arm_runs_for(arm_id) if r.run_id == run_id), None)
        cur_rep = int(cur_run_rec.replicate_idx) if cur_run_rec is not None else 1
        all_reps_done = run_status == "COMPLETED" and len(done_reps_before | {cur_rep}) >= target_reps
        last: Exception | None = None
        for _ in range(6):
            bundle, arm = self._current(study_id, arm_id)
            if arm.status != ArmStatus.EXECUTING:
                return
            try:
                if target_reps > 1 and run_status == "COMPLETED" and not all_reps_done and hasattr(self.repo, "complete_arm_run"):
                    self.repo.complete_arm_run(study_id, arm_id, run_id, expected_study_version=bundle.study.resource_version, run_status=run_status, run_summary_meta=detail)
                elif target_reps > 1 and hasattr(self.repo, "complete_arm_run") and hasattr(self.repo, "finalize_arm"):
                    self.repo.complete_arm_run(study_id, arm_id, run_id, expected_study_version=bundle.study.resource_version, run_status=run_status, run_summary_meta=detail)
                    self.repo.finalize_arm(study_id, arm_id, expected_study_version=self.repo.get_study(study_id).study.resource_version, arm_status=arm_status, verdict=verdict, verdict_detail=detail)
                else:
                    self.repo.complete_arm_execution(study_id, arm_id, run_id, expected_study_version=bundle.study.resource_version, arm_status=arm_status, verdict=verdict, verdict_detail=detail, run_status=run_status)
                self._emit("study.arm.execution_finished", {"study_id": study_id, "arm_id": arm_id, "experiment_id": experiment_id, "run_id": run_id, "status": run_status, "verdict": verdict, "replicate_idx": cur_rep})
                if self._on_arm_run_terminal is not None:
                    try:
                        self._on_arm_run_terminal(study_id, arm_id)
                    except Exception:
                        pass
                return
            except OptimisticLockError as exc:
                last = exc
                time.sleep(0.02)
        raise RuntimeError(f"could not reconcile arm result after concurrent updates: {last}")

    def _reconcile(self, study_id: str, arm_id: str, experiment_id: str, run_id: str, job_id: str) -> None:
        deadline = time.monotonic() + self.max_wait_sec
        wake_ev = threading.Event()
        with self._lock:
            self._wake_events[job_id] = wake_ev
        try:
            while not self._stop.is_set():
                job = self._get_job(job_id)
                if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                    self._finish(study_id, arm_id, experiment_id, run_id, job)
                    return
                if time.monotonic() >= deadline:
                    self._finish(study_id, arm_id, experiment_id, run_id, {"job_id": job_id, "status": "failed", "error": "Study arm execution timed out"})
                    return
                wake_ev.wait(self.poll_interval_sec)
                wake_ev.clear()
        except Exception as exc:
            self.last_errors.append(f"{type(exc).__name__}: {exc}")
            self._emit("study.arm.execution_reconcile_failed", {"study_id": study_id, "arm_id": arm_id, "run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            with self._lock:
                self._wake_events.pop(job_id, None)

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
        wake_ev = threading.Event()
        with self._lock:
            self._wake_events[job_id] = wake_ev
        try:
            while not self._stop.is_set():
                job = self._get_job(job_id)
                if str(job.get("status") or "") in {"completed", "failed", "aborted"}:
                    self._finish_s4(study_id, arm_id, experiment_id, run_id, job)
                    return
                if time.monotonic() >= deadline:
                    self._finish_s4(study_id, arm_id, experiment_id, run_id, {"job_id": job_id, "status": "failed", "error": "S4 verification timed out"})
                    return
                wake_ev.wait(self.poll_interval_sec)
                wake_ev.clear()
        except Exception as exc:
            self.last_errors.append(f"{type(exc).__name__}: {exc}")
            self._emit("study.s4.execution_reconcile_failed", {"study_id": study_id, "arm_id": arm_id, "run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            with self._lock:
                self._wake_events.pop(job_id, None)

    def close(self, timeout_sec: float = 2.0) -> None:
        self._stop.set()
        deadline = time.monotonic() + timeout_sec
        with self._lock:
            threads = list(self._threads.values())
            wakes = list(self._wake_events.values())
        for ev in wakes:
            ev.set()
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
        if len(parts) == 5 and parts[3].startswith("r") and parts[3][1:].isdigit() and parts[4].startswith("a") and parts[4][1:].isdigit():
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
