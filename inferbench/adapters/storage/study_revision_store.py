"""Append-only SQLite storage for immutable sealed Study revision payloads."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from inferbench.domain.study import utc_now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_sealed_revisions (
    revision_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    sealed_summary_sha256 TEXT NOT NULL,
    supersedes_summary_sha256 TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    payload_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_study_sealed_revisions_study
    ON study_sealed_revisions(study_id, created_at);
"""


class SqliteStudyRevisionStore:
    """Content-addressed revision payloads survive service restarts and never mutate in place."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "revision_id": str(row["revision_id"]),
            "study_id": str(row["study_id"]),
            "sealed_summary_sha256": str(row["sealed_summary_sha256"]),
            "supersedes_summary_sha256": str(row["supersedes_summary_sha256"]),
            "payload": json.loads(str(row["payload_json"])),
            "payload_bytes": int(row["payload_bytes"]),
            "created_at": str(row["created_at"]),
        }

    def save(self, revision: dict[str, Any]) -> dict[str, Any]:
        revision_id = str(revision.get("revision_id") or "")
        payload = revision.get("payload")
        if not revision_id or not isinstance(payload, dict):
            raise ValueError("sealed revision requires revision_id and payload")
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = str(revision.get("sealed_summary_sha256") or "")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("sealed revision requires a sha256 digest")
        record = {
            "revision_id": revision_id, "study_id": str(revision.get("study_id") or ""),
            "sealed_summary_sha256": digest, "supersedes_summary_sha256": str(revision.get("supersedes_summary_sha256") or ""),
            "payload_json": canonical.decode("utf-8"), "payload_bytes": len(canonical),
            "created_at": str(revision.get("created_at") or utc_now()),
        }
        if not record["study_id"]:
            raise ValueError("sealed revision requires study_id")
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM study_sealed_revisions WHERE revision_id=?", (revision_id,)).fetchone()
            if existing is not None:
                current = self._row(existing)
                if current["payload"] != payload or current["sealed_summary_sha256"] != digest:
                    raise ValueError("sealed revision id is immutable and already has different content")
                return current
            conn.execute(
                "INSERT INTO study_sealed_revisions(revision_id,study_id,sealed_summary_sha256,supersedes_summary_sha256,payload_json,payload_bytes,created_at) VALUES (?,?,?,?,?,?,?)",
                (revision_id, record["study_id"], digest, record["supersedes_summary_sha256"], record["payload_json"], record["payload_bytes"], record["created_at"]),
            )
            row = conn.execute("SELECT * FROM study_sealed_revisions WHERE revision_id=?", (revision_id,)).fetchone()
        return self._row(row)

    def get(self, revision_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM study_sealed_revisions WHERE revision_id=?", (str(revision_id),)).fetchone()
        return self._row(row) if row is not None else None

    def list_for_study(self, study_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM study_sealed_revisions WHERE study_id=? ORDER BY created_at ASC, revision_id ASC", (str(study_id),)
            ).fetchall()
        return [self._row(row) for row in rows]


__all__ = ["SqliteStudyRevisionStore"]
