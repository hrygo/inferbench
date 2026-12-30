"""LoadGen resilience primitives for 24h unattended benchmarks (zero external deps)."""

from __future__ import annotations

import gzip
import json
import math
import multiprocessing
import os
import random
import resource
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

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


def is_burst_index(index: int, *, burst_every: int, burst_window: int = 1) -> bool:
    """Return True when 0-based request index falls in the trailing burst window of a period."""
    period = int(burst_every)
    if period <= 0:
        return False
    win = max(1, min(int(burst_window), period))
    return (int(index) % period) >= (period - win)


class PoissonPacer:
    """Monotonic open-loop Poisson/Gamma request scheduler with optional burst windows."""

    def __init__(
        self,
        rate_rps: float,
        *,
        seed: int = 42,
        burst_multiplier: float = 1.0,
        burst_every: int = 0,
        burstiness: float = 1.0,
        burst_window_requests: int = 1,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._rate = max(0.0, float(rate_rps))
        self._rng = random.Random(seed)
        self._burst_mult = max(1.0, float(burst_multiplier))
        self._burst_every = max(0, int(burst_every))
        self._burstiness = max(0.01, float(burstiness))
        self._burst_window = max(1, int(burst_window_requests))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._next_t = self._clock()
        self._seq = 0

    def reserve_delay(self) -> float:
        """Reserve the next dispatch slot and return seconds to wait (>= 0)."""
        if self._rate <= 0:
            return 0.0
        with self._lock:
            self._seq += 1
            eff_rate = self._rate
            if is_burst_index(self._seq - 1, burst_every=self._burst_every, burst_window=self._burst_window):
                eff_rate = self._rate * self._burst_mult
            if abs(self._burstiness - 1.0) < 1e-6:
                inter = self._rng.expovariate(eff_rate)
            else:
                inter = self._rng.gammavariate(
                    self._burstiness,
                    1.0 / (eff_rate * self._burstiness),
                )
            now = self._clock()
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


def classify_soak_evidence_tier(actual_duration_sec: float) -> str:
    """Classify soak run evidence tier strictly from measured duration (never planned duration)."""
    dur = max(0.0, float(actual_duration_sec))
    if dur >= 86400.0:
        return "soak_24h_verified"
    if dur >= 3600.0:
        return "soak_precheck_1h"
    if dur >= 300.0:
        return "soak_short_run"
    return "framework_smoke"


class RollingSoakTracker:
    """Time-windowed soak stability & drift detector (bounded window history)."""

    def __init__(
        self,
        window_sec: float = 60.0,
        *,
        max_windows: int = 288,
        planned_duration_sec: float = 0.0,
        prior_elapsed_sec: float = 0.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._window_sec = max(5.0, float(window_sec))
        self._max_windows = max(4, int(max_windows))
        self._planned_duration_sec = max(0.0, float(planned_duration_sec))
        self._prior_elapsed_sec = max(0.0, float(prior_elapsed_sec))
        self._clock = clock or time.monotonic
        self._t0 = self._clock()
        self._lock = threading.Lock()
        self._windows: list[dict[str, Any]] = []
        self._cur_idx = int(self._prior_elapsed_sec // self._window_sec)
        self._reset_bucket()

    def _elapsed(self, now_t: float) -> float:
        return self._prior_elapsed_sec + max(0.0, now_t - self._t0)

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
            "elapsed_sec": round(self._elapsed(now_t), 1),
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
        now_t = self._clock()
        with self._lock:
            idx = int(self._elapsed(now_t) // self._window_sec)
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
        now_t = self._clock()
        with self._lock:
            self._flush_locked(now_t)
            windows = list(self._windows)
            actual_duration_sec = round(self._elapsed(now_t), 2)
        evidence_tier = classify_soak_evidence_tier(actual_duration_sec)
        if not windows:
            return [], {
                "window_count": 0,
                "window_sec": self._window_sec,
                "planned_duration_sec": round(self._planned_duration_sec, 2),
                "actual_duration_sec": actual_duration_sec,
                "evidence_tier": "insufficient_evidence",
                "ttft_p95_drift_pct": 0.0,
                "tpot_p95_drift_pct": 0.0,
                "error_rate_max": 0.0,
                "stability_verdict": "INSUFFICIENT_EVIDENCE",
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
            "planned_duration_sec": round(self._planned_duration_sec, 2),
            "actual_duration_sec": actual_duration_sec,
            "evidence_tier": evidence_tier,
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

    def __enter__(self) -> StreamingTraceWriter:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class SoakCheckpointStore:
    """Atomic JSON checkpoint store for resumable long-running soak tests (Issue #26)."""

    SCHEMA = "inferbench.soak_checkpoint.v1"

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def _is_valid_numeric(val: Any) -> bool:
        if isinstance(val, bool) or val is None:
            return False
        if isinstance(val, (int, float)):
            return math.isfinite(float(val))
        return False

    def load(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._path.is_file():
                return None
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(data, dict) or data.get("schema") != self.SCHEMA:
                return None
            for key in ("next_seq", "elapsed_sec", "completed_count", "ok_count", "error_count", "total_out_tokens"):
                if key in data and not self._is_valid_numeric(data[key]):
                    return None
            return data

    def save(self, state: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "schema": self.SCHEMA,
            "updated_at_epoch": round(time.time(), 3),
            **state,
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(encoded)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self._path)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
        return payload

    def clear(self) -> None:
        with self._lock:
            candidates = [self._path]
            if self._path.parent.is_dir():
                candidates.extend(self._path.parent.glob(f".{self._path.name}.*.tmp"))
            for candidate in candidates:
                if candidate.exists():
                    try:
                        candidate.unlink()
                    except OSError:
                        pass


def _count_open_fds() -> int | None:
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        p = Path(fd_dir)
        if p.is_dir():
            try:
                return len(list(p.iterdir()))
            except OSError:
                continue
    return None


def _current_max_rss_kb() -> int:
    try:
        rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform == "darwin":
            return rss // 1024
        return rss
    except (ValueError, OSError):
        return 0


def capture_process_resource_snapshot(
    work_dir: Path | None = None,
    *,
    extra_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Capture process-level resource metrics for post-soak leak audit."""
    residual_tmps: list[str] = []
    scan_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for d in [work_dir, *(extra_dirs or ())]:
        if d is not None and d.is_dir():
            resolved = d.resolve()
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                scan_dirs.append(d)
    for d in scan_dirs:
        residual_tmps.extend(p.name for p in d.glob("*.tmp"))
    residual_tmps = sorted(set(residual_tmps))
    return {
        "thread_count": threading.active_count(),
        "open_fd_count": _count_open_fds(),
        "max_rss_kb": _current_max_rss_kb(),
        "child_process_count": len(multiprocessing.active_children()),
        "residual_tmp_files": residual_tmps,
    }


def diff_process_resource_snapshots(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    max_fd_delta: int = 16,
    max_thread_delta: int = 4,
) -> dict[str, Any]:
    """Compare pre/post soak resource snapshots and report clean-exit audit."""
    fd_before = before.get("open_fd_count")
    fd_after = after.get("open_fd_count")
    fd_delta = (int(fd_after) - int(fd_before)) if isinstance(fd_before, int) and isinstance(fd_after, int) else None
    thread_delta = int(after.get("thread_count", 0)) - int(before.get("thread_count", 0))
    rss_delta_kb = int(after.get("max_rss_kb", 0)) - int(before.get("max_rss_kb", 0))
    child_after = int(after.get("child_process_count", 0))
    residual_tmps = list(after.get("residual_tmp_files") or [])
    clean_exit = (
        child_after == 0
        and len(residual_tmps) == 0
        and thread_delta <= max_thread_delta
        and (fd_delta is None or fd_delta <= max_fd_delta)
    )
    return {
        "fd_before": fd_before,
        "fd_after": fd_after,
        "fd_delta": fd_delta,
        "thread_before": int(before.get("thread_count", 0)),
        "thread_after": int(after.get("thread_count", 0)),
        "thread_delta": thread_delta,
        "max_rss_before_kb": int(before.get("max_rss_kb", 0)),
        "max_rss_after_kb": int(after.get("max_rss_kb", 0)),
        "max_rss_delta_kb": rss_delta_kb,
        "child_process_count": child_after,
        "residual_tmp_files": residual_tmps,
        "clean_exit": clean_exit,
    }
