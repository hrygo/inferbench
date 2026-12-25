"""Study scorecard comparator port."""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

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
        run_summaries: Mapping[str, Any] | None = None,
        runs: Mapping[str, Any] | None = None,
        request_traces: Mapping[str, Any] | None = None,
        traces: Mapping[str, Any] | None = None,
    ) -> StudyScorecard: ...
