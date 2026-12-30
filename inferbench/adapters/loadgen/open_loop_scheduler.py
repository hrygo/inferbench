"""Monotonic open-loop arrival scheduler, overload shedding, and cross-shard pacing merge."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from inferbench.adapters.loadgen.resilience import BoundedReservoir, is_burst_index
from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    check_open_file_limit,
    clone_for_cycle,
    parse_optional_bool,
    prompt_sha256,
)
from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord, StageSpec

VALID_OPEN_LOOP_OVERLOAD_POLICIES: tuple[str, ...] = ("queue", "shed_counted")


def resolve_open_loop_overload_policy(spec: StageSpec) -> str:
    """Resolve open-loop overload behavior (`queue` default vs `shed_counted`)."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    return "shed_counted" if str(extra.get("open_loop_overload_policy") or "queue").strip().lower() == "shed_counted" else "queue"


def overload_shed_trace(
    req: PlannedRequest, *, scheduled_start_ns: int, dispatch_start_ns: int, queue_delay_ms: float = 0.0,
) -> RequestTraceRecord:
    """Build a synthetic client-shed trace distinct from server HTTP 5xx failures."""
    return RequestTraceRecord(
        req_id=req.req_id, ts_start_ns=int(dispatch_start_ns), ts_end_ns=int(dispatch_start_ns),
        template_id=req.template_id, prompt_sha256=prompt_sha256(req.payload),
        prompt_tokens=req.prompt_tokens_est, completion_tokens=0, http_status=0,
        error_code="CLIENT_OVERLOAD_SHED", worker_url=req.worker_url, user_id=req.user_id,
        turn_idx=req.turn_idx, scheduled_start_ns=int(scheduled_start_ns),
        dispatch_start_ns=int(dispatch_start_ns),
        client_queue_delay_ms=round(max(0.0, float(queue_delay_ms)), 2),
    )


class OpenLoopSchedule:
    """Strictly monotonic open-loop arrival offset generator (never resets to ``now``)."""

    def __init__(
        self, rate_rps: float, *, seed: int = 42, burst_multiplier: float = 1.0,
        burst_every: int = 0, burstiness: float = 1.0, burst_window_requests: int = 1,
        shard_offset: int = 0, shard_stride: int = 1,
    ) -> None:
        self.rate_rps = max(0.0, float(rate_rps))
        self._rng = random.Random(int(seed))
        self._burst_mult = max(1.0, float(burst_multiplier))
        self._burst_every = max(0, int(burst_every))
        self._burstiness = max(0.01, float(burstiness))
        self._burst_window = max(1, int(burst_window_requests))
        self._shard_stride = max(1, int(shard_stride))
        self._shard_offset = max(0, int(shard_offset)) % self._shard_stride
        self._lock = threading.Lock()
        self._offset_sec = 0.0
        self._seq = 0

    def _sample_interarrival(self, index: int) -> float:
        if self.rate_rps <= 0:
            return 0.0
        eff_rate = (
            self.rate_rps * self._burst_mult
            if is_burst_index(index, burst_every=self._burst_every, burst_window=self._burst_window)
            else self.rate_rps
        )
        if abs(self._burstiness - 1.0) < 1e-6:
            return self._rng.expovariate(eff_rate)
        return self._rng.gammavariate(self._burstiness, 1.0 / (eff_rate * self._burstiness))

    def next_offset_sec(self) -> float:
        """Advance and return the next cumulative arrival offset in seconds from ``t0``."""
        if self.rate_rps <= 0:
            return 0.0
        with self._lock:
            while True:
                idx, cur = self._seq, self._offset_sec
                self._seq += 1
                self._offset_sec = cur + self._sample_interarrival(idx)
                if self._shard_stride <= 1 or (idx % self._shard_stride) == self._shard_offset:
                    return cur

    def reserve_slot(self, t0_mono: float, t0_wall_ns: int) -> tuple[float, int]:
        """Return ``(scheduled_mono, scheduled_start_ns)`` anchored at ``(t0_mono, t0_wall_ns)``."""
        offset = self.next_offset_sec()
        return t0_mono + offset, int(t0_wall_ns) + int(round(offset * 1_000_000_000.0))


