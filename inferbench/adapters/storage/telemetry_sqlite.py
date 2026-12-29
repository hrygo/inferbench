"""Dedicated SQLite WAL time-series store for control-plane fleet & experiment observability."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.adapters.storage._telemetry_conn_pool import TelemetryConnManager
from inferbench.adapters.storage.telemetry_maintenance import (
    META_KEY_MIN_DIRTY_TS,
    META_KEY_ROLLUP_WATERMARK,
    NS_PER_SEC,
    execute_rollup_and_retention,
    persist_min_dirty_ts_if_behind,
    read_telemetry_meta_int,
)
from inferbench.domain.models import TelemetrySample
from inferbench.domain.observability import ObservabilityEvent, RunProgressSample

_MIGRATION_003 = Path(__file__).resolve().parent / "migrations" / "003_control_telemetry.sql"
_NS_PER_2H = 2 * 3600 * NS_PER_SEC
_NS_PER_48H = 48 * 3600 * NS_PER_SEC

_RAW_COLS: tuple[str, ...] = (
    "node_id", "ts_ns", "vendor", "source_mode", "run_id", "stage_id", "seq_no",
    "hbm_used_gib", "hbm_total_gib", "hbm_peak_pct",
    "card_util_avg_pct", "card_util_min_pct", "card_util_max_pct", "card_util_imbalance_pct",
    "card_temp_max_c", "card_power_total_w", "card_clock_avg_mhz", "hw_health_ok",
    "host_ram_used_gib", "host_ram_total_gib", "host_ram_pct", "cpu_util_pct",
    "net_err_total", "net_drop_total",
    "engine_retracted_total", "engine_cache_hit_rate", "engine_queue_depth",
    "engine_running_requests", "engine_kv_cache_usage_pct",
    "engine_prompt_tokens_total", "engine_generation_tokens_total", "engine_cached_tokens_total",
    "engine_hicache_host_used_tokens", "engine_hicache_load_back_tokens_total",
    "engine_queue_time_avg_ms", "engine_prefill_time_avg_ms", "engine_decode_time_avg_ms",
    "engine_ttft_sum_s", "engine_ttft_count", "engine_tpot_sum_s", "engine_tpot_count",
    "collector_status", "collector_error", "cards_json", "per_instance_json",
)
_RAW_PASSTHROUGH_COLS: tuple[str, ...] = tuple(
    c for c in _RAW_COLS if c not in ("ts_ns", "hw_health_ok", "cards_json", "per_instance_json")
)
_UPSERT_RAW_SQL = (
    f"INSERT INTO node_telemetry_raw ({', '.join(_RAW_COLS)}) "
    f"VALUES ({', '.join('?' for _ in _RAW_COLS)}) "
    "ON CONFLICT(node_id, ts_ns) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in _RAW_COLS[2:])
    + " WHERE node_telemetry_raw.run_id IS NULL"
    " OR (excluded.run_id IS NOT NULL AND node_telemetry_raw.run_id = excluded.run_id)"
)


def _downsample(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    cap = max(1, int(limit))
    if len(rows) <= cap:
        return rows
    if cap == 1:
        return [rows[-1]]
    step = (len(rows) - 1) / (cap - 1)
    return [rows[int(round(i * step))] for i in range(cap)]


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


class SqliteTelemetryStore:
    """Thread-safe SQLite WAL repository implementing TelemetryStorePort."""

    def __init__(self, db_path: Path | str, *, max_ro_conns: int = 8) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._pool = TelemetryConnManager(self._db_path, self._write_lock, max_ro_conns=max_ro_conns)
        self._last_watermark_ns: int = 0
        self._min_dirty_ts_ns: int | None = None
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        """Close pooled read-only connections and the persistent writer connection."""
        self._pool.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Backward-compatible serialized write transaction handle."""
        with self._pool.write_tx() as conn:
            yield conn

    def _init_schema(self) -> None:
        ddl = _MIGRATION_003.read_text(encoding="utf-8")
        with self._pool.write_raw() as conn:
            conn.executescript(ddl)
            for col, spec in (
                ("engine_generation_tokens_total", "INTEGER"),
                ("engine_ttft_sum_s", "REAL"),
                ("engine_ttft_count", "INTEGER"),
                ("engine_tpot_sum_s", "REAL"),
                ("engine_tpot_count", "INTEGER"),
                ("per_instance_json", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                self._ensure_column(conn, "node_telemetry_raw", col, spec)
            for col, spec in (
                ("engine_prompt_tokens_delta", "INTEGER"),
                ("engine_generation_tokens_delta", "INTEGER"),
                ("engine_output_tok_s_avg", "REAL"),
                ("engine_output_tok_s_max", "REAL"),
            ):
                self._ensure_column(conn, "node_telemetry_rollup", col, spec)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS telemetry_meta (
                    key TEXT PRIMARY KEY,
                    int_val INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS telemetry_known_nodes (
                    node_id TEXT PRIMARY KEY
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_idle_ts
                    ON node_telemetry_raw(ts_ns) WHERE run_id IS NULL;
                CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_exp_ts
                    ON node_telemetry_raw(ts_ns) WHERE run_id IS NOT NULL;
                """
            )
            known_cnt = int(conn.execute("SELECT COUNT(*) FROM telemetry_known_nodes").fetchone()[0])
            if known_cnt == 0:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_known_nodes(node_id)
                    SELECT node_id FROM node_runtime_snapshot
                    UNION
                    SELECT DISTINCT node_id FROM node_telemetry_rollup
                    """
                )
                if int(conn.execute("SELECT COUNT(*) FROM telemetry_known_nodes").fetchone()[0]) == 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO telemetry_known_nodes(node_id) SELECT DISTINCT node_id FROM node_telemetry_raw"
                    )
            if conn.in_transaction:
                conn.execute("COMMIT")
            self._last_watermark_ns = read_telemetry_meta_int(conn, META_KEY_ROLLUP_WATERMARK, 0)
            persisted_dirty = read_telemetry_meta_int(conn, META_KEY_MIN_DIRTY_TS, 0)
            self._min_dirty_ts_ns = persisted_dirty if persisted_dirty > 0 else None

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # --- Raw Hardware + Engine Samples ---

    def insert_node_samples(
        self,
        samples: Iterable[tuple[TelemetrySample, Mapping[str, Any]]],
    ) -> int:
        rows: list[tuple[Any, ...]] = []
        node_ids: set[str] = set()
        for sample, meta in samples:
            ts_ns = int(sample.ts_ns or 0) or time.time_ns()
            m = meta or {}
            node_id = str(m.get("node_id") or sample.node_id or "").strip()
            if not node_id:
                continue
            node_ids.add(node_id)
            run_id = str(m["run_id"]) if m.get("run_id") else None
            stage_id = str(m["stage_id"]) if m.get("stage_id") else None
            seq_no = int(m["seq_no"]) if m.get("seq_no") is not None else None
            source_mode = str(m.get("source_mode") or ("experiment" if run_id else "idle"))
            cards_json = json.dumps([c.to_dict() for c in sample.cards], ensure_ascii=False)
            per_instance_json = json.dumps([dict(p) for p in sample.per_instance], ensure_ascii=False)
            hw_ok = None if sample.hw_health_ok is None else (1 if sample.hw_health_ok else 0)
            rows.append((
                node_id, ts_ns, sample.vendor.value, source_mode, run_id, stage_id, seq_no,
                sample.hbm_used_gib, sample.hbm_total_gib, sample.hbm_peak_pct,
                sample.card_util_avg_pct, sample.card_util_min_pct, sample.card_util_max_pct,
                sample.card_util_imbalance_pct, sample.card_temp_max_c, sample.card_power_total_w,
                sample.card_clock_avg_mhz, hw_ok,
                sample.host_ram_used_gib, sample.host_ram_total_gib, sample.host_ram_pct, sample.cpu_util_pct,
                sample.net_err_total, sample.net_drop_total,
                sample.engine_retracted_total, sample.engine_cache_hit_rate, sample.engine_queue_depth,
                sample.engine_running_requests, sample.engine_kv_cache_usage_pct,
                sample.engine_prompt_tokens_total, sample.engine_generation_tokens_total,
                sample.engine_cached_tokens_total, sample.engine_hicache_host_used_tokens,
                sample.engine_hicache_load_back_tokens_total,
                sample.engine_queue_time_avg_ms, sample.engine_prefill_time_avg_ms, sample.engine_decode_time_avg_ms,
                sample.engine_ttft_sum_s, sample.engine_ttft_count, sample.engine_tpot_sum_s, sample.engine_tpot_count,
                sample.collector_status or "ok", sample.collector_error or "", cards_json, per_instance_json,
            ))
        if not rows:
            return 0
        batch_min_ts = min(int(r[1]) for r in rows)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._write_lock:
            with self._pool.write_tx() as conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO telemetry_known_nodes(node_id) VALUES (?)",
                    [(nid,) for nid in sorted(node_ids)],
                )
                conn.executemany(_UPSERT_RAW_SQL, rows)
                persist_min_dirty_ts_if_behind(
                    conn,
                    batch_min_ts_ns=batch_min_ts,
                    watermark_ns=self._last_watermark_ns,
                    updated_at=now_iso,
                )
            # Mutate in-memory dirty floor only after COMMIT succeeds inside write_tx().
            self._min_dirty_ts_ns = (
                batch_min_ts if self._min_dirty_ts_ns is None else min(self._min_dirty_ts_ns, batch_min_ts)
            )
        return len(rows)

    @staticmethod
    def _row_to_raw_dict(row: sqlite3.Row, *, t0_ns: int | None = None) -> dict[str, Any]:
        ts_ns = int(row["ts_ns"])
        elapsed = round(max(0.0, (ts_ns - t0_ns) / NS_PER_SEC), 1) if t0_ns is not None else 0.0
        keys = set(row.keys())
        out: dict[str, Any] = {"ts_ns": ts_ns, "elapsed_sec": elapsed}
        for col in _RAW_PASSTHROUGH_COLS:
            out[col] = row[col] if col in keys else None
        out["hw_health_ok"] = None if row["hw_health_ok"] is None else bool(row["hw_health_ok"])
        out["cards"] = _safe_json_loads(row["cards_json"], [])
        out["per_instance"] = _safe_json_loads(row["per_instance_json"] if "per_instance_json" in keys else None, [])
        return out

    @staticmethod
    def _row_to_rollup_dict(row: sqlite3.Row, *, t0_ns: int | None = None) -> dict[str, Any]:
        ts_ns = int(row["bucket_ts_ns"])
        elapsed = round(max(0.0, (ts_ns - t0_ns) / NS_PER_SEC), 1) if t0_ns is not None else 0.0
        return {
            "node_id": row["node_id"], "ts_ns": ts_ns, "bucket_ts_ns": ts_ns, "elapsed_sec": elapsed,
            "granularity": row["granularity"], "sample_count": int(row["sample_count"]),
            "hbm_peak_pct": row["hbm_peak_pct_max"], "hbm_peak_pct_avg": row["hbm_peak_pct_avg"],
            "hbm_peak_pct_min": row["hbm_peak_pct_min"], "hbm_peak_pct_max": row["hbm_peak_pct_max"],
            "hbm_used_gib": row["hbm_used_gib_avg"], "hbm_used_gib_max": row["hbm_used_gib_max"],
            "card_util_avg_pct": row["card_util_avg_pct_avg"], "card_util_avg_pct_max": row["card_util_avg_pct_max"],
            "card_util_imbalance_pct": row["card_util_imbalance_pct_max"],
            "card_temp_max_c": row["card_temp_max_c_max"],
            "card_power_total_w": row["card_power_total_w_avg"],
            "card_power_total_w_max": row["card_power_total_w_max"],
            "host_ram_pct": row["host_ram_pct_avg"], "host_ram_pct_max": row["host_ram_pct_max"],
            "cpu_util_pct": row["cpu_util_pct_avg"], "cpu_util_pct_max": row["cpu_util_pct_max"],
            "engine_kv_cache_usage_pct": row["engine_kv_cache_usage_pct_max"],
            "engine_kv_cache_usage_pct_avg": row["engine_kv_cache_usage_pct_avg"],
            "engine_cache_hit_rate": row["engine_cache_hit_rate_avg"],
            "engine_queue_depth": row["engine_queue_depth_max"],
            "engine_running_requests": row["engine_running_requests_avg"],
            "engine_running_requests_max": row["engine_running_requests_max"],
            "engine_retracted_delta": int(row["engine_retracted_delta"] or 0),
            "engine_prompt_tokens_delta": row["engine_prompt_tokens_delta"],
            "engine_generation_tokens_delta": row["engine_generation_tokens_delta"],
            "engine_output_tok_s_avg": row["engine_output_tok_s_avg"],
            "engine_output_tok_s_max": row["engine_output_tok_s_max"],
            "error_samples": int(row["error_samples"] or 0),
        }

    # --- Node Runtime Snapshot ---

    @staticmethod
    def _merge_snapshot_tuple(
        node_id: str,
        item: Mapping[str, Any],
        existing: Mapping[str, Any] | sqlite3.Row | None,
        default_iso: str,
    ) -> tuple[Any, ...]:
        ts_ns = item.get("ts_ns")
        now_iso = str(item.get("updated_at") or default_iso)
        cur_ts = int(existing["ts_ns"]) if existing else 0
        cur_mode = str(existing["source_mode"]) if existing else "idle"
        cur_run = str(existing["active_run_id"]) if existing else ""
        cur_sample = str(existing["sample_json"]) if existing else "{}"
        cur_procs = str(existing["processes_json"]) if existing else "[]"
        cur_models = str(existing["models_json"]) if existing else "[]"
        cur_sampler = str(existing["sampler_status_json"]) if existing else "{}"
        cur_synced = int(existing["last_synced_ts_ns"]) if existing else 0
        cur_health = str(existing["health_summary_json"]) if existing else "{}"

        if ts_ns is not None and int(ts_ns) < cur_ts:
            new_ts, new_mode, new_run, new_sample, new_health = cur_ts, cur_mode, cur_run, cur_sample, cur_health
        else:
            new_ts = max(cur_ts, int(ts_ns)) if ts_ns is not None else cur_ts
            new_mode = str(item["source_mode"]) if item.get("source_mode") is not None else cur_mode
            new_run = str(item["active_run_id"]) if item.get("active_run_id") is not None else cur_run
            new_sample = (
                json.dumps(dict(item["sample"]), ensure_ascii=False)
                if item.get("sample") is not None
                else cur_sample
            )
            new_health = (
                json.dumps(dict(item["health_summary"]), ensure_ascii=False)
                if item.get("health_summary") is not None
                else cur_health
            )
        new_procs = (
            json.dumps([dict(p) for p in item["processes"]], ensure_ascii=False)
            if item.get("processes") is not None
            else cur_procs
        )
        new_models = (
            json.dumps([dict(m) for m in item["models"]], ensure_ascii=False)
            if item.get("models") is not None
            else cur_models
        )
        new_sampler = (
            json.dumps(dict(item["sampler_status"]), ensure_ascii=False)
            if item.get("sampler_status") is not None
            else cur_sampler
        )
        ls = item.get("last_synced_ts_ns")
        new_synced = max(cur_synced, int(ls)) if ls is not None else cur_synced
        return (
            node_id, new_ts, now_iso, new_mode, new_run,
            new_sample, new_procs, new_models, new_sampler, new_synced, new_health,
        )

    def upsert_node_snapshots_batch(self, items: Sequence[Mapping[str, Any]]) -> int:
        valid_items = [it for it in items if str(it.get("node_id") or "").strip()]
        if not valid_items:
            return 0
        default_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        node_ids = sorted({str(it["node_id"]).strip() for it in valid_items})
        placeholders = ",".join("?" for _ in node_ids)
        snap_cols = (
            "node_id", "ts_ns", "updated_at", "source_mode", "active_run_id",
            "sample_json", "processes_json", "models_json", "sampler_status_json",
            "last_synced_ts_ns", "health_summary_json",
        )
        with self._pool.write_tx() as conn:
            conn.executemany("INSERT OR IGNORE INTO telemetry_known_nodes(node_id) VALUES (?)", [(n,) for n in node_ids])
            existing_by_id: dict[str, dict[str, Any]] = {
                str(r["node_id"]): dict(r)
                for r in conn.execute(
                    f"SELECT * FROM node_runtime_snapshot WHERE node_id IN ({placeholders})",
                    tuple(node_ids),
                ).fetchall()
            }
            out_rows: list[tuple[Any, ...]] = []
            for item in valid_items:
                nid = str(item["node_id"]).strip()
                merged = self._merge_snapshot_tuple(nid, item, existing_by_id.get(nid), default_iso)
                existing_by_id[nid] = dict(zip(snap_cols, merged, strict=True))
                out_rows.append(merged)
            conn.executemany(
                f"INSERT INTO node_runtime_snapshot ({', '.join(snap_cols)}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(node_id) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in snap_cols[1:]),
                out_rows,
            )
        return len(out_rows)

    def upsert_node_snapshot(
        self,
        node_id: str,
        *,
        ts_ns: int | None = None,
        updated_at: str | None = None,
        source_mode: str | None = None,
        active_run_id: str | None = None,
        sample: Mapping[str, Any] | None = None,
        processes: Iterable[Mapping[str, Any]] | None = None,
        models: Iterable[Mapping[str, Any]] | None = None,
        sampler_status: Mapping[str, Any] | None = None,
        last_synced_ts_ns: int | None = None,
        health_summary: Mapping[str, Any] | None = None,
    ) -> None:
        self.upsert_node_snapshots_batch([{
            "node_id": node_id, "ts_ns": ts_ns, "updated_at": updated_at,
            "source_mode": source_mode, "active_run_id": active_run_id, "sample": sample,
            "processes": processes, "models": models, "sampler_status": sampler_status,
            "last_synced_ts_ns": last_synced_ts_ns, "health_summary": health_summary,
        }])

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "node_id": row["node_id"], "ts_ns": int(row["ts_ns"]), "updated_at": row["updated_at"],
            "source_mode": row["source_mode"], "active_run_id": row["active_run_id"],
            "sample": _safe_json_loads(row["sample_json"], {}),
            "processes": _safe_json_loads(row["processes_json"], []),
            "models": _safe_json_loads(row["models_json"], []),
            "sampler_status": _safe_json_loads(row["sampler_status_json"], {}),
            "last_synced_ts_ns": int(row["last_synced_ts_ns"]),
            "health_summary": _safe_json_loads(row["health_summary_json"], {}),
        }

    def get_node_snapshot(self, node_id: str) -> dict[str, Any] | None:
        with self._pool.read_conn() as conn:
            row = conn.execute("SELECT * FROM node_runtime_snapshot WHERE node_id = ?", (node_id,)).fetchone()
        return self._row_to_snapshot(row) if row else None

    def list_node_snapshots(self) -> list[dict[str, Any]]:
        with self._pool.read_conn() as conn:
            rows = conn.execute("SELECT * FROM node_runtime_snapshot ORDER BY node_id ASC").fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def delete_node_snapshot(self, node_id: str) -> None:
        with self._pool.write_tx() as conn:
            conn.execute("DELETE FROM node_runtime_snapshot WHERE node_id = ?", (node_id,))

    # --- Node Telemetry Queries (Auto-Routing) ---

    def query_node_telemetry(
        self,
        node_id: str,
        *,
        since_ts_ns: int,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 240,
    ) -> dict[str, Any]:
        eff_since = max(0, int(since_ts_ns))
        eff_until = int(until_ts_ns) if until_ts_ns is not None else time.time_ns()
        span = max(0, eff_until - eff_since)
        req_gran = str(granularity or "auto").strip().lower()
        if req_gran == "auto":
            order = ("raw", "1m", "15m") if span <= _NS_PER_2H else (("1m", "raw", "15m") if span <= _NS_PER_48H else ("15m", "1m", "raw"))
        elif req_gran in ("raw", "1m", "15m"):
            order = (req_gran,)
        else:
            order = ("raw",)

        chosen = order[-1]
        out_rows: list[dict[str, Any]] = []
        total_matched = 0
        with self._pool.read_conn() as conn:
            for cand in order:
                if cand == "raw":
                    rows = conn.execute(
                        "SELECT * FROM node_telemetry_raw WHERE node_id = ? AND ts_ns >= ? AND ts_ns <= ? ORDER BY ts_ns ASC",
                        (node_id, eff_since, eff_until),
                    ).fetchall()
                    if rows or cand == order[-1]:
                        chosen, total_matched = "raw", len(rows)
                        t0 = int(rows[0]["ts_ns"]) if rows else eff_since
                        out_rows = _downsample([self._row_to_raw_dict(r, t0_ns=t0) for r in rows], limit)
                        break
                else:
                    rows = conn.execute(
                        "SELECT * FROM node_telemetry_rollup WHERE granularity = ? AND node_id = ? AND bucket_ts_ns >= ? AND bucket_ts_ns <= ? ORDER BY bucket_ts_ns ASC",
                        (cand, node_id, eff_since, eff_until),
                    ).fetchall()
                    if rows or cand == order[-1]:
                        chosen, total_matched = cand, len(rows)
                        t0 = int(rows[0]["bucket_ts_ns"]) if rows else eff_since
                        out_rows = _downsample([self._row_to_rollup_dict(r, t0_ns=t0) for r in rows], limit)
                        break

        return {
            "node_id": node_id, "granularity": chosen, "since_ts_ns": eff_since, "until_ts_ns": eff_until,
            "samples": out_rows, "count": len(out_rows), "total_matched": total_matched,
        }

    # --- Run Progress & Run Telemetry ---

    def insert_run_progress(self, sample: RunProgressSample) -> None:
        ts_ns = int(sample.ts_ns or 0) or time.time_ns()
        with self._pool.write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO run_progress_samples (
                    run_id, ts_ns, experiment_id, stage_id, seq_no, stage_name,
                    node_id, load_mode, engine, completed, total, ok_count, error_count,
                    in_flight, elapsed_sec, eta_sec, cum_rps, cum_tps, win_rps, win_tps,
                    ttft_p50_ms, ttft_p95_ms, tpot_p95_ms, itl_p95_ms,
                    win_ttft_p95_ms, win_tpot_p95_ms, win_error_rate, phase
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample.run_id, ts_ns, sample.experiment_id, sample.stage_id, sample.seq_no, sample.stage_name,
                    sample.node_id, sample.load_mode, sample.engine, sample.completed, sample.total,
                    sample.ok_count, sample.error_count, sample.in_flight, sample.elapsed_sec, sample.eta_sec,
                    sample.cum_rps, sample.cum_tps, sample.win_rps, sample.win_tps,
                    sample.ttft_p50_ms, sample.ttft_p95_ms, sample.tpot_p95_ms, sample.itl_p95_ms,
                    sample.win_ttft_p95_ms, sample.win_tpot_p95_ms, sample.win_error_rate, sample.phase or "running",
                ),
            )

    def query_run_progress(
        self,
        run_id: str,
        *,
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 240,
    ) -> list[dict[str, Any]]:
        clauses, params = ["run_id = ?"], [run_id]
        if since_ts_ns is not None:
            clauses.append("ts_ns >= ?")
            params.append(int(since_ts_ns))
        if until_ts_ns is not None:
            clauses.append("ts_ns <= ?")
            params.append(int(until_ts_ns))
        with self._pool.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM run_progress_samples WHERE {' AND '.join(clauses)} ORDER BY ts_ns ASC",
                tuple(params),
            ).fetchall()
        return _downsample([dict(r) for r in rows], limit)

    def query_run_telemetry(
        self,
        run_id: str,
        *,
        node_ids: tuple[str, ...] = (),
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 240,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["run_id = ?"]
        params: list[Any] = [run_id]
        if node_ids:
            clauses.append(f"node_id IN ({','.join('?' for _ in node_ids)})")
            params.extend(node_ids)
        if since_ts_ns is not None:
            clauses.append("ts_ns >= ?")
            params.append(int(since_ts_ns))
        if until_ts_ns is not None:
            clauses.append("ts_ns <= ?")
            params.append(int(until_ts_ns))
        with self._pool.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM node_telemetry_raw WHERE {' AND '.join(clauses)} ORDER BY ts_ns ASC",
                tuple(params),
            ).fetchall()
        if not rows:
            return []
        t0 = int(rows[0]["ts_ns"])
        return _downsample([self._row_to_raw_dict(r, t0_ns=t0) for r in rows], limit)

    # --- Observability Events & Annotations ---

    def append_observability_events(self, events: Iterable[ObservabilityEvent]) -> int:
        rows = [
            (
                ev.event_id, int(ev.ts_ns or 0) or time.time_ns(), ev.severity.value, ev.category,
                ev.event_type, ev.node_id, ev.experiment_id, ev.run_id, ev.stage_id, ev.seq_no,
                ev.title, json.dumps(ev.detail, ensure_ascii=False),
            )
            for ev in events
            if ev.event_id
        ]
        if not rows:
            return 0
        with self._pool.write_tx() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO observability_events (
                    event_id, ts_ns, severity, category, event_type,
                    node_id, experiment_id, run_id, stage_id, seq_no, title, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def query_observability_events(
        self,
        *,
        node_id: str | None = None,
        run_id: str | None = None,
        experiment_id: str | None = None,
        severity: str | None = None,
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for col, val in (("node_id", node_id), ("run_id", run_id), ("experiment_id", experiment_id)):
            if val:
                clauses.append(f"{col} = ?")
                params.append(val)
        if severity:
            clauses.append("severity = ?")
            params.append(severity.lower())
        if since_ts_ns is not None:
            clauses.append("ts_ns >= ?")
            params.append(int(since_ts_ns))
        if until_ts_ns is not None:
            clauses.append("ts_ns <= ?")
            params.append(int(until_ts_ns))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 1000)))
        with self._pool.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM observability_events {where} ORDER BY ts_ns DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [
            {
                "event_id": r["event_id"], "ts_ns": int(r["ts_ns"]), "severity": r["severity"],
                "category": r["category"], "event_type": r["event_type"], "node_id": r["node_id"],
                "experiment_id": r["experiment_id"], "run_id": r["run_id"], "stage_id": r["stage_id"],
                "seq_no": r["seq_no"], "title": r["title"],
                "detail": _safe_json_loads(r["detail_json"], {}),
            }
            for r in rows
        ]

    # --- Rollup & Retention ---

    def run_rollup_and_retention(
        self,
        *,
        now_ns: int | None = None,
        raw_idle_ttl_sec: int = 72 * 3600,
        raw_exp_ttl_sec: int = 14 * 86400,
        rollup_1m_ttl_sec: int = 30 * 86400,
        rollup_15m_ttl_sec: int = 90 * 86400,
        progress_ttl_sec: int = 30 * 86400,
        event_ttl_sec: int = 90 * 86400,
    ) -> dict[str, int]:
        eff_now = int(now_ns) if now_ns is not None else time.time_ns()
        with self._write_lock:
            counts, new_watermark = execute_rollup_and_retention(
                self._pool,
                eff_now=eff_now,
                mem_min_dirty_ts_ns=self._min_dirty_ts_ns,
                raw_idle_ttl_sec=raw_idle_ttl_sec,
                raw_exp_ttl_sec=raw_exp_ttl_sec,
                rollup_1m_ttl_sec=rollup_1m_ttl_sec,
                rollup_15m_ttl_sec=rollup_15m_ttl_sec,
                progress_ttl_sec=progress_ttl_sec,
                event_ttl_sec=event_ttl_sec,
            )
            self._last_watermark_ns = new_watermark
            self._min_dirty_ts_ns = None
        return counts
