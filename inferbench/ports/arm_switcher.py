"""Future P3 managed arm switching extension point."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from inferbench.domain.study import StudyArm, SwitchResult


@runtime_checkable
class ArmSwitcherPort(Protocol):
    def switch_arm(self, arm: StudyArm, *, timeout_sec: int = 600) -> SwitchResult: ...
