"""Monotonic open-loop arrival scheduler eliminating Coordinated Omission."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from inferbench.adapters.loadgen.resilience import BoundedReservoir, is_burst_index
from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    check_open_file_limit,
    clone_for_cycle,
    parse_optional_bool,
)
from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord, StageSpec


class OpenLoopSchedule:
    """Strictly monotonic open-loop arrival offset generator (never resets to ``now``)."""

    def __init__(
        self,
        rate_rps: float,
        *,
        seed: int = 42,
        burst_multiplier: float = 1.0,
        burst_every: int = 0,
        burstiness: float = 1.0,
        burst_window_requests: int = 1,
    ) -> None:
        self.rate_rps = max(0.0, float(rate_rps))
        self._rng = random.Random(int(seed))
        self._burst_mult = max(1.0, float(burst_multiplier))
        self._burst_every = max(0, int(burst_every))
        self._burstiness = max(0.01, float(burstiness))
        self._burst_window = max(1, int(burst_window_requests))
        self._lock = threading.Lock()
        self._offset_sec = 0.0
        self._seq = 0

    def _sample_interarrival(self, index: int) -> float:
        if self.rate_rps <= 0:
            return 0.0
        eff_rate = self.rate_rps
        if is_burst_index(index, burst_every=self._burst_every, burst_window=self._burst_window):
            eff_rate = self.rate_rps * self._burst_mult
        if abs(self._burstiness - 1.0) < 1e-6:
            return self._rng.expovariate(eff_rate)
        return self._rng.gammavariate(
            self._burstiness,
            1.0 / (eff_rate * self._burstiness),
        )

    def next_offset_sec(self) -> float:
        """Advance and return the next cumulative arrival offset in seconds from ``t0``."""
        if self.rate_rps <= 0:
            return 0.0
        with self._lock:
            idx = self._seq
            self._seq += 1
            cur = self._offset_sec
            self._offset_sec = cur + self._sample_interarrival(idx)
            return cur

    def reserve_slot(self, t0_mono: float, t0_wall_ns: int) -> tuple[float, int]:
        """Return ``(scheduled_mono, scheduled_start_ns)`` anchored at ``(t0_mono, t0_wall_ns)``."""
        offset = self.next_offset_sec()
        return t0_mono + offset, int(t0_wall_ns) + int(round(offset * 1_000_000_000.0))


def build_open_loop_schedule(spec: StageSpec) -> OpenLoopSchedule | None:
    """Construct an ``OpenLoopSchedule`` when ``request_rate > 0``, else ``None``."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    rr = float(extra.get("request_rate", 0.0) or 0.0)
    if rr <= 0:
        return None
    return OpenLoopSchedule(
        rr,
        seed=int(extra.get("seed", 42) or 42),
        burst_multiplier=float(extra.get("burst_multiplier", 1.0) or 1.0),
        burst_every=int(extra.get("burst_every", 0) or 0),
        burstiness=float(extra.get("burstiness", 1.0) or 1.0),
        burst_window_requests=int(extra.get("burst_window_requests", 1) or 1),
    )