class PrecomputedOpenLoopSchedule:
    """Deterministic precomputed arrival offset iterator for multiprocess count-based open-loop shards."""

    def __init__(self, offsets_sec: Sequence[float], *, rate_rps: float) -> None:
        self.rate_rps = max(0.0, float(rate_rps))
        self._offsets = [max(0.0, float(x)) for x in offsets_sec]
        self._idx = 0
        self._lock = threading.Lock()

    def next_offset_sec(self) -> float:
        with self._lock:
            if self._idx < len(self._offsets):
                val = self._offsets[self._idx]
                self._idx += 1
                return val
            return self._offsets[-1] if self._offsets else 0.0

    def reserve_slot(self, t0_mono: float, t0_wall_ns: int) -> tuple[float, int]:
        offset = self.next_offset_sec()
        return t0_mono + offset, int(t0_wall_ns) + int(round(offset * 1_000_000_000.0))


def precompute_open_loop_offsets(spec: StageSpec, count: int) -> list[float]:
    """Precompute ``count`` exact cumulative arrival offsets in parent before sharding."""
    ep = spec.extra_params or {}
    base = OpenLoopSchedule(
        float(ep.get("request_rate", 0.0) or 0.0), seed=int(ep.get("seed", 42) or 42),
        burst_multiplier=float(ep.get("burst_multiplier", 1.0) or 1.0),
        burst_every=int(ep.get("burst_every", 0) or 0),
        burstiness=float(ep.get("burstiness", 1.0) or 1.0),
        burst_window_requests=int(ep.get("burst_window_requests", 1) or 1),
    )
    return [round(base.next_offset_sec(), 9) for _ in range(max(0, int(count)))]


