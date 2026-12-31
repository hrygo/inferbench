"""Thread-safe bounded telemetry ring buffer and adaptive background sampler for Node Agent."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Any, Callable

_MIN_INTERVAL_SEC = 0.05
_MAX_INTERVAL_SEC = 60.0
_MAX_IDLE_INTERVAL_SEC = 15.0
_DEFAULT_ACTIVE_INTERVAL_SEC = 5.0
_DEFAULT_IDLE_ENTER_STREAK = 3
_WAKE_COALESCE_SEC = 0.2
_MAX_QUERY_LIMIT = 2000


def _coerce_finite_float(value: float | int, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return parsed


def _clamp_active_interval(value: float | int) -> float:
    parsed = _coerce_finite_float(value, name="interval_sec")
    return max(_MIN_INTERVAL_SEC, min(parsed, _MAX_INTERVAL_SEC))


class TelemetryRingBuffer:
    """Bounded FIFO ring buffer storing recent TelemetrySample dicts for window-pull queries."""

    def __init__(self, capacity: int = 3600) -> None:
        self._capacity = max(1, int(capacity))
        self._buf: deque[dict[str, Any]] = deque(maxlen=self._capacity)
        self._lock = threading.RLock()
        self._total_collected = 0
        self._dropped_overwritten = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    def append(self, sample: dict[str, Any]) -> int:
        entry = dict(sample)
        raw_ts = entry.get("ts_ns")
        if raw_ts is None:
            ts_ns = time.time_ns()
        else:
            try:
                ts_ns = int(raw_ts)
            except (TypeError, ValueError):
                ts_ns = time.time_ns()
        entry["ts_ns"] = ts_ns
        with self._lock:
            if len(self._buf) == self._capacity:
                self._dropped_overwritten += 1
            self._buf.append(entry)
            self._total_collected += 1
        return ts_ns

    def query(
        self,
        *,
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        eff_since = int(since_ts_ns)
        eff_until = int(until_ts_ns) if until_ts_ns is not None else None
        eff_limit = max(1, min(int(limit), _MAX_QUERY_LIMIT))
        with self._lock:
            matched = [
                dict(item)
                for item in self._buf
                if int(item.get("ts_ns", 0)) >= eff_since
                and (eff_until is None or int(item.get("ts_ns", 0)) <= eff_until)
            ]
            # For unbounded initial reads (since_ts_ns <= 0), return the most recent window;
            # for cursor pulls (since_ts_ns > 0), return from oldest-after-cursor forward so no sample is skipped.
            if eff_since <= 0 and len(matched) > eff_limit:
                selected = matched[-eff_limit:]
            else:
                selected = matched[:eff_limit]
            oldest_ts = int(self._buf[0]["ts_ns"]) if self._buf else None
            newest_ts = int(self._buf[-1]["ts_ns"]) if self._buf else None
            return {
                "samples": selected,
                "count": len(selected),
                "has_more": len(matched) > len(selected),
                "size": len(self._buf),
                "capacity": self._capacity,
                "total_collected": self._total_collected,
                "dropped_overwritten": self._dropped_overwritten,
                "oldest_ts_ns": oldest_ts,
                "newest_ts_ns": newest_ts,
            }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            oldest_ts = int(self._buf[0]["ts_ns"]) if self._buf else None
            newest_ts = int(self._buf[-1]["ts_ns"]) if self._buf else None
            return {
                "size": len(self._buf),
                "capacity": self._capacity,
                "total_collected": self._total_collected,
                "dropped_overwritten": self._dropped_overwritten,
                "oldest_ts_ns": oldest_ts,
                "newest_ts_ns": newest_ts,
            }

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def latest(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._buf[-1]) if self._buf else None


class BackgroundTelemetrySampler:
    """Daemon thread that periodically samples telemetry with dual-aware adaptive idle throttling."""

    def __init__(
        self,
        *,
        buffer: TelemetryRingBuffer,
        collect_fn: Callable[[tuple[str, ...]], dict[str, Any]],
        interval_sec: float = _DEFAULT_ACTIVE_INTERVAL_SEC,
        idle_interval_sec: float | None = None,
        activity_probe_fn: Callable[[dict[str, Any] | None], bool] | None = None,
        idle_enter_streak: int = _DEFAULT_IDLE_ENTER_STREAK,
        metrics_urls: tuple[str, ...] = (),
        metrics_urls_fn: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self._buffer = buffer
        self._collect_fn = collect_fn
        self._activity_probe_fn = activity_probe_fn
        self._idle_enter_streak = max(1, int(idle_enter_streak))
        self._metrics_urls = tuple(metrics_urls)
        self._metrics_urls_fn = metrics_urls_fn
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop_requested = False
        self._wake_seq = 0
        self._thread: threading.Thread | None = None
        self._error_count = 0
        self._last_error = ""
        self._last_sample_ts_ns: int | None = None
        self._last_sample_mono: float | None = None
        self._interval_sec = _DEFAULT_ACTIVE_INTERVAL_SEC
        self._idle_interval_sec = _DEFAULT_ACTIVE_INTERVAL_SEC
        self._adaptive_enabled = False
        self._mode = "fixed"
        self._idle_streak = 0
        self._configure_intervals_locked(
            interval_sec=interval_sec,
            idle_interval_sec=idle_interval_sec,
        )

    def _configure_intervals_locked(
        self,
        *,
        interval_sec: float,
        idle_interval_sec: float | None,
    ) -> None:
        active = _clamp_active_interval(interval_sec)
        self._interval_sec = active
        self._idle_streak = 0
        if idle_interval_sec is None:
            self._idle_interval_sec = active
            self._adaptive_enabled = False
            self._mode = "fixed"
            return
        raw_idle = _coerce_finite_float(idle_interval_sec, name="idle_interval_sec")
        if raw_idle <= 0.0:
            self._idle_interval_sec = active
            self._adaptive_enabled = False
            self._mode = "fixed"
            return
        eff_idle = max(active, min(raw_idle, _MAX_IDLE_INTERVAL_SEC))
        self._idle_interval_sec = eff_idle
        if eff_idle <= active:
            self._adaptive_enabled = False
            self._mode = "fixed"
        else:
            self._adaptive_enabled = True
            self._mode = "active"

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def interval_sec(self) -> float:
        with self._lock:
            return self._interval_sec

    @property
    def idle_interval_sec(self) -> float:
        with self._lock:
            return self._idle_interval_sec

    @property
    def effective_interval_sec(self) -> float:
        with self._lock:
            if self._adaptive_enabled and self._mode == "idle":
                return self._idle_interval_sec
            return self._interval_sec

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def metrics_urls(self) -> tuple[str, ...]:
        with self._lock:
            return self._metrics_urls

    def wake(self) -> bool:
        """Interrupt idle sleep immediately when a lease is acquired or a local benchmark starts."""
        with self._cond:
            was_idle = self._mode == "idle"
            self._idle_streak = 0
            if self._adaptive_enabled:
                self._mode = "active"
            running = (
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop_requested
            )
            if not running:
                return False
            now_mono = time.monotonic()
            coalesce_window = min(_WAKE_COALESCE_SEC, self._interval_sec)
            if (
                not was_idle
                and self._last_sample_mono is not None
                and (now_mono - self._last_sample_mono) < coalesce_window
            ):
                return False
            self._wake_seq += 1
            self._cond.notify_all()
            return True

    def start(
        self,
        *,
        interval_sec: float | None = None,
        idle_interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        with self._cond:
            if interval_sec is not None and idle_interval_sec is None:
                # Explicit manual interval override without idle_interval_sec locks fixed high-rate mode.
                self._configure_intervals_locked(
                    interval_sec=interval_sec,
                    idle_interval_sec=None,
                )
            elif interval_sec is not None or idle_interval_sec is not None:
                eff_active = interval_sec if interval_sec is not None else self._interval_sec
                self._configure_intervals_locked(
                    interval_sec=eff_active,
                    idle_interval_sec=idle_interval_sec,
                )
            else:
                self._idle_streak = 0
                if self._adaptive_enabled:
                    self._mode = "active"
            if metrics_urls is not None:
                self._metrics_urls = tuple(str(u) for u in metrics_urls)
            if self._thread is not None and self._thread.is_alive():
                self._wake_seq += 1
                self._cond.notify_all()
                return self.status()
            self._stop_requested = False
            t = threading.Thread(
                target=self._run_loop,
                name="inferbench-telemetry-sampler",
                daemon=True,
            )
            self._thread = t
            t.start()
            return self.status()

    def stop(self, timeout_sec: float = 2.0) -> dict[str, Any]:
        with self._cond:
            t = self._thread
            self._stop_requested = True
            self._wake_seq += 1
            self._cond.notify_all()
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_sec)))
        with self._cond:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            stopping = running and self._stop_requested
            effective = (
                self._idle_interval_sec
                if (self._adaptive_enabled and self._mode == "idle")
                else self._interval_sec
            )
            buf_stats = self._buffer.stats()
            return {
                "running": running,
                "stopping": stopping,
                "mode": self._mode,
                "interval_sec": self._interval_sec,
                "idle_interval_sec": self._idle_interval_sec,
                "effective_interval_sec": effective,
                "idle_streak": self._idle_streak,
                "idle_enter_streak": self._idle_enter_streak,
                "metrics_urls": list(self._metrics_urls),
                "error_count": self._error_count,
                "last_error": self._last_error,
                "last_sample_ts_ns": self._last_sample_ts_ns,
                "buffer": buf_stats,
            }

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                if self._stop_requested:
                    break
                observed_wake_seq = self._wake_seq
                urls = self._metrics_urls
                urls_fn = self._metrics_urls_fn
                probe_fn = self._activity_probe_fn
            started = time.monotonic()
            if not urls and urls_fn is not None:
                try:
                    discovered = urls_fn()
                    if discovered:
                        urls = tuple(discovered)
                except Exception:
                    pass
            sample: dict[str, Any] | None = None
            try:
                collected = self._collect_fn(urls)
                if isinstance(collected, dict):
                    sample = collected
                    recorded_ts = self._buffer.append(collected)
                    done_mono = time.monotonic()
                    with self._cond:
                        self._last_sample_ts_ns = recorded_ts
                        self._last_sample_mono = done_mono
            except Exception as exc:
                with self._cond:
                    self._error_count += 1
                    self._last_error = str(exc)

            is_busy = False
            if probe_fn is not None:
                try:
                    is_busy = bool(probe_fn(sample))
                except Exception:
                    is_busy = True

            with self._cond:
                if self._stop_requested:
                    break
                woken_mid_scrape = self._wake_seq != observed_wake_seq
                if self._adaptive_enabled:
                    if is_busy or woken_mid_scrape:
                        self._idle_streak = 0
                        self._mode = "active"
                    else:
                        self._idle_streak += 1
                        if self._idle_streak >= self._idle_enter_streak:
                            self._mode = "idle"
                        else:
                            self._mode = "active"
                    target_interval = (
                        self._idle_interval_sec
                        if self._mode == "idle"
                        else self._interval_sec
                    )
                else:
                    self._idle_streak = 0
                    self._mode = "fixed"
                    target_interval = self._interval_sec

                if woken_mid_scrape:
                    continue

                elapsed = time.monotonic() - started
                min_wait = min(0.05, self._interval_sec * 0.25)
                wait_sec = max(min_wait, target_interval - elapsed)
                self._cond.wait_for(
                    lambda seq=observed_wake_seq: self._stop_requested or self._wake_seq != seq,
                    timeout=wait_sec,
                )
