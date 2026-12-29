"""Single-writer + read-only LIFO SQLite connection pool for control-plane telemetry.db."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote as _url_quote


class TelemetryReadOnlyConnPool:
    """Thread-safe exclusive checkout/checkin read-only connection pool for telemetry.db.

    Connections open in URI ``mode=ro`` with ``PRAGMA query_only = ON`` and never run
    ``PRAGMA journal_mode = WAL`` on checkout, eliminating SHM/header write handshakes
    and preserving page cache locality across concurrent UI and API polling threads.
    """

    def __init__(self, db_path: Path, *, max_conns: int = 8) -> None:
        self._db_path = Path(db_path)
        self._max_conns = max(1, int(max_conns))
        self._lock = threading.Lock()
        self._idle: list[sqlite3.Connection] = []
        self._generation = 0
        self._opened_total = 0
        self._closed = False

    @property
    def max_conns(self) -> int:
        return self._max_conns

    @property
    def opened_total(self) -> int:
        with self._lock:
            return self._opened_total

    @property
    def idle_count(self) -> int:
        with self._lock:
            return len(self._idle)

    def _open_ro_connection(self) -> sqlite3.Connection:
        resolved = self._db_path.resolve()
        uri = f"file:{_url_quote(resolved.as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=15.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -16384;")
        except BaseException:
            self._safe_close(conn)
            raise
        with self._lock:
            self._opened_total += 1
        return conn

    @staticmethod
    def _safe_close(conn: sqlite3.Connection) -> None:
        try:
            conn.close()
        except sqlite3.Error:
            pass

    @contextmanager
    def acquire(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        with self._lock:
            gen = self._generation
            closed_at_checkout = self._closed
            if not closed_at_checkout and self._idle:
                conn = self._idle.pop()
        if conn is None:
            conn = self._open_ro_connection()

        healthy = True
        try:
            yield conn
        except sqlite3.DatabaseError:
            healthy = False
            raise
        finally:
            discard = not healthy or closed_at_checkout
            if not discard and conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    discard = True
            if not discard:
                with self._lock:
                    if (
                        not self._closed
                        and self._generation == gen
                        and len(self._idle) < self._max_conns
                    ):
                        self._idle.append(conn)
                    else:
                        discard = True
            if discard:
                self._safe_close(conn)

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            to_close = list(self._idle)
            self._idle.clear()
        for conn in to_close:
            self._safe_close(conn)


class TelemetryConnManager:
    """Manages one persistent serialized writer connection plus a read-only connection pool."""

    def __init__(
        self,
        db_path: Path,
        write_lock: threading.RLock,
        *,
        max_ro_conns: int = 8,
    ) -> None:
        self._db_path = Path(db_path)
        self._write_lock = write_lock
        self._writer_conn: sqlite3.Connection | None = None
        self._writer_opened_total = 0
        self.ro_pool = TelemetryReadOnlyConnPool(self._db_path, max_conns=max_ro_conns)

    @property
    def writer_opened_total(self) -> int:
        with self._write_lock:
            return self._writer_opened_total

    def _ensure_writer_locked(self) -> sqlite3.Connection:
        if self._writer_conn is not None:
            return self._writer_conn
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA cache_size = -16384;")
        except BaseException:
            TelemetryReadOnlyConnPool._safe_close(conn)
            raise
        self._writer_conn = conn
        self._writer_opened_total += 1
        return conn

    def _reset_writer_locked(self) -> None:
        conn = self._writer_conn
        self._writer_conn = None
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def write_raw(self) -> Iterator[sqlite3.Connection]:
        """Yield the serialized autocommit writer connection (for DDL or incremental_vacuum)."""
        with self._write_lock:
            conn = self._ensure_writer_locked()
            try:
                yield conn
            except sqlite3.DatabaseError:
                self._reset_writer_locked()
                raise

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Yield the serialized writer connection inside a ``BEGIN IMMEDIATE`` transaction."""
        with self._write_lock:
            conn = self._ensure_writer_locked()
            nested = conn.in_transaction
            if not nested:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.DatabaseError:
                    self._reset_writer_locked()
                    conn = self._ensure_writer_locked()
                    conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if not nested and conn.in_transaction:
                    conn.execute("COMMIT")
            except sqlite3.DatabaseError:
                if not nested:
                    self._reset_writer_locked()
                raise
            except BaseException:
                if not nested and conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        self._reset_writer_locked()
                raise

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """Borrow an exclusive read-only connection from the pool."""
        with self.ro_pool.acquire() as conn:
            yield conn

    def close(self) -> None:
        """Close all pooled read-only connections and the persistent writer connection."""
        self.ro_pool.close_all()
        with self._write_lock:
            self._reset_writer_locked()
