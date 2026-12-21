"""Thread-safe bounded telemetry ring buffer and background periodic sampler for Node Agent."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

_MIN_INTERVAL_SEC = 0.2
_MAX_INTERVAL_SEC = 60.0
_MAX_QUERY_LIMIT = 2000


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
    """Optional daemon thread that periodically samples telemetry into a TelemetryRingBuffer."""

    def __init__(
        self,
        *,
        buffer: TelemetryRingBuffer,
        collect_fn: Callable[[tuple[str, ...]], dict[str, Any]],
        interval_sec: float = 1.0,
        metrics_urls: tuple[str, ...] = (),
        metrics_urls_fn: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self._buffer = buffer
        self._collect_fn = collect_fn
        self._interval_sec = max(_MIN_INTERVAL_SEC, min(float(interval_sec), _MAX_INTERVAL_SEC))
        self._metrics_urls = tuple(metrics_urls)
        self._metrics_urls_fn = metrics_urls_fn
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._error_count = 0
        self._last_error = ""
        self._last_sample_ts_ns: int | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def interval_sec(self) -> float:
        with self._lock:
            return self._interval_sec

    @property
    def metrics_urls(self) -> tuple[str, ...]:
        with self._lock:
            return self._metrics_urls

    def start(
        self,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if interval_sec is not None:
                self._interval_sec = max(_MIN_INTERVAL_SEC, min(float(interval_sec), _MAX_INTERVAL_SEC))
            if metrics_urls is not None:
                self._metrics_urls = tuple(str(u) for u in metrics_urls)
            if self._thread is not None and self._thread.is_alive():
                return self.status()
            self._stop_event.clear()
            t = threading.Thread(target=self._run_loop, name="inferbench-telemetry-sampler", daemon=True)
            self._thread = t
            t.start()
            return self.status()

    def stop(self, timeout_sec: float = 2.0) -> dict[str, Any]:
        with self._lock:
            t = self._thread
            self._stop_event.set()
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_sec)))
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            stopping = running and self._stop_event.is_set()
            buf_stats = self._buffer.stats()
            return {
                "running": running,
                "stopping": stopping,
                "interval_sec": self._interval_sec,
                "metrics_urls": list(self._metrics_urls),
                "error_count": self._error_count,
                "last_error": self._last_error,
                "last_sample_ts_ns": self._last_sample_ts_ns,
                "buffer": buf_stats,
            }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            with self._lock:
                urls = self._metrics_urls
                interval = self._interval_sec
                urls_fn = self._metrics_urls_fn
            if not urls and urls_fn is not None:
                try:
                    discovered = urls_fn()
                    if discovered:
                        urls = tuple(discovered)
                except Exception:
                    pass
            try:
                sample = self._collect_fn(urls)
                if isinstance(sample, dict):
                    recorded_ts = self._buffer.append(sample)
                    with self._lock:
                        self._last_sample_ts_ns = recorded_ts
            except Exception as exc:
                with self._lock:
                    self._error_count += 1
                    self._last_error = str(exc)
            elapsed = time.monotonic() - started
            wait_sec = max(0.05, interval - elapsed)
            self._stop_event.wait(timeout=wait_sec)
