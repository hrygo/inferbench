"""Statistical Wilson 95% CI sequential & coarse-to-fine controller for ``slo_knee_point_finder``."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.transport_common import parse_optional_bool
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
    traces: tuple[RequestTraceRecord, ...] | list[RequestTraceRecord],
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


def _is_present(val: Any) -> bool:
    return val is not None and str(val).strip() != ""


def run_slo_knee_search(
    engine: Any,
    spec: StageSpec,
    *,
    work_dir: Path,
    job_id: str = "",
    progress_cb: ProgressCallback | None = None,
) -> LoadGenExecutionResult:
    """Coarse-to-fine + Wilson 95% CI sequential search over open-loop arrival rates."""
    extra = dict(spec.extra_params or {})
    min_rps, max_rps = _parse_rate_bounds(extra)
    raw_ttft = extra.get("slo_ttft_ms")
    slo_ttft_ms = float(raw_ttft) if _is_present(raw_ttft) else 2000.0
    raw_tpot = extra.get("slo_tpot_ms")
    slo_tpot_ms = float(raw_tpot) if _is_present(raw_tpot) else 50.0
    raw_att = extra.get("slo_attainment_min")
    slo_attainment_min = max(
        0.0,
        min(1.0, float(raw_att) if _is_present(raw_att) else 0.95),
    )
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

    has_explicit_max_probe = _is_present(extra.get("max_probe_requests_per_step"))
    has_explicit_confirm = _is_present(extra.get("confirm_requests"))
    use_sequential_ci = has_explicit_max_probe or parse_optional_bool(
        extra.get("sequential_wilson_ci"),
        default=not low_resolution,
    )
    if has_explicit_max_probe:
        max_probe_n = max(probe_n, min(400, int(extra["max_probe_requests_per_step"])))
    elif use_sequential_ci:
        max_probe_n = max(probe_n, min(100, probe_n * 4))
    else:
        max_probe_n = probe_n

    raw_strategy = str(extra.get("search_strategy") or "").strip().lower()
    if raw_strategy in ("doubling_binary", "bracket_binary"):
        search_strategy = raw_strategy
    else:
        search_strategy = "doubling_binary" if not low_resolution else "bracket_binary"

    if has_explicit_confirm:
        confirm_n = max(0, int(extra["confirm_requests"]))
    elif not low_resolution:
        confirm_n = max(100, probe_n)
    else:
        confirm_n = 0

    raw_cd = extra.get("step_cooldown_sec", 0.0)
    step_cooldown_sec = max(0.0, min(120.0, float(raw_cd or 0.0))) if _is_present(raw_cd) else 0.0
    sleep_fn: Callable[[float], None] = (
        extra["_cooldown_sleep_fn"]
        if callable(extra.get("_cooldown_sleep_fn"))
        else time.sleep
    )
    base_seed = int(extra.get("seed", 42) or 42)

    trajectory: list[dict[str, Any]] = []
    all_traces: list[RequestTraceRecord] = []
    best_passing_rps: float | None = None
    lowest_failing_rps: float | None = None
    probe_wall_sec = 0.0
    total_cooldown_sec = 0.0
    last_result: LoadGenExecutionResult | None = None
    step_results: dict[int, LoadGenExecutionResult] = {}
    observed_basis = "server_ttft_ms"

    def _maybe_cooldown(iteration: int) -> None:
        nonlocal total_cooldown_sec
        if iteration > 0 and step_cooldown_sec > 0.0:
            sleep_fn(step_cooldown_sec)
            total_cooldown_sec += step_cooldown_sec

    def _clean_step_extra(rps: float, *, first_batch_of_first_iter: bool, seed_val: int) -> dict[str, Any]:
        step_extra = {
            k: v
            for k, v in extra.items()
            if k != "_cooldown_sleep_fn"
        }
        step_extra.update(
            {
                "request_rate": round(rps, 4),
                "_slo_knee_inner": True,
                "slo_ttft_ms": slo_ttft_ms,
                "slo_tpot_ms": slo_tpot_ms,
                "seed": seed_val,
            }
        )
        step_extra.pop("duration_sec", None)
        if not first_batch_of_first_iter:
            step_extra["warmup_requests"] = 0
        return step_extra

    def _run_probe(iteration: int, rps: float) -> tuple[LoadGenExecutionResult, bool, float, float, int]:
        nonlocal probe_wall_sec, observed_basis
        _maybe_cooldown(iteration)
        step_traces: list[RequestTraceRecord] = []
        step_wall_sec = 0.0
        norm_total_sum = 0
        ok_count_sum = 0
        batches_run = 0
        step_rate_throttled = False
        step_achieved_rps: float | None = None
        sched_p95: float | None = None
        last_batch_res: LoadGenExecutionResult | None = None
        decision_basis = "point_estimate"
        passed = False
        attainment = 0.0
        goodput_rps = 0.0
        compliant = 0
        ci95 = [0.0, 0.0]

        while True:
            rem_budget = max_probe_n - len(step_traces)
            batch_n = probe_n if batches_run == 0 else min(probe_n, max(1, rem_budget))
            seed_val = base_seed + iteration * 997 + batches_run * 131
            step_extra = _clean_step_extra(
                rps,
                first_batch_of_first_iter=(iteration == 0 and batches_run == 0),
                seed_val=seed_val,
            )
            step_spec = replace(spec, num_requests=batch_n, extra_params=step_extra)
            suffix = f"k{iteration}" if batches_run == 0 else f"k{iteration}b{batches_run}"
            step_job = f"{job_id}_{suffix}" if job_id else f"{spec.stage_name}_{suffix}"
            batch_res = engine.run(step_spec, work_dir=work_dir, job_id=step_job, progress_cb=progress_cb)
            last_batch_res = batch_res
            batches_run += 1
            step_traces.extend(batch_res.traces)
            step_wall_sec += max(0.0, float(batch_res.normalized.wall_sec or 0.0))
            b_total = int(batch_res.normalized.total_requests or len(batch_res.traces))
            norm_total_sum += b_total
            ok_count_sum += int(batch_res.normalized.ok_count or 0)
            pacing_meta = batch_res.normalized.extra.get("open_loop_pacing")
            if isinstance(pacing_meta, dict):
                if pacing_meta.get("rate_throttled"):
                    step_rate_throttled = True
                if pacing_meta.get("achieved_dispatch_rps") is not None:
                    step_achieved_rps = pacing_meta.get("achieved_dispatch_rps")
                if pacing_meta.get("scheduled_ttft_p95_ms") is not None:
                    sched_p95 = pacing_meta.get("scheduled_ttft_p95_ms")

            passed, attainment, goodput_rps, compliant, step_basis = _evaluate_step(
                step_traces,
                slo_ttft_ms=slo_ttft_ms,
                slo_tpot_ms=slo_tpot_ms,
                slo_attainment_min=slo_attainment_min,
                wall_sec=step_wall_sec,
            )
            if step_basis == "scheduled_ttft_ms":
                observed_basis = "scheduled_ttft_ms"
            ci95 = _wilson_interval_95(compliant, len(step_traces))

            if not use_sequential_ci or max_probe_n <= probe_n:
                decision_basis = "point_estimate"
                break
            if ci95[0] >= slo_attainment_min:
                passed = True
                decision_basis = "wilson_ci_pass"
                break
            if ci95[1] < slo_attainment_min:
                passed = False
                decision_basis = "wilson_ci_fail"
                break
            if (
                len(step_traces) >= max_probe_n
                or len(batch_res.traces) < batch_n
                or step_rate_throttled
            ):
                decision_basis = "max_budget_point_estimate"
                break

        assert last_batch_res is not None
        if batches_run > 1:
            from inferbench.adapters.loadgen.sse_metrics import aggregate_bench_result

            merged_meta = dict(last_batch_res.extra_metadata)
            merged_norm = aggregate_bench_result(
                spec=replace(
                    spec,
                    num_requests=len(step_traces),
                    extra_params={**extra, "request_rate": round(rps, 4), "steady_state_window_mode": "off"},
                ),
                traces=list(step_traces),
                wall_sec=max(0.001, step_wall_sec),
                meta=merged_meta,
            )
            res_out = LoadGenExecutionResult(
                normalized=merged_norm,
                traces=tuple(step_traces),
                extra_metadata=merged_meta,
            )
        else:
            res_out = last_batch_res

        step_total = len(step_traces)
        step_results[iteration] = res_out
        row: dict[str, Any] = {
            "iteration": iteration,
            "request_rate_rps": round(rps, 4),
            "attainment_rate": round(attainment, 4),
            "attainment_ci95": ci95,
            "goodput_rps": round(goodput_rps, 3),
            "slo_compliant_count": compliant,
            "ttft_p95_ms": res_out.normalized.ttft_p95_ms,
            "scheduled_ttft_p95_ms": sched_p95,
            "tpot_p95_ms": res_out.normalized.tpot_p95_ms,
            "ttft_slo_basis": observed_basis if sched_p95 is not None else (
                "scheduled_ttft_ms" if any(t.scheduled_ttft_ms is not None for t in step_traces) else "server_ttft_ms"
            ),
            "ok_count": ok_count_sum,
            "total_requests": norm_total_sum if norm_total_sum > 0 else step_total,
            "evaluated_trace_count": step_total,
            "batches": batches_run,
            "decision_basis": decision_basis,
            "passed_slo": passed,
        }
        if step_rate_throttled:
            row["rate_throttled"] = True
        if step_achieved_rps is not None:
            row["achieved_dispatch_rps"] = step_achieved_rps
        if norm_total_sum > step_total:
            row["sample_truncated"] = True
        trajectory.append(row)
        probe_wall_sec += step_wall_sec
        all_traces.extend(step_traces)
        return res_out, passed, attainment, goodput_rps, compliant

    low = min_rps
    high = max_rps
    base_tolerance_rps = max(0.05, min_rps * 0.05)

    # Iteration 0: verify lower bound.
    res0, pass0, _att0, _gp0, _c0 = _run_probe(0, low)
    last_result = res0
    if pass0:
        best_passing_rps = low
    else:
        lowest_failing_rps = low

    next_iter = 1
    if pass0 and max_iterations >= 2 and high > low + 1e-6:
        if search_strategy == "doubling_binary":
            cand = min(high, low * 2.0)
            while next_iter < max_iterations:
                if next_iter == max_iterations - 1 and lowest_failing_rps is None:
                    cand = high
                res_c, pass_c, _att_c, _gp_c, _cc = _run_probe(next_iter, cand)
                last_result = res_c
                next_iter += 1
                if pass_c:
                    best_passing_rps = cand
                    if cand >= high - 1e-6:
                        break
                    cand = min(high, cand * 2.0)
                else:
                    lowest_failing_rps = cand
                    break
        else:
            res1, pass1, _att1, _gp1, _c1 = _run_probe(1, high)
            last_result = res1
            next_iter = 2
            if pass1:
                best_passing_rps = high
            else:
                lowest_failing_rps = high

    if best_passing_rps is not None and lowest_failing_rps is not None:
        search_low = best_passing_rps
        search_high = lowest_failing_rps
        for it in range(next_iter, max_iterations):
            step_tol = (
                max(base_tolerance_rps, search_low * 0.05)
                if search_strategy == "doubling_binary"
                else base_tolerance_rps
            )
            if search_high - search_low <= step_tol:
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

    tolerance_rps = (
        max(base_tolerance_rps, best_passing_rps * 0.05)
        if (search_strategy == "doubling_binary" and best_passing_rps is not None)
        else base_tolerance_rps
    )
    bracket_width_rps = (
        lowest_failing_rps - best_passing_rps
        if best_passing_rps is not None and lowest_failing_rps is not None
        else None
    )
    lowest_failing_row = min(
        (row for row in trajectory if not row["passed_slo"]),
        key=lambda row: row["request_rate_rps"],
        default=None,
    )
    failing_bound_throttled = bool(lowest_failing_row and lowest_failing_row.get("rate_throttled"))
    if failing_bound_throttled:
        status = "client_throttled"
    elif not pass0:
        status = "lower_bound_failed"
    elif best_passing_rps is not None and lowest_failing_rps is None and best_passing_rps >= high - 1e-6:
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
    knee_row = max(
        passed_rows,
        key=lambda row: (row["request_rate_rps"], row["goodput_rps"]),
        default=None,
    )
    best_goodput_rps = float(best_row["goodput_rps"]) if best_row is not None else 0.0
    knee_rps = round(best_passing_rps, 4) if best_passing_rps is not None else 0.0
    any_throttled = any(bool(row.get("rate_throttled")) for row in trajectory)

    confirmation_summary: dict[str, Any] | None = None
    confirm_res: LoadGenExecutionResult | None = None
    if converged and confirm_n > 0 and knee_rps > 0.0 and not any_throttled:
        _maybe_cooldown(len(trajectory))
        confirm_extra = _clean_step_extra(
            knee_rps,
            first_batch_of_first_iter=False,
            seed_val=base_seed + 7919,
        )
        confirm_spec = replace(spec, num_requests=confirm_n, extra_params=confirm_extra)
        confirm_job = f"{job_id}_confirm" if job_id else f"{spec.stage_name}_confirm"
        confirm_res = engine.run(confirm_spec, work_dir=work_dir, job_id=confirm_job, progress_cb=progress_cb)
        c_passed, c_att, c_gp, c_comp, c_basis = _evaluate_step(
            confirm_res.traces,
            slo_ttft_ms=slo_ttft_ms,
            slo_tpot_ms=slo_tpot_ms,
            slo_attainment_min=slo_attainment_min,
            wall_sec=confirm_res.normalized.wall_sec,
        )
        if c_basis == "scheduled_ttft_ms":
            observed_basis = "scheduled_ttft_ms"
        c_total = len(confirm_res.traces)
        c_ci95 = _wilson_interval_95(c_comp, c_total)
        c_pacing = confirm_res.normalized.extra.get("open_loop_pacing")
        c_throttled = bool(c_pacing.get("rate_throttled")) if isinstance(c_pacing, dict) else False
        if c_throttled:
            any_throttled = True
        confirmation_summary = {
            "request_rate_rps": knee_rps,
            "requested_requests": confirm_n,
            "total_requests": int(confirm_res.normalized.total_requests or c_total),
            "evaluated_trace_count": c_total,
            "ok_count": confirm_res.normalized.ok_count,
            "slo_compliant_count": c_comp,
            "attainment_rate": round(c_att, 4),
            "attainment_ci95": c_ci95,
            "goodput_rps": round(c_gp, 3),
            "ttft_p95_ms": confirm_res.normalized.ttft_p95_ms,
            "scheduled_ttft_p95_ms": c_pacing.get("scheduled_ttft_p95_ms") if isinstance(c_pacing, dict) else None,
            "tpot_p95_ms": confirm_res.normalized.tpot_p95_ms,
            "sample_confidence": confirm_res.normalized.extra.get("sample_confidence"),
            "rate_throttled": c_throttled,
            "passed_slo": c_passed and not c_throttled,
        }
        if c_throttled:
            status = "client_throttled"
            converged = False
        elif not c_passed:
            status = "confirmation_failed"
            converged = False
        else:
            best_goodput_rps = max(best_goodput_rps, float(c_gp))

    throttled_warning = (
        "One or more SLO knee probe steps reported client-side open_loop_pacing.rate_throttled=true; "
        "raise open_loop_max_in_flight or client capacity before treating the knee as server saturation."
        if any_throttled
        else None
    )
    knee_ci = (
        confirmation_summary["attainment_ci95"]
        if (confirmation_summary is not None and confirmation_summary.get("passed_slo"))
        else (knee_row["attainment_ci95"] if knee_row is not None else [0.0, 0.0])
    )
    search_summary: dict[str, Any] = {
        "rate_bounds": [round(min_rps, 4), round(max_rps, 4)],
        "search_strategy": search_strategy,
        "sequential_wilson_ci": bool(use_sequential_ci and max_probe_n > probe_n),
        "tolerance_rps": round(tolerance_rps, 4),
        "bracket_width_rps": round(bracket_width_rps, 4) if bracket_width_rps is not None else None,
        "slo_ttft_ms": slo_ttft_ms,
        "slo_tpot_ms": slo_tpot_ms,
        "slo_attainment_min": slo_attainment_min,
        "ttft_slo_basis": observed_basis,
        "probe_requests_per_step": probe_n,
        "max_probe_requests_per_step": max_probe_n,
        "confirm_requests": confirm_n,
        "step_cooldown_sec": round(step_cooldown_sec, 3),
        "total_cooldown_sec": round(total_cooldown_sec, 3),
        "min_resolution_n": min_resolution_n,
        "low_resolution": low_resolution,
        "any_step_rate_throttled": any_throttled,
        "status": status,
        "knee_request_rate_rps": knee_rps,
        "knee_attainment_ci95": knee_ci,
        "best_step_attainment_ci95": best_row["attainment_ci95"] if best_row is not None else [0.0, 0.0],
        "max_goodput_rps": round(best_goodput_rps, 3),
        "lowest_failing_rps": round(lowest_failing_rps, 4) if lowest_failing_rps is not None else None,
        "converged": converged,
        "iterations": len(trajectory),
        "probe_trace_count": len(all_traces),
        "best_step_request_rate_rps": best_row["request_rate_rps"] if best_row is not None else None,
        "scan_trajectory": trajectory,
    }
    if confirmation_summary is not None:
        search_summary["confirmation_step"] = confirmation_summary
    if low_resolution_warning is not None:
        search_summary["low_resolution_warning"] = low_resolution_warning
    if throttled_warning is not None:
        search_summary["client_throttled_warning"] = throttled_warning

    use_confirm_as_truth = (
        confirm_res is not None
        and confirmation_summary is not None
        and bool(confirmation_summary.get("passed_slo"))
    )
    if use_confirm_as_truth and confirmation_summary is not None:
        goodput_summary: dict[str, Any] = {
            "total_requests": confirmation_summary["evaluated_trace_count"],
            "slo_compliant_count": confirmation_summary["slo_compliant_count"],
            "slo_attainment_rate": confirmation_summary["attainment_rate"],
            "attainment_ci95": confirmation_summary["attainment_ci95"],
            "goodput_rps": confirmation_summary["goodput_rps"],
            "slo_ttft_ms": slo_ttft_ms,
            "slo_tpot_ms": slo_tpot_ms,
            "ttft_slo_basis": observed_basis,
            "step_request_rate_rps": knee_rps,
            "source": "confirmation_step",
        }
    else:
        goodput_summary = {
            "total_requests": best_row["evaluated_trace_count"] if best_row is not None else 0,
            "slo_compliant_count": best_row["slo_compliant_count"] if best_row is not None else 0,
            "slo_attainment_rate": best_row["attainment_rate"] if best_row is not None else 0.0,
            "attainment_ci95": best_row["attainment_ci95"] if best_row is not None else [0.0, 0.0],
            "goodput_rps": round(best_goodput_rps, 3),
            "slo_ttft_ms": slo_ttft_ms,
            "slo_tpot_ms": slo_tpot_ms,
            "ttft_slo_basis": observed_basis,
            "step_request_rate_rps": best_row["request_rate_rps"] if best_row is not None else None,
        }
        if best_row is not None and best_row.get("sample_truncated"):
            goodput_summary["sample_truncated"] = True

    from inferbench.adapters.loadgen.sse_metrics import aggregate_bench_result

    assert last_result is not None
    if use_confirm_as_truth and confirm_res is not None:
        ref_result: LoadGenExecutionResult | None = confirm_res
        ref_scope = "confirmation_step"
        final_traces = list(confirm_res.traces)
        final_wall_sec = max(0.001, float(confirm_res.normalized.wall_sec or 0.001))
    else:
        if confirm_res is not None:
            all_traces.extend(confirm_res.traces)
            probe_wall_sec += max(0.0, float(confirm_res.normalized.wall_sec or 0.0))
        ref_result = step_results.get(int(best_row["iteration"])) if best_row is not None else last_result
        ref_scope = "best_step" if best_row is not None else "last_probe"
        final_traces = all_traces
        final_wall_sec = max(0.001, probe_wall_sec)

    agg_meta = dict((ref_result or last_result).extra_metadata)
    agg_meta.pop("steady_state_summary", None)
    agg_meta.pop("goodput", None)
    if isinstance(agg_meta.get("open_loop_pacing"), dict):
        agg_meta["open_loop_pacing"] = {**agg_meta["open_loop_pacing"], "scope": ref_scope}
    agg_spec = replace(
        spec,
        extra_params={
            **{k: v for k, v in extra.items() if k != "_cooldown_sleep_fn"},
            "steady_state_window_mode": "off",
            "steady_state_trim_pct": 0.0,
        },
    )
    normalized = aggregate_bench_result(
        spec=agg_spec,
        traces=final_traces,
        wall_sec=final_wall_sec,
        meta=agg_meta,
    )
    extra_out = dict(normalized.extra)
    extra_out["slo_knee_search"] = search_summary
    extra_out["goodput"] = goodput_summary
    if low_resolution_warning is not None:
        extra_out["low_resolution_warning"] = low_resolution_warning
    if throttled_warning is not None:
        extra_out["client_throttled_warning"] = throttled_warning
    updated_norm = replace(normalized, extra=extra_out)
    updated_meta = dict(agg_meta)
    updated_meta["slo_knee_search"] = search_summary
    updated_meta["goodput"] = goodput_summary
    if low_resolution_warning is not None:
        updated_meta["low_resolution_warning"] = low_resolution_warning
    if throttled_warning is not None:
        updated_meta["client_throttled_warning"] = throttled_warning
    return LoadGenExecutionResult(
        normalized=updated_norm,
        traces=tuple(final_traces),
        extra_metadata=updated_meta,
    )
