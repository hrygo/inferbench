"""Pure-domain steady-state windowing and sample confidence classification (zero I/O)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord

VALID_STEADY_STATE_MODES: frozenset[str] = frozenset({"off", "trim_pct", "full_concurrency"})
_MIN_WINDOW_NS = 1_000_000


def classify_sample_confidence(ok_count: int) -> str:
    """Classify statistical confidence tier from successful sample count."""
    n = max(0, int(ok_count or 0))
    if n < 20:
        return "smoke"
    if n < 100:
        return "indicative"
    return "stable"


def validate_steady_state_config(raw_mode: Any, raw_trim_pct: Any = 0.0) -> tuple[str | None, float | None]:
    """Validate steady-state window mode and trim percentage, rounding before checks."""
    mode: str | None = None
    if raw_mode is not None and str(raw_mode).strip() != "":
        mode = str(raw_mode).strip().lower()
        if mode not in VALID_STEADY_STATE_MODES:
            raise ValueError(
                f"Invalid steady_state_window_mode {raw_mode!r}; supported={sorted(VALID_STEADY_STATE_MODES)}"
            )
    trim_val: float | None = None
    if raw_trim_pct is not None and str(raw_trim_pct).strip() != "":
        if isinstance(raw_trim_pct, bool):
            raise ValueError("steady_state_trim_pct must be a finite number between 0.0 and 0.35, got bool")
        try:
            parsed = float(raw_trim_pct)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"steady_state_trim_pct must be a finite number, got {raw_trim_pct!r}") from exc
        if not math.isfinite(parsed) or not (0.0 <= parsed <= 0.35):
            raise ValueError("steady_state_trim_pct must be between 0.0 and 0.35")
        trim_val = round(parsed, 4)
    if mode == "trim_pct" and (trim_val is None or trim_val <= 0.0):
        raise ValueError("steady_state_window_mode='trim_pct' requires steady_state_trim_pct > 0.0")
    return mode, trim_val


def resolve_steady_state_mode(raw_mode: Any, raw_trim_pct: Any = 0.0) -> tuple[str, float]:
    """Normalize steady-state window mode and trim percentage ([0.0, 0.35])."""
    if isinstance(raw_trim_pct, bool):
        trim_pct = 0.0
    else:
        try:
            parsed = float(raw_trim_pct or 0.0)
            trim_pct = max(0.0, min(0.35, parsed)) if math.isfinite(parsed) else 0.0
        except (TypeError, ValueError, OverflowError):
            trim_pct = 0.0
    if raw_mode is None or str(raw_mode).strip() == "":
        return ("trim_pct", trim_pct) if trim_pct > 0.0 else ("off", 0.0)
    mode = str(raw_mode).strip().lower()
    if mode not in VALID_STEADY_STATE_MODES:
        return ("off", 0.0)
    if mode == "trim_pct" and trim_pct <= 0.0:
        return ("off", 0.0)
    return mode, trim_pct


def _trace_start_ns(trace: RequestTraceRecord) -> int:
    if trace.dispatch_start_ns is not None and int(trace.dispatch_start_ns) > 0:
        return int(trace.dispatch_start_ns)
    return int(trace.ts_start_ns)


def _trace_first_token_ns(trace: RequestTraceRecord, start_ns: int, end_ns: int) -> int | None:
    if trace.first_token_ts_ns is not None and int(trace.first_token_ts_ns) > 0:
        return min(end_ns, max(start_ns, int(trace.first_token_ts_ns)))
    eff_server_ttft = trace.server_ttft_ms if trace.server_ttft_ms is not None else trace.ttft_ms
    if eff_server_ttft is not None and eff_server_ttft >= 0:
        return min(end_ns, start_ns + int(round(float(eff_server_ttft) * 1_000_000.0)))
    return None


def _build_concurrency_events(traces: Sequence[RequestTraceRecord]) -> list[tuple[int, int]]:
    events: list[tuple[int, int]] = []
    for tr in traces:
        s_ns = _trace_start_ns(tr)
        e_ns = int(tr.ts_end_ns)
        if s_ns <= 0 or e_ns <= s_ns:
            continue
        events.append((s_ns, 1))
        events.append((e_ns, -1))
    # Process completions (-1) before arrivals (+1) at identical nanosecond timestamps.
    events.sort(key=lambda item: (item[0], item[1]))
    return events


def _scan_full_concurrency_window(
    events: Sequence[tuple[int, int]],
    *,
    target_concurrency: int,
) -> tuple[int | None, int | None, int]:
    cur = 0
    peak = 0
    first_full_ns: int | None = None
    last_full_ns: int | None = None
    for ts_ns, delta in events:
        prev = cur
        cur += delta
        if cur > peak:
            peak = cur
        if prev < target_concurrency and cur >= target_concurrency and first_full_ns is None:
            first_full_ns = ts_ns
        if prev >= target_concurrency and cur < target_concurrency:
            last_full_ns = ts_ns
    return first_full_ns, last_full_ns, peak


def _full_concurrency_duty_ratio(
    events: Sequence[tuple[int, int]],
    *,
    target_concurrency: int,
    w_start_ns: int,
    w_end_ns: int,
) -> float:
    span = w_end_ns - w_start_ns
    if span <= 0:
        return 0.0
    cur = 0
    prev_ts = w_start_ns
    full_ns = 0
    for ts_ns, delta in events:
        if ts_ns >= w_end_ns:
            if cur >= target_concurrency:
                full_ns += w_end_ns - prev_ts
            break
        if ts_ns > w_start_ns:
            if cur >= target_concurrency:
                full_ns += ts_ns - prev_ts
            prev_ts = ts_ns
        cur += delta
    else:
        if prev_ts < w_end_ns and cur >= target_concurrency:
            full_ns += w_end_ns - prev_ts
    return round(min(1.0, full_ns / span), 4)


def _pct_round(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    val = percentile(values, q)
    return round(val, 2) if val is not None else None


def build_skipped_steady_state_summary(
    *,
    mode: Any,
    trim_pct: Any,
    target_concurrency: int,
    total_ok_count: int,
    reason: str,
) -> dict[str, Any] | None:
    """Return an explicit degraded summary when streaming/truncation prevents windowing."""
    req_mode, eff_trim = resolve_steady_state_mode(mode, trim_pct)
    if req_mode == "off":
        return None
    return {
        "requested_mode": req_mode,
        "effective_mode": "skipped_stream_truncated",
        "degraded_reason": reason,
        "target_concurrency": max(1, int(target_concurrency or 1)),
        "peak_concurrency_observed": 0,
        "trim_pct": round(eff_trim, 4),
        "total_ok_count": max(0, int(total_ok_count or 0)),
        "in_window_ok_count": 0,
        "effective_sample_ratio": 0.0,
        "agg_output_tps": None,
    }


def compute_steady_state_summary(
    traces: Sequence[RequestTraceRecord],
    *,
    target_concurrency: int,
    mode: str | None = "off",
    trim_pct: float = 0.0,
    is_open_loop: bool = False,
) -> dict[str, Any] | None:
    """Compute steady-state windowed throughput and latency percentiles excluding ramp-up/down."""
    req_mode, eff_trim = resolve_steady_state_mode(mode, trim_pct)
    if req_mode == "off":
        return None

    target_c = max(1, int(target_concurrency or 1))
    ok_traces = [
        t
        for t in traces
        if not t.error_code
        and 200 <= int(t.http_status) < 300
        and int(t.ts_end_ns) >= _trace_start_ns(t)
    ]
    if not ok_traces:
        return {
            "requested_mode": req_mode,
            "effective_mode": "fallback_full_span",
            "degraded_reason": "no_ok_samples",
            "target_concurrency": target_c,
            "peak_concurrency_observed": 0,
            "trim_pct": round(eff_trim, 4),
            "total_ok_count": 0,
            "in_window_ok_count": 0,
            "effective_sample_ratio": 0.0,
            "agg_output_tps": 0.0,
        }

    valid_occupancy_traces = [
        t
        for t in traces
        if t.error_code != "ABORTED"
        and _trace_start_ns(t) > 0
        and int(t.ts_end_ns) > _trace_start_ns(t)
    ]
    occ_events = _build_concurrency_events(valid_occupancy_traces or ok_traces)
    starts = [_trace_start_ns(t) for t in ok_traces]
    ends = [max(s, int(t.ts_end_ns)) for s, t in zip(starts, ok_traces, strict=False)]
    t_min_ns = min(starts)
    t_max_ns = max(ends)
    full_span_ns = max(1, t_max_ns - t_min_ns)
    f_start, f_end, peak_c = _scan_full_concurrency_window(occ_events, target_concurrency=target_c)

    effective_mode = req_mode
    degraded_reason: str | None = None
    w_start_ns = t_min_ns
    w_end_ns = t_max_ns

    if len(ok_traces) < 4:
        effective_mode = "fallback_full_span"
        degraded_reason = f"insufficient_ok_samples:{len(ok_traces)}<4"
    elif req_mode == "full_concurrency" and is_open_loop:
        eff_trim = eff_trim if eff_trim > 0.0 else 0.1
        cut = int(full_span_ns * eff_trim)
        if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
            w_start_ns = t_min_ns + cut
            w_end_ns = t_max_ns - cut
            effective_mode = "trim_pct"
            degraded_reason = "open_loop_uses_trim_pct_instead_of_full_concurrency"
        else:
            effective_mode = "fallback_full_span"
            degraded_reason = "open_loop_uses_trim_pct_instead_of_full_concurrency;trimmed_window_too_short"
    elif req_mode == "full_concurrency":
        if f_start is not None and f_end is not None and (f_end - f_start) >= _MIN_WINDOW_NS:
            w_start_ns, w_end_ns = f_start, f_end
        else:
            reason = (
                f"target_concurrency_not_sustained:peak={peak_c}<target={target_c}"
                if peak_c < target_c
                else f"full_concurrency_window_too_short:peak={peak_c},target={target_c}"
            )
            if eff_trim > 0.0:
                cut = int(full_span_ns * eff_trim)
                if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
                    w_start_ns = t_min_ns + cut
                    w_end_ns = t_max_ns - cut
                    effective_mode = "trim_pct"
                    degraded_reason = f"{reason};fallback_to_trim_pct"
                else:
                    effective_mode = "fallback_full_span"
                    degraded_reason = f"{reason};trimmed_window_too_short"
            else:
                effective_mode = "fallback_full_span"
                degraded_reason = reason
    elif req_mode == "trim_pct":
        cut = int(full_span_ns * eff_trim)
        if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
            w_start_ns = t_min_ns + cut
            w_end_ns = t_max_ns - cut
        else:
            effective_mode = "fallback_full_span"
            degraded_reason = "trimmed_window_too_short"

    win_span_ns = max(1, w_end_ns - w_start_ns)
    window_sec = max(1e-6, win_span_ns / 1_000_000_000.0)

    window_tokens = 0.0
    overlap_count = 0
    used_token_overlap = False
    completed_in_window: list[RequestTraceRecord] = []
    active_overlap_traces: list[RequestTraceRecord] = []

    for tr, s_ns, e_ns in zip(ok_traces, starts, ends, strict=False):
        if s_ns <= w_end_ns and e_ns >= w_start_ns:
            overlap_count += 1
            active_overlap_traces.append(tr)
        if w_start_ns <= e_ns <= w_end_ns:
            completed_in_window.append(tr)

        comp = max(0, int(tr.completion_tokens or 0))
        if comp <= 0:
            continue
        ft_ns = _trace_first_token_ns(tr, s_ns, e_ns)
        if ft_ns is not None and e_ns > ft_ns:
            used_token_overlap = True
            first_tok = 1.0 if w_start_ns <= ft_ns <= w_end_ns else 0.0
            rem = max(0, comp - 1)
            if rem > 0:
                ov_s = max(ft_ns, w_start_ns)
                ov_e = min(e_ns, w_end_ns)
                if ov_e > ov_s:
                    window_tokens += first_tok + rem * ((ov_e - ov_s) / (e_ns - ft_ns))
                else:
                    window_tokens += first_tok
            else:
                window_tokens += first_tok
        elif w_start_ns <= e_ns <= w_end_ns:
            window_tokens += float(comp)

    min_lat_samples = min(4, len(ok_traces))
    if len(completed_in_window) >= min_lat_samples:
        lat_traces = completed_in_window
        latency_basis = "completed_in_window"
    elif active_overlap_traces:
        lat_traces = active_overlap_traces
        latency_basis = "active_overlap"
    else:
        lat_traces = list(ok_traces)
        latency_basis = "fallback_all_ok"
        degraded_reason = (
            f"{degraded_reason};no_ok_overlap_in_window" if degraded_reason else "no_ok_overlap_in_window"
        )

    ttfts = [float(t.ttft_ms) for t in lat_traces if t.ttft_ms is not None]
    sched_ttfts = [float(t.scheduled_ttft_ms) for t in lat_traces if t.scheduled_ttft_ms is not None]
    tpots = [float(t.tpot_ms) for t in lat_traces if t.tpot_ms is not None]
    itls = [float(t.itl_ms) for t in lat_traces if t.itl_ms is not None]

    summary: dict[str, Any] = {
        "requested_mode": req_mode,
        "effective_mode": effective_mode,
        "degraded_reason": degraded_reason,
        "target_concurrency": target_c,
        "peak_concurrency_observed": peak_c,
        "trim_pct": round(eff_trim, 4),
        "window_start_ns": w_start_ns,
        "window_end_ns": w_end_ns,
        "window_sec": round(window_sec, 4),
        "full_span_sec": round(full_span_ns / 1_000_000_000.0, 4),
        "window_coverage_ratio": round(min(1.0, win_span_ns / full_span_ns), 4),
        "full_concurrency_duty_ratio": _full_concurrency_duty_ratio(
            occ_events,
            target_concurrency=target_c,
            w_start_ns=w_start_ns,
            w_end_ns=w_end_ns,
        ),
        "total_ok_count": len(ok_traces),
        "in_window_ok_count": len(lat_traces),
        "completed_in_window_count": len(completed_in_window),
        "overlap_request_count": overlap_count,
        "effective_sample_ratio": round(len(lat_traces) / len(ok_traces), 4),
        "window_output_tokens": round(window_tokens, 2),
        "agg_output_tps": round(window_tokens / window_sec, 2),
        "throughput_basis": "token_overlap" if used_token_overlap else "completion_in_window",
        "latency_filter_basis": latency_basis,
        "ttft_p50_ms": _pct_round(ttfts, 50.0),
        "ttft_p95_ms": _pct_round(ttfts, 95.0),
        "ttft_p99_ms": _pct_round(ttfts, 99.0),
        "tpot_p50_ms": _pct_round(tpots, 50.0),
        "tpot_p95_ms": _pct_round(tpots, 95.0),
        "tpot_p99_ms": _pct_round(tpots, 99.0),
        "itl_p95_ms": _pct_round(itls, 95.0),
    }
    if sched_ttfts:
        summary["scheduled_ttft_p50_ms"] = _pct_round(sched_ttfts, 50.0)
        summary["scheduled_ttft_p95_ms"] = _pct_round(sched_ttfts, 95.0)
        summary["scheduled_ttft_p99_ms"] = _pct_round(sched_ttfts, 99.0)
    return summary


__all__ = [
    "VALID_STEADY_STATE_MODES",
    "build_skipped_steady_state_summary",
    "classify_sample_confidence",
    "compute_steady_state_summary",
    "resolve_steady_state_mode",
    "validate_steady_state_config",
]
