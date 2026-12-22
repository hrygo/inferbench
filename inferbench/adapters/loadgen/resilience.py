"""LoadGen resilience primitives for 24h unattended benchmarks (zero external deps)."""

from __future__ import annotations

import gzip
import json
import random
import threading
import time
from pathlib import Path
from typing import Any

from inferbench.domain.calculators import percentile
from inferbench.domain.models import RequestTraceRecord
from inferbench.domain.policies import assert_no_raw_prompt_body

RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRYABLE_ERR_CODES = frozenset(
    {
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ConnectError",
        "RemoteProtocolError",
        "TimeoutError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "URLError",
        "IncompleteRead",
    }
)


def is_retryable_failure(http_status: int, err_code: str) -> bool:
    """Return True only for transient HTTP/network failures safe to retry."""
    if err_code == "ABORTED":
        return False
    if http_status in RETRYABLE_HTTP_STATUSES:
        return True
    if err_code in RETRYABLE_ERR_CODES:
        return True
    return False


def retry_backoff_sec(attempt: int, base: float = 0.5, cap: float = 15.0) -> float:
    """Exponential backoff with bounded jitter."""
    exp = min(cap, base * (2 ** max(0, int(attempt))))
    return round(exp * (0.75 + 0.5 * random.random()), 3)


class CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker for unattended loadgen."""

    def __init__(self, threshold: int = 15) -> None:
        self._threshold = max(1, int(threshold))
        self._lock = threading.Lock()
        self._consecutive = 0
        self._tripped = False

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._tripped

    def record_success(self) -> None:
        with self._lock:
            self._consecutive = 0

    def record_failure(self) -> bool:
        with self._lock:
            self._consecutive += 1
            if self._consecutive >= self._threshold:
                self._tripped = True
            return self._tripped


class PoissonPacer:
    """Monotonic open-loop Poisson request scheduler with optional periodic bursts."""

    def __init__(
        self,
        rate_rps: float,
        *,
        seed: int = 42,
        burst_multiplier: float = 1.0,
        burst_every: int = 0,
    ) -> None:
        self._rate = max(0.0, float(rate_rps))
        self._rng = random.Random(seed)
        self._burst_mult = max(1.0, float(burst_multiplier))
        self._burst_every = max(0, int(burst_every))
        self._lock = threading.Lock()
        self._next_t = time.monotonic()
        self._seq = 0

    def reserve_delay(self) -> float:
        """Reserve the next dispatch slot and return seconds to wait (>= 0)."""
        if self._rate <= 0:
            return 0.0
        with self._lock:
            self._seq += 1
            eff_rate = self._rate
            if self._burst_every > 0 and (self._seq % self._burst_every) == 0:
                eff_rate = self._rate * self._burst_mult
            inter = self._rng.expovariate(eff_rate)
            now = time.monotonic()
            scheduled = max(now, self._next_t)
            self._next_t = scheduled + inter
            return max(0.0, scheduled - now)


class BoundedReservoir:
    """Algorithm-R reservoir sampler for O(capacity) memory latency percentiles over 24h."""

    def __init__(self, capacity: int = 10_000, *, seed: int = 1337) -> None:
        self._capacity = max(16, int(capacity))
        self._rng = random.Random(seed)
        self._count = 0
        self._values: list[float] = []

    def add(self, value: float | None) -> None:
        if value is None:
            return
        self._count += 1
        if len(self._values) < self._capacity:
            self._values.append(float(value))
        else:
            idx = self._rng.randint(0, self._count - 1)
            if idx < self._capacity:
                self._values[idx] = float(value)

    @property
    def values(self) -> list[float]:
        return self._values

    @property
    def count(self) -> int:
        return self._count

    def pct(self, p: float) -> float | None:
        if not self._values:
            return None
        v = percentile(self._values, p)
        return round(v, 2) if v is not None else None


class RollingSoakTracker:
    """Time-windowed soak stability & drift detector (bounded window history)."""

    def __init__(self, window_sec: float = 60.0, *, max_windows: int = 288) -> None:
        self._window_sec = max(5.0, float(window_sec))
        self._max_windows = max(4, int(max_windows))
        self._t0 = time.monotonic()
        self._lock = threading.Lock()
        self._windows: list[dict[str, Any]] = []
        self._cur_idx = 0
        self._reset_bucket()

    def _reset_bucket(self) -> None:
        self._cur_reqs = 0
        self._cur_ok = 0
        self._cur_err = 0
        self._cur_tokens = 0
        self._cur_ttfts = BoundedReservoir(capacity=2000)
        self._cur_tpots = BoundedReservoir(capacity=2000)

    def _flush_locked(self, now_t: float) -> None:
        if self._cur_reqs == 0:
            return
        err_rate = round(self._cur_err / self._cur_reqs, 4)
        snap = {
            "window_idx": self._cur_idx,
            "elapsed_sec": round(now_t - self._t0, 1),
            "requests": self._cur_reqs,
            "ok_count": self._cur_ok,
            "error_count": self._cur_err,
            "error_rate": err_rate,
            "ttft_p50_ms": self._cur_ttfts.pct(50.0),
            "ttft_p95_ms": self._cur_ttfts.pct(95.0),
            "tpot_p95_ms": self._cur_tpots.pct(95.0),
            "agg_output_tps": round(self._cur_tokens / self._window_sec, 2),
        }
        self._windows.append(snap)
        if len(self._windows) > self._max_windows:
            # Keep anchor first window plus latest windows to preserve drift baseline
            self._windows = [self._windows[0], *self._windows[-(self._max_windows - 1) :]]
        self._cur_idx += 1
        self._reset_bucket()

    def record(self, trace: RequestTraceRecord) -> dict[str, Any] | None:
        now_t = time.monotonic()
        with self._lock:
            idx = int((now_t - self._t0) // self._window_sec)
            flushed: dict[str, Any] | None = None
            if idx > self._cur_idx:
                prev_len = len(self._windows)
                self._flush_locked(now_t)
                if len(self._windows) > prev_len:
                    flushed = self._windows[-1]
                self._cur_idx = idx
            ok = not trace.error_code and 200 <= trace.http_status < 300
            self._cur_reqs += 1
            if ok:
                self._cur_ok += 1
                self._cur_tokens += trace.completion_tokens
                self._cur_ttfts.add(trace.ttft_ms)
                self._cur_tpots.add(trace.tpot_ms)
            else:
                self._cur_err += 1
            return flushed

    def finalize(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        now_t = time.monotonic()
        with self._lock:
            self._flush_locked(now_t)
            windows = list(self._windows)
        if not windows:
            return [], {
                "window_count": 0,
                "ttft_p95_drift_pct": 0.0,
                "tpot_p95_drift_pct": 0.0,
                "error_rate_max": 0.0,
                "stability_verdict": "STABLE",
            }
        first, last = windows[0], windows[-1]
        ttft_drift = _drift_pct(first.get("ttft_p95_ms"), last.get("ttft_p95_ms"))
        tpot_drift = _drift_pct(first.get("tpot_p95_ms"), last.get("tpot_p95_ms"))
        err_max = max(float(w.get("error_rate", 0.0)) for w in windows)
        if err_max >= 0.05 or ttft_drift > 35.0 or tpot_drift > 30.0:
            verdict = "DEGRADED"
        elif err_max >= 0.01 or ttft_drift > 15.0 or tpot_drift > 15.0:
            verdict = "DRIFT_WARN"
        else:
            verdict = "STABLE"
        summary = {
            "window_count": len(windows),
            "window_sec": self._window_sec,
            "ttft_p95_drift_pct": ttft_drift,
            "tpot_p95_drift_pct": tpot_drift,
            "error_rate_max": round(err_max, 4),
            "stability_verdict": verdict,
        }
        return windows, summary

    def recent_windows(self, limit: int = 24) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._windows[-max(1, limit) :])


def _drift_pct(first: Any, last: Any) -> float:
    try:
        f = float(first)
        last_value = float(last)
    except (TypeError, ValueError):
        return 0.0
    if f <= 0:
        return 0.0
    return round(((last_value - f) / f) * 100.0, 2)


class StreamingTraceWriter:
    """Streams traces to .jsonl.gz while bounding in-memory retained records."""

    def __init__(self, path: Path, *, flush_every: int = 100, max_in_memory: int = 5_000) -> None:
        self._path = Path(path)
        self._flush_every = max(1, int(flush_every))
        self._max_in_memory = max(50, int(max_in_memory))
        self._buf: list[RequestTraceRecord] = []
        self._retained: list[RequestTraceRecord] = []
        self._lock = threading.Lock()
        self._dropped_from_ram = 0

    def append(self, rec: RequestTraceRecord) -> None:
        to_flush: list[RequestTraceRecord] | None = None
        with self._lock:
            if len(self._retained) < self._max_in_memory:
                self._retained.append(rec)
            else:
                self._dropped_from_ram += 1
            self._buf.append(rec)
            if len(self._buf) >= self._flush_every:
                to_flush = self._buf
                self._buf = []
        if to_flush:
            self._write_batch(to_flush)

    def _write_batch(self, batch: list[RequestTraceRecord]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(self._path, "at", encoding="utf-8") as fh:
            for rec in batch:
                row = rec.to_dict()
                assert_no_raw_prompt_body(row)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def close(self) -> tuple[list[RequestTraceRecord], int]:
        with self._lock:
            rem = self._buf
            self._buf = []
            retained = list(self._retained)
            dropped = self._dropped_from_ram
        if rem:
            self._write_batch(rem)
        return retained, dropped
