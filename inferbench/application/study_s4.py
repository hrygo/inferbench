"""S4 verification trigger coordinator: bind real verification Runs to the winner's Experiment."""
from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from inferbench.domain.study import (
    ArmVerdict,
    PendingGateKind,
    S4VerificationStatus,
    StudyArmRun,
    StudyStatus,
)
from inferbench.ports.errors import OptimisticLockError


class StudyS4Coordinator:
    def __init__(self, repo: Any, *, runner: Any | None = None, emit: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        self.repo = repo
        self.runner = runner
        self._emit = emit or (lambda _name, _data: None)

    def trigger(self, study_id: str, arm_ref: str, *, expected_version: int, actor_name: str = "human") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if bundle.study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if arm.verdict not in (ArmVerdict.PASS_GREEN, ArmVerdict.PASS_YELLOW):
            raise ValueError("S4 requires a compliant arm")
        allowed = bundle.study.status == StudyStatus.COMPLETED or (
            bundle.study.status == StudyStatus.RUNNING
            and bundle.study.s4_verification_status == S4VerificationStatus.PENDING
        ) or (
            bundle.study.status == StudyStatus.WAITING_GATE
            and bundle.study.pending_gate_kind == PendingGateKind.S4_FALLBACK
        )
        if not allowed:
            raise ValueError("study must be COMPLETED, a pending S4 run, or at s4_fallback gate")
        if any(r.is_active and r.run_kind == "s4_verification" for r in bundle.arm_runs):
            raise ValueError("an S4 verification run is already active")
        winner_ids = set(bundle.study.winner_arm_ids)
        if winner_ids and arm.arm_id not in winner_ids and arm.arm_id != bundle.study.pending_target_id:
            raise ValueError("S4 may only verify the locked winner or the approved fallback target")
        study = self.repo.transition_study(
            study_id, expected_version=expected_version, new_status=StudyStatus.RUNNING,
            updates={"s4_verification_status": S4VerificationStatus.PENDING},
        )
        launch = getattr(self.runner, "launch_s4", None)
        if callable(launch):
            outcome = launch(study_id, arm.arm_id) or {}
            if outcome.get("ok") is False:
                raise RuntimeError(str(outcome.get("error") or "S4 runner rejected execution"))
            bundle = self.repo.get_study(study_id)
            run_id = str(outcome.get("run_id") or "")
            run = next((r for r in bundle.arm_runs if r.run_id == run_id and r.run_kind == "s4_verification"), None)
            if run is None:
                raise RuntimeError("S4 runner did not attach a durable verification Run")
        else:
            run = StudyArmRun(
                arm_id=arm.arm_id, run_id="S4RUN-" + uuid.uuid4().hex[:12].upper(), attempt_no=1, replicate_idx=1,
                run_kind="s4_verification", status="RUNNING", is_active=True,
            )
            run = self.repo.attach_arm_run(run, expected_study_version=study.resource_version)
            study = self.repo.get_study(study_id).study
        self._emit("study.s4.started", {"study_id": study_id, "arm_id": arm.arm_id, "run_id": run.run_id, "actor": actor_name})
        return {
            "study": self.repo.get_study(study_id).study.to_dict(), "arm_id": arm.arm_id,
            "s4_verification_status": "PENDING", "run_kind": "s4_verification",
            "run_id": run.run_id, "arm_run": run.to_dict(),
        }

    def record_result(self, study_id: str, *, passed: bool, expected_version: int | None = None) -> Any:
        bundle = self.repo.get_study(study_id)
        ver = bundle.study.resource_version if expected_version is None else expected_version
        if int(ver) != bundle.study.resource_version:
            raise OptimisticLockError("study resource_version mismatch")
        if bundle.study.s4_verification_status != S4VerificationStatus.PENDING:
            raise ValueError("S4 result requires a pending verification")
        if not any(r.is_active and r.run_kind == "s4_verification" for r in bundle.arm_runs):
            raise ValueError("S4 result requires an active s4_verification run")
        status = S4VerificationStatus.PASSED if passed else S4VerificationStatus.FAILED
        updated = self.repo.update_study(
            study_id, expected_version=bundle.study.resource_version, updates={"s4_verification_status": status}
        )
        if hasattr(self.repo, "finish_s4_runs"):
            self.repo.finish_s4_runs(
                study_id, "COMPLETED" if passed else "FAILED", expected_study_version=updated.resource_version
            )
        cur = self.repo.get_study(study_id).study
        if passed:
            if cur.status != StudyStatus.COMPLETED:
                if cur.status in (StudyStatus.RUNNING, StudyStatus.WAITING_GATE):
                    cur = self.repo.transition_study(
                        study_id, expected_version=cur.resource_version, new_status=StudyStatus.ANALYZING
                    )
                if cur.status == StudyStatus.ANALYZING:
                    cur = self.repo.transition_study(
                        study_id, expected_version=cur.resource_version, new_status=StudyStatus.COMPLETED
                    )
            return cur
        winner_ids = set(bundle.study.winner_arm_ids)
        fallback = next((
            a.arm_id for a in bundle.arms
            if a.arm_id not in winner_ids and a.verdict in (ArmVerdict.PASS_GREEN, ArmVerdict.PASS_YELLOW)
        ), None)
        return self.repo.transition_study(
            study_id,
            expected_version=cur.resource_version,
            new_status=StudyStatus.WAITING_GATE,
            pending_gate_kind=PendingGateKind.S4_FALLBACK,
            pending_target_id=fallback,
        )
