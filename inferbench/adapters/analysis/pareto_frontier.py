"""Declarative non-dominated Pareto frontier and ghost overlay view models."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from inferbench.domain.study import ArmVerdict, ParetoAxisSpec

ELIGIBLE_VERDICTS = {ArmVerdict.PASS_GREEN.value, ArmVerdict.PASS_YELLOW.value, "PASS_GREEN", "PASS_YELLOW"}


@dataclass(frozen=True)
class ParetoPoint:
    arm_id: str
    concurrency: int
    metrics: dict[str, Any] = field(default_factory=dict)
    verdict: str = "PASS_GREEN"
    label: str = ""
    p0_violations: list[str] = field(default_factory=list)
    winner_eligible: bool = True

    @property
    def point_key(self) -> str:
        return f"{self.arm_id}:{self.concurrency}"

    def metric(self, name: str) -> float | None:
        value = self.metrics.get(name)
        if value is None and name == "s2b_tpot_p95_ms":
            value = self.metrics.get("tpot_p95_ms")
        try:
            parsed = None if value is None else float(value)
            return parsed if parsed is not None and math.isfinite(parsed) else None
        except (TypeError, ValueError):
            return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "label": self.label or self.arm_id,
            "concurrency": self.concurrency,
            "metrics": dict(self.metrics),
            "verdict": self.verdict,
            "p0_violations": list(self.p0_violations),
            "winner_eligible": self.winner_eligible,
        }


def _better(a: float, b: float, direction: str) -> bool:
    return a > b if direction == "maximize" else a < b


def _is_eligible(point: ParetoPoint) -> bool:
    return str(point.verdict) in ELIGIBLE_VERDICTS and bool(point.winner_eligible)


def dominates(a: ParetoPoint, b: ParetoPoint, axes: Sequence[ParetoAxisSpec]) -> bool:
    """Return True iff a is no worse on every axis and strictly better on at least one."""
    if not axes:
        return False
    strictly = False
    for axis in axes:
        av, bv = a.metric(axis.metric), b.metric(axis.metric)
        if av is None or bv is None:
            return False
        if _better(bv, av, axis.direction):
            return False
        if _better(av, bv, axis.direction):
            strictly = True
    return strictly


def pareto_frontier(points: Sequence[ParetoPoint], axes: Sequence[ParetoAxisSpec]) -> list[ParetoPoint]:
    """Only PASS_GREEN/PASS_YELLOW winner-eligible points with all axes measured can be non-dominated."""
    eligible = [p for p in points if _is_eligible(p) and all(p.metric(a.metric) is not None for a in axes)]
    return [p for p in eligible if not any(dominates(other, p, axes) for other in eligible if other is not p)]


def frontier_points(points: Sequence[ParetoPoint], axes: Sequence[ParetoAxisSpec]) -> list[ParetoPoint]:
    return pareto_frontier(points, axes)


def _point_from_row(row: Mapping[str, Any], arm_id: str, verdict: str) -> ParetoPoint:
    metrics = dict(row.get("metrics") or {})
    for key, value in row.items():
        if key not in ("metrics", "p0_violations", "ci", "comparison", "replica_metrics"):
            if isinstance(value, (int, float)) or value is None:
                metrics.setdefault(key, value)
    return ParetoPoint(
        arm_id=arm_id,
        concurrency=int(row.get("concurrency", 1) or 1),
        metrics=metrics,
        verdict=str(verdict),
        label=str(row.get("label") or arm_id),
        p0_violations=[str(x) for x in (row.get("p0_violations") or [])],
        winner_eligible=bool(row.get("winner_eligible", True)),
    )


def _delta_pct(value: Any, baseline: Any) -> float | None:
    if value is None or baseline is None:
        return None
    try:
        base = float(baseline)
        if base == 0:
            return None
        return round((float(value) - base) / abs(base) * 100.0, 4)
    except (TypeError, ValueError):
        return None


def build_pareto_views(
    rows: Sequence[Mapping[str, Any]], axes: Sequence[ParetoAxisSpec], *, baseline_arm_id: str | None = None
) -> list[dict[str, Any]]:
    """Build one or more axis-pair views, preserving ghost/disqualified and hollow/incomparable points."""
    if not axes:
        return []
    baseline_metrics: dict[str, Any] = {}
    for row in rows:
        if baseline_arm_id and row.get("arm_id") == baseline_arm_id:
            baseline_metrics = dict(row.get("metrics") or {})
            break
    points_by_row: list[tuple[Mapping[str, Any], ParetoPoint]] = []
    for row in rows:
        arm_id = str(row.get("arm_id") or row.get("label") or "")
        verdict = str(row.get("verdict") or "PENDING")
        row_win_eligible = bool(row.get("winner_eligible", True))
        nested = row.get("pareto_points") or row.get("points")
        if isinstance(nested, list) and nested:
            for p in nested:
                if isinstance(p, Mapping):
                    pm = dict(
                        p.get("metrics")
                        or {k: v for k, v in p.items() if k not in ("arm_id", "label", "concurrency", "verdict")}
                    )
                    points_by_row.append(
                        (
                            row,
                            ParetoPoint(
                                str(p.get("arm_id") or arm_id),
                                int(p.get("concurrency", row.get("concurrency", 1)) or 1),
                                pm,
                                verdict,
                                str(row.get("label") or arm_id),
                                list(row.get("p0_violations") or []),
                                row_win_eligible and bool(p.get("winner_eligible", True)),
                            ),
                        )
                    )
        else:
            points_by_row.append((row, _point_from_row(row, arm_id, verdict)))
    axis_pairs: list[tuple[ParetoAxisSpec, ...]] = []
    if len(axes) == 1:
        axis_pairs = [(axes[0],)]
    else:
        for i in range(len(axes)):
            for j in range(i + 1, len(axes)):
                axis_pairs.append((axes[i], axes[j]))
    views: list[dict[str, Any]] = []
    for pair in axis_pairs:
        eligible_points = [
            p for _, p in points_by_row if _is_eligible(p) and all(p.metric(a.metric) is not None for a in pair)
        ]
        front = pareto_frontier(eligible_points, pair)
        front_keys = {p.point_key for p in front}
        rendered: list[dict[str, Any]] = []
        for row, point in points_by_row:
            eligible = _is_eligible(point) and all(point.metric(a.metric) is not None for a in pair)
            is_ghost = str(point.verdict) == "DISQUALIFIED"
            is_hollow = str(point.verdict) == "INCOMPARABLE" or not point.winner_eligible
            if str(row.get("verdict") or point.verdict) in ("DISQUALIFIED", "INCOMPARABLE"):
                is_ghost = str(row.get("verdict") or point.verdict) == "DISQUALIFIED"
                is_hollow = str(row.get("verdict") or point.verdict) == "INCOMPARABLE" or not point.winner_eligible
            resolved = dict(point.metrics)
            for k in baseline_metrics:
                if k in resolved and k not in (a.metric for a in pair):
                    resolved.setdefault(k, resolved[k])
            d = point.to_dict()
            d.update(
                {
                    "eligible": eligible,
                    "frontier": point.point_key in front_keys,
                    "ghost": is_ghost,
                    "hollow": is_hollow,
                    "style": "ghost_dashed" if is_ghost else ("hollow_dashed" if is_hollow else "solid"),
                    "delta_pct": {
                        a.metric: _delta_pct(point.metric(a.metric), baseline_metrics.get(a.metric)) for a in pair
                    },
                    "source_metrics": resolved,
                }
            )
            rendered.append(d)
        views.append(
            {
                "axes": [a.to_dict() for a in pair],
                "frontier_point_keys": sorted(front_keys),
                "frontier_arm_ids": sorted({p.arm_id for p in front}),
                "points": rendered,
            }
        )
    return views
