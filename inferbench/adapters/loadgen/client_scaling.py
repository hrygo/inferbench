"""Client throughput ceiling analysis & CPU-based worker_processes selection (Issue #25)."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Sequence

from inferbench.domain.calculators import percentile


def recommend_client_execution_plan(
    *,
    concurrency: int,
    target_rps: float = 0.0,
    cpu_count: int | None = None,
    duration_sec: float = 0.0,
    httpx_available: bool = True,
) -> dict[str, Any]:
    """Deterministic CPU- and workload-based rule for worker_processes & transport selection.

    Rules:
    - Open-loop Poisson pacing (`target_rps > 0`) or time-bounded soak (`duration_sec > 0`)
      stays in single-process async mode (`worker_processes=1`) to preserve shared pacing
      slots, rolling drift windows, and atomic checkpoints.
    - Closed-loop concurrency sweeps scale `worker_processes` in power-of-two tiers
      capped by `max(1, cpu_count - 1)` to leave 1 core for OS/telemetry:
        * concurrency <= 32   -> 1 worker
        * 33..128             -> up to 2 workers
        * 129..256            -> up to 4 workers
        * > 256               -> up to 8 workers
    """
    conc = max(1, int(concurrency))
    cpus = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 2)))
    usable_cpus = max(1, cpus - 1) if cpus > 1 else 1

    if duration_sec > 0 or target_rps > 0:
        workers = 1
        rationale = "open-loop pacing or soak duration requires single-process shared pacer/checkpoint state"
    elif conc <= 32:
        workers = 1
        rationale = "concurrency <= 32 stays well below single event-loop saturation ceiling"
    elif conc <= 128:
        workers = min(2, usable_cpus)
        rationale = "concurrency 33..128 benefits from 2 GIL-free processes when >=3 CPUs are available"
    elif conc <= 256:
        workers = min(4, usable_cpus)
        rationale = "concurrency 129..256 scales across up to 4 processes to avoid SSE parsing event-loop lag"
    else:
        workers = min(8, usable_cpus)
        rationale = "concurrency > 256 scales across up to 8 processes capped by (cpu_count - 1)"

    if httpx_available:
        transport = "httpx_multiprocess" if workers > 1 else "httpx_async"
    else:
        transport = "urllib_multiprocess" if workers > 1 else "urllib_threadpool"

    return {
        "worker_processes": workers,
        "transport": transport,
        "cpu_count": cpus,
        "usable_cpus": usable_cpus,
        "concurrency": conc,
        "rationale": rationale,
    }


def build_ping_pong_schedule(worker_counts: Sequence[int], *, repeats: int = 2) -> list[int]:
    """Build a deterministic ping-pong sweep order (e.g. 1,2,4,8,8,4,2,1) to cancel drift bias."""
    cleaned = [max(1, int(w)) for w in worker_counts]
    if not cleaned:
        return []
    rep = max(1, int(repeats))
    schedule: list[int] = []
    for idx in range(rep):
        schedule.extend(cleaned if idx % 2 == 0 else list(reversed(cleaned)))
    return schedule


class EventLoopLagMonitor:
    """Measures asyncio event-loop scheduling lag (ms) while SSE loadgen runs."""

    def __init__(self, interval_sec: float = 0.02, *, warn_p95_ms: float = 25.0) -> None:
        self._interval = max(0.005, float(interval_sec))
        self._warn_p95_ms = max(1.0, float(warn_p95_ms))
        self._lags_ms: list[float] = []
        self._task: asyncio.Task[None] | None = None
        self._stop = False

    def start(self) -> None:
        self._stop = False
        self._lags_ms.clear()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop:
            t0 = loop.time()
            await asyncio.sleep(self._interval)
            elapsed = loop.time() - t0
            lag_ms = max(0.0, (elapsed - self._interval) * 1000.0)
            self._lags_ms.append(round(lag_ms, 3))

    async def stop(self) -> dict[str, Any]:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        return self.summary()

    def summary(self) -> dict[str, Any]:
        if not self._lags_ms:
            return {
                "samples": 0,
                "lag_p50_ms": 0.0,
                "lag_p95_ms": 0.0,
                "lag_max_ms": 0.0,
                "saturated": False,
            }
        p50 = round(percentile(self._lags_ms, 50.0) or 0.0, 3)
        p95 = round(percentile(self._lags_ms, 95.0) or 0.0, 3)
        mx = round(max(self._lags_ms), 3)
        return {
            "samples": len(self._lags_ms),
            "lag_p50_ms": p50,
            "lag_p95_ms": p95,
            "lag_max_ms": mx,
            "saturated": p95 >= self._warn_p95_ms,
        }


def analyze_scaling_plateau(
    points: Sequence[dict[str, Any]],
    *,
    min_gain_pct: float = 10.0,
    lag_p95_warn_ms: float = 25.0,
) -> dict[str, Any]:
    """Identify throughput plateau, scaling efficiency, and client saturation knee."""
    if not points:
        return {"groups": [], "best_overall_worker_processes": 1}

    grouped: dict[int, dict[int, list[dict[str, Any]]]] = {}
    for pt in points:
        conc = int(pt.get("concurrency", 0) or 0)
        wp = int(pt.get("worker_processes", 1) or 1)
        grouped.setdefault(conc, {}).setdefault(wp, []).append(pt)

    groups_out: list[dict[str, Any]] = []
    best_global_wp = 1
    best_global_rps = -1.0

    for conc in sorted(grouped):
        wp_map = grouped[conc]
        tiers: list[dict[str, Any]] = []
        for wp in sorted(wp_map):
            rows = wp_map[wp]
            avg_rps = round(sum(float(r.get("rps", 0.0) or 0.0) for r in rows) / len(rows), 3)
            avg_lag = round(
                sum(float(r.get("event_loop_lag_p95_ms", 0.0) or 0.0) for r in rows) / len(rows), 3
            )
            avg_ttft_p95 = round(
                sum(float(r.get("ttft_p95_ms", 0.0) or 0.0) for r in rows) / len(rows), 3
            )
            err_sum = sum(int(r.get("error_count", 0) or 0) for r in rows)
            tiers.append(
                {
                    "worker_processes": wp,
                    "repeats": len(rows),
                    "mean_rps": avg_rps,
                    "mean_event_loop_lag_p95_ms": avg_lag,
                    "mean_ttft_p95_ms": avg_ttft_p95,
                    "total_errors": err_sum,
                    "loop_saturated": avg_lag >= lag_p95_warn_ms,
                }
            )
            if avg_rps > best_global_rps and err_sum == 0:
                best_global_rps = avg_rps
                best_global_wp = wp

        base_rps = tiers[0]["mean_rps"] if tiers else 0.0
        clean_tiers = [t for t in tiers if t["total_errors"] == 0]
        plateau_wp = clean_tiers[0]["worker_processes"] if clean_tiers else (tiers[0]["worker_processes"] if tiers else 1)
        prev_rps = clean_tiers[0]["mean_rps"] if clean_tiers else base_rps
        for idx, tier in enumerate(tiers):
            tier["speedup_vs_base"] = round(tier["mean_rps"] / base_rps, 3) if base_rps > 0 else 1.0
            if idx == 0:
                tier["marginal_gain_pct"] = 0.0
            else:
                gain = ((tier["mean_rps"] - prev_rps) / prev_rps * 100.0) if prev_rps > 0 else 0.0
                tier["marginal_gain_pct"] = round(gain, 2)
                if gain >= min_gain_pct and tier["total_errors"] == 0:
                    plateau_wp = tier["worker_processes"]
                if tier["total_errors"] == 0:
                    prev_rps = max(prev_rps, tier["mean_rps"])

        groups_out.append(
            {
                "concurrency": conc,
                "recommended_worker_processes": plateau_wp,
                "tiers": tiers,
            }
        )

    return {
        "groups": groups_out,
        "best_overall_worker_processes": best_global_wp,
    }
