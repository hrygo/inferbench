"""Thread-safe read-only SQLite connection pool for immutable offline mirror.db snapshots."""

from __future__ import annotations

import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote as _url_quote


class MirrorReadOnlyConnPool:
    """Exclusive checkout/checkin read-only connection pool keyed by snapshot_id.

    A single sqlite3.Connection is NEVER shared concurrently across worker threads.
    Connections are handed out exclusively and returned to a per-snapshot LIFO stack
    unless the snapshot's generation was evicted while the connection was checked out.
    """

    def __init__(
        self,
        *,
        max_snapshots: int = 4,
        max_conns_per_snapshot: int = 4,
    ) -> None:
        self._max_snapshots = max(1, int(max_snapshots))
        self._max_conns_per_snapshot = max(1, int(max_conns_per_snapshot))
        self._lock = threading.Lock()
        self._pools: OrderedDict[str, list[sqlite3.Connection]] = OrderedDict()
        self._generations: dict[str, int] = {}

    @staticmethod
    def _open_ro_connection(db_path: Path) -> sqlite3.Connection:
        uri = f"file:{_url_quote(db_path.as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -16384;")
        conn.execute("PRAGMA mmap_size = 268435456;")
        return conn

    @staticmethod
    def _safe_close(conn: sqlite3.Connection) -> None:
        try:
            conn.close()
        except sqlite3.Error:
            pass

    @contextmanager
    def acquire(self, snapshot_id: str, db_path: Path) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        to_close: list[sqlite3.Connection] = []
        created_slot = False
        with self._lock:
            gen = self._generations.get(snapshot_id, 0)
            stack = self._pools.get(snapshot_id)
            if stack is not None:
                self._pools.move_to_end(snapshot_id)
                if stack:
                    conn = stack.pop()
            else:
                while len(self._pools) >= self._max_snapshots:
                    _old_sid, old_stack = self._pools.popitem(last=False)
                    to_close.extend(old_stack)
                self._pools[snapshot_id] = []
                created_slot = True

        for stale in to_close:
            self._safe_close(stale)

        if conn is None:
            try:
                conn = self._open_ro_connection(db_path)
            except Exception:
                if created_slot:
                    with self._lock:
                        cur_stack = self._pools.get(snapshot_id)
                        if cur_stack is not None and not cur_stack:
                            self._pools.pop(snapshot_id, None)
                raise

        healthy = True
        try:
            yield conn
        except sqlite3.DatabaseError:
            healthy = False
            raise
        finally:
            discard = not healthy
            if not discard and conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    discard = True
            if not discard:
                with self._lock:
                    cur_gen = self._generations.get(snapshot_id, 0)
                    stack = self._pools.get(snapshot_id)
                    if cur_gen == gen and stack is not None and len(stack) < self._max_conns_per_snapshot:
                        stack.append(conn)
                    else:
                        discard = True
            if discard:
                self._safe_close(conn)

    def evict(self, snapshot_id: str) -> None:
        to_close: list[sqlite3.Connection] = []
        with self._lock:
            self._generations[snapshot_id] = self._generations.get(snapshot_id, 0) + 1
            stack = self._pools.pop(snapshot_id, None)
            if stack:
                to_close.extend(stack)
        for conn in to_close:
            self._safe_close(conn)

    def close_all(self) -> None:
        to_close: list[sqlite3.Connection] = []
        with self._lock:
            for sid in list(self._generations.keys()) + [k for k in self._pools if k not in self._generations]:
                self._generations[sid] = self._generations.get(sid, 0) + 1
            for stack in self._pools.values():
                to_close.extend(stack)
            self._pools.clear()
        for conn in to_close:
            self._safe_close(conn)
