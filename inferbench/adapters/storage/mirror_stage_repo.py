"""SQLite repository for Upload-Once mirror import stages and startup recovery."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_MIGRATION_008 = Path(__file__).resolve().parent / "migrations" / "008_mirror_batches_and_instance_metrics.sql"

_OFFLINE_SNAPSHOTS_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("schema_version", "TEXT NOT NULL DEFAULT 'inferbench.mirror.v2'"),
    ("profile", "TEXT NOT NULL DEFAULT 'standard'"),
    ("source_export_id", "TEXT NOT NULL DEFAULT ''"),
    ("domains_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("warnings_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("is_active", "INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1))"),
    ("role_owner", "TEXT NOT NULL DEFAULT ''"),
)


def ensure_offline_snapshots_v2_columns(conn: sqlite3.Connection) -> None:
    """Upgrade legacy 19-column offline_snapshots tables in place before 008 DDL runs."""
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(offline_snapshots)").fetchall()}
    if not cols:
        return
    for col_name, col_ddl in _OFFLINE_SNAPSHOTS_V2_COLUMNS:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE offline_snapshots ADD COLUMN {col_name} {col_ddl}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _safe_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


class SqliteMirrorStageRepo:
    """Upload-Once staging state kept beside the offline mirror catalog."""

    def __init__(self, db_path: Path | str, *, write_lock: threading.RLock | None = None) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = write_lock or threading.RLock()
        self._init_schema()

    @property
    def write_lock(self) -> threading.RLock:
        return self._write_lock

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        if _MIGRATION_008.exists():
            ddl = _MIGRATION_008.read_text(encoding="utf-8")
            with self._write_lock, self._connect() as conn:
                ensure_offline_snapshots_v2_columns(conn)
                conn.executescript(ddl)

    def recover_zombie_tasks(self, *, staging_dir: Path | None = None, now_iso: str | None = None) -> dict[str, int]:
        now_str = now_iso or _utc_now_iso()
        now_dt = _parse_iso(now_str) or datetime.now(timezone.utc)
        reconciled_exports = 0
        reverted_stages = 0
        expired_stages = 0
        reaped_files = 0
        with self._write_lock, self._connect() as conn:
            has_exports = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_exports'").fetchone()
            if has_exports:
                rows = conn.execute("SELECT export_id, payload_json FROM control_exports WHERE status = 'running'").fetchall()
                for row in rows:
                    payload = _safe_json(row["payload_json"], {})
                    if not isinstance(payload, dict):
                        payload = {}
                    payload["export_id"] = str(row["export_id"])
                    payload["status"] = "failed"
                    payload["error_code"] = "SERVER_RESTARTED"
                    payload["error_message"] = "Control plane restarted before export completed"
                    payload["updated_at"] = now_str
                    conn.execute(
                        "UPDATE control_exports SET status = 'failed', payload_json = ?, updated_at = ? WHERE export_id = ?",
                        (json.dumps(payload, ensure_ascii=False), now_str, row["export_id"]),
                    )
                    reconciled_exports += 1
            rows = conn.execute("SELECT staged_token, file_path, expires_at FROM mirror_import_stages WHERE status IN ('committing', 'staged')").fetchall()
            for row in rows:
                token = str(row["staged_token"])
                fpath = str(row["file_path"] or "")
                exp_dt = _parse_iso(str(row["expires_at"] or ""))
                if exp_dt is None or exp_dt <= now_dt:
                    conn.execute(
                        "UPDATE mirror_import_stages SET status = 'expired', file_path = '', updated_at = ? WHERE staged_token = ?",
                        (now_str, token),
                    )
                    expired_stages += 1
                    if fpath:
                        try:
                            p = Path(fpath)
                            if p.exists():
                                p.unlink()
                                reaped_files += 1
                        except OSError:
                            pass
                else:
                    cur = conn.execute(
                        "UPDATE mirror_import_stages SET status = 'staged', updated_at = ? WHERE staged_token = ? AND status = 'committing'",
                        (now_str, token),
                    )
                    reverted_stages += max(0, int(cur.rowcount))
        if staging_dir is not None:
            reaped_files += self.cleanup_staging_dir(staging_dir, now_iso=now_str, part_max_age_sec=0)
        return {
            "reconciled_exports": reconciled_exports,
            "reverted_stages": reverted_stages,
            "expired_stages": expired_stages,
            "reaped_files": reaped_files,
        }

    def cleanup_staging_dir(
        self,
        staging_dir: Path,
        *,
        now_iso: str | None = None,
        part_max_age_sec: int = 1800,
    ) -> int:
        now_str = now_iso or _utc_now_iso()
        now_dt = _parse_iso(now_str) or datetime.now(timezone.utc)
        now_epoch = now_dt.timestamp()
        reaped = 0
        resolved_dir = staging_dir.resolve() if staging_dir.exists() else None
        stage_map: dict[str, tuple[str, datetime | None]] = {}
        with self._write_lock, self._connect() as conn:
            for row in conn.execute(
                "SELECT staged_token, status, expires_at, file_path FROM mirror_import_stages"
            ).fetchall():
                tok = str(row["staged_token"])
                st = str(row["status"])
                exp_dt = _parse_iso(str(row["expires_at"] or ""))
                fpath = str(row["file_path"] or "")
                if st == "staged" and (exp_dt is None or exp_dt <= now_dt):
                    conn.execute(
                        "UPDATE mirror_import_stages SET status = 'expired', file_path = '', updated_at = ? "
                        "WHERE staged_token = ? AND status = 'staged'",
                        (now_str, tok),
                    )
                    st = "expired"
                    if fpath:
                        try:
                            fp = Path(fpath)
                            if (
                                not fp.is_symlink()
                                and fp.is_file()
                                and (resolved_dir is None or fp.resolve().is_relative_to(resolved_dir))
                            ):
                                fp.unlink()
                                reaped += 1
                        except OSError:
                            pass
                stage_map[tok] = (st, exp_dt)

        if not staging_dir.exists() or not staging_dir.is_dir():
            return reaped

        orphan_grace_sec = 0 if part_max_age_sec <= 0 else max(part_max_age_sec, 300)
        for entry in list(staging_dir.iterdir()):
            if entry.is_symlink():
                continue
            name = entry.name
            if name.endswith(".tar.gz"):
                try:
                    if not entry.is_file():
                        continue
                    st_meta = entry.stat()
                except OSError:
                    continue
                token = name[:-7]
                info = stage_map.get(token)
                if info is None:
                    should_remove = orphan_grace_sec <= 0 or (now_epoch - st_meta.st_mtime) >= orphan_grace_sec
                else:
                    status, exp_dt = info
                    should_remove = status in ("committed", "expired") or (
                        status == "staged" and (exp_dt is None or exp_dt <= now_dt)
                    )
                if should_remove:
                    try:
                        entry.unlink()
                        reaped += 1
                    except OSError:
                        pass
            elif name.endswith(".part"):
                try:
                    if not entry.is_file():
                        continue
                    age_sec = now_epoch - entry.stat().st_mtime
                    if part_max_age_sec <= 0 or age_sec >= part_max_age_sec:
                        entry.unlink()
                        reaped += 1
                except OSError:
                    pass
        return reaped

    @staticmethod
    def _row_to_stage(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "staged_token": str(row["staged_token"]),
            "archive_sha256": str(row["archive_sha256"]),
            "filename": str(row["filename"] or ""),
            "file_path": str(row["file_path"] or ""),
            "size_bytes": int(row["size_bytes"] or 0),
            "status": str(row["status"]),
            "expires_at": str(row["expires_at"]),
            "result": _safe_json(row["result_json"], None),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def create_stage(
        self, *, staged_token: str, archive_sha256: str, filename: str, file_path: str,
        size_bytes: int, expires_at: str, now_iso: str | None = None,
    ) -> dict[str, Any]:
        ts = now_iso or _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO mirror_import_stages (staged_token, archive_sha256, filename, file_path, size_bytes, status, expires_at, result_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'staged', ?, '', ?, ?)",
                (staged_token, archive_sha256, filename, file_path, int(size_bytes), expires_at, ts, ts),
            )
            row = conn.execute("SELECT * FROM mirror_import_stages WHERE staged_token = ?", (staged_token,)).fetchone()
        assert row is not None
        return self._row_to_stage(row)

    def get_stage(self, staged_token: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM mirror_import_stages WHERE staged_token = ?", (staged_token,)).fetchone()
        return self._row_to_stage(row) if row else None

    def list_active_stages(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM mirror_import_stages WHERE status IN ('staged', 'committing') ORDER BY created_at ASC").fetchall()
        return [self._row_to_stage(r) for r in rows]

    def update_stage_status(
        self, staged_token: str, *, status: str, expires_at: str | None = None,
        file_path: str | None = None, result: Mapping[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        now_str = _utc_now_iso()
        clauses = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, now_str]
        if expires_at is not None:
            clauses.append("expires_at = ?")
            params.append(expires_at)
        if file_path is not None:
            clauses.append("file_path = ?")
            params.append(file_path)
        if result is not None:
            clauses.append("result_json = ?")
            params.append(json.dumps(dict(result), ensure_ascii=False))
        params.append(staged_token)
        sql = f"UPDATE mirror_import_stages SET {', '.join(clauses)} WHERE staged_token = ?"
        if conn is not None:
            conn.execute(sql, tuple(params))
        else:
            with self._write_lock, self._connect() as owned:
                owned.execute(sql, tuple(params))
