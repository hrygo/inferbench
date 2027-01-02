"""Thread-safe bounded event hub with monotonic sequence numbers for SSE streaming."""

from __future__ import annotations

import secrets
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

_COALESCABLE_HEARTBEAT_TYPES = frozenset({"node_heartbeat", "node_registered"})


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

    @staticmethod
    def _coalesce_heartbeats(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the latest periodic heartbeat per (type, node_id) so alerts never starve."""
        counts: dict[tuple[str, str], int] = {}
        latest_idx: dict[tuple[str, str], int] = {}
        for idx, ev in enumerate(events):
            ev_type = str(ev.get("type") or "")
            if ev_type not in _COALESCABLE_HEARTBEAT_TYPES:
                continue
            node_id = str(ev.get("node_id") or "")
            key = (ev_type, node_id)
            counts[key] = counts.get(key, 0) + 1
            latest_idx[key] = idx
        if not counts or all(c == 1 for c in counts.values()):
            return events
        out: list[dict[str, Any]] = []
        for idx, ev in enumerate(events):
            ev_type = str(ev.get("type") or "")
            if ev_type not in _COALESCABLE_HEARTBEAT_TYPES:
                out.append(ev)
                continue
            key = (ev_type, str(ev.get("node_id") or ""))
            if latest_idx.get(key) != idx:
                continue
            cnt = counts[key]
            if cnt > 1:
                folded = dict(ev)
                folded["coalesced_count"] = cnt
                out.append(folded)
            else:
                out.append(ev)
        return out

    def since(
        self,
        after_seq: int = 0,
        limit: int = 200,
        *,
        coalesce_heartbeats: bool = True,
    ) -> list[dict[str, Any]]:
        with self._lock:
            matched = [ev for ev in self._events if int(ev.get("seq", 0)) > after_seq]
            if coalesce_heartbeats:
                matched = self._coalesce_heartbeats(matched)
            return matched[-limit:] if limit > 0 else matched
