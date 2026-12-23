"""Study repository port protocol (pure domain types only)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from inferbench.domain.study import (
    PendingGateKind,
    Study,
    StudyArm,
    StudyArmRun,
    StudyBundle,
    StudyStatus,
    StudyTopologyMode,
    StudyTrack,
    StudyWaiver,
    StudyWave,
)


@runtime_checkable
class StudyRepoPort(Protocol):
    def create_study(
        self, study: Study, tracks: list[StudyTrack], waves: list[StudyWave], arms: list[StudyArm]
    ) -> Study: ...
    def get_study(self, study_id: str) -> StudyBundle: ...
    def get_arm(self, study_id: str, arm_ref: str) -> StudyArm: ...
    def list_studies(
        self,
        *,
        status: StudyStatus | None = None,
        topology_mode: StudyTopologyMode | None = None,
        owner_name: str | None = None,
    ) -> list[Study]: ...
    def transition_study(
        self,
        study_id: str,
        *,
        expected_version: int,
        new_status: StudyStatus,
        pending_gate_kind: PendingGateKind = PendingGateKind.NONE,
        pending_target_id: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> Study: ...
    def add_wave(
        self, study_id: str, track_id: str, wave: StudyWave, arms: list[StudyArm], *, expected_study_version: int
    ) -> StudyWave: ...
    def add_track(
        self, study_id: str, track: StudyTrack, *, expected_study_version: int
    ) -> StudyTrack: ...
    def add_arms(
        self, study_id: str, wave_id: str, arms: list[StudyArm], *, expected_study_version: int
    ) -> list[StudyArm]: ...
    def update_study(self, study_id: str, *, expected_version: int, updates: dict[str, Any]) -> Study: ...
    def update_track(
        self, study_id: str, track_id: str, *, expected_study_version: int, updates: dict[str, Any]
    ) -> StudyTrack: ...
    def update_wave(
        self, study_id: str, wave_id: str, *, expected_study_version: int, updates: dict[str, Any]
    ) -> StudyWave: ...
    def update_arm(
        self, study_id: str, arm_id: str, *, expected_study_version: int, updates: dict[str, Any]
    ) -> StudyArm: ...
    def attach_arm_run(self, arm_run: StudyArmRun, *, expected_study_version: int) -> StudyArmRun: ...
    def complete_arm_execution(self, study_id: str, arm_id: str, run_id: str, *, expected_study_version: int, arm_status: str, verdict: str, verdict_detail: dict, run_status: str) -> tuple[StudyArm, StudyArmRun]: ...
    def finish_s4_runs(self, study_id: str, status: str, *, expected_study_version: int) -> int: ...
    def cancel_active_arm_runs(self, study_id: str, *, expected_study_version: int) -> list[StudyArmRun]: ...
    def record_waiver(self, waiver: StudyWaiver, *, expected_study_version: int) -> StudyWaiver: ...
    def list_waivers(self, study_id: str) -> list[StudyWaiver]: ...
    def list_linked_experiment_ids(self) -> set[str]: ...
    def archive_study(self, study_id: str, *, expected_study_version: int) -> Study: ...
    def delete_study(self, study_id: str, *, expected_study_version: int) -> None: ...
