"""Semaphore-decoupled causal session scheduler separating virtual sessions from active HTTP slots."""

from __future__ import annotations

import asyncio
import queue
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from inferbench.adapters.loadgen.transport_common import (
    PlannedRequest,
    split_root_barrier_requests,
)


def _build_indexed_causal_queues(
    items: list[tuple[int, PlannedRequest]],
) -> tuple[list[str], dict[str, deque[tuple[int, PlannedRequest]]]]:
    order: list[str] = []
    queues: dict[str, deque[tuple[int, PlannedRequest]]] = {}
    for orig_seq, req in items:
        raw_key = req.causal_group_key.strip()
        gkey = f"grp:{raw_key}" if raw_key else f"solo:{orig_seq}"
        if gkey not in queues:
            queues[gkey] = deque()
            order.append(gkey)
        queues[gkey].append((orig_seq, req))
    return order, queues


def _next_turn_pause_sec(req: PlannedRequest) -> float:
    if req.turn_idx <= 0 or not isinstance(req.extra, dict):
        return 0.0
    pause_ms = int(req.extra.get("tool_pause_ms", 0) or 0)
    if pause_ms <= 0:
        return 0.0
    return min(pause_ms, 5000) / 1000.0


async def execute_causal_sessions_httpx(
    planned: list[PlannedRequest],
    *,
    conc: int,
    single_stream: bool,
    stop_ev: threading.Event,
    local_stop: threading.Event,
    dispatch_http_fn: Callable[[int, PlannedRequest], Awaitable[bool]],
    async_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Execute causal multi-turn/branching requests without holding HTTP concurrency slots during tool pauses."""
    barrier_items, post_items = split_root_barrier_requests(planned)
    for b_seq, b_req in barrier_items:
        if stop_ev.is_set() or local_stop.is_set():
            return
        pause_sec = _next_turn_pause_sec(b_req)
        if pause_sec > 0:
            await async_sleep(pause_sec)
        if not await dispatch_http_fn(b_seq, b_req):
            return

    if not post_items or stop_ev.is_set() or local_stop.is_set():
        return

    group_order, group_queues = _build_indexed_causal_queues(post_items)
    if not group_order:
        return

    drain_contiguous = conc <= 1 or single_stream
    if drain_contiguous:
        for gkey in group_order:
            q = group_queues[gkey]
            while q and not stop_ev.is_set() and not local_stop.is_set():
                seq, req = q.popleft()
                pause_sec = _next_turn_pause_sec(req)
                if pause_sec > 0:
                    await async_sleep(pause_sec)
                    if stop_ev.is_set() or local_stop.is_set():
                        return
                if not await dispatch_http_fn(seq, req):
                    return
        return

    eff_conc = max(1, int(conc))
    http_sem = asyncio.Semaphore(eff_conc)
    worker_n = max(1, min(eff_conc, len(group_order)))
    ready_q: asyncio.Queue[str | None] = asyncio.Queue()
    pending_timers: set[asyncio.Task[None]] = set()
    remaining = [len(post_items)]
    done_signaled = [False]

    def _signal_done() -> None:
        if done_signaled[0]:
            return
        done_signaled[0] = True
        for _ in range(worker_n):
            ready_q.put_nowait(None)

    async def _delayed_enqueue(gkey: str, delay_sec: float) -> None:
        try:
            await async_sleep(delay_sec)
        except asyncio.CancelledError:
            return
        if not done_signaled[0] and not stop_ev.is_set() and not local_stop.is_set():
            ready_q.put_nowait(gkey)

    def _schedule_session(gkey: str) -> None:
        q = group_queues[gkey]
        if not q:
            return
        _next_seq, next_req = q[0]
        delay_sec = _next_turn_pause_sec(next_req)
        if delay_sec <= 0.0:
            ready_q.put_nowait(gkey)
            return
        t = asyncio.create_task(_delayed_enqueue(gkey, delay_sec))
        pending_timers.add(t)
        t.add_done_callback(pending_timers.discard)

    for gkey in group_order:
        _schedule_session(gkey)

    async def _causal_worker() -> None:
        while not stop_ev.is_set() and not local_stop.is_set():
            if remaining[0] <= 0:
                _signal_done()
                break
            try:
                gkey = await asyncio.wait_for(ready_q.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if gkey is None:
                break
            q = group_queues[gkey]
            if not q:
                continue
            seq, req = q.popleft()
            async with http_sem:
                if stop_ev.is_set() or local_stop.is_set():
                    _signal_done()
                    return
                ok_cont = await dispatch_http_fn(seq, req)
            remaining[0] -= 1
            if not ok_cont or stop_ev.is_set() or local_stop.is_set() or remaining[0] <= 0:
                _signal_done()
                return
            if q:
                _schedule_session(gkey)

    try:
        await asyncio.gather(*(_causal_worker() for _ in range(worker_n)))
    finally:
        _signal_done()
        timers_snapshot = list(pending_timers)
        for timer_task in timers_snapshot:
            timer_task.cancel()
        if timers_snapshot:
            await asyncio.gather(*timers_snapshot, return_exceptions=True)
        pending_timers.clear()


def execute_causal_sessions_urllib(
    planned: list[PlannedRequest],
    *,
    conc: int,
    single_stream: bool,
    stop_ev: threading.Event,
    local_stop: threading.Event,
    dispatch_barrier_fn: Callable[[PlannedRequest], bool],
    dispatch_turn_fn: Callable[[PlannedRequest], bool],
) -> None:
    """ThreadPool causal executor releasing worker threads during inter-turn ``tool_pause_ms``."""
    from concurrent.futures import ThreadPoolExecutor

    barrier_items, post_items = split_root_barrier_requests(planned)
    for _b_seq, b_req in barrier_items:
        if stop_ev.is_set() or local_stop.is_set():
            return
        pause_sec = _next_turn_pause_sec(b_req)
        if pause_sec > 0 and stop_ev.wait(timeout=pause_sec):
            return
        if not dispatch_barrier_fn(b_req):
            return

    if not post_items or stop_ev.is_set() or local_stop.is_set():
        return

    group_order, group_queues = _build_indexed_causal_queues(post_items)
    if not group_order:
        return

    drain_contiguous = conc <= 1 or single_stream
    if drain_contiguous:
        for gkey in group_order:
            q = group_queues[gkey]
            while q and not stop_ev.is_set() and not local_stop.is_set():
                _seq, req = q.popleft()
                pause_sec = _next_turn_pause_sec(req)
                if pause_sec > 0 and stop_ev.wait(timeout=pause_sec):
                    return
                if not dispatch_turn_fn(req):
                    return
        return

    worker_n = max(1, min(int(conc), len(group_order)))
    ready_q: queue.Queue[str | None] = queue.Queue()
    state_lock = threading.Lock()
    remaining = [len(post_items)]
    done_signaled = [False]
    timers: set[threading.Timer] = set()

    def _signal_done() -> None:
        with state_lock:
            if done_signaled[0]:
                return
            done_signaled[0] = True
        for _ in range(worker_n):
            ready_q.put(None)

    def _schedule_session(gkey: str) -> None:
        q = group_queues[gkey]
        if not q:
            return
        _next_seq, next_req = q[0]
        delay_sec = _next_turn_pause_sec(next_req)
        if delay_sec <= 0.0:
            ready_q.put(gkey)
            return

        def _fire() -> None:
            with state_lock:
                timers.discard(timer)
                is_done = done_signaled[0]
            if not is_done and not stop_ev.is_set() and not local_stop.is_set():
                ready_q.put(gkey)

        timer = threading.Timer(delay_sec, _fire)
        timer.daemon = True
        with state_lock:
            if done_signaled[0]:
                return
            timers.add(timer)
        timer.start()

    for gkey in group_order:
        _schedule_session(gkey)

    def _worker() -> None:
        while not stop_ev.is_set() and not local_stop.is_set():
            with state_lock:
                if remaining[0] <= 0:
                    _signal_done()
                    break
            try:
                gkey = ready_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if gkey is None:
                break
            q = group_queues[gkey]
            if not q:
                continue
            _seq, req = q.popleft()
            ok_cont = dispatch_turn_fn(req)
            with state_lock:
                remaining[0] -= 1
                done_all = remaining[0] <= 0
            if not ok_cont or stop_ev.is_set() or local_stop.is_set() or done_all:
                _signal_done()
                return
            if q:
                _schedule_session(gkey)

    try:
        with ThreadPoolExecutor(max_workers=worker_n) as pool:
            futs = [pool.submit(_worker) for _ in range(worker_n)]
            for fut in futs:
                fut.result()
    finally:
        _signal_done()
        with state_lock:
            active_timers = list(timers)
            timers.clear()
        for t in active_timers:
            t.cancel()


__all__ = [
    "execute_causal_sessions_httpx",
    "execute_causal_sessions_urllib",
]
