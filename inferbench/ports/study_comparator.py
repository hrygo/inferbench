"""Study scorecard comparator port."""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

from inferbench.domain.study import ParetoAxisSpec, StudyArm, StudyBundle, StudyScorecard


@runtime_checkable
class StudyComparatorPort(Protocol):
    def evaluate_study(
        self,
        bundle: StudyBundle,
        *,
        baseline_arm_id: str | None = None,
        stage_filter: str | None = None,
        pareto_axes: list[ParetoAxisSpec] | None = None,
        run_summaries: Mapping[str, Any] | None = None,
        runs: Mapping[str, Any] | None = None,
        request_traces: Mapping[str, Any] | None = None,
        traces: Mapping[str, Any] | None = None,
        scoring_policy: Any = None,
        is_simulation: bool = False,
    ) -> StudyScorecard: ...

    def resolve_arm_summaries(
        self,
        bundle: StudyBundle,
        arm: StudyArm,
        run_summaries: Mapping[str, Any] | None = None,
    ) -> list[Mapping[str, Any]]: ...
