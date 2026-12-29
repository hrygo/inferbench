"""Adaptive step/binary arrival-rate controller for ``slo_knee_point_finder``."""

from __future__ import annotations

import math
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


def _min_resolution_sample_size(slo_attainment_min: float) -> int:
    gap = max(0.01, round(1.0 - float(slo_attainment_min), 6))
    return max(1, int(math.ceil(round(1.0 / gap, 9))))


def _wilson_interval_95(compliant: int, total: int) -> list[float]:
    n = max(0, int(total))
    if n == 0:
        return [0.0, 0.0]
    k = max(0, min(n, int(compliant)))
    z = 1.959963984540054
    z2 = z * z
    p_hat = k / n
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _evaluate_step(
    traces: tuple[RequestTraceRecord, ...],
    *,
    slo_ttft_ms: float,
    slo_tpot_ms: float,
    slo_attainment_min: float,
    wall_sec: float,
) -> tuple[bool, float, float, int, str]:
    total = len(traces)
    if total == 0:
        return False, 0.0, 0.0, 0, "server_ttft_ms"
    ok_traces = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
    basis = (
        "scheduled_ttft_ms"
        if any(t.scheduled_ttft_ms is not None for t in ok_traces)
        else "server_ttft_ms"
    )
    compliant = 0
    for t in ok_traces:
        eff_ttft = t.scheduled_ttft_ms if t.scheduled_ttft_ms is not None else t.ttft_ms
        if eff_ttft is not None and eff_ttft <= slo_ttft_ms and (t.tpot_ms is None or t.tpot_ms <= slo_tpot_ms):
            compliant += 1
    attainment = compliant / total
    goodput_rps = compliant / max(0.001, wall_sec)
    return attainment >= slo_attainment_min, attainment, goodput_rps, compliant, basis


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
    min_resolution_n = _min_resolution_sample_size(slo_attainment_min)
    if "probe_requests_per_step" in extra and extra.get("probe_requests_per_step") is not None:
        probe_n = max(1, int(extra["probe_requests_per_step"]))
    elif spec.num_requests >= min_resolution_n:
        probe_n = min_resolution_n
    else:
        default_step_n = max(4, spec.num_requests) if spec.num_requests >= 4 else max(1, spec.num_requests)
        probe_n = min(spec.num_requests, default_step_n)
    low_resolution = probe_n < min_resolution_n
    low_resolution_warning = (
        f"probe_requests_per_step={probe_n} < min_resolution_n={min_resolution_n} for "
        f"slo_attainment_min={slo_attainment_min:.2f}; single failure shifts attainment by "
        f"{100.0 / probe_n:.1f}%, reducing knee search precision."
        if low_resolution
        else None
    )

    trajectory: list[dict[str, Any]] = []
    all_traces: list[RequestTraceRecord] = []
    best_passing_rps: float | None = None
    lowest_failing_rps: float | None = None
    probe_wall_sec = 0.0
    last_result: LoadGenExecutionResult | None = None
    observed_basis = "server_ttft_ms"

    def _run_probe(iteration: int, rps: float) -> tuple[LoadGenExecutionResult, bool, float, float, int]:
        nonlocal probe_wall_sec, observed_basis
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
        passed, attainment, goodput_rps, compliant, step_basis = _evaluate_step(
            res.traces,
            slo_ttft_ms=slo_ttft_ms,
            slo_tpot_ms=slo_tpot_ms,
            slo_attainment_min=slo_attainment_min,
            wall_sec=res.normalized.wall_sec,
        )
        if step_basis == "scheduled_ttft_ms":
            observed_basis = "scheduled_ttft_ms"
        step_total = res.normalized.total_requests
        pacing_meta = res.normalized.extra.get("open_loop_pacing")
        sched_p95 = pacing_meta.get("scheduled_ttft_p95_ms") if isinstance(pacing_meta, dict) else None
        trajectory.append(
            {
                "iteration": iteration,
                "request_rate_rps": round(rps, 4),
                "attainment_rate": round(attainment, 4),
                "attainment_ci95": _wilson_interval_95(compliant, step_total),
                "goodput_rps": round(goodput_rps, 3),
                "slo_compliant_count": compliant,
                "ttft_p95_ms": res.normalized.ttft_p95_ms,
                "scheduled_ttft_p95_ms": sched_p95,
                "tpot_p95_ms": res.normalized.tpot_p95_ms,
                "ttft_slo_basis": step_basis,
                "ok_count": res.normalized.ok_count,
                "total_requests": step_total,
                "passed_slo": passed,
            }
        )
        probe_wall_sec += res.normalized.wall_sec
        all_traces.extend(res.traces)
        return res, passed, attainment, goodput_rps, compliant

    low = min_rps
    high = max_rps
    tolerance_rps = max(0.05, min_rps * 0.05)

    # Iteration 0: verify lower bound.
    res0, pass0, _att0, _gp0, _c0 = _run_probe(0, low)
    last_result = res0
    if pass0:
        best_passing_rps = low
    else:
        lowest_failing_rps = low

    # Iteration 1: verify upper bound if lower passed and range is non-degenerate.
    next_iter = 1
    if pass0 and max_iterations >= 2 and high > low + 1e-6:
        res1, pass1, _att1, _gp1, _c1 = _run_probe(1, high)
        last_result = res1
        next_iter = 2
        if pass1:
            best_passing_rps = high
        else:
            lowest_failing_rps = high

    # Remaining iterations: binary search within [best_passing_rps, lowest_failing_rps].
    if best_passing_rps is not None and lowest_failing_rps is not None:
        search_low = best_passing_rps
        search_high = lowest_failing_rps
        for it in range(next_iter, max_iterations):
            if search_high - search_low <= tolerance_rps:
                break
            mid = 0.5 * (search_low + search_high)
            res_m, pass_m, _att_m, _gp_m, _cm = _run_probe(it, mid)
            last_result = res_m
            if pass_m:
                search_low = mid
                best_passing_rps = mid
            else:
                search_high = mid
                lowest_failing_rps = mid

    bracket_width_rps = (
        lowest_failing_rps - best_passing_rps
        if best_passing_rps is not None and lowest_failing_rps is not None
        else None
    )
    if not pass0:
        status = "lower_bound_failed"
    elif best_passing_rps is not None and lowest_failing_rps is None and best_passing_rps >= high:
        status = "upper_bound_saturated"
    elif bracket_width_rps is not None and bracket_width_rps <= tolerance_rps + 1e-9:
        status = "bracketed"
    else:
        status = "budget_exhausted"
    converged = status == "bracketed"

    passed_rows = [row for row in trajectory if row["passed_slo"]]
    best_row = max(
        passed_rows,
        key=lambda row: (row["goodput_rps"], row["request_rate_rps"]),
        default=None,
    )
    best_goodput_rps = float(best_row["goodput_rps"]) if best_row is not None else 0.0
    knee_rps = round(best_passing_rps, 4) if best_passing_rps is not None else 0.0
    search_summary: dict[str, Any] = {
        "rate_bounds": [round(min_rps, 4), round(max_rps, 4)],
        "tolerance_rps": round(tolerance_rps, 4),
        "bracket_width_rps": round(bracket_width_rps, 4) if bracket_width_rps is not None else None,
        "slo_ttft_ms": slo_ttft_ms,
        "slo_tpot_ms": slo_tpot_ms,
        "slo_attainment_min": slo_attainment_min,
        "ttft_slo_basis": observed_basis,
        "probe_requests_per_step": probe_n,
        "min_resolution_n": min_resolution_n,
        "low_resolution": low_resolution,
        "status": status,
        "knee_request_rate_rps": knee_rps,
        "knee_attainment_ci95": best_row["attainment_ci95"] if best_row is not None else [0.0, 0.0],
        "max_goodput_rps": round(best_goodput_rps, 3),
        "lowest_failing_rps": round(lowest_failing_rps, 4) if lowest_failing_rps is not None else None,
        "converged": converged,
        "iterations": len(trajectory),
        "best_step_request_rate_rps": best_row["request_rate_rps"] if best_row is not None else None,
        "scan_trajectory": trajectory,
    }
    if low_resolution_warning is not None:
        search_summary["low_resolution_warning"] = low_resolution_warning
    goodput_summary = {
        "total_requests": best_row["total_requests"] if best_row is not None else 0,
        "slo_compliant_count": best_row["slo_compliant_count"] if best_row is not None else 0,
        "slo_attainment_rate": best_row["attainment_rate"] if best_row is not None else 0.0,
        "attainment_ci95": best_row["attainment_ci95"] if best_row is not None else [0.0, 0.0],
        "goodput_rps": round(best_goodput_rps, 3),
        "slo_ttft_ms": slo_ttft_ms,
        "slo_tpot_ms": slo_tpot_ms,
        "ttft_slo_basis": observed_basis,
        "step_request_rate_rps": best_row["request_rate_rps"] if best_row is not None else None,
    }

    from inferbench.adapters.loadgen.sse_metrics import aggregate_bench_result

    assert last_result is not None
    agg_meta = dict(last_result.extra_metadata)
    normalized = aggregate_bench_result(
        spec=spec,
        traces=all_traces,
        wall_sec=max(0.001, probe_wall_sec),
        meta=agg_meta,
    )
    extra_out = dict(normalized.extra)
    extra_out["slo_knee_search"] = search_summary
    extra_out["goodput"] = goodput_summary
    if low_resolution_warning is not None:
        extra_out["low_resolution_warning"] = low_resolution_warning
    updated_norm = replace(normalized, extra=extra_out)
    updated_meta = dict(agg_meta)
    updated_meta["slo_knee_search"] = search_summary
    updated_meta["goodput"] = goodput_summary
    if low_resolution_warning is not None:
        updated_meta["low_resolution_warning"] = low_resolution_warning
    return LoadGenExecutionResult(
        normalized=updated_norm,
        traces=tuple(all_traces),
        extra_metadata=updated_meta,
    )