def build_open_loop_schedule(spec: StageSpec) -> OpenLoopSchedule | PrecomputedOpenLoopSchedule | None:
    """Construct an open-loop arrival schedule when ``request_rate > 0``, else ``None``."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    rr = float(extra.get("request_rate", 0.0) or 0.0)
    if rr <= 0:
        return None
    if isinstance(pre_offsets := extra.get("_mp_precomputed_offsets"), (list, tuple)):
        return PrecomputedOpenLoopSchedule([float(x) for x in pre_offsets], rate_rps=rr)
    return OpenLoopSchedule(
        rr, seed=int(extra.get("seed", 42) or 42),
        burst_multiplier=float(extra.get("burst_multiplier", 1.0) or 1.0),
        burst_every=int(extra.get("burst_every", 0) or 0),
        burstiness=float(extra.get("burstiness", 1.0) or 1.0),
        burst_window_requests=int(extra.get("burst_window_requests", 1) or 1),
        shard_offset=int(extra.get("_mp_shard_id", 0) or 0),
        shard_stride=int(extra.get("_mp_shard_stride", 1) or 1),
    )


def resolve_open_loop_max_in_flight(
    spec: StageSpec, *, check_fd_fn: Callable[[], dict[str, Any]] | None = None,
) -> tuple[int, str]:
    """Resolve protective max-in-flight ceiling and policy label for open-loop dispatch."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    if (raw_explicit := extra.get("open_loop_max_in_flight")) is not None and str(raw_explicit).strip() != "":
        return max(1, int(raw_explicit)), "explicit_open_loop_max_in_flight"
    if parse_optional_bool(extra.get("single_stream"), default=False):
        return 1, "single_stream"
    soft_fd = int((check_fd_fn or check_open_file_limit)().get("soft", -1) or -1)
    safe_fd_cap = 2048 if soft_fd <= 0 else (max(16, (soft_fd - 64) // 2) if soft_fd <= 256 else max(64, (soft_fd - 128) // 2))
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
        self.omitted_arrival_count = 0
        self.cur_in_flight = 0
        self.max_in_flight_observed = 0
        self._first_sched_mono: float | None = None
        self._last_sched_mono: float | None = None
        self._first_disp_mono: float | None = None
        self._last_disp_mono: float | None = None

    def record_dispatch(self, sched_mono: float, disp_mono: float, *, throttled: bool = False) -> None:
        with self._lock:
            self._first_sched_mono = sched_mono if (self._first_sched_mono is None or sched_mono < self._first_sched_mono) else self._first_sched_mono
            self._last_sched_mono = sched_mono if (self._last_sched_mono is None or sched_mono > self._last_sched_mono) else self._last_sched_mono
            self._first_disp_mono = disp_mono if (self._first_disp_mono is None or disp_mono < self._first_disp_mono) else self._first_disp_mono
            self._last_disp_mono = disp_mono if (self._last_disp_mono is None or disp_mono > self._last_disp_mono) else self._last_disp_mono
            self.dispatched_count += 1
            if throttled:
                self.throttled_request_count += 1
            self.cur_in_flight += 1
            self.max_in_flight_observed = max(self.max_in_flight_observed, self.cur_in_flight)

    def record_shed(self, sched_mono: float) -> None:
        with self._lock:
            self._first_sched_mono = sched_mono if (self._first_sched_mono is None or sched_mono < self._first_sched_mono) else self._first_sched_mono
            self._last_sched_mono = sched_mono if (self._last_sched_mono is None or sched_mono > self._last_sched_mono) else self._last_sched_mono
            self.omitted_arrival_count += 1
            self.throttled_request_count += 1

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
        q_val = float(tr.client_queue_delay_ms) if (tr.client_queue_delay_ms is not None and tr.client_queue_delay_ms >= 0) else None
        srv_val = (tr.server_ttft_ms if tr.server_ttft_ms is not None else tr.ttft_ms) if ok else None
        sched_val = tr.scheduled_ttft_ms if ok else None
        with self._lock:
            self.recorded_count += 1
            if q_val is not None:
                self.q_delays.add(q_val)
                self.max_q_ms = max(self.max_q_ms, q_val)
            if srv_val is not None:
                self.srv_ttfts.add(float(srv_val))
            if sched_val is not None:
                self.sched_ttfts.add(float(sched_val))

    def to_shard_dict(
        self, *, first_sched_ns: int | None = None, last_sched_ns: int | None = None,
        first_disp_ns: int | None = None, last_disp_ns: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return {
                "recorded_count": self.recorded_count, "max_q_ms": round(self.max_q_ms, 3),
                "q_delays": list(self.q_delays.values), "srv_ttfts": list(self.srv_ttfts.values),
                "sched_ttfts": list(self.sched_ttfts.values),
                "first_sched_ns": first_sched_ns, "last_sched_ns": last_sched_ns,
                "first_disp_ns": first_disp_ns, "last_disp_ns": last_disp_ns,
            }


def merge_shard_open_loop_pacing(
    shard_pacings: Sequence[Mapping[str, Any]],
    shard_collectors: Sequence[Mapping[str, Any]],
    *,
    target_rps: float,
    duration_sec: float,
    measurement_wall_sec: float,
) -> dict[str, Any] | None:
    """Merge per-shard ``open_loop_pacing`` summaries and bounded reservoirs in the parent process."""
    if not (valid_p := [p for p in shard_pacings if isinstance(p, Mapping)]):
        return None
    merged_collector = OpenLoopPacingCollector(capacity=10_000)
    sched_ns_lo: int | None = None
    sched_ns_hi: int | None = None
    disp_ns_lo: int | None = None
    disp_ns_hi: int | None = None
    for c_dict in shard_collectors:
        if not isinstance(c_dict, Mapping):
            continue
        merged_collector.recorded_count += int(c_dict.get("recorded_count") or 0)
        merged_collector.max_q_ms = max(merged_collector.max_q_ms, float(c_dict.get("max_q_ms") or 0.0))
        for res, k in ((merged_collector.q_delays, "q_delays"), (merged_collector.srv_ttfts, "srv_ttfts"), (merged_collector.sched_ttfts, "sched_ttfts")):
            for v in c_dict.get(k) or ():
                res.add(float(v))
        s_lo, s_hi, d_lo, d_hi = c_dict.get("first_sched_ns"), c_dict.get("last_sched_ns"), c_dict.get("first_disp_ns"), c_dict.get("last_disp_ns")
        if s_lo is not None and (sched_ns_lo is None or int(s_lo) < sched_ns_lo):
            sched_ns_lo = int(s_lo)
        if s_hi is not None and (sched_ns_hi is None or int(s_hi) > sched_ns_hi):
            sched_ns_hi = int(s_hi)
        if d_lo is not None and (disp_ns_lo is None or int(d_lo) < disp_ns_lo):
            disp_ns_lo = int(d_lo)
        if d_hi is not None and (disp_ns_hi is None or int(d_hi) > disp_ns_hi):
            disp_ns_hi = int(d_hi)

    sched_span = (
        (sched_ns_hi - sched_ns_lo) / 1_000_000_000.0
        if (sched_ns_lo is not None and sched_ns_hi is not None and sched_ns_hi >= sched_ns_lo)
        else max((float(p.get("_scheduled_span_sec", 0.0) or 0.0) for p in valid_p), default=0.0)
    )
    disp_span = (
        (disp_ns_hi - disp_ns_lo) / 1_000_000_000.0
        if (disp_ns_lo is not None and disp_ns_hi is not None and disp_ns_hi >= disp_ns_lo)
        else max((float(p.get("_dispatch_span_sec", 0.0) or 0.0) for p in valid_p), default=0.0)
    )
    out = summarize_open_loop_pacing(
        target_rps=target_rps, traces=(),
        dispatched_count=sum(int(p.get("dispatched_requests", 0) or 0) for p in valid_p),
        scheduled_span_sec=sched_span, dispatch_span_sec=disp_span,
        duration_sec=duration_sec, measurement_wall_sec=measurement_wall_sec,
        open_loop_max_in_flight=sum(int(p.get("open_loop_max_in_flight", 0) or 0) for p in valid_p),
        in_flight_policy=str(valid_p[0].get("in_flight_policy") or "elastic_fd_safe"),
        max_in_flight_observed=sum(int(p.get("max_in_flight_observed", 0) or 0) for p in valid_p),
        throttled_request_count=sum(int(p.get("throttled_request_count", 0) or 0) for p in valid_p),
        omitted_arrival_count=sum(int(p.get("omitted_arrival_count", 0) or 0) for p in valid_p),
        overload_policy=str(valid_p[0].get("overload_policy") or "queue"),
        collector=merged_collector,
    )
    out["shards_merged"] = len(valid_p)
    return out


def summarize_open_loop_pacing(
    *, target_rps: float, traces: Sequence[RequestTraceRecord], dispatched_count: int,
    scheduled_span_sec: float, dispatch_span_sec: float, duration_sec: float,
    measurement_wall_sec: float, open_loop_max_in_flight: int, in_flight_policy: str,
    max_in_flight_observed: int, throttled_request_count: int = 0,
    omitted_arrival_count: int = 0, overload_policy: str = "queue",
    collector: OpenLoopPacingCollector | None = None,
) -> dict[str, Any]:
    """Build standardized open-loop pacing & Coordinated-Omission audit metadata."""
    n_disp, n_omit = max(0, int(dispatched_count)), max(0, int(omitted_arrival_count))
    n_sched = n_disp + n_omit
    if duration_sec > 0:
        denom = max(0.001, duration_sec if measurement_wall_sec <= 0 else min(measurement_wall_sec, max(duration_sec, dispatch_span_sec)))
        achieved_rps = n_disp / denom
    elif n_disp >= 2 and dispatch_span_sec > 1e-6:
        achieved_rps = (n_disp - 1) / dispatch_span_sec
    elif n_disp > 0:
        achieved_rps = n_disp / max(0.001, measurement_wall_sec)
    else:
        achieved_rps = 0.0

    scheduled_rps = (n_sched - 1) / scheduled_span_sec if (n_sched >= 2 and scheduled_span_sec > 1e-6) else target_rps
    if collector is not None and collector.recorded_count > 0:
        q_delays = list(collector.q_delays.values)
        srv_ttfts = list(collector.srv_ttfts.values)
        sched_ttfts = list(collector.sched_ttfts.values)
        max_q_ms = round(collector.max_q_ms, 2)
    else:
        ok_traces = [t for t in traces if not t.error_code and 200 <= int(t.http_status) < 300]
        q_delays = [float(t.client_queue_delay_ms) for t in traces if t.client_queue_delay_ms is not None and t.client_queue_delay_ms >= 0]
        srv_ttfts = [float(v) for t in ok_traces if (v := (t.server_ttft_ms if t.server_ttft_ms is not None else t.ttft_ms)) is not None]
        sched_ttfts = [float(t.scheduled_ttft_ms) for t in ok_traces if t.scheduled_ttft_ms is not None]
        max_q_ms = round(max(q_delays), 2) if q_delays else 0.0
    p95_q_ms = _pct_round(q_delays, 95.0) or 0.0
    ref_rps = target_rps if duration_sec > 0 else (scheduled_rps if (n_sched >= 2 and scheduled_span_sec > 1e-6) else target_rps)
    below_ref = ref_rps > 0 and achieved_rps < ref_rps * 0.95
    backpressured = (
        n_omit > 0 or throttled_request_count > 0 or p95_q_ms >= 50.0 or max_q_ms >= 50.0
        or (duration_sec > 0 and max_in_flight_observed >= open_loop_max_in_flight)
    )
    return {
        "scheduler": "monotonic_open_loop", "overload_policy": overload_policy,
        "target_request_rate_rps": round(target_rps, 4), "scheduled_arrival_rps": round(scheduled_rps, 4),
        "achieved_dispatch_rps": round(achieved_rps, 4), "rate_throttled": bool(n_omit > 0 or (below_ref and backpressured)),
        "dispatched_requests": n_disp, "omitted_arrival_count": n_omit, "total_scheduled_arrivals": n_sched,
        "throttled_request_count": int(throttled_request_count), "open_loop_max_in_flight": int(open_loop_max_in_flight),
        "in_flight_policy": in_flight_policy, "max_in_flight_observed": int(max_in_flight_observed),
        "client_queue_delay_p50_ms": _pct_round(q_delays, 50.0), "client_queue_delay_p95_ms": _pct_round(q_delays, 95.0),
        "client_queue_delay_p99_ms": _pct_round(q_delays, 99.0), "client_queue_delay_max_ms": max_q_ms,
        "server_ttft_p50_ms": _pct_round(srv_ttfts, 50.0), "server_ttft_p95_ms": _pct_round(srv_ttfts, 95.0),
        "server_ttft_p99_ms": _pct_round(srv_ttfts, 99.0), "scheduled_ttft_p50_ms": _pct_round(sched_ttfts, 50.0),
        "scheduled_ttft_p95_ms": _pct_round(sched_ttfts, 95.0), "scheduled_ttft_p99_ms": _pct_round(sched_ttfts, 99.0),
    }


async def execute_open_loop_httpx(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    schedule: OpenLoopSchedule | PrecomputedOpenLoopSchedule,
    start_seq: int,
    duration_sec: float,
    remaining_duration_sec: float,
    stop_ev: threading.Event,
    local_stop: threading.Event,
    dispatch_fn: Callable[..., Awaitable[bool]],
    on_shed_fn: Callable[[int, PlannedRequest, int, float], Awaitable[None] | None] | None = None,
    t0_anchor: tuple[float, int] | None = None,
    deadline_mono: float | None = None,
    accepts_slot_lease: bool = False,
    mono_clock: Callable[[], float] | None = None,
    wall_ns_clock: Callable[[], int] | None = None,
    async_sleep: Callable[[float], Awaitable[None]] | None = None,
    check_fd_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Single-dispatcher bounded-semaphore open-loop executor without Coordinated Omission."""
    now_mono, now_ns, sleep_fn = mono_clock or time.monotonic, wall_ns_clock or time.time_ns, async_sleep or asyncio.sleep
    max_in_flight, in_flight_policy = resolve_open_loop_max_in_flight(spec, check_fd_fn=check_fd_fn)
    overload_policy = resolve_open_loop_overload_policy(spec)
    in_flight_sem = asyncio.Semaphore(max_in_flight)
    t0_mono, t0_wall_ns = (float(t0_anchor[0]), int(t0_anchor[1])) if t0_anchor is not None else (now_mono(), now_ns())
    deadline = float(deadline_mono) if (deadline_mono is not None and duration_sec > 0) else ((t0_mono + max(0.0, remaining_duration_sec)) if duration_sec > 0 else 0.0)

    active_tasks: set[asyncio.Task[None]] = set()
    first_exc: BaseException | None = None
    cur_in_flight, max_in_flight_obs, throttled_cnt, omitted_cnt, dispatched_cnt = 0, 0, 0, 0, 0
    first_sched_mono: float | None = None
    last_sched_mono: float | None = None
    first_disp_mono: float | None = None
    last_disp_mono: float | None = None
    first_sched_ns: int | None = None
    last_sched_ns: int | None = None
    first_disp_ns: int | None = None
    last_disp_ns: int | None = None
    seq = max(0, int(start_seq))

    async def _run_task(req_seq: int, req_obj: PlannedRequest, sched_ns: int, sched_m: float) -> None:
        nonlocal cur_in_flight, max_in_flight_obs, first_exc
        slot_held = [True]

        def _release_for_backoff() -> None:
            nonlocal cur_in_flight
            if slot_held[0]:
                slot_held[0] = False
                cur_in_flight = max(0, cur_in_flight - 1)
                in_flight_sem.release()

        async def _reacquire_after_backoff() -> bool:
            nonlocal cur_in_flight, max_in_flight_obs
            if slot_held[0]:
                return True
            if stop_ev.is_set() or local_stop.is_set():
                return False
            if duration_sec > 0:
                if (rem_b := deadline - now_mono()) <= 0:
                    return False
                try:
                    await asyncio.wait_for(in_flight_sem.acquire(), timeout=rem_b)
                except asyncio.TimeoutError:
                    return False
            else:
                await in_flight_sem.acquire()
            slot_held[0] = True
            cur_in_flight += 1
            max_in_flight_obs = max(max_in_flight_obs, cur_in_flight)
            return True

        try:
            if accepts_slot_lease:
                await dispatch_fn(req_seq, req_obj, sched_ns, sched_m, (_release_for_backoff, _reacquire_after_backoff))
            else:
                await dispatch_fn(req_seq, req_obj, sched_ns, sched_m)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if first_exc is None:
                first_exc = exc
            local_stop.set()
        finally:
            if slot_held[0]:
                slot_held[0] = False
                cur_in_flight = max(0, cur_in_flight - 1)
                in_flight_sem.release()

    try:
        while not stop_ev.is_set() and not local_stop.is_set():
            if not planned or (duration_sec <= 0 and seq >= len(planned)):
                break
            sched_mono, sched_ns = schedule.reserve_slot(t0_mono, t0_wall_ns)
            if duration_sec > 0 and sched_mono >= deadline:
                break
            if (wait_sec := sched_mono - now_mono()) > 0:
                if async_sleep is not None or wait_sec <= 0.25:
                    await sleep_fn(wait_sec)
                else:
                    while not stop_ev.is_set() and not local_stop.is_set() and (rem_w := sched_mono - now_mono()) > 0:
                        await asyncio.sleep(min(rem_w, 0.25))
            if stop_ev.is_set() or local_stop.is_set() or (duration_sec > 0 and now_mono() >= deadline):
                break

            if in_flight_sem.locked():
                throttled_cnt += 1
                if overload_policy == "shed_counted":
                    omitted_cnt += 1
                    req_shed = clone_for_cycle(planned[seq % len(planned)], seq // len(planned)) if duration_sec > 0 else planned[seq]
                    cur_seq, seq = seq, seq + 1
                    if first_sched_mono is None:
                        first_sched_mono, first_sched_ns = sched_mono, sched_ns
                    last_sched_mono, last_sched_ns = sched_mono, sched_ns
                    if on_shed_fn is not None and asyncio.iscoroutine(maybe_coro := on_shed_fn(cur_seq, req_shed, sched_ns, sched_mono)):
                        await maybe_coro
                    continue

            if duration_sec > 0:
                if (rem := deadline - now_mono()) <= 0:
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

            req = clone_for_cycle(planned[seq % len(planned)], seq // len(planned)) if duration_sec > 0 else planned[seq]
            cur_seq, seq = seq, seq + 1
            disp_mono, disp_ns = now_mono(), now_ns()
            if first_sched_mono is None:
                first_sched_mono, first_sched_ns = sched_mono, sched_ns
            last_sched_mono, last_sched_ns = sched_mono, sched_ns
            if first_disp_mono is None:
                first_disp_mono, first_disp_ns = disp_mono, disp_ns
            last_disp_mono, last_disp_ns = disp_mono, disp_ns
            dispatched_cnt += 1
            cur_in_flight += 1
            max_in_flight_obs = max(max_in_flight_obs, cur_in_flight)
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

    return {
        "dispatched_count": dispatched_cnt, "omitted_arrival_count": omitted_cnt,
        "overload_policy": overload_policy,
        "scheduled_span_sec": max(0.0, last_sched_mono - first_sched_mono) if (first_sched_mono is not None and last_sched_mono is not None) else 0.0,
        "dispatch_span_sec": max(0.0, last_disp_mono - first_disp_mono) if (first_disp_mono is not None and last_disp_mono is not None) else 0.0,
        "open_loop_max_in_flight": max_in_flight, "in_flight_policy": in_flight_policy,
        "max_in_flight_observed": max_in_flight_obs, "throttled_request_count": throttled_cnt,
        "first_sched_ns": first_sched_ns, "last_sched_ns": last_sched_ns,
        "first_disp_ns": first_disp_ns, "last_disp_ns": last_disp_ns,
    }


__all__ = [
    "OpenLoopPacingCollector", "OpenLoopSchedule", "PrecomputedOpenLoopSchedule",
    "VALID_OPEN_LOOP_OVERLOAD_POLICIES", "build_open_loop_schedule", "execute_open_loop_httpx",
    "merge_shard_open_loop_pacing", "overload_shed_trace", "precompute_open_loop_offsets",
    "resolve_open_loop_max_in_flight", "resolve_open_loop_overload_policy", "summarize_open_loop_pacing",
]
