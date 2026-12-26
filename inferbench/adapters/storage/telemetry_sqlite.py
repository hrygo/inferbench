"""Dedicated SQLite WAL time-series store for control-plane fleet & experiment observability."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from inferbench.domain.models import TelemetrySample
from inferbench.domain.observability import ObservabilityEvent, RunProgressSample

_MIGRATION_003 = Path(__file__).resolve().parent / "migrations" / "003_control_telemetry.sql"

_NS_PER_SEC = 1_000_000_000
_NS_PER_MIN = 60 * _NS_PER_SEC
_NS_PER_15M = 15 * _NS_PER_MIN
_NS_PER_2H = 2 * 3600 * _NS_PER_SEC
_NS_PER_48H = 48 * 3600 * _NS_PER_SEC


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

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        ddl = _MIGRATION_003.read_text(encoding="utf-8")
        with self._write_lock, self._connect() as conn:
            conn.executescript(ddl)

    # --- Raw Hardware + Engine Samples ---

    def insert_node_samples(
        self,
        samples: Iterable[tuple[TelemetrySample, Mapping[str, Any]]],
    ) -> int:
        rows: list[tuple[Any, ...]] = []
        for sample, meta in samples:
            ts_ns = int(sample.ts_ns or 0)
            if ts_ns <= 0:
                ts_ns = time.time_ns()
            m = meta or {}
            node_id = str(m.get("node_id") or sample.node_id or "").strip()
            if not node_id:
                continue
            run_id_raw = m.get("run_id")
            run_id = str(run_id_raw) if run_id_raw else None
            stage_id_raw = m.get("stage_id")
            stage_id = str(stage_id_raw) if stage_id_raw else None
            seq_no_raw = m.get("seq_no")
            seq_no = int(seq_no_raw) if seq_no_raw is not None else None
            source_mode = str(m.get("source_mode") or ("experiment" if run_id else "idle"))
            cards_json = json.dumps([c.to_dict() for c in sample.cards], ensure_ascii=False)
            hw_ok = None if sample.hw_health_ok is None else (1 if sample.hw_health_ok else 0)
            rows.append(
                (
                    node_id,
                    ts_ns,
                    sample.vendor.value,
                    source_mode,
                    run_id,
                    stage_id,
                    seq_no,
                    sample.hbm_used_gib,
                    sample.hbm_total_gib,
                    sample.hbm_peak_pct,
                    sample.card_util_avg_pct,
                    sample.card_util_min_pct,
                    sample.card_util_max_pct,
                    sample.card_util_imbalance_pct,
                    sample.card_temp_max_c,
                    sample.card_power_total_w,
                    sample.card_clock_avg_mhz,
                    hw_ok,
                    sample.host_ram_used_gib,
                    sample.host_ram_total_gib,
                    sample.host_ram_pct,
                    sample.cpu_util_pct,
                    sample.net_err_total,
                    sample.net_drop_total,
                    sample.engine_retracted_total,
                    sample.engine_cache_hit_rate,
                    sample.engine_queue_depth,
                    sample.engine_running_requests,
                    sample.engine_kv_cache_usage_pct,
                    sample.engine_prompt_tokens_total,
                    sample.engine_cached_tokens_total,
                    sample.engine_hicache_host_used_tokens,
                    sample.engine_hicache_load_back_tokens_total,
                    sample.engine_queue_time_avg_ms,
                    sample.engine_prefill_time_avg_ms,
                    sample.engine_decode_time_avg_ms,
                    sample.collector_status or "ok",
                    sample.collector_error or "",
                    cards_json,
                )
            )
        if not rows:
            return 0
        with self._write_lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO node_telemetry_raw (
                    node_id, ts_ns, vendor, source_mode, run_id, stage_id, seq_no,
                    hbm_used_gib, hbm_total_gib, hbm_peak_pct,
                    card_util_avg_pct, card_util_min_pct, card_util_max_pct, card_util_imbalance_pct,
                    card_temp_max_c, card_power_total_w, card_clock_avg_mhz, hw_health_ok,
                    host_ram_used_gib, host_ram_total_gib, host_ram_pct, cpu_util_pct,
                    net_err_total, net_drop_total,
                    engine_retracted_total, engine_cache_hit_rate, engine_queue_depth,
                    engine_running_requests, engine_kv_cache_usage_pct,
                    engine_prompt_tokens_total, engine_cached_tokens_total,
                    engine_hicache_host_used_tokens, engine_hicache_load_back_tokens_total,
                    engine_queue_time_avg_ms, engine_prefill_time_avg_ms, engine_decode_time_avg_ms,
                    collector_status, collector_error, cards_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?
                )
                ON CONFLICT(node_id, ts_ns) DO UPDATE SET
                    vendor = excluded.vendor,
                    source_mode = excluded.source_mode,
                    run_id = excluded.run_id,
                    stage_id = excluded.stage_id,
                    seq_no = excluded.seq_no,
                    hbm_used_gib = excluded.hbm_used_gib,
                    hbm_total_gib = excluded.hbm_total_gib,
                    hbm_peak_pct = excluded.hbm_peak_pct,
                    card_util_avg_pct = excluded.card_util_avg_pct,
                    card_util_min_pct = excluded.card_util_min_pct,
                    card_util_max_pct = excluded.card_util_max_pct,
                    card_util_imbalance_pct = excluded.card_util_imbalance_pct,
                    card_temp_max_c = excluded.card_temp_max_c,
                    card_power_total_w = excluded.card_power_total_w,
                    card_clock_avg_mhz = excluded.card_clock_avg_mhz,
                    hw_health_ok = excluded.hw_health_ok,
                    host_ram_used_gib = excluded.host_ram_used_gib,
                    host_ram_total_gib = excluded.host_ram_total_gib,
                    host_ram_pct = excluded.host_ram_pct,
                    cpu_util_pct = excluded.cpu_util_pct,
                    net_err_total = excluded.net_err_total,
                    net_drop_total = excluded.net_drop_total,
                    engine_retracted_total = excluded.engine_retracted_total,
                    engine_cache_hit_rate = excluded.engine_cache_hit_rate,
                    engine_queue_depth = excluded.engine_queue_depth,
                    engine_running_requests = excluded.engine_running_requests,
                    engine_kv_cache_usage_pct = excluded.engine_kv_cache_usage_pct,
                    engine_prompt_tokens_total = excluded.engine_prompt_tokens_total,
                    engine_cached_tokens_total = excluded.engine_cached_tokens_total,
                    engine_hicache_host_used_tokens = excluded.engine_hicache_host_used_tokens,
                    engine_hicache_load_back_tokens_total = excluded.engine_hicache_load_back_tokens_total,
                    engine_queue_time_avg_ms = excluded.engine_queue_time_avg_ms,
                    engine_prefill_time_avg_ms = excluded.engine_prefill_time_avg_ms,
                    engine_decode_time_avg_ms = excluded.engine_decode_time_avg_ms,
                    collector_status = excluded.collector_status,
                    collector_error = excluded.collector_error,
                    cards_json = excluded.cards_json
                WHERE node_telemetry_raw.run_id IS NULL
                   OR (
                       excluded.run_id IS NOT NULL
                       AND node_telemetry_raw.run_id = excluded.run_id
                   )
                """,
                rows,
            )
        return len(rows)

    @staticmethod
    def _row_to_raw_dict(row: sqlite3.Row, *, t0_ns: int | None = None) -> dict[str, Any]:
        ts_ns = int(row["ts_ns"])
        elapsed = round(max(0.0, (ts_ns - t0_ns) / _NS_PER_SEC), 1) if t0_ns is not None else 0.0
        hw_ok = None if row["hw_health_ok"] is None else bool(row["hw_health_ok"])
        cpu_val = row["cpu_util_pct"]
        return {
            "node_id": row["node_id"],
            "ts_ns": ts_ns,
            "elapsed_sec": elapsed,
            "vendor": row["vendor"],
            "source_mode": row["source_mode"],
            "run_id": row["run_id"],
            "stage_id": row["stage_id"],
            "seq_no": row["seq_no"],
            "hbm_used_gib": row["hbm_used_gib"],
            "hbm_total_gib": row["hbm_total_gib"],
            "hbm_peak_pct": row["hbm_peak_pct"],
            "card_util_avg_pct": row["card_util_avg_pct"],
            "card_util_min_pct": row["card_util_min_pct"],
            "card_util_max_pct": row["card_util_max_pct"],
            "card_util_imbalance_pct": row["card_util_imbalance_pct"],
            "card_temp_max_c": row["card_temp_max_c"],
            "card_power_total_w": row["card_power_total_w"],
            "card_clock_avg_mhz": row["card_clock_avg_mhz"],
            "hw_health_ok": hw_ok,
            "host_ram_used_gib": row["host_ram_used_gib"],
            "host_ram_total_gib": row["host_ram_total_gib"],
            "host_ram_pct": row["host_ram_pct"],
            "cpu_util_pct": cpu_val,
            "net_err_total": row["net_err_total"],
            "net_drop_total": row["net_drop_total"],
            "engine_retracted_total": row["engine_retracted_total"],
            "engine_cache_hit_rate": row["engine_cache_hit_rate"],
            "engine_queue_depth": row["engine_queue_depth"],
            "engine_running_requests": row["engine_running_requests"],
            "engine_kv_cache_usage_pct": row["engine_kv_cache_usage_pct"],
            "engine_prompt_tokens_total": row["engine_prompt_tokens_total"],
            "engine_cached_tokens_total": row["engine_cached_tokens_total"],
            "engine_hicache_host_used_tokens": row["engine_hicache_host_used_tokens"],
            "engine_hicache_load_back_tokens_total": row["engine_hicache_load_back_tokens_total"],
            "engine_queue_time_avg_ms": row["engine_queue_time_avg_ms"],
            "engine_prefill_time_avg_ms": row["engine_prefill_time_avg_ms"],
            "engine_decode_time_avg_ms": row["engine_decode_time_avg_ms"],
            "collector_status": row["collector_status"],
            "collector_error": row["collector_error"],
            "cards": _safe_json_loads(row["cards_json"], []),
        }

    @staticmethod
    def _row_to_rollup_dict(row: sqlite3.Row, *, t0_ns: int | None = None) -> dict[str, Any]:
        ts_ns = int(row["bucket_ts_ns"])
        elapsed = round(max(0.0, (ts_ns - t0_ns) / _NS_PER_SEC), 1) if t0_ns is not None else 0.0
        cpu_avg = row["cpu_util_pct_avg"]
        return {
            "node_id": row["node_id"],
            "ts_ns": ts_ns,
            "bucket_ts_ns": ts_ns,
            "elapsed_sec": elapsed,
            "granularity": row["granularity"],
            "sample_count": int(row["sample_count"]),
            "hbm_peak_pct": row["hbm_peak_pct_max"],
            "hbm_peak_pct_avg": row["hbm_peak_pct_avg"],
            "hbm_peak_pct_min": row["hbm_peak_pct_min"],
            "hbm_peak_pct_max": row["hbm_peak_pct_max"],
            "hbm_used_gib": row["hbm_used_gib_avg"],
            "hbm_used_gib_max": row["hbm_used_gib_max"],
            "card_util_avg_pct": row["card_util_avg_pct_avg"],
            "card_util_avg_pct_max": row["card_util_avg_pct_max"],
            "card_util_imbalance_pct": row["card_util_imbalance_pct_max"],
            "card_temp_max_c": row["card_temp_max_c_max"],
            "card_power_total_w": row["card_power_total_w_avg"],
            "card_power_total_w_max": row["card_power_total_w_max"],
            "host_ram_pct": row["host_ram_pct_avg"],
            "host_ram_pct_max": row["host_ram_pct_max"],
            "cpu_util_pct": cpu_avg,
            "cpu_util_pct_max": row["cpu_util_pct_max"],
            "engine_kv_cache_usage_pct": row["engine_kv_cache_usage_pct_max"],
            "engine_kv_cache_usage_pct_avg": row["engine_kv_cache_usage_pct_avg"],
            "engine_cache_hit_rate": row["engine_cache_hit_rate_avg"],
            "engine_queue_depth": row["engine_queue_depth_max"],
            "engine_running_requests": row["engine_running_requests_avg"],
            "engine_running_requests_max": row["engine_running_requests_max"],
            "engine_retracted_delta": int(row["engine_retracted_delta"] or 0),
            "error_samples": int(row["error_samples"] or 0),
        }

    # --- Node Runtime Snapshot ---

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
        now_iso = updated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._write_lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM node_runtime_snapshot WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            cur_ts = int(existing["ts_ns"]) if existing else 0
            cur_mode = str(existing["source_mode"]) if existing else "idle"
            cur_run = str(existing["active_run_id"]) if existing else ""
            cur_sample = str(existing["sample_json"]) if existing else "{}"
            cur_procs = str(existing["processes_json"]) if existing else "[]"
            cur_models = str(existing["models_json"]) if existing else "[]"
            cur_sampler = str(existing["sampler_status_json"]) if existing else "{}"
            cur_synced = int(existing["last_synced_ts_ns"]) if existing else 0
            cur_health = str(existing["health_summary_json"]) if existing else "{}"

            # Ignore only stale sample-bearing fields. Process/model/sampler
            # metadata has its own freshness and must still be retained.
            stale_sample = ts_ns is not None and int(ts_ns) < cur_ts
            if stale_sample:
                new_ts = cur_ts
                new_mode = cur_mode
                new_run = cur_run
                new_sample = cur_sample
                new_health = cur_health
            else:
                new_ts = max(cur_ts, int(ts_ns)) if ts_ns is not None else cur_ts
                new_mode = str(source_mode) if source_mode is not None else cur_mode
                new_run = str(active_run_id) if active_run_id is not None else cur_run
                new_sample = json.dumps(dict(sample), ensure_ascii=False) if sample is not None else cur_sample
                new_health = (
                    json.dumps(dict(health_summary), ensure_ascii=False)
                    if health_summary is not None
                    else cur_health
                )
            new_procs = (
                json.dumps([dict(p) for p in processes], ensure_ascii=False)
                if processes is not None
                else cur_procs
            )
            new_models = (
                json.dumps([dict(m) for m in models], ensure_ascii=False)
                if models is not None
                else cur_models
            )
            new_sampler = (
                json.dumps(dict(sampler_status), ensure_ascii=False)
                if sampler_status is not None
                else cur_sampler
            )
            new_synced = max(cur_synced, int(last_synced_ts_ns)) if last_synced_ts_ns is not None else cur_synced
            conn.execute(
                """
                INSERT INTO node_runtime_snapshot (
                    node_id, ts_ns, updated_at, source_mode, active_run_id,
                    sample_json, processes_json, models_json, sampler_status_json,
                    last_synced_ts_ns, health_summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    ts_ns = excluded.ts_ns,
                    updated_at = excluded.updated_at,
                    source_mode = excluded.source_mode,
                    active_run_id = excluded.active_run_id,
                    sample_json = excluded.sample_json,
                    processes_json = excluded.processes_json,
                    models_json = excluded.models_json,
                    sampler_status_json = excluded.sampler_status_json,
                    last_synced_ts_ns = excluded.last_synced_ts_ns,
                    health_summary_json = excluded.health_summary_json
                """,
                (
                    node_id,
                    new_ts,
                    now_iso,
                    new_mode,
                    new_run,
                    new_sample,
                    new_procs,
                    new_models,
                    new_sampler,
                    new_synced,
                    new_health,
                ),
            )

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "node_id": row["node_id"],
            "ts_ns": int(row["ts_ns"]),
            "updated_at": row["updated_at"],
            "source_mode": row["source_mode"],
            "active_run_id": row["active_run_id"],
            "sample": _safe_json_loads(row["sample_json"], {}),
            "processes": _safe_json_loads(row["processes_json"], []),
            "models": _safe_json_loads(row["models_json"], []),
            "sampler_status": _safe_json_loads(row["sampler_status_json"], {}),
            "last_synced_ts_ns": int(row["last_synced_ts_ns"]),
            "health_summary": _safe_json_loads(row["health_summary_json"], {}),
        }

    def get_node_snapshot(self, node_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM node_runtime_snapshot WHERE node_id = ?",
                (node_id,),
            ).fetchone()
        return self._row_to_snapshot(row) if row else None

    def list_node_snapshots(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM node_runtime_snapshot ORDER BY node_id ASC").fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def delete_node_snapshot(self, node_id: str) -> None:
        with self._write_lock, self._connect() as conn:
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
            if span <= _NS_PER_2H:
                order = ("raw", "1m", "15m")
            elif span <= _NS_PER_48H:
                order = ("1m", "raw", "15m")
            else:
                order = ("15m", "1m", "raw")
        elif req_gran in ("raw", "1m", "15m"):
            order = (req_gran,)
        else:
            order = ("raw",)

        chosen = order[-1]
        out_rows: list[dict[str, Any]] = []
        total_matched = 0
        with self._connect() as conn:
            for cand in order:
                if cand == "raw":
                    rows = conn.execute(
                        """
                        SELECT * FROM node_telemetry_raw
                        WHERE node_id = ? AND ts_ns >= ? AND ts_ns <= ?
                        ORDER BY ts_ns ASC
                        """,
                        (node_id, eff_since, eff_until),
                    ).fetchall()
                    if rows or cand == order[-1]:
                        chosen = "raw"
                        total_matched = len(rows)
                        t0 = int(rows[0]["ts_ns"]) if rows else eff_since
                        dicts = [self._row_to_raw_dict(r, t0_ns=t0) for r in rows]
                        out_rows = _downsample(dicts, limit)
                        break
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM node_telemetry_rollup
                        WHERE granularity = ? AND node_id = ? AND bucket_ts_ns >= ? AND bucket_ts_ns <= ?
                        ORDER BY bucket_ts_ns ASC
                        """,
                        (cand, node_id, eff_since, eff_until),
                    ).fetchall()
                    if rows or cand == order[-1]:
                        chosen = cand
                        total_matched = len(rows)
                        t0 = int(rows[0]["bucket_ts_ns"]) if rows else eff_since
                        dicts = [self._row_to_rollup_dict(r, t0_ns=t0) for r in rows]
                        out_rows = _downsample(dicts, limit)
                        break

        return {
            "node_id": node_id,
            "granularity": chosen,
            "since_ts_ns": eff_since,
            "until_ts_ns": eff_until,
            "samples": out_rows,
            "count": len(out_rows),
            "total_matched": total_matched,
        }

    # --- Run Progress & Run Telemetry ---

    def insert_run_progress(self, sample: RunProgressSample) -> None:
        ts_ns = int(sample.ts_ns or 0) or time.time_ns()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO run_progress_samples (
                    run_id, ts_ns, experiment_id, stage_id, seq_no, stage_name,
                    node_id, load_mode, engine, completed, total, ok_count, error_count,
                    in_flight, elapsed_sec, eta_sec, cum_rps, cum_tps, win_rps, win_tps,
                    ttft_p50_ms, ttft_p95_ms, tpot_p95_ms, itl_p95_ms,
                    win_ttft_p95_ms, win_tpot_p95_ms, win_error_rate, phase
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    sample.run_id,
                    ts_ns,
                    sample.experiment_id,
                    sample.stage_id,
                    sample.seq_no,
                    sample.stage_name,
                    sample.node_id,
                    sample.load_mode,
                    sample.engine,
                    sample.completed,
                    sample.total,
                    sample.ok_count,
                    sample.error_count,
                    sample.in_flight,
                    sample.elapsed_sec,
                    sample.eta_sec,
                    sample.cum_rps,
                    sample.cum_tps,
                    sample.win_rps,
                    sample.win_tps,
                    sample.ttft_p50_ms,
                    sample.ttft_p95_ms,
                    sample.tpot_p95_ms,
                    sample.itl_p95_ms,
                    sample.win_ttft_p95_ms,
                    sample.win_tpot_p95_ms,
                    sample.win_error_rate,
                    sample.phase or "running",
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
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if since_ts_ns is not None:
            clauses.append("ts_ns >= ?")
            params.append(int(since_ts_ns))
        if until_ts_ns is not None:
            clauses.append("ts_ns <= ?")
            params.append(int(until_ts_ns))
        sql = f"SELECT * FROM run_progress_samples WHERE {' AND '.join(clauses)} ORDER BY ts_ns ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        dicts = [dict(r) for r in rows]
        return _downsample(dicts, limit)

    def query_run_telemetry(
        self,
        run_id: str,
        *,
        node_ids: tuple[str, ...] = (),
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 240,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            clauses = ["run_id = ?"]
            params: list[Any] = [run_id]
            if node_ids:
                placeholders = ",".join("?" for _ in node_ids)
                clauses.append(f"node_id IN ({placeholders})")
                params.extend(node_ids)
            if since_ts_ns is not None:
                clauses.append("ts_ns >= ?")
                params.append(int(since_ts_ns))
            if until_ts_ns is not None:
                clauses.append("ts_ns <= ?")
                params.append(int(until_ts_ns))
            sql = f"SELECT * FROM node_telemetry_raw WHERE {' AND '.join(clauses)} ORDER BY ts_ns ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
        if not rows:
            return []
        t0 = int(rows[0]["ts_ns"])
        dicts = [self._row_to_raw_dict(r, t0_ns=t0) for r in rows]
        return _downsample(dicts, limit)

    # --- Observability Events & Annotations ---

    def append_observability_events(self, events: Iterable[ObservabilityEvent]) -> int:
        rows = [
            (
                ev.event_id,
                int(ev.ts_ns or 0) or time.time_ns(),
                ev.severity.value,
                ev.category,
                ev.event_type,
                ev.node_id,
                ev.experiment_id,
                ev.run_id,
                ev.stage_id,
                ev.seq_no,
                ev.title,
                json.dumps(ev.detail, ensure_ascii=False),
            )
            for ev in events
            if ev.event_id
        ]
        if not rows:
            return 0
        with self._write_lock, self._connect() as conn:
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
        if node_id:
            clauses.append("node_id = ?")
            params.append(node_id)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if experiment_id:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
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
        cap = max(1, min(int(limit), 1000))
        sql = f"SELECT * FROM observability_events {where} ORDER BY ts_ns DESC LIMIT ?"
        params.append(cap)
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "event_id": r["event_id"],
                    "ts_ns": int(r["ts_ns"]),
                    "severity": r["severity"],
                    "category": r["category"],
                    "event_type": r["event_type"],
                    "node_id": r["node_id"],
                    "experiment_id": r["experiment_id"],
                    "run_id": r["run_id"],
                    "stage_id": r["stage_id"],
                    "seq_no": r["seq_no"],
                    "title": r["title"],
                    "detail": _safe_json_loads(r["detail_json"], {}),
                }
            )
        return out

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
        counts: dict[str, int] = {}
        with self._write_lock, self._connect() as conn:
            for gran, bucket_ns in (("1m", _NS_PER_MIN), ("15m", _NS_PER_15M)):
                cur = conn.execute(
                    """
                    INSERT INTO node_telemetry_rollup (
                        granularity, node_id, bucket_ts_ns, sample_count,
                        hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
                        hbm_used_gib_avg, hbm_used_gib_max,
                        card_util_avg_pct_avg, card_util_avg_pct_max,
                        card_util_imbalance_pct_max, card_temp_max_c_max,
                        card_power_total_w_avg, card_power_total_w_max,
                        host_ram_pct_avg, host_ram_pct_max,
                        cpu_util_pct_avg, cpu_util_pct_max,
                        engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
                        engine_cache_hit_rate_avg,
                        engine_queue_depth_max,
                        engine_running_requests_avg, engine_running_requests_max,
                        engine_retracted_delta, error_samples
                    )
                    SELECT
                        ?,
                        node_id,
                        (ts_ns / ?) * ? AS bucket_ts_ns,
                        COUNT(*) AS sample_count,
                        AVG(hbm_peak_pct), MAX(hbm_peak_pct), MIN(hbm_peak_pct),
                        AVG(hbm_used_gib), MAX(hbm_used_gib),
                        AVG(card_util_avg_pct), MAX(card_util_avg_pct),
                        MAX(card_util_imbalance_pct), MAX(card_temp_max_c),
                        AVG(card_power_total_w), MAX(card_power_total_w),
                        AVG(host_ram_pct), MAX(host_ram_pct),
                        AVG(cpu_util_pct), MAX(cpu_util_pct),
                        AVG(engine_kv_cache_usage_pct), MAX(engine_kv_cache_usage_pct),
                        AVG(engine_cache_hit_rate),
                        MAX(engine_queue_depth),
                        AVG(engine_running_requests), MAX(engine_running_requests),
                        MAX(COALESCE(MAX(engine_retracted_total) - MIN(engine_retracted_total), 0), 0),
                        SUM(CASE WHEN collector_status != 'ok' THEN 1 ELSE 0 END)
                    FROM node_telemetry_raw
                    GROUP BY node_id, bucket_ts_ns
                    ON CONFLICT(granularity, node_id, bucket_ts_ns) DO UPDATE SET
                        sample_count = excluded.sample_count,
                        hbm_peak_pct_avg = excluded.hbm_peak_pct_avg,
                        hbm_peak_pct_max = excluded.hbm_peak_pct_max,
                        hbm_peak_pct_min = excluded.hbm_peak_pct_min,
                        hbm_used_gib_avg = excluded.hbm_used_gib_avg,
                        hbm_used_gib_max = excluded.hbm_used_gib_max,
                        card_util_avg_pct_avg = excluded.card_util_avg_pct_avg,
                        card_util_avg_pct_max = excluded.card_util_avg_pct_max,
                        card_util_imbalance_pct_max = excluded.card_util_imbalance_pct_max,
                        card_temp_max_c_max = excluded.card_temp_max_c_max,
                        card_power_total_w_avg = excluded.card_power_total_w_avg,
                        card_power_total_w_max = excluded.card_power_total_w_max,
                        host_ram_pct_avg = excluded.host_ram_pct_avg,
                        host_ram_pct_max = excluded.host_ram_pct_max,
                        cpu_util_pct_avg = excluded.cpu_util_pct_avg,
                        cpu_util_pct_max = excluded.cpu_util_pct_max,
                        engine_kv_cache_usage_pct_avg = excluded.engine_kv_cache_usage_pct_avg,
                        engine_kv_cache_usage_pct_max = excluded.engine_kv_cache_usage_pct_max,
                        engine_cache_hit_rate_avg = excluded.engine_cache_hit_rate_avg,
                        engine_queue_depth_max = excluded.engine_queue_depth_max,
                        engine_running_requests_avg = excluded.engine_running_requests_avg,
                        engine_running_requests_max = excluded.engine_running_requests_max,
                        engine_retracted_delta = excluded.engine_retracted_delta,
                        error_samples = excluded.error_samples
                    WHERE excluded.sample_count >= node_telemetry_rollup.sample_count
                    """,
                    (gran, bucket_ns, bucket_ns),
                )
                counts[f"rollup_{gran}_rows"] = max(0, int(cur.rowcount))

            idle_cutoff = eff_now - max(0, int(raw_idle_ttl_sec)) * _NS_PER_SEC
            exp_cutoff = eff_now - max(0, int(raw_exp_ttl_sec)) * _NS_PER_SEC
            r1m_cutoff = eff_now - max(0, int(rollup_1m_ttl_sec)) * _NS_PER_SEC
            r15m_cutoff = eff_now - max(0, int(rollup_15m_ttl_sec)) * _NS_PER_SEC
            prog_cutoff = eff_now - max(0, int(progress_ttl_sec)) * _NS_PER_SEC
            ev_cutoff = eff_now - max(0, int(event_ttl_sec)) * _NS_PER_SEC

            counts["pruned_raw_idle"] = max(
                0,
                conn.execute(
                    "DELETE FROM node_telemetry_raw WHERE run_id IS NULL AND ts_ns < ?",
                    (idle_cutoff,),
                ).rowcount,
            )
            counts["pruned_raw_exp"] = max(
                0,
                conn.execute(
                    "DELETE FROM node_telemetry_raw WHERE run_id IS NOT NULL AND ts_ns < ?",
                    (exp_cutoff,),
                ).rowcount,
            )
            counts["pruned_rollup_1m"] = max(
                0,
                conn.execute(
                    "DELETE FROM node_telemetry_rollup WHERE granularity = '1m' AND bucket_ts_ns < ?",
                    (r1m_cutoff,),
                ).rowcount,
            )
            counts["pruned_rollup_15m"] = max(
                0,
                conn.execute(
                    "DELETE FROM node_telemetry_rollup WHERE granularity = '15m' AND bucket_ts_ns < ?",
                    (r15m_cutoff,),
                ).rowcount,
            )
            counts["pruned_progress"] = max(
                0,
                conn.execute(
                    "DELETE FROM run_progress_samples WHERE ts_ns < ?",
                    (prog_cutoff,),
                ).rowcount,
            )
            counts["pruned_events"] = max(
                0,
                conn.execute(
                    "DELETE FROM observability_events WHERE ts_ns < ?",
                    (ev_cutoff,),
                ).rowcount,
            )
            try:
                conn.execute("PRAGMA incremental_vacuum(200);")
            except sqlite3.OperationalError:
                pass
        return counts

    # --- Read-Only Export Helpers (Fleet Snapshot Isolation) ---

    def list_active_node_ids_in_window(self, since_ts_ns: int, until_ts_ns: int) -> set[str]:
        """Return node IDs with at least one rollup, raw sample, or runtime snapshot in window."""
        active: set[str] = set()
        with self._connect() as conn:
            for row in conn.execute(
                "SELECT DISTINCT node_id FROM node_telemetry_rollup WHERE bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                (int(since_ts_ns), int(until_ts_ns)),
            ):
                active.add(str(row["node_id"]))
            for row in conn.execute(
                "SELECT DISTINCT node_id FROM node_telemetry_raw WHERE ts_ns >= ? AND ts_ns <= ?",
                (int(since_ts_ns), int(until_ts_ns)),
            ):
                active.add(str(row["node_id"]))
        return active

    def query_rollup_rows_for_export(
        self,
        *,
        granularity: str,
        node_ids: Iterable[str],
        since_ts_ns: int,
        until_ts_ns: int,
    ) -> list[dict[str, Any]]:
        """Return ordered rollup dicts for the selected nodes and window."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql = (
            "SELECT * FROM node_telemetry_rollup "
            f"WHERE granularity = ? AND node_id IN ({placeholders}) "
            "AND bucket_ts_ns >= ? AND bucket_ts_ns <= ? "
            "ORDER BY bucket_ts_ns ASC, node_id ASC"
        )
        params: list[Any] = [str(granularity), *ids, int(since_ts_ns), int(until_ts_ns)]
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def query_rollup_preview_summary(
        self,
        *,
        granularity: str,
        node_ids: Iterable[str],
        since_ts_ns: int,
        until_ts_ns: int,
        service_node_sets: Sequence[Sequence[str]] = (),
        thresholds: Any | None = None,
    ) -> dict[str, Any]:
        """Lightweight SQL-side rollup count, service bucket count, and highlight scan for preview."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return {
                "non_empty_rows": 0,
                "pruned_empty_rows": 0,
                "service_rollup_rows": 0,
                "highlighted_rows": [],
            }
        placeholders = ",".join("?" for _ in ids)
        non_empty_pred = (
            "COALESCE(sample_count, 1) > 0 AND ("
            "hbm_peak_pct_avg IS NOT NULL OR hbm_peak_pct_max IS NOT NULL OR "
            "card_util_avg_pct_avg IS NOT NULL OR card_util_avg_pct_max IS NOT NULL OR "
            "host_ram_pct_avg IS NOT NULL OR cpu_util_pct_avg IS NOT NULL OR "
            "engine_kv_cache_usage_pct_avg IS NOT NULL OR engine_cache_hit_rate_avg IS NOT NULL OR "
            "engine_running_requests_avg IS NOT NULL OR engine_queue_depth_max IS NOT NULL OR "
            "COALESCE(engine_retracted_delta, 0) > 0 OR COALESCE(error_samples, 0) > 0)"
        )
        base_where = (
            f"WHERE granularity = ? AND node_id IN ({placeholders}) "
            "AND bucket_ts_ns >= ? AND bucket_ts_ns <= ?"
        )
        base_params: list[Any] = [str(granularity), *ids, int(since_ts_ns), int(until_ts_ns)]
        with self._connect() as conn:
            cnt_row = conn.execute(
                f"SELECT COUNT(*) AS total, SUM(CASE WHEN {non_empty_pred} THEN 1 ELSE 0 END) AS non_empty "
                f"FROM node_telemetry_rollup {base_where}",
                base_params,
            ).fetchone()
            total_rows = int(cnt_row["total"] or 0) if cnt_row else 0
            non_empty_rows = int(cnt_row["non_empty"] or 0) if cnt_row else 0
            pruned_empty_rows = max(0, total_rows - non_empty_rows)

            svc_rollup_rows = 0
            if non_empty_rows > 0 and service_node_sets:
                for svc_nids in service_node_sets:
                    clean_snids = sorted({str(n).strip() for n in svc_nids if str(n).strip()})
                    if not clean_snids:
                        continue
                    s_ph = ",".join("?" for _ in clean_snids)
                    s_row = conn.execute(
                        "SELECT COUNT(DISTINCT bucket_ts_ns) AS c FROM node_telemetry_rollup "
                        f"WHERE granularity = ? AND node_id IN ({s_ph}) "
                        f"AND bucket_ts_ns >= ? AND bucket_ts_ns <= ? AND ({non_empty_pred})",
                        [str(granularity), *clean_snids, int(since_ts_ns), int(until_ts_ns)],
                    ).fetchone()
                    svc_rollup_rows += int(s_row["c"] or 0) if s_row else 0

            highlighted_rows: list[dict[str, Any]] = []
            if non_empty_rows > 0 and thresholds is not None:
                hl_preds: list[str] = []
                hl_params: list[Any] = list(base_params)
                if getattr(thresholds, "include_errors", True):
                    hl_preds.append("COALESCE(error_samples, 0) > 0")
                if getattr(thresholds, "include_retracted", True):
                    hl_preds.append("COALESCE(engine_retracted_delta, 0) > 0")
                hl_preds.append("hbm_peak_pct_max >= ?")
                hl_params.append(float(getattr(thresholds, "hbm_peak_pct", 85.0)))
                hl_preds.append("engine_kv_cache_usage_pct_max >= ?")
                hl_params.append(float(getattr(thresholds, "kv_cache_pct", 80.0)))
                hl_preds.append("card_util_imbalance_pct_max >= ?")
                hl_params.append(float(getattr(thresholds, "card_imbalance_pct", 40.0)))
                if getattr(thresholds, "include_queue_depth", True):
                    hl_preds.append("COALESCE(engine_queue_depth_max, 0) > 0")
                hl_sql = (
                    "SELECT node_id, bucket_ts_ns, error_samples, engine_retracted_delta, "
                    "hbm_peak_pct_max, engine_kv_cache_usage_pct_max, "
                    "card_util_imbalance_pct_max, engine_queue_depth_max "
                    f"FROM node_telemetry_rollup {base_where} AND ({non_empty_pred}) "
                    f"AND ({' OR '.join(hl_preds)}) ORDER BY bucket_ts_ns ASC, node_id ASC"
                )
                highlighted_rows = [dict(r) for r in conn.execute(hl_sql, hl_params).fetchall()]

        return {
            "non_empty_rows": non_empty_rows,
            "pruned_empty_rows": pruned_empty_rows,
            "service_rollup_rows": svc_rollup_rows,
            "highlighted_rows": highlighted_rows,
        }

    @staticmethod
    def _group_windows_by_node(
        ids: Sequence[str],
        windows: Iterable[tuple[Any, ...]],
    ) -> dict[str, list[tuple[int, int]]]:
        """Normalize (start, end) or (start, end, node_id) windows into merged per-node intervals."""
        id_set = set(ids)
        per_node: dict[str, list[tuple[int, int]]] = {nid: [] for nid in ids}
        global_wins: list[tuple[int, int]] = []
        for win in windows:
            if len(win) < 2:
                continue
            s, e = int(win[0]), int(win[1])
            if e < s:
                continue
            wnid = str(win[2]).strip() if len(win) >= 3 and win[2] is not None else ""
            if not wnid:
                global_wins.append((s, e))
            elif wnid in id_set:
                per_node[wnid].append((s, e))
        merged_by_node: dict[str, list[tuple[int, int]]] = {}
        for nid in ids:
            combined = sorted(per_node[nid] + global_wins)
            if not combined:
                continue
            merged: list[tuple[int, int]] = []
            for s, e in combined:
                if not merged or s > merged[-1][1]:
                    merged.append((s, e))
                else:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            merged_by_node[nid] = merged
        return merged_by_node

    def query_raw_rows_in_windows(
        self,
        *,
        node_ids: Iterable[str],
        windows: Iterable[tuple[Any, ...]],
        max_rows: int = 200_000,
    ) -> list[dict[str, Any]]:
        """Return deduplicated raw 5s telemetry dicts falling inside node-scoped or global highlight windows."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return []
        merged_by_node = self._group_windows_by_node(ids, windows)
        if not merged_by_node:
            return []
        cap = max(1, int(max_rows))
        out: list[dict[str, Any]] = []
        with self._connect() as conn:
            for nid in sorted(merged_by_node):
                for start_ns, end_ns in merged_by_node[nid]:
                    remaining = cap - len(out)
                    if remaining <= 0:
                        break
                    sql = (
                        "SELECT * FROM node_telemetry_raw "
                        "WHERE node_id = ? AND ts_ns >= ? AND ts_ns <= ? "
                        "ORDER BY ts_ns ASC LIMIT ?"
                    )
                    for row in conn.execute(sql, (nid, start_ns, end_ns, remaining)).fetchall():
                        d = dict(row)
                        d["cards"] = _safe_json_loads(d.pop("cards_json", "[]"), [])
                        out.append(d)
                if len(out) >= cap:
                    break
        out.sort(key=lambda r: (int(r["ts_ns"]), str(r["node_id"])))
        return out

    def count_raw_rows_in_windows(
        self,
        *,
        node_ids: Iterable[str],
        windows: Iterable[tuple[Any, ...]],
        max_rows: int = 200_000,
    ) -> int:
        """Count raw 5s telemetry rows in node-scoped or global highlight windows without fetching payloads."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return 0
        merged_by_node = self._group_windows_by_node(ids, windows)
        if not merged_by_node:
            return 0
        cap = max(1, int(max_rows))
        total = 0
        with self._connect() as conn:
            for nid in sorted(merged_by_node):
                for start_ns, end_ns in merged_by_node[nid]:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM node_telemetry_raw "
                        "WHERE node_id = ? AND ts_ns >= ? AND ts_ns <= ?",
                        (nid, start_ns, end_ns),
                    ).fetchone()
                    total += int(row["cnt"] or 0) if row is not None else 0
                    if total >= cap:
                        return cap
        return total

    def query_event_timestamps_for_export(
        self,
        *,
        node_ids: Iterable[str],
        since_ts_ns: int,
        until_ts_ns: int,
        limit: int = 20_000,
    ) -> tuple[int, list[tuple[int, str, str]]]:
        """Lightweight count + high-severity event timestamps (with node_id) for preview."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return 0, []
        cap = max(1, int(limit))
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            cnt_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM observability_events "
                f"WHERE (node_id IN ({placeholders}) OR node_id = '') "
                "AND ts_ns >= ? AND ts_ns <= ?",
                [*ids, int(since_ts_ns), int(until_ts_ns)],
            ).fetchone()
            total = min(cap, int(cnt_row["cnt"] or 0) if cnt_row is not None else 0)
            if total == 0:
                return 0, []
            rows = conn.execute(
                f"SELECT ts_ns, severity, node_id FROM observability_events "
                f"WHERE (node_id IN ({placeholders}) OR node_id = '') "
                "AND ts_ns >= ? AND ts_ns <= ? "
                "AND LOWER(severity) IN ('warn', 'warning', 'critical', 'error') "
                "ORDER BY ts_ns ASC LIMIT ?",
                [*ids, int(since_ts_ns), int(until_ts_ns), cap],
            ).fetchall()
            return total, [
                (int(r["ts_ns"]), str(r["severity"] or "").lower(), str(r["node_id"] or ""))
                for r in rows
            ]

    def query_events_for_export(
        self,
        *,
        node_ids: Iterable[str],
        since_ts_ns: int,
        until_ts_ns: int,
        limit: int = 20_000,
    ) -> list[dict[str, Any]]:
        """Return observability events for selected nodes (or cluster-wide empty node_id)."""
        ids = [str(n).strip() for n in node_ids if str(n).strip()]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql = (
            "SELECT * FROM observability_events "
            f"WHERE (node_id IN ({placeholders}) OR node_id = '') "
            "AND ts_ns >= ? AND ts_ns <= ? "
            "ORDER BY ts_ns ASC LIMIT ?"
        )
        params: list[Any] = [*ids, int(since_ts_ns), int(until_ts_ns), max(1, int(limit))]
        with self._connect() as conn:
            out: list[dict[str, Any]] = []
            for row in conn.execute(sql, params).fetchall():
                d = dict(row)
                d["detail"] = _safe_json_loads(d.pop("detail_json", "{}"), {})
                out.append(d)
            return out
