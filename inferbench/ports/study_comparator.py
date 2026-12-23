"""Study scorecard comparator port."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from inferbench.domain.study import ParetoAxisSpec, StudyBundle, StudyScorecard


@runtime_checkable
class StudyComparatorPort(Protocol):
    def evaluate_study(
        self,
        bundle: StudyBundle,
        *,
        baseline_arm_id: str | None = None,
        stage_filter: str | None = None,
        pareto_axes: list[ParetoAxisSpec] | None = None,
    ) -> StudyScorecard: ...