def resolve_open_loop_max_in_flight(
    spec: StageSpec,
    *,
    check_fd_fn: Callable[[], dict[str, Any]] | None = None,
) -> tuple[int, str]:
    """Resolve protective max-in-flight ceiling and policy label for open-loop dispatch."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    raw_explicit = extra.get("open_loop_max_in_flight")
    if raw_explicit is not None and str(raw_explicit).strip() != "":
        return max(1, int(raw_explicit)), "explicit_open_loop_max_in_flight"
    if parse_optional_bool(extra.get("single_stream"), default=False):
        return 1, "single_stream"
    fd_info = (check_fd_fn or check_open_file_limit)()
    soft_fd = int(fd_info.get("soft", -1) or -1)
    if soft_fd <= 0:
        safe_fd_cap = 2048
    elif soft_fd <= 256:
        safe_fd_cap = max(16, (soft_fd - 64) // 2)
    else:
        safe_fd_cap = max(64, (soft_fd - 128) // 2)
    if parse_optional_bool(extra.get("open_loop_unbounded"), default=False):
        return min(safe_fd_cap, 16_384), "unbounded_fd_safe"
    conc = max(1, int(spec.concurrency or 1))
    if parse_optional_bool(extra.get("open_loop_cap_by_concurrency"), default=False):
        return conc, "capped_by_concurrency"
    return min(max(conc * 8, min(256, safe_fd_cap)), safe_fd_cap, 16_384), "elastic_fd_safe"


def _pct_round(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    val = percentile(values, q)
    return round(val, 2) if val is not None else None


class OpenLoopPacingCollector:
    """Thread-safe O(1) dispatch span & bounded-reservoir collector for open-loop pacing."""

    def __init__(self, capacity: int = 10_000) -> None:
        self._lock = threading.Lock()
        self.q_delays = BoundedReservoir(capacity=capacity)
        self.srv_ttfts = BoundedReservoir(capacity=capacity)
        self.sched_ttfts = BoundedReservoir(capacity=capacity)
        self.max_q_ms = 0.0
        self.recorded_count = 0
        self.dispatched_count = 0
        self.throttled_request_count = 0
        self.cur_in_flight = 0
        self.max_in_flight_observed = 0
        self._first_sched_mono: float | None = None
        self._last_sched_mono: float | None = None
        self._first_disp_mono: float | None = None
        self._last_disp_mono: float | None = None

    def record_dispatch(self, sched_mono: float, disp_mono: float, *, throttled: bool = False) -> None:
        with self._lock:
            if self._first_sched_mono is None or sched_mono < self._first_sched_mono:
                self._first_sched_mono = sched_mono
            if self._last_sched_mono is None or sched_mono > self._last_sched_mono:
                self._last_sched_mono = sched_mono
            if self._first_disp_mono is None or disp_mono < self._first_disp_mono:
                self._first_disp_mono = disp_mono
            if self._last_disp_mono is None or disp_mono > self._last_disp_mono:
                self._last_disp_mono = disp_mono
            self.dispatched_count += 1
            if throttled:
                self.throttled_request_count += 1
            self.cur_in_flight += 1
            if self.cur_in_flight > self.max_in_flight_observed:
                self.max_in_flight_observed = self.cur_in_flight

    def on_finish(self) -> None:
        with self._lock:
            self.cur_in_flight = max(0, self.cur_in_flight - 1)

    @property
    def scheduled_span_sec(self) -> float:
        with self._lock:
            if self._first_sched_mono is None or self._last_sched_mono is None:
                return 0.0
            return max(0.0, self._last_sched_mono - self._first_sched_mono)

    @property
    def dispatch_span_sec(self) -> float:
        with self._lock:
            if self._first_disp_mono is None or self._last_disp_mono is None:
                return 0.0
            return max(0.0, self._last_disp_mono - self._first_disp_mono)

    def record(self, tr: RequestTraceRecord) -> None:
        ok = not tr.error_code and 200 <= int(tr.http_status) < 300
        q_val = (
            float(tr.client_queue_delay_ms)
            if (tr.client_queue_delay_ms is not None and tr.client_queue_delay_ms >= 0)
            else None
        )
        srv_val = (tr.server_ttft_ms if tr.server_ttft_ms is not None else tr.ttft_ms) if ok else None
        sched_val = tr.scheduled_ttft_ms if ok else None
        with self._lock:
            self.recorded_count += 1
            if q_val is not None:
                self.q_delays.add(q_val)
                if q_val > self.max_q_ms:
                    self.max_q_ms = q_val
            if srv_val is not None:
                self.srv_ttfts.add(float(srv_val))
            if sched_val is not None:
                self.sched_ttfts.add(float(sched_val))


def summarize_open_loop_pacing(
    *,
    target_rps: float,
    traces: Sequence[RequestTraceRecord],
    dispatched_count: int,
    scheduled_span_sec: float,
    dispatch_span_sec: float,
    duration_sec: float,
    measurement_wall_sec: float,
    open_loop_max_in_flight: int,
    in_flight_policy: str,
    max_in_flight_observed: int,
    throttled_request_count: int = 0,
    collector: OpenLoopPacingCollector | None = None,
) -> dict[str, Any]:
    """Build standardized open-loop pacing & Coordinated-Omission audit metadata."""
    n_disp = max(0, int(dispatched_count))
    if duration_sec > 0:
        denom = max(0.001, duration_sec if measurement_wall_sec <= 0 else min(measurement_wall_sec, max(duration_sec, dispatch_span_sec)))
        achieved_rps = n_disp / denom
    elif n_disp >= 2 and dispatch_span_sec > 1e-6:
        achieved_rps = (n_disp - 1) / dispatch_span_sec
    elif n_disp > 0:
        achieved_rps = n_disp / max(0.001, measurement_wall_sec)
    else:
        achieved_rps = 0.0

    scheduled_rps = (
        (n_disp - 1) / scheduled_span_sec
        if (n_disp >= 2 and scheduled_span_sec > 1e-6)
        else target_rps
    )
    if collector is not None and collector.recorded_count > 0:
        q_delays = list(collector.q_delays.values)
        srv_ttfts = list(collector.srv_ttfts.values)
        sched_ttfts = list(collector.sched_ttfts.values)
        max_q_ms = round(collector.max_q_ms, 2)
    else:
        ok_traces = [t for t in traces if not t.error_code and 200 <= int(t.http_status) < 300]
        q_delays = [
            float(t.client_queue_delay_ms)
            for t in traces
            if t.client_queue_delay_ms is not None and t.client_queue_delay_ms >= 0
        ]
        srv_ttfts = [
            float(t.server_ttft_ms if t.server_ttft_ms is not None else t.ttft_ms)
            for t in ok_traces
            if (t.server_ttft_ms if t.server_ttft_ms is not None else t.ttft_ms) is not None
        ]
        sched_ttfts = [
            float(t.scheduled_ttft_ms)
            for t in ok_traces
            if t.scheduled_ttft_ms is not None
        ]
        max_q_ms = round(max(q_delays), 2) if q_delays else 0.0
    p95_q_ms = _pct_round(q_delays, 95.0) or 0.0
    if duration_sec > 0:
        below_ref = target_rps > 0 and achieved_rps < target_rps * 0.95
    else:
        ref_rps = scheduled_rps if (n_disp >= 2 and scheduled_span_sec > 1e-6) else target_rps
        below_ref = ref_rps > 0 and achieved_rps < ref_rps * 0.95
    backpressured = (
        throttled_request_count > 0
        or p95_q_ms >= 50.0
        or max_q_ms >= 50.0
        or (duration_sec > 0 and max_in_flight_observed >= open_loop_max_in_flight)
    )
    return {
        "scheduler": "monotonic_open_loop",
        "target_request_rate_rps": round(target_rps, 4),
        "scheduled_arrival_rps": round(scheduled_rps, 4),
        "achieved_dispatch_rps": round(achieved_rps, 4),
        "rate_throttled": bool(below_ref and backpressured),
        "dispatched_requests": n_disp,
        "throttled_request_count": int(throttled_request_count),
        "open_loop_max_in_flight": int(open_loop_max_in_flight),
        "in_flight_policy": in_flight_policy,
        "max_in_flight_observed": int(max_in_flight_observed),
        "client_queue_delay_p50_ms": _pct_round(q_delays, 50.0),
        "client_queue_delay_p95_ms": _pct_round(q_delays, 95.0),
        "client_queue_delay_p99_ms": _pct_round(q_delays, 99.0),
        "client_queue_delay_max_ms": max_q_ms,
        "server_ttft_p50_ms": _pct_round(srv_ttfts, 50.0),
        "server_ttft_p95_ms": _pct_round(srv_ttfts, 95.0),
        "server_ttft_p99_ms": _pct_round(srv_ttfts, 99.0),
        "scheduled_ttft_p50_ms": _pct_round(sched_ttfts, 50.0),
        "scheduled_ttft_p95_ms": _pct_round(sched_ttfts, 95.0),
        "scheduled_ttft_p99_ms": _pct_round(sched_ttfts, 99.0),
    }


async def execute_open_loop_httpx(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    schedule: OpenLoopSchedule,
    start_seq: int,
    duration_sec: float,
    remaining_duration_sec: float,
    stop_ev: threading.Event,
    local_stop: threading.Event,
    dispatch_fn: Callable[[int, PlannedRequest, int, float], Awaitable[bool]],
    mono_clock: Callable[[], float] | None = None,
    wall_ns_clock: Callable[[], int] | None = None,
    async_sleep: Callable[[float], Awaitable[None]] | None = None,
    check_fd_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Single-dispatcher bounded-semaphore open-loop executor without Coordinated Omission."""
    now_mono = mono_clock or time.monotonic
    now_ns = wall_ns_clock or time.time_ns
    sleep_fn = async_sleep or asyncio.sleep

    max_in_flight, in_flight_policy = resolve_open_loop_max_in_flight(spec, check_fd_fn=check_fd_fn)
    in_flight_sem = asyncio.Semaphore(max_in_flight)
    t0_mono = now_mono()
    t0_wall_ns = now_ns()
    deadline = (t0_mono + max(0.0, remaining_duration_sec)) if duration_sec > 0 else 0.0

    active_tasks: set[asyncio.Task[None]] = set()
    first_exc: BaseException | None = None
    cur_in_flight = 0
    max_in_flight_obs = 0
    throttled_cnt = 0
    dispatched_cnt = 0
    first_sched_mono: float | None = None
    last_sched_mono: float | None = None
    first_disp_mono: float | None = None
    last_disp_mono: float | None = None
    seq = max(0, int(start_seq))

    async def _run_task(
        req_seq: int,
        req_obj: PlannedRequest,
        sched_ns: int,
        sched_m: float,
    ) -> None:
        nonlocal cur_in_flight, first_exc
        try:
            await dispatch_fn(req_seq, req_obj, sched_ns, sched_m)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if first_exc is None:
                first_exc = exc
            local_stop.set()
        finally:
            cur_in_flight = max(0, cur_in_flight - 1)
            in_flight_sem.release()

    try:
        while not stop_ev.is_set() and not local_stop.is_set():
            if not planned:
                break
            if duration_sec <= 0 and seq >= len(planned):
                break
            sched_mono, sched_ns = schedule.reserve_slot(t0_mono, t0_wall_ns)
            if duration_sec > 0 and sched_mono >= deadline:
                break
            wait_sec = sched_mono - now_mono()
            if wait_sec > 0:
                if async_sleep is not None or wait_sec <= 0.25:
                    await sleep_fn(wait_sec)
                else:
                    while not stop_ev.is_set() and not local_stop.is_set():
                        rem_w = sched_mono - now_mono()
                        if rem_w <= 0:
                            break
                        await asyncio.sleep(min(rem_w, 0.25))
            if stop_ev.is_set() or local_stop.is_set():
                break
            if duration_sec > 0 and now_mono() >= deadline:
                break

            if in_flight_sem.locked():
                throttled_cnt += 1
            if duration_sec > 0:
                rem = deadline - now_mono()
                if rem <= 0:
                    break
                try:
                    await asyncio.wait_for(in_flight_sem.acquire(), timeout=rem)
                except asyncio.TimeoutError:
                    break
            else:
                await in_flight_sem.acquire()

            if stop_ev.is_set() or local_stop.is_set():
                in_flight_sem.release()
                break

            req = (
                clone_for_cycle(planned[seq % len(planned)], seq // len(planned))
                if duration_sec > 0
                else planned[seq]
            )
            cur_seq = seq
            seq += 1
            disp_mono = now_mono()
            if first_sched_mono is None:
                first_sched_mono = sched_mono
            last_sched_mono = sched_mono
            if first_disp_mono is None:
                first_disp_mono = disp_mono
            last_disp_mono = disp_mono
            dispatched_cnt += 1
            cur_in_flight += 1
            if cur_in_flight > max_in_flight_obs:
                max_in_flight_obs = cur_in_flight
            try:
                task = asyncio.create_task(_run_task(cur_seq, req, sched_ns, sched_mono))
            except Exception:
                cur_in_flight = max(0, cur_in_flight - 1)
                in_flight_sem.release()
                raise
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)
    finally:
        if active_tasks:
            await asyncio.gather(*list(active_tasks), return_exceptions=True)
    if first_exc is not None:
        raise first_exc

    sched_span = (
        max(0.0, last_sched_mono - first_sched_mono)
        if (first_sched_mono is not None and last_sched_mono is not None)
        else 0.0
    )
    disp_span = (
        max(0.0, last_disp_mono - first_disp_mono)
        if (first_disp_mono is not None and last_disp_mono is not None)
        else 0.0
    )
    return {
        "dispatched_count": dispatched_cnt,
        "scheduled_span_sec": sched_span,
        "dispatch_span_sec": disp_span,
        "open_loop_max_in_flight": max_in_flight,
        "in_flight_policy": in_flight_policy,
        "max_in_flight_observed": max_in_flight_obs,
        "throttled_request_count": throttled_cnt,
    }


__all__ = [
    "OpenLoopPacingCollector",
    "OpenLoopSchedule",
    "build_open_loop_schedule",
    "execute_open_loop_httpx",
    "resolve_open_loop_max_in_flight",
    "summarize_open_loop_pacing",
]
