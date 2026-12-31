"""Thread-safe bounded event hub with monotonic sequence numbers for SSE streaming."""

from __future__ import annotations

import secrets
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any


class EventHub:
    """In-memory ring buffer storing recent control-plane events with monotonic `seq`."""

    def __init__(self, *, maxlen: int = 500) -> None:
        self._lock = threading.RLock()
        self._boot_id = f"boot_{secrets.token_hex(6)}"
        self._seq = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=max(1, int(maxlen)))

    def boot_id(self) -> str:
        return self._boot_id

    def publish(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            ev = {
                "boot_id": self._boot_id,
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **payload,
            }
            self._events.append(ev)
            return ev

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)[-limit:]

    def since(self, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            matched = [ev for ev in self._events if int(ev.get("seq", 0)) > after_seq]
            return matched[-limit:] if limit > 0 else matched
