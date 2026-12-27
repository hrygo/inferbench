"""SQLite WAL repository for mirror batches, Upload-Once stages, and per-instance metrics."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_MIGRATION_008 = Path(__file__).resolve().parent / "migrations" / "008_mirror_batches_and_instance_metrics.sql"

INSTANCE_METRICS_SORT_WHITELIST: frozenset[str] = frozenset(
    {
        "hbm_pct_peak",
        "input_tok_s_avg",
        "output_tok_s_avg",
        "output_tok_s_peak",
        "output_tok_s_per_gpu_avg",
        "spec_accept_rate",
        "ttft_p95_ms",
        "tpot_p95_ms",
        "engine_ttft_win_avg_ms",
        "engine_tpot_win_avg_ms",
        "generation_tokens_total",
        "kv_cache_pct_peak",
        "retracted_delta",
    }
)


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


class SqliteMirrorRepo:
    """Dedicated SQLite repository for mirror_batches, mirror_import_stages & instance metrics."""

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
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        if _MIGRATION_008.exists():
            ddl = _MIGRATION_008.read_text(encoding="utf-8")
            with self._write_lock, self._connect() as conn:
                conn.executescript(ddl)

    # --- Startup Zombie Recovery & Orphan Staging Cleanup ---

    def recover_zombie_tasks(
        self,
        *,
        staging_dir: Path | None = None,
        now_iso: str | None = None,
    ) -> dict[str, int]:
        """Reconcile interrupted control_exports ('running') and mirror_import_stages ('committing')."""
        now_str = now_iso or _utc_now_iso()
        now_dt = _parse_iso(now_str) or datetime.now(timezone.utc)
        reconciled_exports = 0
        reverted_stages = 0
        expired_stages = 0
        reaped_files = 0

        with self._write_lock, self._connect() as conn:
            # 1. Reconcile control_exports running -> failed (SERVER_RESTARTED)
            has_exports = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_exports'"
            ).fetchone()
            if has_exports:
                rows = conn.execute(
                    "SELECT export_id, payload_json FROM control_exports WHERE status = 'running'"
                ).fetchall()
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
                        "UPDATE control_exports SET status = 'failed', payload_json = ?, updated_at = ? "
                        "WHERE export_id = ?",
                        (json.dumps(payload, ensure_ascii=False), now_str, row["export_id"]),
                    )
                    reconciled_exports += 1

            # 2. Reconcile mirror_import_stages committing -> staged (if valid TTL) or expired
            stage_rows = conn.execute(
                "SELECT staged_token, file_path, expires_at FROM mirror_import_stages "
                "WHERE status IN ('committing', 'staged')"
            ).fetchall()
            for row in stage_rows:
                token = str(row["staged_token"])
                fpath = str(row["file_path"] or "")
                exp_dt = _parse_iso(str(row["expires_at"] or ""))
                is_expired = exp_dt is None or exp_dt <= now_dt
                if is_expired:
                    conn.execute(
                        "UPDATE mirror_import_stages SET status = 'expired', file_path = '', updated_at = ? "
                        "WHERE staged_token = ?",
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
                    # Only 'committing' needs reverting back to 'staged'
                    cur = conn.execute(
                        "UPDATE mirror_import_stages SET status = 'staged', updated_at = ? "
                        "WHERE staged_token = ? AND status = 'committing'",
                        (now_str, token),
                    )
                    reverted_stages += max(0, int(cur.rowcount))

        # 3. Directory-scan orphan / committed / expired .tar.gz cleanup in artifacts/.staging/
        if staging_dir is not None:
            reaped_files += self.cleanup_staging_dir(staging_dir, now_iso=now_str)

        return {
            "reconciled_exports": reconciled_exports,
            "reverted_stages": reverted_stages,
            "expired_stages": expired_stages,
            "reaped_files": reaped_files,
        }

    def cleanup_staging_dir(self, staging_dir: Path, *, now_iso: str | None = None) -> int:
        """Scan staging_dir/*.tar.gz and reap committed/expired/orphan files without touching committing."""
        if not staging_dir.exists() or not staging_dir.is_dir():
            return 0
        now_dt = _parse_iso(now_iso or _utc_now_iso()) or datetime.now(timezone.utc)
        reaped = 0
        with self._write_lock, self._connect() as conn:
            stage_map: dict[str, tuple[str, datetime | None]] = {}
            for row in conn.execute(
                "SELECT staged_token, status, expires_at FROM mirror_import_stages"
            ).fetchall():
                stage_map[str(row["staged_token"])] = (
                    str(row["status"]),
                    _parse_iso(str(row["expires_at"] or "")),
                )
        for path in staging_dir.glob("*.tar.gz"):
            token = path.name[:-7] if path.name.endswith(".tar.gz") else path.stem
            info = stage_map.get(token)
            should_remove = False
            if info is None:
                should_remove = True
            else:
                status, exp_dt = info
                if status in ("committed", "expired"):
                    should_remove = True
                elif status == "staged" and (exp_dt is None or exp_dt <= now_dt):
                    should_remove = True
            if should_remove:
                try:
                    path.unlink()
                    reaped += 1
                except OSError:
                    pass
        return reaped

    # --- Mirror Batches ---

    @staticmethod
    def _row_to_batch(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "batch_id": str(row["batch_id"]),
            "source_export_id": str(row["source_export_id"] or ""),
            "archive_sha256": str(row["archive_sha256"]),
            "filename": str(row["filename"] or ""),
            "bundle_label": str(row["bundle_label"] or ""),
            "schema_version": str(row["schema_version"] or "inferbench.mirror.v2"),
            "profile": str(row["profile"] or "standard"),
            "artifact_dir": str(row["artifact_dir"] or ""),
            "source_generated_at": str(row["source_generated_at"] or ""),
            "imported_at": str(row["imported_at"] or ""),
            "is_active": bool(row["is_active"]),
            "domains": _safe_json(row["domains_json"], []),
            "summary": _safe_json(row["summary_json"], {}),
            "cluster_state": _safe_json(row["cluster_state_json"], {}),
            "analysis_summary": _safe_json(row["analysis_summary_json"], {}),
            "warnings": _safe_json(row["warnings_json"], []),
        }

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM mirror_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        return self._row_to_batch(row) if row else None

    def get_batch_by_sha256(self, archive_sha256: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mirror_batches WHERE archive_sha256 = ?", (archive_sha256,)
            ).fetchone()
        return self._row_to_batch(row) if row else None

    def get_active_batch(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM mirror_batches WHERE is_active = 1 LIMIT 1").fetchone()
        return self._row_to_batch(row) if row else None

    def list_batches(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        cap = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mirror_batches ORDER BY imported_at DESC LIMIT ? OFFSET ?",
                (cap, off),
            ).fetchall()
        return [self._row_to_batch(r) for r in rows]

    def delete_batch(self, batch_id: str) -> dict[str, Any]:
        """Delete a mirror batch (cascading instance metrics) and promote newest remaining if active."""
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM mirror_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Mirror batch not found: {batch_id}")
            batch = self._row_to_batch(row)
            was_active = bool(row["is_active"])
            conn.execute("DELETE FROM mirror_batches WHERE batch_id = ?", (batch_id,))
            if was_active:
                nxt = conn.execute(
                    "SELECT batch_id FROM mirror_batches ORDER BY imported_at DESC LIMIT 1"
                ).fetchone()
                if nxt is not None:
                    conn.execute(
                        "UPDATE mirror_batches SET is_active = 1 WHERE batch_id = ?",
                        (str(nxt["batch_id"]),),
                    )
        return batch

    def insert_batch(self, conn: sqlite3.Connection, batch: Mapping[str, Any], *, activate: bool = False) -> None:
        """Insert a mirror_batches row inside caller's transaction."""
        if activate:
            conn.execute("UPDATE mirror_batches SET is_active = 0 WHERE is_active = 1")
        conn.execute(
            """
            INSERT INTO mirror_batches (
                batch_id, source_export_id, archive_sha256, filename, bundle_label,
                schema_version, profile, artifact_dir, source_generated_at, imported_at,
                is_active, domains_json, summary_json, cluster_state_json,
                analysis_summary_json, warnings_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(batch["batch_id"]),
                str(batch.get("source_export_id", "")),
                str(batch["archive_sha256"]),
                str(batch.get("filename", "")),
                str(batch.get("bundle_label", "")),
                str(batch.get("schema_version", "inferbench.mirror.v2")),
                str(batch.get("profile", "standard")),
                str(batch.get("artifact_dir", "")),
                str(batch.get("source_generated_at", "")),
                str(batch.get("imported_at", _utc_now_iso())),
                1 if activate else 0,
                json.dumps(list(batch.get("domains") or []), ensure_ascii=False),
                json.dumps(dict(batch.get("summary") or {}), ensure_ascii=False),
                json.dumps(dict(batch.get("cluster_state") or {}), ensure_ascii=False),
                json.dumps(dict(batch.get("analysis_summary") or {}), ensure_ascii=False),
                json.dumps(list(batch.get("warnings") or []), ensure_ascii=False),
            ),
        )

    def activate_batch(self, batch_id: str) -> dict[str, Any]:
        """Atomically switch active mirror batch under write_lock + partial unique index."""
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                "SELECT 1 FROM mirror_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if not exists:
                raise KeyError(f"Mirror batch not found: {batch_id}")
            conn.execute("UPDATE mirror_batches SET is_active = 0 WHERE is_active = 1")
            conn.execute("UPDATE mirror_batches SET is_active = 1 WHERE batch_id = ?", (batch_id,))
            row = conn.execute("SELECT * FROM mirror_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        assert row is not None
        return self._row_to_batch(row)

    # --- Upload-Once Import Stages ---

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
        self,
        *,
        staged_token: str,
        archive_sha256: str,
        filename: str,
        file_path: str,
        size_bytes: int,
        expires_at: str,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        ts = now_iso or _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mirror_import_stages (
                    staged_token, archive_sha256, filename, file_path, size_bytes,
                    status, expires_at, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'staged', ?, '', ?, ?)
                """,
                (staged_token, archive_sha256, filename, file_path, int(size_bytes), expires_at, ts, ts),
            )
            row = conn.execute(
                "SELECT * FROM mirror_import_stages WHERE staged_token = ?", (staged_token,)
            ).fetchone()
        assert row is not None
        return self._row_to_stage(row)

    def get_stage(self, staged_token: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM mirror_import_stages WHERE staged_token = ?", (staged_token,)
            ).fetchone()
        return self._row_to_stage(row) if row else None

    def list_active_stages(self) -> list[dict[str, Any]]:
        """List staged/committing entries ordered oldest-first for LRU quota checks."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mirror_import_stages WHERE status IN ('staged', 'committing') "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_stage(r) for r in rows]

    def update_stage_status(
        self,
        staged_token: str,
        *,
        status: str,
        expires_at: str | None = None,
        file_path: str | None = None,
        result: Mapping[str, Any] | None = None,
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

    # --- Per-Instance Metrics Summary ---

    def insert_instance_metrics(
        self,
        conn: sqlite3.Connection,
        batch_id: str,
        rows: Iterable[Mapping[str, Any]],
    ) -> int:
        payload = [
            (
                batch_id,
                str(r.get("service_id", "")),
                str(r.get("service_name", "")),
                str(r.get("instance_id", "")),
                str(r.get("node_id", "")),
                str(r.get("role") or "unified"),
                str(r.get("model", "")),
                str(r.get("engine", "")),
                int(r.get("card_count") or 0),
                str(r.get("card_ownership") or "node_fallback"),
                int(r.get("window_start_ns") or 0),
                int(r.get("window_end_ns") or 0),
                r.get("prompt_tokens_total"),
                r.get("generation_tokens_total"),
                r.get("cached_tokens_total"),
                r.get("total_tokens_total"),
                r.get("input_tok_s_avg"),
                r.get("input_tok_s_peak"),
                r.get("output_tok_s_avg"),
                r.get("output_tok_s_peak"),
                r.get("output_tok_s_per_gpu_avg"),
                r.get("goodput_tok_s_per_gpu_avg"),
                r.get("spec_accept_rate"),
                r.get("hbm_used_gib_peak"),
                r.get("hbm_pct_avg"),
                r.get("hbm_pct_peak"),
                r.get("kv_cache_pct_peak"),
                r.get("ttft_p50_ms"),
                r.get("ttft_p95_ms"),
                r.get("tpot_p95_ms"),
                r.get("engine_ttft_win_avg_ms"),
                r.get("engine_tpot_win_avg_ms"),
                r.get("engine_prefill_time_avg_ms"),
                r.get("engine_decode_time_avg_ms"),
                int(r.get("retracted_delta") or 0),
            )
            for r in rows
        ]
        if not payload:
            return 0
        conn.executemany(
            """
            INSERT OR REPLACE INTO mirror_instance_metrics_summary (
                batch_id, service_id, service_name, instance_id, node_id, role,
                model, engine, card_count, card_ownership, window_start_ns, window_end_ns,
                prompt_tokens_total, generation_tokens_total, cached_tokens_total, total_tokens_total,
                input_tok_s_avg, input_tok_s_peak, output_tok_s_avg, output_tok_s_peak,
                output_tok_s_per_gpu_avg, goodput_tok_s_per_gpu_avg, spec_accept_rate,
                hbm_used_gib_peak, hbm_pct_avg, hbm_pct_peak, kv_cache_pct_peak,
                ttft_p50_ms, ttft_p95_ms, tpot_p95_ms,
                engine_ttft_win_avg_ms, engine_tpot_win_avg_ms,
                engine_prefill_time_avg_ms, engine_decode_time_avg_ms,
                retracted_delta
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?,
                ?, ?,
                ?
            )
            """,
            payload,
        )
        return len(payload)

    def query_instance_metrics(
        self,
        batch_id: str,
        *,
        service_id: str | None = None,
        node_id: str | None = None,
        role: str | None = None,
        q: str | None = None,
        sort: str = "hbm_pct_peak:desc",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """Paginated, whitelist-sorted query over mirror_instance_metrics_summary."""
        if page_size < 1 or page_size > 200:
            raise ValueError("page_size must be between 1 and 200")
        safe_page = max(1, int(page))
        sort_raw = str(sort or "hbm_pct_peak:desc").strip()
        if ":" in sort_raw:
            col, direction = sort_raw.split(":", 1)
        else:
            col, direction = sort_raw, "desc"
        col = col.strip()
        direction_norm = direction.strip().lower()
        if col not in INSTANCE_METRICS_SORT_WHITELIST or direction_norm not in ("asc", "desc"):
            raise ValueError(f"Invalid sort specification: {sort_raw}")
        order_sql = f"{col} {'ASC' if direction_norm == 'asc' else 'DESC'} NULLS LAST, instance_id ASC"

        clauses = ["batch_id = ?"]
        params: list[Any] = [batch_id]
        if service_id:
            clauses.append("service_id = ?")
            params.append(service_id)
        if node_id:
            clauses.append("node_id = ?")
            params.append(node_id)
        if role:
            clauses.append("role = ?")
            params.append(role)
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(service_name LIKE ? OR instance_id LIKE ? OR node_id LIKE ? OR model LIKE ?)")
            params.extend([like, like, like, like])
        where = " AND ".join(clauses)
        offset = (safe_page - 1) * page_size
        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM mirror_instance_metrics_summary WHERE {where}",
                    tuple(params),
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"SELECT * FROM mirror_instance_metrics_summary WHERE {where} "
                f"ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*params, page_size, offset),
            ).fetchall()
        return {
            "batch_id": batch_id,
            "page": safe_page,
            "page_size": page_size,
            "total": total,
            "sort": f"{col}:{direction_norm}",
            "items": [dict(r) for r in rows],
        }
