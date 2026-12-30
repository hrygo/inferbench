"""Bounded-memory steady-state windowing over `.jsonl.gz` streams and 1s time buckets (Issue #221)."""

from __future__ import annotations

import gzip
import json
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.resilience import BoundedReservoir
from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord
from inferbench.domain.steady_state import resolve_steady_state_mode

_MIN_WINDOW_NS = 1_000_000
_EXACT_OCC_EVENT_CAP = 400_000
_COARSE_OCC_STEP_NS = 100_000_000  # 100ms delta grid fallback above 200k traces
_DEFAULT_BUCKET_NS = 1_000_000_000  # 1s fixed time bucket
_MAX_STEADY_BUCKETS = 90_000  # > 24h at 1s buckets


def _pct_round(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    val = percentile(values, q)
    return round(val, 2) if val is not None else None


def _row_start_ns(row: Mapping[str, Any]) -> int:
    disp = row.get("dispatch_start_ns")
    return int(disp) if (disp is not None and int(disp) > 0) else int(row.get("ts_start_ns") or 0)


def _row_first_token_ns(row: Mapping[str, Any], s_ns: int, e_ns: int) -> int | None:
    ft_raw = row.get("first_token_ts_ns")
    if ft_raw is not None and int(ft_raw) > 0:
        return min(e_ns, max(s_ns, int(ft_raw)))
    srv = row.get("server_ttft_ms")
    eff_ttft = srv if srv is not None else row.get("ttft_ms")
    if eff_ttft is not None and float(eff_ttft) >= 0.0:
        return min(e_ns, s_ns + int(round(float(eff_ttft) * 1_000_000.0)))
    return None


def _empty_ss_summary(req_mode: str, source: str, target_c: int, eff_trim: float) -> dict[str, Any]:
    return {
        "requested_mode": req_mode, "effective_mode": "fallback_full_span",
        "degraded_reason": "no_ok_samples", "aggregation_source": source,
        "target_concurrency": target_c, "peak_concurrency_observed": 0,
        "trim_pct": round(eff_trim, 4), "total_ok_count": 0, "in_window_ok_count": 0,
        "effective_sample_ratio": 0.0, "agg_output_tps": 0.0,
    }


def _format_ss_summary(
    *, req_mode: str, effective_mode: str, degraded_reason: str | None, source: str,
    target_c: int, peak_c: int, eff_trim: float, w_start_ns: int, w_end_ns: int,
    full_span_ns: int, win_span_ns: int, window_sec: float, duty_ratio: float,
    ok_count: int, in_win_cnt: int, completed_count: int, overlap_count: int,
    window_tokens: float, used_token_overlap: bool, latency_basis: str,
    chosen_q: tuple[BoundedReservoir, BoundedReservoir, BoundedReservoir, BoundedReservoir],
    bucket_sec: float | None = None,
) -> dict[str, Any]:
    r_ttft, r_sched, r_tpot, r_itl = chosen_q
    summary: dict[str, Any] = {
        "requested_mode": req_mode, "effective_mode": effective_mode,
        "degraded_reason": degraded_reason, "aggregation_source": source,
        "target_concurrency": target_c, "peak_concurrency_observed": peak_c,
        "trim_pct": round(eff_trim, 4), "window_start_ns": w_start_ns, "window_end_ns": w_end_ns,
        "window_sec": round(window_sec, 4), "full_span_sec": round(full_span_ns / 1_000_000_000.0, 4),
        "window_coverage_ratio": round(min(1.0, win_span_ns / full_span_ns), 4),
        "full_concurrency_duty_ratio": duty_ratio, "total_ok_count": ok_count,
        "in_window_ok_count": in_win_cnt, "completed_in_window_count": completed_count,
        "overlap_request_count": overlap_count, "effective_sample_ratio": round(in_win_cnt / ok_count, 4),
        "window_output_tokens": round(window_tokens, 2),
        "agg_output_tps": round(window_tokens / window_sec, 2),
        "throughput_basis": "token_overlap" if used_token_overlap else "completion_in_window",
        "latency_filter_basis": latency_basis,
        "ttft_p50_ms": _pct_round(r_ttft.values, 50.0), "ttft_p95_ms": _pct_round(r_ttft.values, 95.0),
        "ttft_p99_ms": _pct_round(r_ttft.values, 99.0), "tpot_p50_ms": _pct_round(r_tpot.values, 50.0),
        "tpot_p95_ms": _pct_round(r_tpot.values, 95.0), "tpot_p99_ms": _pct_round(r_tpot.values, 99.0),
        "itl_p95_ms": _pct_round(r_itl.values, 95.0),
    }
    if bucket_sec is not None:
        summary["bucket_sec"] = bucket_sec
    if r_sched.values:
        summary["scheduled_ttft_p50_ms"] = _pct_round(r_sched.values, 50.0)
        summary["scheduled_ttft_p95_ms"] = _pct_round(r_sched.values, 95.0)
        summary["scheduled_ttft_p99_ms"] = _pct_round(r_sched.values, 99.0)
    return summary


def _resolve_window_bounds(
    *, req_mode: str, eff_trim: float, ok_count: int, t_min_ns: int, t_max_ns: int,
    f_start: int | None, f_end: int | None, peak_c: int, target_c: int, is_open_loop: bool,
) -> tuple[str, str | None, float, int, int]:
    full_span_ns = max(1, t_max_ns - t_min_ns)
    if ok_count < 4:
        return "fallback_full_span", f"insufficient_ok_samples:{ok_count}<4", eff_trim, t_min_ns, t_max_ns
    if req_mode == "full_concurrency" and is_open_loop:
        eff_trim = eff_trim if eff_trim > 0.0 else 0.1
        cut = int(full_span_ns * eff_trim)
        if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
            return "trim_pct", "open_loop_uses_trim_pct_instead_of_full_concurrency", eff_trim, t_min_ns + cut, t_max_ns - cut
        return "fallback_full_span", "open_loop_uses_trim_pct_instead_of_full_concurrency;trimmed_window_too_short", eff_trim, t_min_ns, t_max_ns
    if req_mode == "full_concurrency":
        if f_start is not None and f_end is not None and (f_end - f_start) >= _MIN_WINDOW_NS:
            return req_mode, None, eff_trim, f_start, f_end
        reason = (
            f"target_concurrency_not_sustained:peak={peak_c}<target={target_c}"
            if peak_c < target_c
            else f"full_concurrency_window_too_short:peak={peak_c},target={target_c}"
        )
        if eff_trim > 0.0:
            cut = int(full_span_ns * eff_trim)
            if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
                return "trim_pct", f"{reason};fallback_to_trim_pct", eff_trim, t_min_ns + cut, t_max_ns - cut
            return "fallback_full_span", f"{reason};trimmed_window_too_short", eff_trim, t_min_ns, t_max_ns
        return "fallback_full_span", reason, eff_trim, t_min_ns, t_max_ns
    if req_mode == "trim_pct":
        cut = int(full_span_ns * eff_trim)
        if (t_max_ns - cut) - (t_min_ns + cut) >= _MIN_WINDOW_NS:
            return req_mode, None, eff_trim, t_min_ns + cut, t_max_ns - cut
        return "fallback_full_span", "trimmed_window_too_short", eff_trim, t_min_ns, t_max_ns
    return req_mode, None, eff_trim, t_min_ns, t_max_ns


def _scan_events_window_and_duty(
    events: Sequence[tuple[int, int]], *, target_c: int,
) -> tuple[int | None, int | None, int]:
    cur, peak, first_full, last_full = 0, 0, None, None
    for ts_ns, delta in events:
        prev, cur = cur, cur + delta
        peak = max(peak, cur)
        if prev < target_c <= cur and first_full is None:
            first_full = ts_ns
        if prev >= target_c > cur:
            last_full = ts_ns
    return first_full, last_full, peak


def _duty_ratio_from_events(
    events: Sequence[tuple[int, int]], *, target_c: int, w_start_ns: int, w_end_ns: int,
) -> float:
    if (span := w_end_ns - w_start_ns) <= 0:
        return 0.0
    cur, prev_ts, full_ns = 0, w_start_ns, 0
    for ts_ns, delta in events:
        if ts_ns >= w_end_ns:
            if cur >= target_c:
                full_ns += w_end_ns - prev_ts
            break
        if ts_ns > w_start_ns:
            if cur >= target_c:
                full_ns += ts_ns - prev_ts
            prev_ts = ts_ns
        cur += delta
    else:
        if prev_ts < w_end_ns and cur >= target_c:
            full_ns += w_end_ns - prev_ts
    return round(min(1.0, full_ns / span), 4)


def compute_steady_state_from_jsonl_gz(
    path: Path | str,
    *,
    target_concurrency: int,
    mode: Any = "off",
    trim_pct: Any = 0.0,
    is_open_loop: bool = False,
    reservoir_capacity: int = 10_000,
) -> dict[str, Any] | None:
    """Two-pass bounded-memory steady-state scan over a streamed `.jsonl.gz` trace file."""
    req_mode, eff_trim = resolve_steady_state_mode(mode, trim_pct)
    if req_mode == "off" or not (gz_path := Path(path)).is_file():
        return None

    target_c = max(1, int(target_concurrency or 1))
    ok_count = 0
    t_min_ns: int | None = None
    t_max_ns: int | None = None
    exact_events: list[tuple[int, int]] = []
    coarse_deltas: dict[int, int] | None = None

    def _add_occ(s_ns: int, e_ns: int) -> None:
        nonlocal coarse_deltas
        if s_ns <= 0 or e_ns <= s_ns:
            return
        if coarse_deltas is None:
            if len(exact_events) < _EXACT_OCC_EVENT_CAP:
                exact_events.append((s_ns, 1))
                exact_events.append((e_ns, -1))
                return
            coarse_deltas = {}
            for ev_ts, ev_d in exact_events:
                b_ts = (ev_ts // _COARSE_OCC_STEP_NS) * _COARSE_OCC_STEP_NS
                coarse_deltas[b_ts] = coarse_deltas.get(b_ts, 0) + ev_d
            exact_events.clear()
        bs = (s_ns // _COARSE_OCC_STEP_NS) * _COARSE_OCC_STEP_NS
        be = max(bs + _COARSE_OCC_STEP_NS, ((e_ns + _COARSE_OCC_STEP_NS - 1) // _COARSE_OCC_STEP_NS) * _COARSE_OCC_STEP_NS)
        coarse_deltas[bs] = coarse_deltas.get(bs, 0) + 1
        coarse_deltas[be] = coarse_deltas.get(be, 0) - 1

    try:
        with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            for raw_line in fh:
                if not (line := raw_line.strip()):
                    continue
                row = json.loads(line)
                if not isinstance(row, Mapping):
                    continue
                err, status = str(row.get("error_code") or ""), int(row.get("http_status") or 0)
                s_ns, e_ns = _row_start_ns(row), int(row.get("ts_end_ns") or 0)
                if err != "ABORTED" and s_ns > 0 and e_ns > s_ns:
                    _add_occ(s_ns, e_ns)
                if not err and 200 <= status < 300 and e_ns >= s_ns:
                    ok_count += 1
                    e_clamp = max(s_ns, e_ns)
                    t_min_ns = s_ns if (t_min_ns is None or s_ns < t_min_ns) else t_min_ns
                    t_max_ns = e_clamp if (t_max_ns is None or e_clamp > t_max_ns) else t_max_ns
    except (OSError, ValueError, EOFError):
        return None

    if ok_count == 0 or t_min_ns is None or t_max_ns is None:
        return _empty_ss_summary(req_mode, "jsonl_gz_two_pass", target_c, eff_trim)

    if coarse_deltas is not None:
        sorted_events = [(ts, d) for ts, d in sorted(coarse_deltas.items()) if d != 0]
        coarse_deltas.clear()
    else:
        exact_events.sort(key=lambda item: (item[0], item[1]))
        sorted_events = list(exact_events)
        exact_events.clear()

    f_start, f_end, peak_c = _scan_events_window_and_duty(sorted_events, target_c=target_c)
    effective_mode, degraded_reason, eff_trim, w_start_ns, w_end_ns = _resolve_window_bounds(
        req_mode=req_mode, eff_trim=eff_trim, ok_count=ok_count, t_min_ns=t_min_ns, t_max_ns=t_max_ns,
        f_start=f_start, f_end=f_end, peak_c=peak_c, target_c=target_c, is_open_loop=is_open_loop,
    )
    duty_ratio = _duty_ratio_from_events(sorted_events, target_c=target_c, w_start_ns=w_start_ns, w_end_ns=w_end_ns)
    sorted_events.clear()

    full_span_ns = max(1, t_max_ns - t_min_ns)
    win_span_ns = max(1, w_end_ns - w_start_ns)
    window_sec = max(1e-6, win_span_ns / 1_000_000_000.0)
    window_tokens, overlap_count, completed_count, used_token_overlap = 0.0, 0, 0, False

    def _mk_quad(cap: int) -> tuple[BoundedReservoir, BoundedReservoir, BoundedReservoir, BoundedReservoir]:
        return (BoundedReservoir(cap), BoundedReservoir(cap), BoundedReservoir(cap), BoundedReservoir(cap))

    comp_q, ov_q, all_q = _mk_quad(reservoir_capacity), _mk_quad(reservoir_capacity), _mk_quad(min(2_048, reservoir_capacity))

    try:
        with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            for raw_line in fh:
                if not (line := raw_line.strip()):
                    continue
                row = json.loads(line)
                if not isinstance(row, Mapping):
                    continue
                err, status = str(row.get("error_code") or ""), int(row.get("http_status") or 0)
                s_ns, e_ns_raw = _row_start_ns(row), int(row.get("ts_end_ns") or 0)
                if err or not (200 <= status < 300) or e_ns_raw < s_ns:
                    continue
                e_ns = max(s_ns, e_ns_raw)
                vals = (
                    float(row["ttft_ms"]) if row.get("ttft_ms") is not None else None,
                    float(row["scheduled_ttft_ms"]) if row.get("scheduled_ttft_ms") is not None else None,
                    float(row["tpot_ms"]) if row.get("tpot_ms") is not None else None,
                    float(row["itl_ms"]) if row.get("itl_ms") is not None else None,
                )
                for r_b, v in zip(all_q, vals, strict=True):
                    r_b.add(v)
                if s_ns <= w_end_ns and e_ns >= w_start_ns:
                    overlap_count += 1
                    for r_b, v in zip(ov_q, vals, strict=True):
                        r_b.add(v)
                if w_start_ns <= e_ns <= w_end_ns:
                    completed_count += 1
                    for r_b, v in zip(comp_q, vals, strict=True):
                        r_b.add(v)

                if (comp_toks := max(0, int(row.get("completion_tokens") or 0))) <= 0:
                    continue
                ft_ns = _row_first_token_ns(row, s_ns, e_ns)
                if ft_ns is not None and e_ns > ft_ns:
                    used_token_overlap = True
                    first_tok = 1.0 if w_start_ns <= ft_ns <= w_end_ns else 0.0
                    rem = max(0, comp_toks - 1)
                    if rem > 0:
                        ov_s, ov_e = max(ft_ns, w_start_ns), min(e_ns, w_end_ns)
                        window_tokens += first_tok + (rem * ((ov_e - ov_s) / (e_ns - ft_ns)) if ov_e > ov_s else 0.0)
                    else:
                        window_tokens += first_tok
                elif w_start_ns <= e_ns <= w_end_ns:
                    window_tokens += float(comp_toks)
    except (OSError, ValueError, EOFError):
        return None

    if completed_count >= min(4, ok_count):
        in_win_cnt, latency_basis, chosen_q = completed_count, "completed_in_window", comp_q
    elif overlap_count > 0:
        in_win_cnt, latency_basis, chosen_q = overlap_count, "active_overlap", ov_q
    else:
        in_win_cnt, latency_basis, chosen_q = ok_count, "fallback_all_ok", all_q
        degraded_reason = f"{degraded_reason};no_ok_overlap_in_window" if degraded_reason else "no_ok_overlap_in_window"

    return _format_ss_summary(
        req_mode=req_mode, effective_mode=effective_mode, degraded_reason=degraded_reason,
        source="jsonl_gz_two_pass", target_c=target_c, peak_c=peak_c, eff_trim=eff_trim,
        w_start_ns=w_start_ns, w_end_ns=w_end_ns, full_span_ns=full_span_ns, win_span_ns=win_span_ns,
        window_sec=window_sec, duty_ratio=duty_ratio, ok_count=ok_count, in_win_cnt=in_win_cnt,
        completed_count=completed_count, overlap_count=overlap_count, window_tokens=window_tokens,
        used_token_overlap=used_token_overlap, latency_basis=latency_basis, chosen_q=chosen_q,
    )


class _TimeBucket:
    __slots__ = ("occ_ns", "ok_completed", "ok_overlap", "out_tokens", "ttfts", "sched_ttfts", "tpots", "itls")

    def __init__(self, res_cap: int) -> None:
        self.occ_ns, self.ok_completed, self.ok_overlap, self.out_tokens = 0, 0, 0, 0.0
        self.ttfts = BoundedReservoir(capacity=res_cap)
        self.sched_ttfts = BoundedReservoir(capacity=res_cap)
        self.tpots = BoundedReservoir(capacity=res_cap)
        self.itls = BoundedReservoir(capacity=res_cap)


class TimeBucketSteadyStateAggregator:
    """1s fixed-bucket O(1)-memory steady-state aggregator for >50k non-disk runs."""

    def __init__(
        self, *, bucket_ns: int = _DEFAULT_BUCKET_NS, per_bucket_reservoir: int = 64, max_buckets: int = _MAX_STEADY_BUCKETS,
    ) -> None:
        self.bucket_ns = max(10_000_000, int(bucket_ns))
        self.per_bucket_reservoir = max(16, int(per_bucket_reservoir))
        self.max_buckets = max(64, int(max_buckets))
        self._lock = threading.Lock()
        self._buckets: dict[int, _TimeBucket] = {}
        self.ok_count = 0
        self.used_token_overlap = False
        self.t_min_ns: int | None = None
        self.t_max_ns: int | None = None

    def _get_bucket(self, b_idx: int) -> _TimeBucket | None:
        if (bucket := self._buckets.get(b_idx)) is not None:
            return bucket
        if len(self._buckets) >= self.max_buckets:
            return None
        bucket = _TimeBucket(16 if len(self._buckets) >= 3_600 else self.per_bucket_reservoir)
        self._buckets[b_idx] = bucket
        return bucket

    def record(self, tr: RequestTraceRecord) -> None:
        s_ns = int(tr.dispatch_start_ns) if (tr.dispatch_start_ns is not None and int(tr.dispatch_start_ns) > 0) else int(tr.ts_start_ns)
        e_ns_raw, err = int(tr.ts_end_ns), str(tr.error_code or "")
        ok = (not err) and (200 <= int(tr.http_status) < 300) and (e_ns_raw >= s_ns)
        b_width = self.bucket_ns

        with self._lock:
            if err != "ABORTED" and s_ns > 0 and e_ns_raw > s_ns:
                b_start, b_end = s_ns // b_width, (e_ns_raw - 1) // b_width
                if b_end - b_start <= 86_400:
                    for b_idx in range(b_start, b_end + 1):
                        b_lo = b_idx * b_width
                        if (ov := min(e_ns_raw, b_lo + b_width) - max(s_ns, b_lo)) > 0 and (b_obj := self._get_bucket(b_idx)) is not None:
                            b_obj.occ_ns += ov
            if not ok:
                return

            e_ns = max(s_ns, e_ns_raw)
            self.ok_count += 1
            self.t_min_ns = s_ns if (self.t_min_ns is None or s_ns < self.t_min_ns) else self.t_min_ns
            self.t_max_ns = e_ns if (self.t_max_ns is None or e_ns > self.t_max_ns) else self.t_max_ns

            end_b_idx = e_ns // b_width
            if (end_bucket := self._get_bucket(end_b_idx)) is not None:
                end_bucket.ok_completed += 1
                end_bucket.ttfts.add(tr.ttft_ms)
                end_bucket.sched_ttfts.add(tr.scheduled_ttft_ms)
                end_bucket.tpots.add(tr.tpot_ms)
                end_bucket.itls.add(tr.itl_ms)

            s_b_idx = s_ns // b_width
            if end_b_idx - s_b_idx <= 86_400:
                for b_idx in range(s_b_idx, end_b_idx + 1):
                    if (b_obj := self._get_bucket(b_idx)) is not None:
                        b_obj.ok_overlap += 1

            if (comp := max(0, int(tr.completion_tokens or 0))) <= 0:
                return
            ft_ns: int | None = None
            if tr.first_token_ts_ns is not None and int(tr.first_token_ts_ns) > 0:
                ft_ns = min(e_ns, max(s_ns, int(tr.first_token_ts_ns)))
            else:
                eff_ttft = tr.server_ttft_ms if tr.server_ttft_ms is not None else tr.ttft_ms
                if eff_ttft is not None and eff_ttft >= 0:
                    ft_ns = min(e_ns, s_ns + int(round(float(eff_ttft) * 1_000_000.0)))

            if ft_ns is not None and e_ns > ft_ns:
                self.used_token_overlap = True
                if (ft_bucket := self._get_bucket(ft_ns // b_width)) is not None:
                    ft_bucket.out_tokens += 1.0
                if (rem := max(0, comp - 1)) > 0:
                    dec_span = e_ns - ft_ns
                    fb_start, fb_end = ft_ns // b_width, (e_ns - 1) // b_width
                    if fb_end - fb_start <= 86_400:
                        for b_idx in range(fb_start, fb_end + 1):
                            b_lo = b_idx * b_width
                            if (ov := min(e_ns, b_lo + b_width) - max(ft_ns, b_lo)) > 0 and (b_obj := self._get_bucket(b_idx)) is not None:
                                b_obj.out_tokens += rem * (ov / dec_span)
            elif end_bucket is not None:
                end_bucket.out_tokens += float(comp)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            rows = [
                [b_idx, b.occ_ns, b.ok_completed, b.ok_overlap, round(b.out_tokens, 6),
                 list(b.ttfts.values), list(b.sched_ttfts.values), list(b.tpots.values), list(b.itls.values)]
                for b_idx, b in sorted(self._buckets.items())
            ]
            return {
                "bucket_ns": self.bucket_ns, "per_bucket_reservoir": self.per_bucket_reservoir,
                "ok_count": self.ok_count, "used_token_overlap": self.used_token_overlap,
                "t_min_ns": self.t_min_ns, "t_max_ns": self.t_max_ns, "buckets": rows,
            }

    @classmethod
    def merge_from_dicts(cls, payloads: Sequence[Mapping[str, Any]]) -> TimeBucketSteadyStateAggregator | None:
        if not (valid := [p for p in payloads if isinstance(p, Mapping) and p.get("bucket_ns")]):
            return None
        merged = cls(
            bucket_ns=int(valid[0].get("bucket_ns") or _DEFAULT_BUCKET_NS),
            per_bucket_reservoir=int(valid[0].get("per_bucket_reservoir") or 64),
        )
        for p in valid:
            merged.ok_count += int(p.get("ok_count") or 0)
            merged.used_token_overlap = merged.used_token_overlap or bool(p.get("used_token_overlap"))
            p_min, p_max = p.get("t_min_ns"), p.get("t_max_ns")
            if p_min is not None and (merged.t_min_ns is None or int(p_min) < merged.t_min_ns):
                merged.t_min_ns = int(p_min)
            if p_max is not None and (merged.t_max_ns is None or int(p_max) > merged.t_max_ns):
                merged.t_max_ns = int(p_max)
            for row in p.get("buckets") or ():
                if not isinstance(row, (list, tuple)) or len(row) < 9 or (b_obj := merged._get_bucket(int(row[0]))) is None:
                    continue
                b_obj.occ_ns += int(row[1] or 0)
                b_obj.ok_completed += int(row[2] or 0)
                b_obj.ok_overlap += int(row[3] or 0)
                b_obj.out_tokens += float(row[4] or 0.0)
                for res, vals in ((b_obj.ttfts, row[5]), (b_obj.sched_ttfts, row[6]), (b_obj.tpots, row[7]), (b_obj.itls, row[8])):
                    for v in vals or ():
                        res.add(float(v))
        return merged

    def summarize(
        self, *, target_concurrency: int, mode: Any = "off", trim_pct: Any = 0.0, is_open_loop: bool = False,
    ) -> dict[str, Any] | None:
        req_mode, eff_trim = resolve_steady_state_mode(mode, trim_pct)
        if req_mode == "off":
            return None
        target_c = max(1, int(target_concurrency or 1))
        with self._lock:
            ok_count, t_min_ns, t_max_ns = self.ok_count, self.t_min_ns, self.t_max_ns
            used_tok_ov, ordered = self.used_token_overlap, sorted(self._buckets.items())
        if ok_count == 0 or t_min_ns is None or t_max_ns is None or not ordered:
            return _empty_ss_summary(req_mode, "time_bucket_1s", target_c, eff_trim)

        b_width, f_start, f_end, peak_c, full_occ_floor = self.bucket_ns, None, None, 0, target_c * 0.95
        for b_idx, b_obj in ordered:
            b_lo, b_hi = max(t_min_ns, b_idx * b_width), min(t_max_ns, (b_idx + 1) * b_width)
            avg_c = b_obj.occ_ns / max(1, min(b_width, b_hi - b_lo))
            peak_c = max(peak_c, max(target_c, int(round(avg_c))) if avg_c >= full_occ_floor else int(round(avg_c)))
            if avg_c >= full_occ_floor:
                f_start = b_lo if f_start is None else f_start
                f_end = b_hi

        effective_mode, degraded_reason, eff_trim, w_start_ns, w_end_ns = _resolve_window_bounds(
            req_mode=req_mode, eff_trim=eff_trim, ok_count=ok_count, t_min_ns=t_min_ns, t_max_ns=t_max_ns,
            f_start=f_start, f_end=f_end, peak_c=peak_c, target_c=target_c, is_open_loop=is_open_loop,
        )
        full_span_ns, win_span_ns = max(1, t_max_ns - t_min_ns), max(1, w_end_ns - w_start_ns)
        window_sec = max(1e-6, win_span_ns / 1_000_000_000.0)
        window_tokens, completed_in_window, overlap_est, full_duty_ns = 0.0, 0, 0, 0
        m_q = (BoundedReservoir(10_000), BoundedReservoir(10_000), BoundedReservoir(10_000), BoundedReservoir(10_000))
        a_q = (BoundedReservoir(2_048), BoundedReservoir(2_048), BoundedReservoir(2_048), BoundedReservoir(2_048))

        for b_idx, b_obj in ordered:
            b_vals = (b_obj.ttfts.values, b_obj.sched_ttfts.values, b_obj.tpots.values, b_obj.itls.values)
            for res, vals in zip(a_q, b_vals, strict=True):
                for v in vals:
                    res.add(v)
            b_lo, b_hi = b_idx * b_width, (b_idx + 1) * b_width
            if (ov_hi := min(w_end_ns, b_hi)) <= (ov_lo := max(w_start_ns, b_lo)):
                continue
            active_lo, active_hi = max(t_min_ns, b_lo), min(t_max_ns, b_hi)
            active_span = max(1, active_hi - active_lo)
            if (ov_span := min(ov_hi, active_hi) - max(ov_lo, active_lo)) <= 0:
                continue
            frac = min(1.0, ov_span / active_span)
            window_tokens += b_obj.out_tokens * frac
            completed_in_window += int(round(b_obj.ok_completed * frac))
            overlap_est += int(round(b_obj.ok_overlap * frac))
            if (b_obj.occ_ns / active_span) >= full_occ_floor:
                full_duty_ns += ov_span
            if frac >= 0.25 or win_span_ns <= b_width:
                for res, vals in zip(m_q, b_vals, strict=True):
                    for v in vals:
                        res.add(v)

        comp_clamped = min(ok_count, completed_in_window)
        if completed_in_window >= min(4, ok_count) and m_q[0].values:
            in_win_cnt, latency_basis, chosen_q = comp_clamped, "completed_in_window", m_q
        else:
            in_win_cnt, latency_basis, chosen_q = ok_count, "fallback_all_ok", a_q

        return _format_ss_summary(
            req_mode=req_mode, effective_mode=effective_mode, degraded_reason=degraded_reason,
            source="time_bucket_1s", target_c=target_c, peak_c=peak_c, eff_trim=eff_trim,
            w_start_ns=w_start_ns, w_end_ns=w_end_ns, full_span_ns=full_span_ns, win_span_ns=win_span_ns,
            window_sec=window_sec, duty_ratio=round(min(1.0, full_duty_ns / win_span_ns), 4),
            ok_count=ok_count, in_win_cnt=in_win_cnt, completed_count=comp_clamped,
            overlap_count=max(comp_clamped, overlap_est), window_tokens=window_tokens,
            used_token_overlap=used_tok_ov, latency_basis=latency_basis, chosen_q=chosen_q,
            bucket_sec=round(b_width / 1_000_000_000.0, 3),
        )


__all__ = ["TimeBucketSteadyStateAggregator", "compute_steady_state_from_jsonl_gz"]
