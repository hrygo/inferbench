"""Adaptive step/binary arrival-rate controller for ``slo_knee_point_finder``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from inferbench.domain.models import RequestTraceRecord, StageSpec
from inferbench.ports.loadgen import LoadGenExecutionResult

ProgressCallback = Callable[[dict[str, Any]], None]


def _parse_rate_bounds(extra: dict[str, Any]) -> tuple[float, float]:
    raw = extra.get("rate_bounds")
    low, high = 1.0, 16.0
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            low = float(raw[0])
            high = float(raw[1])
        except (TypeError, ValueError):
            low, high = 1.0, 16.0
    low = max(0.05, low)
    high = max(low, high)
    return low, high


def _evaluate_step(
    traces: tuple[RequestTraceRecord, ...],
    *,
    slo_ttft_ms: float,
    slo_tpot_ms: float,
    slo_attainment_min: float,
    wall_sec: float,
) -> tuple[bool, float, float, int]:
    total = len(traces)
    if total == 0:
        return False, 0.0, 0.0, 0
    ok_traces = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
    compliant = sum(
        1
        for t in ok_traces
        if t.ttft_ms is not None and t.ttft_ms <= slo_ttft_ms and (t.tpot_ms is None or t.tpot_ms <= slo_tpot_ms)
    )
    attainment = compliant / total
    goodput_rps = compliant / max(0.001, wall_sec)
    return attainment >= slo_attainment_min, attainment, goodput_rps, compliant


def run_slo_knee_search(
    engine: Any,
    spec: StageSpec,
    *,
    work_dir: Path,
    job_id: str = "",
    progress_cb: ProgressCallback | None = None,
) -> LoadGenExecutionResult:
    """Binary/bracket search over open-loop Poisson arrival rates to locate max SLO goodput."""
    extra = dict(spec.extra_params or {})
    min_rps, max_rps = _parse_rate_bounds(extra)
    slo_ttft_ms = float(extra.get("slo_ttft_ms", 2000.0) or 2000.0)
    slo_tpot_ms = float(extra.get("slo_tpot_ms", 50.0) or 50.0)
    slo_attainment_min = max(0.0, min(1.0, float(extra.get("slo_attainment_min", 0.95) or 0.95)))
    max_iterations = max(1, min(10, int(extra.get("max_iterations", 5) or 5)))
    default_step_n = max(4, spec.num_requests // 3) if spec.num_requests >= 4 else max(1, spec.num_requests)
    probe_n = max(1, int(extra.get("probe_requests_per_step", min(spec.num_requests, default_step_n)) or default_step_n))

    trajectory: list[dict[str, Any]] = []
    all_traces: list[RequestTraceRecord] = []
    best_result: LoadGenExecutionResult | None = None
    best_passing_rps: float | None = None
    best_goodput_rps = 0.0
    lowest_failing_rps: float | None = None
    last_result: LoadGenExecutionResult | None = None

    def _run_probe(iteration: int, rps: float) -> tuple[LoadGenExecutionResult, bool, float, float, int]:
        step_extra = {
            **extra,
            "request_rate": round(rps, 4),
            "_slo_knee_inner": True,
            "slo_ttft_ms": slo_ttft_ms,
            "slo_tpot_ms": slo_tpot_ms,
        }
        if iteration > 0:
            step_extra["warmup_requests"] = 0
        step_spec = replace(
            spec,
            num_requests=probe_n,
            extra_params=step_extra,
        )
        step_job = f"{job_id}_k{iteration}" if job_id else f"{spec.stage_name}_k{iteration}"
        res = engine.run(step_spec, work_dir=work_dir, job_id=step_job, progress_cb=progress_cb)
        passed, attainment, goodput_rps, compliant = _evaluate_step(
            res.traces,
            slo_ttft_ms=slo_ttft_ms,
            slo_tpot_ms=slo_tpot_ms,
            slo_attainment_min=slo_attainment_min,
            wall_sec=res.normalized.wall_sec,
        )
        trajectory.append(
            {
                "iteration": iteration,
                "request_rate_rps": round(rps, 4),
                "attainment_rate": round(attainment, 4),
                "goodput_rps": round(goodput_rps, 3),
                "slo_compliant_count": compliant,
                "ttft_p95_ms": res.normalized.ttft_p95_ms,
                "tpot_p95_ms": res.normalized.tpot_p95_ms,
                "ok_count": res.normalized.ok_count,
                "total_requests": res.normalized.total_requests,
                "passed_slo": passed,
            }
        )
        all_traces.extend(res.traces)
        return res, passed, attainment, goodput_rps, compliant

    low = min_rps
    high = max_rps

    # Iteration 0: verify lower bound.
    res0, pass0, _att0, gp0, _c0 = _run_probe(0, low)
    last_result = res0
    if pass0:
        best_passing_rps = low
        best_goodput_rps = gp0
        best_result = res0
    else:
        lowest_failing_rps = low

    # Iteration 1: verify upper bound if lower passed and range is non-degenerate.
    next_iter = 1
    if pass0 and max_iterations >= 2 and high > low + 1e-6:
        res1, pass1, _att1, gp1, _c1 = _run_probe(1, high)
        last_result = res1
        next_iter = 2
        if pass1:
            best_passing_rps = high
            best_goodput_rps = max(best_goodput_rps, gp1)
            best_result = res1
        else:
            lowest_failing_rps = high

    # Remaining iterations: binary search within [best_passing_rps, lowest_failing_rps].
    if best_passing_rps is not None and lowest_failing_rps is not None:
        search_low = best_passing_rps
        search_high = lowest_failing_rps
        for it in range(next_iter, max_iterations):
            if search_high - search_low <= max(0.05, min_rps * 0.05):
                break
            mid = 0.5 * (search_low + search_high)
            res_m, pass_m, _att_m, gp_m, _cm = _run_probe(it, mid)
            last_result = res_m
            if pass_m:
                search_low = mid
                best_passing_rps = mid
                best_goodput_rps = max(best_goodput_rps, gp_m)
                best_result = res_m
            else:
                search_high = mid
                lowest_failing_rps = mid

    chosen = best_result or last_result
    assert chosen is not None
    converged = bool(
        (best_passing_rps is not None and lowest_failing_rps is not None)
        or (pass0 and best_passing_rps == high)
        or (not pass0)
    )
    knee_rps = round(best_passing_rps, 4) if best_passing_rps is not None else 0.0
    search_summary = {
        "rate_bounds": [round(min_rps, 4), round(max_rps, 4)],
        "slo_ttft_ms": slo_ttft_ms,
        "slo_tpot_ms": slo_tpot_ms,
        "slo_attainment_min": slo_attainment_min,
        "knee_request_rate_rps": knee_rps,
        "max_goodput_rps": round(best_goodput_rps, 3),
        "lowest_failing_rps": round(lowest_failing_rps, 4) if lowest_failing_rps is not None else None,
        "converged": converged,
        "iterations": len(trajectory),
        "scan_trajectory": trajectory,
    }
    extra_out = dict(chosen.normalized.extra)
    extra_out["slo_knee_search"] = search_summary
    best_step = (
        max((row for row in trajectory if row["passed_slo"]), key=lambda r: r["request_rate_rps"], default=trajectory[0])
    )
    extra_out["goodput"] = {
        "total_requests": best_step["total_requests"],
        "slo_compliant_count": best_step["slo_compliant_count"],
        "slo_attainment_rate": best_step["attainment_rate"],
        "goodput_rps": round(best_goodput_rps, 3),
        "slo_ttft_ms": slo_ttft_ms,
        "slo_tpot_ms": slo_tpot_ms,
    }
    updated_norm = replace(chosen.normalized, extra=extra_out)
    updated_meta = dict(chosen.extra_metadata)
    updated_meta["slo_knee_search"] = search_summary
    return LoadGenExecutionResult(
        normalized=updated_norm,
        traces=tuple(all_traces),
        extra_metadata=updated_meta,
    )
