"""Physically isolated read-only mirror.db store for imported offline fleet snapshots."""

from __future__ import annotations

import itertools
import json
import os
import shutil
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from inferbench.adapters.storage._mirror_ro_pool import MirrorReadOnlyConnPool
from inferbench.adapters.storage.offline_snapshot_diff import compute_snapshot_diff
from inferbench.domain.fleet_snapshot import ns_to_iso
from inferbench.ports.fleet_snapshot import OfflineSnapshotNotFoundError

INSTANCE_METRICS_SORT_WHITELIST: frozenset[str] = frozenset(
    {
        "hbm_pct_peak", "input_tok_s_avg", "output_tok_s_avg", "output_tok_s_peak",
        "output_tok_s_per_gpu_avg", "spec_accept_rate", "ttft_p95_ms", "tpot_p95_ms",
        "engine_ttft_win_p95_ms", "engine_tpot_win_p95_ms",
        "engine_ttft_win_avg_ms", "engine_tpot_win_avg_ms", "generation_tokens_total",
        "kv_cache_pct_peak", "retracted_delta",
    }
)

_NS_PER_SEC = 1_000_000_000
_NS_PER_MIN = 60 * _NS_PER_SEC
_NS_PER_15M = 15 * _NS_PER_MIN
_WINDOW_SEC_MAP = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "1d": 24 * 3600,
    "7d": 7 * 86400,
    "14d": 14 * 86400,
    "30d": 30 * 86400,
    "90d": 90 * 86400,
}

_MIRROR_TABLES_DDL = """
CREATE TABLE mirror_meta (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
CREATE TABLE mirror_nodes (node_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
CREATE TABLE mirror_node_runtime_snapshot (node_id TEXT PRIMARY KEY, ts_ns INTEGER NOT NULL DEFAULT 0, payload_json TEXT NOT NULL);
CREATE TABLE mirror_services (service_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
CREATE TABLE mirror_service_members (service_id TEXT NOT NULL, node_id TEXT NOT NULL, instance_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT 'unified', payload_json TEXT NOT NULL, PRIMARY KEY (service_id, node_id, instance_id, role));
CREATE TABLE mirror_node_topologies (node_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
CREATE TABLE mirror_topology_revisions (revision_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, revision_no INTEGER NOT NULL, payload_json TEXT NOT NULL);
CREATE TABLE mirror_topology_changes (event_id TEXT PRIMARY KEY, ts TEXT NOT NULL, node_id TEXT NOT NULL, payload_json TEXT NOT NULL);
CREATE TABLE mirror_global_topology (id INTEGER PRIMARY KEY CHECK (id = 1), payload_json TEXT NOT NULL);
CREATE TABLE mirror_telemetry_rollup (granularity TEXT NOT NULL, node_id TEXT NOT NULL, bucket_ts_ns INTEGER NOT NULL, sample_count INTEGER NOT NULL DEFAULT 0, hbm_peak_pct_avg REAL, hbm_peak_pct_max REAL, hbm_peak_pct_min REAL, hbm_used_gib_avg REAL, hbm_used_gib_max REAL, card_util_avg_pct_avg REAL, card_util_avg_pct_max REAL, card_util_imbalance_pct_max REAL, card_temp_max_c_max REAL, card_power_total_w_avg REAL, card_power_total_w_max REAL, host_ram_pct_avg REAL, host_ram_pct_max REAL, cpu_util_pct_avg REAL, cpu_util_pct_max REAL, engine_kv_cache_usage_pct_avg REAL, engine_kv_cache_usage_pct_max REAL, engine_cache_hit_rate_avg REAL, engine_queue_depth_max INTEGER, engine_running_requests_avg REAL, engine_running_requests_max REAL, engine_retracted_delta INTEGER NOT NULL DEFAULT 0, error_samples INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (granularity, node_id, bucket_ts_ns)) WITHOUT ROWID;
CREATE TABLE mirror_telemetry_raw (node_id TEXT NOT NULL, ts_ns INTEGER NOT NULL, vendor TEXT NOT NULL DEFAULT 'hygon', source_mode TEXT NOT NULL DEFAULT 'idle', run_id TEXT, hbm_used_gib REAL, hbm_total_gib REAL, hbm_peak_pct REAL, card_util_avg_pct REAL, card_util_imbalance_pct REAL, card_temp_max_c REAL, card_power_total_w REAL, host_ram_pct REAL, cpu_util_pct REAL, engine_retracted_total INTEGER, engine_cache_hit_rate REAL, engine_queue_depth INTEGER, engine_running_requests INTEGER, engine_kv_cache_usage_pct REAL, engine_queue_time_avg_ms REAL, engine_prefill_time_avg_ms REAL, engine_decode_time_avg_ms REAL, engine_hicache_host_used_tokens INTEGER, engine_hicache_load_back_tokens_total INTEGER, collector_status TEXT NOT NULL DEFAULT 'ok', cards_json TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (node_id, ts_ns));
CREATE TABLE mirror_service_telemetry_rollup (granularity TEXT NOT NULL, service_id TEXT NOT NULL, bucket_ts_ns INTEGER NOT NULL, sample_count INTEGER NOT NULL DEFAULT 0, member_node_count INTEGER NOT NULL DEFAULT 0, allocated_card_count INTEGER NOT NULL DEFAULT 0, attribution_basis TEXT NOT NULL DEFAULT 'whole_member_nodes', hbm_peak_pct_avg REAL, hbm_peak_pct_max REAL, card_util_avg_pct_avg REAL, card_util_avg_pct_max REAL, engine_kv_cache_usage_pct_avg REAL, engine_kv_cache_usage_pct_max REAL, engine_cache_hit_rate_avg REAL, engine_running_requests_avg REAL, engine_running_requests_max REAL, engine_queue_depth_max INTEGER, engine_retracted_delta INTEGER NOT NULL DEFAULT 0, error_samples INTEGER NOT NULL DEFAULT 0, role_breakdown_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (granularity, service_id, bucket_ts_ns)) WITHOUT ROWID;
CREATE TABLE mirror_service_telemetry_snapshot (service_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
CREATE TABLE mirror_highlight_windows (window_id TEXT PRIMARY KEY, start_ts_ns INTEGER NOT NULL, end_ts_ns INTEGER NOT NULL, payload_json TEXT NOT NULL);
CREATE TABLE mirror_observability_events (event_id TEXT PRIMARY KEY, ts_ns INTEGER NOT NULL, severity TEXT NOT NULL DEFAULT 'info', node_id TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL);
CREATE TABLE mirror_linked_experiments (record_key TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL);
CREATE TABLE mirror_studies (study_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', topology_mode TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', bundle_json TEXT NOT NULL, scorecard_json TEXT);
CREATE TABLE mirror_instance_metrics_summary (
    service_id TEXT NOT NULL DEFAULT '',
    service_name TEXT NOT NULL DEFAULT '',
    instance_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    model TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT '',
    card_count INTEGER NOT NULL DEFAULT 0,
    card_ownership TEXT NOT NULL DEFAULT 'node_fallback',
    window_start_ns INTEGER NOT NULL DEFAULT 0,
    window_end_ns INTEGER NOT NULL DEFAULT 0,
    prompt_tokens_total INTEGER,
    generation_tokens_total INTEGER,
    cached_tokens_total INTEGER,
    total_tokens_total INTEGER,
    input_tok_s_avg REAL,
    input_tok_s_peak REAL,
    output_tok_s_avg REAL,
    output_tok_s_peak REAL,
    output_tok_s_per_gpu_avg REAL,
    goodput_tok_s_per_gpu_avg REAL,
    spec_accept_rate REAL,
    hbm_used_gib_peak REAL,
    hbm_pct_avg REAL,
    hbm_pct_peak REAL,
    kv_cache_pct_peak REAL,
    ttft_p50_ms REAL,
    ttft_p95_ms REAL,
    tpot_p95_ms REAL,
    engine_ttft_win_p95_ms REAL,
    engine_tpot_win_p95_ms REAL,
    engine_ttft_win_avg_ms REAL,
    engine_tpot_win_avg_ms REAL,
    engine_prefill_time_avg_ms REAL,
    engine_decode_time_avg_ms REAL,
    retracted_delta INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (service_id, instance_id, node_id, role)
);
CREATE TABLE mirror_instance_metrics_series (
    instance_id TEXT NOT NULL,
    ts_ns INTEGER NOT NULL,
    service_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    output_tok_s REAL,
    output_tok_s_per_gpu REAL,
    ttft_p95_ms REAL,
    tpot_p95_ms REAL,
    engine_ttft_win_p95_ms REAL,
    engine_tpot_win_p95_ms REAL,
    engine_ttft_win_avg_ms REAL,
    engine_tpot_win_avg_ms REAL,
    inst_hbm_peak_pct REAL,
    engine_kv_cache_usage_pct REAL,
    PRIMARY KEY (instance_id, ts_ns, service_id, node_id, role)
) WITHOUT ROWID;
"""

_MIRROR_INDEXES_DDL = """
CREATE INDEX idx_m_events_ts ON mirror_observability_events(ts_ns DESC);
CREATE INDEX idx_m_events_node_ts ON mirror_observability_events(node_id, ts_ns DESC);
CREATE INDEX idx_m_topo_chg_ts ON mirror_topology_changes(ts DESC);
CREATE INDEX idx_m_topo_chg_node_ts ON mirror_topology_changes(node_id, ts DESC);
CREATE INDEX idx_m_inst_metrics_service ON mirror_instance_metrics_summary(service_id, role);
CREATE INDEX idx_m_inst_metrics_out_tps ON mirror_instance_metrics_summary(output_tok_s_avg DESC, instance_id ASC);
CREATE INDEX idx_m_inst_metrics_hbm_peak ON mirror_instance_metrics_summary(hbm_pct_peak DESC, instance_id ASC);
"""

_MIRROR_DDL = _MIRROR_TABLES_DDL + "\n" + _MIRROR_INDEXES_DDL

_T = TypeVar("_T")
_INSERT_BATCH_SIZE = 5000


def _iter_batches(items: Iterable[_T], batch_size: int = _INSERT_BATCH_SIZE) -> Iterator[list[_T]]:
    it = iter(items)
    while True:
        batch = list(itertools.islice(it, batch_size))
        if not batch:
            break
        yield batch


def _jloads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def _jdumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _downsample(rows: Sequence[_T], limit: int) -> list[_T]:
    cap = max(1, int(limit))
    n = len(rows)
    if n <= cap:
        return list(rows)
    if cap == 1:
        return [rows[-1]]
    step = (n - 1) / (cap - 1)
    return [rows[int(round(i * step))] for i in range(cap)]


class SqliteOfflineSnapshotStore:
    """Catalog in control-plane DB + isolated per-snapshot read-only SQLite mirrors."""

    def __init__(self, *, catalog_db_path: Path | str, state_dir: Path | str) -> None:
        self._catalog_db = Path(catalog_db_path)
        self._state_dir = Path(state_dir).resolve()
        self._mirrors_root = (self._state_dir / "offline_snapshots").resolve()
        self._mirrors_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._meta_cache: dict[str, dict[str, Any]] = {}
        self._ro_pool = MirrorReadOnlyConnPool()

    @property
    def mirrors_root(self) -> Path:
        return self._mirrors_root

    def close(self) -> None:
        self._ro_pool.close_all()

    @contextmanager
    def _catalog_conn(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._catalog_db), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            if write:
                with conn:
                    yield conn
            else:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _mirror_ro_conn(self, snapshot_id: str) -> Iterator[tuple[sqlite3.Connection, dict[str, Any]]]:
        meta = self.get_snapshot(snapshot_id)
        db_path = (self._state_dir / str(meta["db_relpath"])).resolve()
        if not db_path.is_relative_to(self._mirrors_root) or not db_path.is_file():
            with self._lock:
                self._meta_cache.pop(snapshot_id, None)
            self._ro_pool.evict(snapshot_id)
            raise OfflineSnapshotNotFoundError(f"Offline snapshot mirror DB missing: {snapshot_id}")
        with self._ro_pool.acquire(snapshot_id, db_path) as conn:
            yield conn, meta

    @staticmethod
    def _query_sampled_rows(
        conn: sqlite3.Connection,
        *,
        table: str,
        where_sql: str,
        order_col: str,
        params: Sequence[Any],
        limit: int,
    ) -> tuple[int, list[sqlite3.Row]]:
        """Stream-sample at most `limit` uniformly spaced rows in O(limit) memory without temp windowing."""
        cnt_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table} WHERE {where_sql}", params).fetchone()
        total = int(cnt_row["cnt"] or 0) if cnt_row is not None else 0
        if total == 0:
            return 0, []
        cap = max(1, int(limit))
        if total <= cap:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {where_sql} ORDER BY {order_col} ASC",
                params,
            ).fetchall()
            return total, list(rows)
        if cap == 1:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {where_sql} ORDER BY {order_col} DESC LIMIT 1",
                params,
            ).fetchall()
            return total, list(rows)
        step = (total - 1) / (cap - 1)
        targets = [int(round(i * step)) for i in range(cap)]
        sampled: list[sqlite3.Row] = []
        t_idx = 0
        n_targets = len(targets)
        next_target = targets[0]
        cur = conn.execute(
            f"SELECT * FROM {table} WHERE {where_sql} ORDER BY {order_col} ASC",
            params,
        )
        try:
            row_idx = 0
            while t_idx < n_targets:
                chunk = cur.fetchmany(1024)
                if not chunk:
                    break
                for row in chunk:
                    if row_idx == next_target:
                        sampled.append(row)
                        t_idx += 1
                        while t_idx < n_targets and targets[t_idx] == row_idx:
                            sampled.append(row)
                            t_idx += 1
                        if t_idx >= n_targets:
                            break
                        next_target = targets[t_idx]
                    row_idx += 1
        finally:
            cur.close()
        return total, sampled

    def _row_to_meta(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        stats = _jloads(row["stats_json"], {})
        sid = str(row["snapshot_id"])
        display_name = str(row["display_name"])
        captured_at = str(row["captured_at"])
        raw_cov = stats.get("metrics_coverage") if isinstance(stats, Mapping) else None
        if not isinstance(raw_cov, Mapping) and isinstance(stats, Mapping):
            sub_summary = stats.get("summary")
            if isinstance(sub_summary, Mapping) and isinstance(sub_summary.get("metrics_coverage"), Mapping):
                raw_cov = sub_summary.get("metrics_coverage")
        return {
            "snapshot_id": sid,
            "batch_id": sid,
            "display_name": display_name,
            "bundle_label": display_name,
            "source_cluster": str(row["source_cluster"]),
            "source_cluster_id": str(row["source_cluster"]),
            "captured_at": captured_at,
            "source_generated_at": captured_at,
            "snapshot_at": captured_at,
            "window_start_ns": int(row["window_start_ns"]),
            "window_end_ns": int(row["window_end_ns"]),
            "window_start": ns_to_iso(int(row["window_start_ns"])),
            "window_end": ns_to_iso(int(row["window_end_ns"])),
            "data_min_ts_ns": int(row["data_min_ts_ns"]),
            "data_max_ts_ns": int(row["data_max_ts_ns"]),
            "data_min_at": ns_to_iso(int(row["data_min_ts_ns"])),
            "data_max_at": ns_to_iso(int(row["data_max_ts_ns"])),
            "sensitivity_mode": str(row["sensitivity_mode"]),
            "contains_real_ips": bool(int(row["contains_real_ips"])),
            "filter_summary": _jloads(row["filter_summary_json"], {}),
            "stats": stats,
            "summary": stats,
            "counts": stats,
            "metrics_coverage": dict(raw_cov) if isinstance(raw_cov, Mapping) else None,
            "archive_sha256": str(row["archive_sha256"]),
            "source_filename": str(row["source_filename"]),
            "filename": str(row["source_filename"]),
            "db_relpath": str(row["db_relpath"]),
            "artifact_dir": str((self._state_dir / str(row["db_relpath"])).resolve().parent),
            "size_bytes": int(row["size_bytes"]),
            "imported_by": str(row["imported_by"]),
            "imported_at": str(row["imported_at"]),
            "notes": str(row["notes"]),
            "schema_version": str(row["schema_version"]) if "schema_version" in keys else "inferbench.mirror.v2",
            "profile": str(row["profile"]) if "profile" in keys else "standard",
            "source_export_id": str(row["source_export_id"]) if "source_export_id" in keys else "",
            "domains": _jloads(row["domains_json"], []) if "domains_json" in keys else [],
            "warnings": _jloads(row["warnings_json"], []) if "warnings_json" in keys else [],
            "is_active": bool(int(row["is_active"])) if "is_active" in keys else False,
            "owner": str(row["role_owner"]) if "role_owner" in keys else str(row["imported_by"]),
            "data_scope": "offline_snapshot",
            "readonly": True,
        }

    def _wrap(self, snapshot_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"data_scope": "offline_snapshot", "snapshot_id": snapshot_id, "readonly": True, **dict(payload)}

    # --- Catalog CRUD ---

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._catalog_conn() as conn:
            rows = conn.execute("SELECT * FROM offline_snapshots ORDER BY imported_at DESC").fetchall()
            items = [self._row_to_meta(r) for r in rows]
        with self._lock:
            self._meta_cache = {m["snapshot_id"]: dict(m) for m in items}
        return items

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            cached = self._meta_cache.get(snapshot_id)
            if cached is not None:
                return dict(cached)
        with self._catalog_conn() as conn:
            row = conn.execute("SELECT * FROM offline_snapshots WHERE snapshot_id = ?", (snapshot_id,)).fetchone()
            if row is None:
                raise OfflineSnapshotNotFoundError(f"Offline snapshot not found: {snapshot_id}")
            meta = self._row_to_meta(row)
        with self._lock:
            self._meta_cache[snapshot_id] = dict(meta)
        return meta

    def find_by_archive_sha256(self, archive_sha256: str) -> dict[str, Any] | None:
        with self._catalog_conn() as conn:
            row = conn.execute(
                "SELECT * FROM offline_snapshots WHERE archive_sha256 = ? ORDER BY imported_at DESC LIMIT 1",
                (archive_sha256,),
            ).fetchone()
            return self._row_to_meta(row) if row is not None else None

    def get_active_snapshot(self) -> dict[str, Any] | None:
        with self._catalog_conn() as conn:
            row = conn.execute("SELECT * FROM offline_snapshots WHERE is_active = 1 LIMIT 1").fetchone()
            return self._row_to_meta(row) if row is not None else None

    def snapshot_dir(self, snapshot_id: str) -> Path:
        meta = self.get_snapshot(snapshot_id)
        return (self._state_dir / str(meta["db_relpath"])).resolve().parent

    def set_active_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        self.get_snapshot(snapshot_id)
        with self._lock, self._catalog_conn(write=True) as conn:
            conn.execute("UPDATE offline_snapshots SET is_active = 0 WHERE is_active = 1")
            conn.execute("UPDATE offline_snapshots SET is_active = 1 WHERE snapshot_id = ?", (snapshot_id,))
            self._meta_cache.pop(snapshot_id, None)
        return self.get_snapshot(snapshot_id)

    def query_instance_metrics(
        self,
        snapshot_id: str,
        *,
        service_id: str | None = None,
        node_id: str | None = None,
        role: str | None = None,
        q: str | None = None,
        sort: str = "hbm_pct_peak:desc",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        if page_size < 1 or page_size > 200:
            raise ValueError("page_size must be between 1 and 200")
        safe_page = max(1, int(page))
        sort_raw = str(sort or "hbm_pct_peak:desc").strip()
        col, direction = sort_raw.split(":", 1) if ":" in sort_raw else (sort_raw, "desc")
        col = col.strip()
        direction = direction.strip().lower()
        if col not in INSTANCE_METRICS_SORT_WHITELIST or direction not in ("asc", "desc"):
            raise ValueError(f"Invalid sort specification: {sort_raw}")
        dir_sql = "ASC" if direction == "asc" else "DESC"
        clauses = ["1 = 1"]
        params: list[Any] = []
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
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            summary_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(mirror_instance_metrics_summary)").fetchall()
            }
            if col == "ttft_p95_ms":
                sort_expr = (
                    "COALESCE(ttft_p95_ms, engine_ttft_win_p95_ms, engine_ttft_win_avg_ms)"
                    if "engine_ttft_win_p95_ms" in summary_cols
                    else "COALESCE(ttft_p95_ms, engine_ttft_win_avg_ms)"
                )
            elif col == "tpot_p95_ms":
                sort_expr = (
                    "COALESCE(tpot_p95_ms, engine_tpot_win_p95_ms, engine_tpot_win_avg_ms)"
                    if "engine_tpot_win_p95_ms" in summary_cols
                    else "COALESCE(tpot_p95_ms, engine_tpot_win_avg_ms)"
                )
            elif col not in summary_cols:
                sort_expr = "NULL"
            else:
                sort_expr = col
            if dir_sql == "DESC":
                order_sql = f"{sort_expr} DESC, instance_id ASC"
            else:
                order_sql = f"{sort_expr} ASC NULLS LAST, instance_id ASC"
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
            "batch_id": snapshot_id,
            "page": safe_page,
            "page_size": page_size,
            "total": total,
            "sort": f"{col}:{direction}",
            "items": [dict(r) for r in rows],
        }

    def query_instance_series(
        self,
        snapshot_id: str,
        instance_id: str,
        *,
        service_id: str | None = None,
        node_id: str | None = None,
        role: str | None = None,
        from_ns: int | None = None,
        to_ns: int | None = None,
        max_points: int = 300,
    ) -> dict[str, Any]:
        clean_inst = str(instance_id or "").strip()
        if not clean_inst:
            raise ValueError("instance_id must not be blank")
        if from_ns is not None and to_ns is not None and int(from_ns) > int(to_ns):
            raise ValueError("from_ns must be <= to_ns")
        instance_id = clean_inst
        from inferbench.adapters.export.cluster_metrics_io import (
            _project_series_point,
            downsample_instance_series_stream,
            query_series_from_wide_gz,
        )

        with self._mirror_ro_conn(snapshot_id) as (conn, meta):
            manifest_row = conn.execute("SELECT value_json FROM mirror_meta WHERE key = 'manifest'").fetchone()
            manifest_doc = _jloads(manifest_row["value_json"], {}) if manifest_row else {}
            has_series_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mirror_instance_metrics_series'"
                ).fetchone()
                is not None
            )
            if has_series_tbl:
                series_populated = bool(manifest_doc.get("has_wide_series")) or (
                    conn.execute("SELECT 1 FROM mirror_instance_metrics_series LIMIT 1").fetchone() is not None
                )
                if series_populated:
                    clauses = ["instance_id = ?"]
                    params: list[Any] = [instance_id]
                    if from_ns is not None:
                        clauses.append("ts_ns >= ?")
                        params.append(int(from_ns))
                    if to_ns is not None:
                        clauses.append("ts_ns <= ?")
                        params.append(int(to_ns))
                    if service_id:
                        clauses.append("service_id = ?")
                        params.append(service_id)
                    if node_id:
                        clauses.append("node_id = ?")
                        params.append(node_id)
                    if role:
                        clauses.append("role = ?")
                        params.append(role)
                    cap = max(1, min(1000, int(max_points)))
                    where_sql = " AND ".join(clauses)
                    stats_row = conn.execute(
                        f"SELECT COUNT(*) AS cnt, MIN(ts_ns) AS t_min, MAX(ts_ns) AS t_max "
                        f"FROM mirror_instance_metrics_series WHERE {where_sql}",
                        tuple(params),
                    ).fetchone()
                    total_pts = int(stats_row["cnt"] or 0) if stats_row is not None else 0
                    if total_pts == 0:
                        points: list[dict[str, Any]] = []
                    else:
                        sql = (
                            "SELECT ts_ns, output_tok_s, output_tok_s_per_gpu, ttft_p95_ms, tpot_p95_ms, "
                            "engine_ttft_win_p95_ms, engine_tpot_win_p95_ms, engine_ttft_win_avg_ms, "
                            "engine_tpot_win_avg_ms, inst_hbm_peak_pct, engine_kv_cache_usage_pct "
                            f"FROM mirror_instance_metrics_series WHERE {where_sql} ORDER BY ts_ns ASC"
                        )
                        if total_pts <= cap:
                            rows = conn.execute(sql, tuple(params)).fetchall()
                            points = [_project_series_point(dict(r)) for r in rows]
                        else:
                            t_min = int(stats_row["t_min"] or 0)
                            t_max = int(stats_row["t_max"] or 0)
                            cur = conn.execute(sql, tuple(params))

                            def _stream_rows() -> Iterator[Mapping[str, Any]]:
                                try:
                                    while True:
                                        chunk = cur.fetchmany(2048)
                                        if not chunk:
                                            break
                                        for row in chunk:
                                            yield dict(row)
                                finally:
                                    cur.close()

                            points = downsample_instance_series_stream(
                                _stream_rows(), t_min=t_min, t_max=t_max, max_points=cap
                            )
                    return {
                        "batch_id": snapshot_id,
                        "instance_id": instance_id,
                        "service_id": service_id,
                        "node_id": node_id,
                        "role": role,
                        "series_available": True,
                        "unavailable_reason": None,
                        "count": len(points),
                        "points": points,
                    }

        db_path = (self._state_dir / str(meta["db_relpath"])).resolve()
        snap_dir = db_path.parent
        candidates = [
            snap_dir / "metrics" / "instance_metrics_wide.jsonl.gz",
            snap_dir / "instance_metrics_wide.jsonl.gz",
        ]
        wide_gz = next((p for p in candidates if p.is_file()), None)
        if wide_gz is not None:
            points = query_series_from_wide_gz(
                wide_gz,
                instance_id=instance_id,
                service_id=service_id,
                node_id=node_id,
                role=role,
                from_ns=from_ns,
                to_ns=to_ns,
                max_points=max_points,
            )
            return {
                "batch_id": snapshot_id,
                "instance_id": instance_id,
                "service_id": service_id,
                "node_id": node_id,
                "role": role,
                "series_available": True,
                "unavailable_reason": None,
                "count": len(points),
                "points": points,
            }

        profile_str = str(manifest_doc.get("profile") or meta.get("profile") or "").strip().lower()
        scope_doc = manifest_doc.get("scope") if isinstance(manifest_doc.get("scope"), Mapping) else {}
        if profile_str == "lightweight":
            reason = "lightweight_profile"
        elif isinstance(scope_doc, Mapping) and scope_doc.get("include_instance_wide_table") is False:
            reason = "wide_table_excluded"
        else:
            reason = "wide_artifact_missing"
        return {
            "batch_id": snapshot_id,
            "instance_id": instance_id,
            "service_id": service_id,
            "node_id": node_id,
            "role": role,
            "series_available": False,
            "unavailable_reason": reason,
            "count": 0,
            "points": [],
        }

    def update_snapshot_meta(
        self,
        snapshot_id: str,
        *,
        display_name: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        current = self.get_snapshot(snapshot_id)
        new_name = str(display_name).strip() if display_name is not None and str(display_name).strip() else current["display_name"]
        new_notes = str(notes) if notes is not None else current["notes"]
        with self._lock, self._catalog_conn(write=True) as conn:
            conn.execute(
                "UPDATE offline_snapshots SET display_name = ?, notes = ? WHERE snapshot_id = ?",
                (new_name, new_notes, snapshot_id),
            )
            self._meta_cache.pop(snapshot_id, None)
        return self.get_snapshot(snapshot_id)

    def delete_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        meta = self.get_snapshot(snapshot_id)
        target_dir = (self._mirrors_root / snapshot_id).resolve()
        promoted_id: str | None = None
        current_active_id: str | None = None
        with self._lock, self._catalog_conn(write=True) as conn:
            conn.execute("DELETE FROM offline_snapshots WHERE snapshot_id = ?", (snapshot_id,))
            active_left = conn.execute("SELECT snapshot_id FROM offline_snapshots WHERE is_active = 1 LIMIT 1").fetchone()
            if active_left is not None:
                current_active_id = str(active_left["snapshot_id"])
            else:
                nxt = conn.execute(
                    "SELECT snapshot_id FROM offline_snapshots ORDER BY imported_at DESC, snapshot_id DESC LIMIT 1"
                ).fetchone()
                if nxt is not None:
                    promoted_id = str(nxt["snapshot_id"])
                    current_active_id = promoted_id
                    conn.execute("UPDATE offline_snapshots SET is_active = 1 WHERE snapshot_id = ?", (promoted_id,))
            self._meta_cache.pop(snapshot_id, None)
            if promoted_id is not None:
                self._meta_cache.pop(promoted_id, None)
        self._ro_pool.evict(snapshot_id)
        if target_dir.is_relative_to(self._mirrors_root) and target_dir != self._mirrors_root and target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=False)
        return {
            "deleted": True,
            "snapshot_id": snapshot_id,
            "display_name": meta["display_name"],
            "active_snapshot_id": current_active_id,
            "promoted_snapshot_id": promoted_id,
        }

    # --- Atomic Mirror Creation ---

    def create_snapshot_from_parsed(
        self,
        *,
        snapshot_id: str,
        manifest: Mapping[str, Any],
        archive_sha256: str,
        source_filename: str,
        imported_by: str,
        nodes: Sequence[Mapping[str, Any]],
        runtime_snapshots: Sequence[Mapping[str, Any]],
        services: Sequence[Mapping[str, Any]],
        service_snapshots: Sequence[Mapping[str, Any]],
        node_topologies: Sequence[Mapping[str, Any]],
        topology_revisions: Sequence[Mapping[str, Any]],
        topology_changes: Sequence[Mapping[str, Any]],
        global_topology: Mapping[str, Any],
        rollup_rows: Iterable[Mapping[str, Any]],
        raw_rows: Iterable[Mapping[str, Any]],
        service_rollup_rows: Iterable[Mapping[str, Any]],
        highlight_windows: Sequence[Mapping[str, Any]],
        events: Sequence[Mapping[str, Any]],
        linked_experiments: Sequence[Mapping[str, Any]],
        analysis_summary: Mapping[str, Any],
        instance_metrics_rows: Sequence[Mapping[str, Any]] = (),
        wide_gz_path: Path | None = None,
        studies: Sequence[Mapping[str, Any]] = (),
        make_active: bool = False,
        display_name_override: str = "",
        source_cluster_override: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        from inferbench.adapters.export.cluster_metrics_io import iter_series_tuples_from_wide_gz

        snap_dir = (self._mirrors_root / snapshot_id).resolve()
        if not snap_dir.is_relative_to(self._mirrors_root):
            raise ValueError(f"Unsafe snapshot_id path: {snapshot_id!r}")
        snap_dir.mkdir(parents=True, exist_ok=True)
        tmp_db = snap_dir / "mirror.db.tmp"
        final_db = snap_dir / "mirror.db"
        if tmp_db.exists():
            tmp_db.unlink()

        has_wide = wide_gz_path is not None and Path(wide_gz_path).is_file()
        manifest_to_store = {**dict(manifest), "has_wide_series": has_wide}

        conn = sqlite3.connect(str(tmp_db), timeout=30.0)
        conn_closed = False
        try:
            conn.execute("PRAGMA page_size = 8192;")
            conn.execute("PRAGMA journal_mode = OFF;")
            conn.execute("PRAGMA synchronous = OFF;")
            conn.execute("PRAGMA locking_mode = EXCLUSIVE;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -65536;")
            conn.executescript(_MIRROR_TABLES_DDL)
            with conn:
                conn.executemany(
                    "INSERT INTO mirror_meta(key, value_json) VALUES (?, ?)",
                    [
                        ("manifest", _jdumps(manifest_to_store)),
                        ("analysis_summary", _jdumps(dict(analysis_summary))),
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_nodes(node_id, payload_json) VALUES (?, ?)",
                    [(str(n.get("node_id") or ""), _jdumps(dict(n))) for n in nodes if n.get("node_id")],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_node_runtime_snapshot(node_id, ts_ns, payload_json) VALUES (?, ?, ?)",
                    [
                        (str(r.get("node_id") or ""), int(r.get("ts_ns") or 0), _jdumps(dict(r)))
                        for r in runtime_snapshots
                        if r.get("node_id")
                    ],
                )
                svc_member_rows = []
                for s in services:
                    sid = str(s.get("service_id") or "")
                    if not sid:
                        continue
                    conn.execute(
                        "INSERT OR REPLACE INTO mirror_services(service_id, payload_json) VALUES (?, ?)",
                        (sid, _jdumps(dict(s))),
                    )
                    for m in s.get("members") or ():
                        if isinstance(m, Mapping):
                            svc_member_rows.append(
                                (sid, str(m.get("node_id") or ""), str(m.get("instance_id") or ""), str(m.get("role") or "unified"), _jdumps(dict(m)))
                            )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_service_members(service_id, node_id, instance_id, role, payload_json) VALUES (?, ?, ?, ?, ?)",
                    svc_member_rows,
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_service_telemetry_snapshot(service_id, payload_json) VALUES (?, ?)",
                    [
                        (str(r.get("service_id") or ""), _jdumps(dict(r)))
                        for r in service_snapshots
                        if r.get("service_id")
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_node_topologies(node_id, payload_json) VALUES (?, ?)",
                    [
                        (str(t.get("node_id") or ""), _jdumps(dict(t)))
                        for t in node_topologies
                        if t.get("node_id")
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_topology_revisions(revision_id, node_id, revision_no, payload_json) VALUES (?, ?, ?, ?)",
                    [
                        (str(r.get("revision_id") or f"rev_{idx}"), str(r.get("node_id") or ""), int(r.get("revision_no") or 1), _jdumps(dict(r)))
                        for idx, r in enumerate(topology_revisions)
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_topology_changes(event_id, ts, node_id, payload_json) VALUES (?, ?, ?, ?)",
                    [
                        (str(c.get("event_id") or f"tc_{idx}"), str(c.get("ts") or ""), str(c.get("node_id") or ""), _jdumps(dict(c)))
                        for idx, c in enumerate(topology_changes)
                    ],
                )
                conn.execute(
                    "INSERT INTO mirror_global_topology(id, payload_json) VALUES (1, ?)",
                    (_jdumps(dict(global_topology)),),
                )
                rollup_sql = """INSERT OR REPLACE INTO mirror_telemetry_rollup (
                        granularity, node_id, bucket_ts_ns, sample_count, hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
                        hbm_used_gib_avg, hbm_used_gib_max, card_util_avg_pct_avg, card_util_avg_pct_max, card_util_imbalance_pct_max,
                        card_temp_max_c_max, card_power_total_w_avg, card_power_total_w_max, host_ram_pct_avg, host_ram_pct_max,
                        cpu_util_pct_avg, cpu_util_pct_max, engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
                        engine_cache_hit_rate_avg, engine_queue_depth_max, engine_running_requests_avg, engine_running_requests_max,
                        engine_retracted_delta, error_samples
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
                for batch in _iter_batches(
                    (
                        (
                            str(r.get("granularity") or "15m"), str(r.get("node_id") or ""), int(r.get("bucket_ts_ns") or 0),
                            int(r.get("sample_count") or 0), r.get("hbm_peak_pct_avg"), r.get("hbm_peak_pct_max"),
                            r.get("hbm_peak_pct_min"), r.get("hbm_used_gib_avg"), r.get("hbm_used_gib_max"),
                            r.get("card_util_avg_pct_avg"), r.get("card_util_avg_pct_max"), r.get("card_util_imbalance_pct_max"),
                            r.get("card_temp_max_c_max"), r.get("card_power_total_w_avg"), r.get("card_power_total_w_max"),
                            r.get("host_ram_pct_avg"), r.get("host_ram_pct_max"), r.get("cpu_util_pct_avg"), r.get("cpu_util_pct_max"),
                            r.get("engine_kv_cache_usage_pct_avg"), r.get("engine_kv_cache_usage_pct_max"),
                            r.get("engine_cache_hit_rate_avg"), r.get("engine_queue_depth_max"),
                            r.get("engine_running_requests_avg"), r.get("engine_running_requests_max"),
                            int(r.get("engine_retracted_delta") or 0), int(r.get("error_samples") or 0),
                        )
                        for r in rollup_rows
                        if r.get("node_id")
                    )
                ):
                    conn.executemany(rollup_sql, batch)

                raw_sql = """INSERT OR REPLACE INTO mirror_telemetry_raw (
                        node_id, ts_ns, vendor, source_mode, run_id, hbm_used_gib, hbm_total_gib, hbm_peak_pct,
                        card_util_avg_pct, card_util_imbalance_pct, card_temp_max_c, card_power_total_w, host_ram_pct,
                        cpu_util_pct, engine_retracted_total, engine_cache_hit_rate, engine_queue_depth,
                        engine_running_requests, engine_kv_cache_usage_pct, engine_queue_time_avg_ms,
                        engine_prefill_time_avg_ms, engine_decode_time_avg_ms, engine_hicache_host_used_tokens,
                        engine_hicache_load_back_tokens_total, collector_status, cards_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
                for batch in _iter_batches(
                    (
                        (
                            str(r.get("node_id") or ""), int(r.get("ts_ns") or 0), str(r.get("vendor") or "hygon"),
                            str(r.get("source_mode") or "idle"), r.get("run_id"), r.get("hbm_used_gib"), r.get("hbm_total_gib"),
                            r.get("hbm_peak_pct"), r.get("card_util_avg_pct"), r.get("card_util_imbalance_pct"),
                            r.get("card_temp_max_c"), r.get("card_power_total_w"), r.get("host_ram_pct"), r.get("cpu_util_pct"),
                            r.get("engine_retracted_total"), r.get("engine_cache_hit_rate"), r.get("engine_queue_depth"),
                            r.get("engine_running_requests"), r.get("engine_kv_cache_usage_pct"), r.get("engine_queue_time_avg_ms"),
                            r.get("engine_prefill_time_avg_ms"), r.get("engine_decode_time_avg_ms"),
                            r.get("engine_hicache_host_used_tokens"), r.get("engine_hicache_load_back_tokens_total"),
                            str(r.get("collector_status") or "ok"), _jdumps(r.get("cards") or []),
                        )
                        for r in raw_rows
                        if r.get("node_id")
                    )
                ):
                    conn.executemany(raw_sql, batch)

                svc_rollup_sql = """INSERT OR REPLACE INTO mirror_service_telemetry_rollup (
                        granularity, service_id, bucket_ts_ns, sample_count, member_node_count, allocated_card_count,
                        attribution_basis, hbm_peak_pct_avg, hbm_peak_pct_max, card_util_avg_pct_avg, card_util_avg_pct_max,
                        engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max, engine_cache_hit_rate_avg,
                        engine_running_requests_avg, engine_running_requests_max, engine_queue_depth_max,
                        engine_retracted_delta, error_samples, role_breakdown_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
                for batch in _iter_batches(
                    (
                        (
                            str(r.get("granularity") or "15m"), str(r.get("service_id") or ""), int(r.get("bucket_ts_ns") or 0),
                            int(r.get("sample_count") or 0), int(r.get("member_node_count") or 0),
                            int(r.get("allocated_card_count") or 0), str(r.get("attribution_basis") or "whole_member_nodes"),
                            r.get("hbm_peak_pct_avg"), r.get("hbm_peak_pct_max"), r.get("card_util_avg_pct_avg"),
                            r.get("card_util_avg_pct_max"), r.get("engine_kv_cache_usage_pct_avg"),
                            r.get("engine_kv_cache_usage_pct_max"), r.get("engine_cache_hit_rate_avg"),
                            r.get("engine_running_requests_avg"), r.get("engine_running_requests_max"),
                            r.get("engine_queue_depth_max"), int(r.get("engine_retracted_delta") or 0),
                            int(r.get("error_samples") or 0), _jdumps(r.get("role_breakdown") or {}),
                        )
                        for r in service_rollup_rows
                        if r.get("service_id")
                    )
                ):
                    conn.executemany(svc_rollup_sql, batch)
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_highlight_windows(window_id, start_ts_ns, end_ts_ns, payload_json) VALUES (?, ?, ?, ?)",
                    [
                        (str(w.get("window_id") or f"hw_{idx}"), int(w.get("start_ts_ns") or 0), int(w.get("end_ts_ns") or 0), _jdumps(dict(w)))
                        for idx, w in enumerate(highlight_windows)
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_observability_events(event_id, ts_ns, severity, node_id, payload_json) VALUES (?, ?, ?, ?, ?)",
                    [
                        (str(e.get("event_id") or f"ev_{idx}"), int(e.get("ts_ns") or 0), str(e.get("severity") or "info"), str(e.get("node_id") or ""), _jdumps(dict(e)))
                        for idx, e in enumerate(events)
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO mirror_linked_experiments(record_key, experiment_id, run_id, payload_json) VALUES (?, ?, ?, ?)",
                    [
                        (f"{x.get('experiment_id', '')}:{x.get('run_id', '')}:{idx}", str(x.get("experiment_id") or ""), str(x.get("run_id") or ""), _jdumps(dict(x)))
                        for idx, x in enumerate(linked_experiments)
                    ],
                )
                if studies:
                    conn.executemany(
                        "INSERT OR REPLACE INTO mirror_studies(study_id, name, status, topology_mode, created_at, updated_at, bundle_json, scorecard_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                str((rec.get("study") or {}).get("study_id") or rec.get("study_id") or ""),
                                str((rec.get("study") or {}).get("name") or rec.get("name") or ""),
                                str((rec.get("study") or {}).get("status") or rec.get("status") or ""),
                                str((rec.get("study") or {}).get("topology_mode") or rec.get("topology_mode") or ""),
                                str((rec.get("study") or {}).get("created_at") or ""),
                                str((rec.get("study") or {}).get("updated_at") or ""),
                                _jdumps(dict(rec.get("bundle") or rec)),
                                _jdumps(dict(rec["scorecard"])) if isinstance(rec.get("scorecard"), Mapping) else None,
                            )
                            for rec in studies
                            if (rec.get("study") or {}).get("study_id") or rec.get("study_id")
                        ],
                    )
                if instance_metrics_rows:
                    conn.executemany(
                        """INSERT OR REPLACE INTO mirror_instance_metrics_summary (
                            service_id, service_name, instance_id, node_id, role, model, engine,
                            card_count, card_ownership, window_start_ns, window_end_ns,
                            prompt_tokens_total, generation_tokens_total, cached_tokens_total, total_tokens_total,
                            input_tok_s_avg, input_tok_s_peak, output_tok_s_avg, output_tok_s_peak,
                            output_tok_s_per_gpu_avg, goodput_tok_s_per_gpu_avg, spec_accept_rate,
                            hbm_used_gib_peak, hbm_pct_avg, hbm_pct_peak, kv_cache_pct_peak,
                            ttft_p50_ms, ttft_p95_ms, tpot_p95_ms,
                            engine_ttft_win_p95_ms, engine_tpot_win_p95_ms,
                            engine_ttft_win_avg_ms, engine_tpot_win_avg_ms,
                            engine_prefill_time_avg_ms, engine_decode_time_avg_ms, retracted_delta
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [
                            (
                                str(r.get("service_id", "")), str(r.get("service_name", "")),
                                str(r.get("instance_id", "")), str(r.get("node_id", "")),
                                str(r.get("role") or "unified"), str(r.get("model", "")), str(r.get("engine", "")),
                                int(r.get("card_count") or 0), str(r.get("card_ownership") or "node_fallback"),
                                int(r.get("window_start_ns") or 0), int(r.get("window_end_ns") or 0),
                                r.get("prompt_tokens_total"), r.get("generation_tokens_total"),
                                r.get("cached_tokens_total"), r.get("total_tokens_total"),
                                r.get("input_tok_s_avg"), r.get("input_tok_s_peak"), r.get("output_tok_s_avg"),
                                r.get("output_tok_s_peak"), r.get("output_tok_s_per_gpu_avg"),
                                r.get("goodput_tok_s_per_gpu_avg"), r.get("spec_accept_rate"),
                                r.get("hbm_used_gib_peak"), r.get("hbm_pct_avg"), r.get("hbm_pct_peak"),
                                r.get("kv_cache_pct_peak"), r.get("ttft_p50_ms"), r.get("ttft_p95_ms"),
                                r.get("tpot_p95_ms"),
                                r.get("engine_ttft_win_p95_ms"), r.get("engine_tpot_win_p95_ms"),
                                r.get("engine_ttft_win_avg_ms"), r.get("engine_tpot_win_avg_ms"),
                                r.get("engine_prefill_time_avg_ms"), r.get("engine_decode_time_avg_ms"),
                                int(r.get("retracted_delta") or 0),
                            )
                            for r in instance_metrics_rows
                        ],
                    )
                if has_wide and wide_gz_path is not None:
                    series_sql = """INSERT OR REPLACE INTO mirror_instance_metrics_series (
                        instance_id, service_id, node_id, role, ts_ns,
                        output_tok_s, output_tok_s_per_gpu,
                        ttft_p95_ms, engine_ttft_win_p95_ms, engine_ttft_win_avg_ms,
                        tpot_p95_ms, engine_tpot_win_p95_ms, engine_tpot_win_avg_ms,
                        inst_hbm_peak_pct, engine_kv_cache_usage_pct
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
                    for batch in _iter_batches(iter_series_tuples_from_wide_gz(Path(wide_gz_path))):
                        conn.executemany(series_sql, batch)

            conn.executescript(_MIRROR_INDEXES_DDL)
            conn.execute("ANALYZE;")
            conn.commit()
            conn.execute("PRAGMA locking_mode = NORMAL;")
            conn.execute("SELECT 1 FROM mirror_meta LIMIT 1;").fetchall()
            conn.close()
            conn_closed = True
        except Exception:
            if not conn_closed:
                conn.close()
                conn_closed = True
            shutil.rmtree(snap_dir, ignore_errors=True)
            raise
        finally:
            if not conn_closed:
                conn.close()

        fd = os.open(str(tmp_db), os.O_RDWR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_db, final_db)
        self._ro_pool.evict(snapshot_id)
        try:
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            dir_fd = os.open(str(snap_dir), dir_flags)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        size_bytes = final_db.stat().st_size
        db_relpath = final_db.relative_to(self._state_dir).as_posix()
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        source_cluster = (source_cluster_override or str(manifest.get("source_cluster") or "production")).strip()
        display_name = (
            display_name_override
            or str(manifest.get("display_name") or "").strip()
            or f"{source_cluster} · {str(manifest.get('generated_at') or now_iso)[:10]}"
        )
        counts = dict(manifest.get("counts") or {})
        stats: dict[str, Any] = {
            **counts,
            "summary": dict(analysis_summary),
        }
        if isinstance(analysis_summary.get("metrics_coverage"), Mapping):
            stats["metrics_coverage"] = dict(analysis_summary["metrics_coverage"])
        elif isinstance(manifest.get("metrics_coverage"), Mapping):
            stats["metrics_coverage"] = dict(manifest["metrics_coverage"])
        with self._lock, self._catalog_conn(write=True) as cconn:
            if make_active:
                cconn.execute("UPDATE offline_snapshots SET is_active = 0 WHERE is_active = 1")
            cconn.execute(
                """INSERT INTO offline_snapshots (
                    snapshot_id, display_name, source_cluster, captured_at,
                    window_start_ns, window_end_ns, data_min_ts_ns, data_max_ts_ns,
                    sensitivity_mode, contains_real_ips, filter_summary_json, stats_json,
                    archive_sha256, source_filename, db_relpath, size_bytes,
                    imported_by, imported_at, notes,
                    schema_version, profile, source_export_id, domains_json, warnings_json, is_active, role_owner
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    snapshot_id, display_name, source_cluster, str(manifest.get("generated_at") or ""),
                    int(manifest.get("window_start_ns") or 0), int(manifest.get("window_end_ns") or 0),
                    int(manifest.get("data_min_ts_ns") or 0), int(manifest.get("data_max_ts_ns") or 0),
                    str(manifest.get("sensitivity_mode") or "internal_raw"),
                    1 if manifest.get("contains_real_ips", True) else 0,
                    _jdumps(manifest.get("filter_stats") or {}),
                    _jdumps(stats), archive_sha256, source_filename, db_relpath, size_bytes,
                    imported_by, now_iso, notes,
                    str(manifest.get("schema_version") or "inferbench.mirror.v2"),
                    str(manifest.get("profile") or "standard"),
                    str(manifest.get("source_export_id") or manifest.get("export_id") or ""),
                    _jdumps(manifest.get("domains") or []),
                    _jdumps(manifest.get("warnings") or []),
                    1 if make_active else 0,
                    str(imported_by or ""),
                ),
            )
        return self.get_snapshot(snapshot_id)

    # --- Read-Only Query APIs (Anchor timeline to snapshot data_max_ts_ns!) ---

    def _resolve_anchor_bounds(
        self,
        meta: Mapping[str, Any],
        window: str,
        since_ts_ns: int | None,
        until_ts_ns: int | None,
    ) -> tuple[int, int]:
        d_min = int(meta.get("data_min_ts_ns") or 0)
        d_max = int(meta.get("data_max_ts_ns") or 0)
        w_start = int(meta.get("window_start_ns") or d_min)
        w_end = int(meta.get("window_end_ns") or d_max)
        eff_until = int(until_ts_ns) if until_ts_ns is not None else (d_max or w_end)
        if since_ts_ns is not None:
            return int(since_ts_ns), eff_until
        key = str(window or "all").strip().lower()
        if key == "all" or key not in _WINDOW_SEC_MAP:
            return (d_min or w_start), eff_until
        return max(d_min or 0, eff_until - _WINDOW_SEC_MAP[key] * _NS_PER_SEC), eff_until

    def get_overview(self, snapshot_id: str) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, meta):
            summary_row = conn.execute("SELECT value_json FROM mirror_meta WHERE key = 'analysis_summary'").fetchone()
            summary = _jloads(summary_row["value_json"], {}) if summary_row else {}
            windows = [
                _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT payload_json FROM mirror_highlight_windows ORDER BY start_ts_ns ASC").fetchall()
            ]
            return self._wrap(
                snapshot_id,
                {"snapshot": meta, "analysis_summary": summary, "highlight_windows": windows},
            )

    def list_nodes(self, snapshot_id: str) -> list[dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            rows = conn.execute("SELECT payload_json FROM mirror_nodes ORDER BY node_id ASC").fetchall()
            rt_map = {
                str(r["node_id"]): _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT node_id, payload_json FROM mirror_node_runtime_snapshot").fetchall()
            }
            out = []
            for r in rows:
                nd = _jloads(r["payload_json"], {})
                nid = str(nd.get("node_id") or "")
                rt = rt_map.get(nid)
                if rt:
                    nd["runtime_summary"] = rt.get("health_summary") or {}
                    nd["models"] = rt.get("models") or []
                nd["data_scope"] = "offline_snapshot"
                nd["readonly"] = True
                out.append(nd)
            return out

    def get_node_observability(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            nrow = conn.execute("SELECT payload_json FROM mirror_nodes WHERE node_id = ?", (node_id,)).fetchone()
            if nrow is None:
                raise KeyError(f"Offline node not found: {node_id}")
            rtrow = conn.execute("SELECT payload_json FROM mirror_node_runtime_snapshot WHERE node_id = ?", (node_id,)).fetchone()
            rt = _jloads(rtrow["payload_json"], {}) if rtrow else {}
            all_windows = [
                _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT payload_json FROM mirror_highlight_windows ORDER BY start_ts_ns ASC").fetchall()
            ]
            # Filter highlight windows so nodes only see windows triggered by themselves or cluster-wide windows.
            scoped_windows: list[dict[str, Any]] = []
            for w in all_windows:
                w_nodes = [str(n) for n in (w.get("node_ids") or ()) if n]
                if not w_nodes:
                    scoped_windows.append({**w, "scope": "cluster"})
                elif node_id in w_nodes:
                    scoped_windows.append({**w, "scope": "node"})
            return self._wrap(
                snapshot_id,
                {
                    "node": _jloads(nrow["payload_json"], {}),
                    "runtime": rt,
                    "highlight_windows": scoped_windows,
                },
            )

    def query_node_telemetry(
        self,
        snapshot_id: str,
        node_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, meta):
            s_ns, u_ns = self._resolve_anchor_bounds(meta, window, since_ts_ns, until_ts_ns)
            req_g = str(granularity or "auto").strip().lower()
            span = max(0, u_ns - s_ns)
            order = (req_g,) if req_g in ("raw", "1m", "15m") else (
                ("1m", "15m", "raw") if span <= 7 * 86400 * _NS_PER_SEC else ("15m", "1m", "raw")
            )
            chosen = order[0]
            total = 0
            points: list[dict[str, Any]] = []
            for cand in order:
                if cand == "raw":
                    total, sampled = self._query_sampled_rows(
                        conn,
                        table="mirror_telemetry_raw",
                        where_sql="node_id = ? AND ts_ns >= ? AND ts_ns <= ?",
                        order_col="ts_ns",
                        params=(node_id, s_ns, u_ns),
                        limit=limit,
                    )
                    if total > 0:
                        chosen = "raw"
                        points = [
                            {k: v for k, v in dict(r).items() if k != "_ib_rn"} | {"cards": _jloads(r["cards_json"], [])}
                            for r in sampled
                        ]
                        break
                else:
                    total, sampled = self._query_sampled_rows(
                        conn,
                        table="mirror_telemetry_rollup",
                        where_sql="granularity = ? AND node_id = ? AND bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                        order_col="bucket_ts_ns",
                        params=(cand, node_id, s_ns, u_ns),
                        limit=limit,
                    )
                    if total > 0:
                        chosen = cand
                        points = [{k: v for k, v in dict(r).items() if k != "_ib_rn"} for r in sampled]
                        break
            return self._wrap(
                snapshot_id,
                {
                    "node_id": node_id,
                    "granularity": chosen,
                    "window": window,
                    "since_ts_ns": s_ns,
                    "until_ts_ns": u_ns,
                    "total_points": total,
                    "points": points,
                },
            )

    def list_services(self, snapshot_id: str) -> list[dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            rows = conn.execute("SELECT payload_json FROM mirror_services ORDER BY service_id ASC").fetchall()
            snap_map = {
                str(r["service_id"]): _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT service_id, payload_json FROM mirror_service_telemetry_snapshot").fetchall()
            }
            out = []
            for r in rows:
                sd = _jloads(r["payload_json"], {})
                sid = str(sd.get("service_id") or "")
                if sid in snap_map:
                    sd["telemetry_snapshot"] = snap_map[sid]
                sd["data_scope"] = "offline_snapshot"
                sd["readonly"] = True
                out.append(sd)
            return out

    def get_service(self, snapshot_id: str, service_id: str) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            row = conn.execute("SELECT payload_json FROM mirror_services WHERE service_id = ?", (service_id,)).fetchone()
            if row is None:
                raise KeyError(f"Offline service not found: {service_id}")
            srow = conn.execute("SELECT payload_json FROM mirror_service_telemetry_snapshot WHERE service_id = ?", (service_id,)).fetchone()
            return self._wrap(
                snapshot_id,
                {
                    "service": _jloads(row["payload_json"], {}),
                    "telemetry_snapshot": _jloads(srow["payload_json"], {}) if srow else {},
                },
            )

    def query_service_telemetry(
        self,
        snapshot_id: str,
        service_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, meta):
            s_ns, u_ns = self._resolve_anchor_bounds(meta, window, since_ts_ns, until_ts_ns)
            req_g = str(granularity or "auto").strip().lower()
            order = (req_g,) if req_g in ("1m", "15m") else (("1m", "15m") if (u_ns - s_ns) <= 7 * 86400 * _NS_PER_SEC else ("15m", "1m"))
            chosen = order[0]
            total = 0
            points: list[dict[str, Any]] = []
            for cand in order:
                total, sampled = self._query_sampled_rows(
                    conn,
                    table="mirror_service_telemetry_rollup",
                    where_sql="granularity = ? AND service_id = ? AND bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                    order_col="bucket_ts_ns",
                    params=(cand, service_id, s_ns, u_ns),
                    limit=limit,
                )
                if total > 0:
                    chosen = cand
                    points = [
                        {k: v for k, v in dict(r).items() if k != "_ib_rn"} | {"role_breakdown": _jloads(r["role_breakdown_json"], {})}
                        for r in sampled
                    ]
                    break
            return self._wrap(
                snapshot_id,
                {
                    "service_id": service_id,
                    "granularity": chosen,
                    "window": window,
                    "since_ts_ns": s_ns,
                    "until_ts_ns": u_ns,
                    "total_points": total,
                    "points": points,
                },
            )

    def get_global_topology(self, snapshot_id: str) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            row = conn.execute("SELECT payload_json FROM mirror_global_topology WHERE id = 1").fetchone()
            return self._wrap(snapshot_id, _jloads(row["payload_json"], {}) if row else {})

    def get_node_topology(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            row = conn.execute("SELECT payload_json FROM mirror_node_topologies WHERE node_id = ?", (node_id,)).fetchone()
            if row is None:
                raise KeyError(f"Offline node topology not found: {node_id}")
            revs = [
                _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT payload_json FROM mirror_topology_revisions WHERE node_id = ? ORDER BY revision_no DESC LIMIT 50", (node_id,)).fetchall()
            ]
            return self._wrap(snapshot_id, {"node_id": node_id, "topology": _jloads(row["payload_json"], {}), "revisions": revs})

    def list_topology_changes(self, snapshot_id: str, *, node_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            if node_id:
                rows = conn.execute("SELECT payload_json FROM mirror_topology_changes WHERE node_id = ? ORDER BY ts DESC LIMIT ?", (node_id, max(1, min(500, limit)))).fetchall()
            else:
                rows = conn.execute("SELECT payload_json FROM mirror_topology_changes ORDER BY ts DESC LIMIT ?", (max(1, min(500, limit)),)).fetchall()
            return [_jloads(r["payload_json"], {}) for r in rows]

    def list_events(self, snapshot_id: str, *, node_id: str | None = None, severity: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("node_id = ?")
            params.append(node_id)
        if severity:
            clauses.append("severity = ?")
            params.append(severity.lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(1000, limit)))
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            rows = conn.execute(f"SELECT payload_json FROM mirror_observability_events {where} ORDER BY ts_ns DESC LIMIT ?", params).fetchall()
            return [_jloads(r["payload_json"], {}) for r in rows]

    def list_linked_experiments(self, snapshot_id: str, *, service_id: str | None = None) -> list[dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            rows = conn.execute("SELECT payload_json FROM mirror_linked_experiments ORDER BY experiment_id ASC, run_id ASC").fetchall()
            items = [_jloads(r["payload_json"], {}) for r in rows]
            if not service_id:
                return items
            mem_rows = conn.execute(
                "SELECT DISTINCT node_id FROM mirror_service_members WHERE service_id = ?",
                (service_id,),
            ).fetchall()
            svc_nodes = {str(r["node_id"]) for r in mem_rows if r["node_id"]}
            matched: list[dict[str, Any]] = []
            for it in items:
                explicit_sid = str(it.get("target_service_id") or it.get("service_id") or "").strip()
                if explicit_sid:
                    if explicit_sid == service_id:
                        matched.append({**it, "match_basis": "service_id"})
                elif svc_nodes and bool({str(n) for n in (it.get("node_ids") or ()) if n} & svc_nodes):
                    matched.append({**it, "match_basis": "shared_node"})
            return matched

    @staticmethod
    def _agg_node_stats_conn(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        sql = """SELECT node_id,
            CASE WHEN SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN hbm_peak_pct_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS hbm_avg,
            MAX(hbm_peak_pct_max) AS hbm_max,
            CASE WHEN SUM(CASE WHEN card_util_avg_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN card_util_avg_pct_avg IS NOT NULL THEN card_util_avg_pct_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN card_util_avg_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS util_avg,
            CASE WHEN SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN engine_kv_cache_usage_pct_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS kv_avg,
            SUM(engine_retracted_delta) AS ret_sum
            FROM mirror_telemetry_rollup WHERE granularity = ? GROUP BY node_id"""
        out: dict[str, dict[str, Any]] = {}
        for gran in ("15m", "1m"):
            for r in conn.execute(sql, (gran,)).fetchall():
                nid = str(r["node_id"])
                if nid in out:
                    continue
                out[nid] = {
                    "granularity": gran,
                    "hbm_peak_avg": round(float(r["hbm_avg"]), 2) if r["hbm_avg"] is not None else None,
                    "hbm_peak_max": round(float(r["hbm_max"]), 2) if r["hbm_max"] is not None else None,
                    "card_util_avg": round(float(r["util_avg"]), 2) if r["util_avg"] is not None else None,
                    "kv_cache_avg": round(float(r["kv_avg"]), 2) if r["kv_avg"] is not None else None,
                    "retracted_sum": int(r["ret_sum"] or 0),
                }
        return out

    def _agg_node_stats(self, snapshot_id: str) -> dict[str, dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            return self._agg_node_stats_conn(conn)

    @staticmethod
    def _agg_service_stats_conn(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        sql = """SELECT service_id,
            CASE WHEN SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN hbm_peak_pct_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN hbm_peak_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS hbm_avg,
            CASE WHEN SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN engine_kv_cache_usage_pct_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN engine_kv_cache_usage_pct_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS kv_avg,
            CASE WHEN SUM(CASE WHEN engine_cache_hit_rate_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN engine_cache_hit_rate_avg IS NOT NULL THEN engine_cache_hit_rate_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN engine_cache_hit_rate_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS hit_avg,
            CASE WHEN SUM(CASE WHEN engine_running_requests_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) > 0
                 THEN SUM(CASE WHEN engine_running_requests_avg IS NOT NULL THEN engine_running_requests_avg * MAX(sample_count, 1) ELSE 0 END)
                      / SUM(CASE WHEN engine_running_requests_avg IS NOT NULL THEN MAX(sample_count, 1) ELSE 0 END) END AS req_avg,
            MAX(engine_queue_depth_max) AS q_max,
            SUM(engine_retracted_delta) AS ret_sum
            FROM mirror_service_telemetry_rollup WHERE granularity = ? GROUP BY service_id"""
        out: dict[str, dict[str, Any]] = {}
        for gran in ("15m", "1m"):
            for r in conn.execute(sql, (gran,)).fetchall():
                sid = str(r["service_id"])
                if sid in out:
                    continue
                out[sid] = {
                    "granularity": gran,
                    "hbm_peak_avg": round(float(r["hbm_avg"]), 2) if r["hbm_avg"] is not None else None,
                    "kv_cache_avg": round(float(r["kv_avg"]), 2) if r["kv_avg"] is not None else None,
                    "cache_hit_avg": round(float(r["hit_avg"]), 4) if r["hit_avg"] is not None else None,
                    "running_req_avg": round(float(r["req_avg"]), 2) if r["req_avg"] is not None else None,
                    "queue_depth_max": int(r["q_max"]) if r["q_max"] is not None else None,
                    "retracted_sum": int(r["ret_sum"] or 0),
                }
        return out

    def _agg_service_stats(self, snapshot_id: str) -> dict[str, dict[str, Any]]:
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            return self._agg_service_stats_conn(conn)

    def _read_compare_bundle(self, snapshot_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Load all comparison inputs for one snapshot using a single RO SQLite connection."""
        with self._mirror_ro_conn(snapshot_id) as (conn, meta):
            nodes = [
                _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT payload_json FROM mirror_nodes ORDER BY node_id ASC").fetchall()
            ]
            services = [
                _jloads(r["payload_json"], {})
                for r in conn.execute("SELECT payload_json FROM mirror_services ORDER BY service_id ASC").fetchall()
            ]
            trow = conn.execute("SELECT payload_json FROM mirror_global_topology WHERE id = 1").fetchone()
            topo = _jloads(trow["payload_json"], {}) if trow else {}
            node_stats = self._agg_node_stats_conn(conn)
            svc_stats = self._agg_service_stats_conn(conn)
            return meta, nodes, services, topo, node_stats, svc_stats

    def list_studies(self, snapshot_id: str) -> list[dict[str, Any]]:
        """List read-only A/B/N Studies isolated inside this mirror snapshot."""
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "mirror_studies" in tables:
                rows = conn.execute(
                    "SELECT study_id, name, status, topology_mode, created_at, updated_at, scorecard_json IS NOT NULL AS has_scorecard "
                    "FROM mirror_studies ORDER BY updated_at DESC, study_id ASC"
                ).fetchall()
                return [
                    {
                        "study_id": str(r["study_id"]),
                        "name": str(r["name"]),
                        "status": str(r["status"]),
                        "topology_mode": str(r["topology_mode"]),
                        "created_at": str(r["created_at"]),
                        "updated_at": str(r["updated_at"]),
                        "has_scorecard": bool(r["has_scorecard"]),
                        "origin": "imported",
                        "readonly": True,
                    }
                    for r in rows
                ]
        # Legacy snapshot fallback reading snapshot_dir/studies/*/study_bundle.json
        snap_dir = self.snapshot_dir(snapshot_id) / "studies"
        if not snap_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(snap_dir.glob("*/study_bundle.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                st = raw.get("study") or {}
                out.append({
                    "study_id": str(st.get("study_id") or p.parent.name),
                    "name": str(st.get("name") or p.parent.name),
                    "status": str(st.get("status") or ""),
                    "topology_mode": str(st.get("topology_mode") or ""),
                    "created_at": str(st.get("created_at") or ""),
                    "updated_at": str(st.get("updated_at") or ""),
                    "has_scorecard": (p.parent / "scorecard_snapshot.json").is_file(),
                    "origin": "imported",
                    "readonly": True,
                })
            except Exception:
                continue
        return out

    def get_study(self, snapshot_id: str, study_id: str) -> dict[str, Any]:
        """Load one full read-only Study bundle from mirror.db (with legacy disk fallback)."""
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "mirror_studies" in tables:
                row = conn.execute(
                    "SELECT bundle_json FROM mirror_studies WHERE study_id = ?", (study_id,)
                ).fetchone()
                if row is not None:
                    data = _jloads(row["bundle_json"], {})
                    data["data_scope"] = "offline_mirror"
                    data["readonly"] = True
                    return data
        sb_path = self.snapshot_dir(snapshot_id) / "studies" / study_id / "study_bundle.json"
        if sb_path.is_file():
            data = json.loads(sb_path.read_text(encoding="utf-8"))
            data["data_scope"] = "offline_mirror"
            data["readonly"] = True
            return data
        raise KeyError(f"Mirror study not found: {study_id}")

    def get_study_scorecard(
        self, snapshot_id: str, study_id: str, *, baseline_arm_ref: str | None = None, stage_filter: str | None = None
    ) -> dict[str, Any]:
        """Return precomputed scorecard snapshot or self-contained recomputed fallback."""
        with self._mirror_ro_conn(snapshot_id) as (conn, _meta):
            tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "mirror_studies" in tables and not baseline_arm_ref and not stage_filter:
                row = conn.execute(
                    "SELECT scorecard_json FROM mirror_studies WHERE study_id = ?", (study_id,)
                ).fetchone()
                if row is not None and row["scorecard_json"]:
                    card = _jloads(row["scorecard_json"], {})
                    card.setdefault("source", "snapshot")
                    card["data_scope"] = "offline_mirror"
                    card["readonly"] = True
                    return card
        snap_card = self.snapshot_dir(snapshot_id) / "studies" / study_id / "scorecard_snapshot.json"
        if snap_card.is_file() and not baseline_arm_ref and not stage_filter:
            card = json.loads(snap_card.read_text(encoding="utf-8"))
            card.setdefault("source", "snapshot")
            card["data_scope"] = "offline_mirror"
            card["readonly"] = True
            return card
        bundle_data = self.get_study(snapshot_id, study_id)
        study_d = bundle_data.get("study") or {}
        arms_d = bundle_data.get("arms") or []
        return {
            "study_id": study_id,
            "baseline_arm_id": next((a.get("arm_id") for a in arms_d if a.get("role") == "control"), arms_d[0].get("arm_id") if arms_d else None),
            "rows": [
                {
                    "arm_id": a.get("arm_id"),
                    "label": a.get("label"),
                    "role": a.get("role"),
                    "verdict": a.get("verdict") or "PENDING",
                    "metrics": ((a.get("verdict_detail") or {}).get("summary") or (a.get("verdict_detail") or {}).get("metrics") or {}),
                    "ci": {},
                    "guardrail_checks": [],
                }
                for a in arms_d
            ],
            "comparability": [],
            "pareto_views": [],
            "final_verdict": study_d.get("final_verdict_type") or "PENDING",
            "ci_status": "not_available",
            "verdict_detail": {"rationale": study_d.get("verdict_rationale") or ""},
            "per_atom_breakdown": [],
            "source": "recomputed_fallback",
            "data_scope": "offline_mirror",
            "readonly": True,
        }

    def compare_snapshots(self, left_id: str, right_id: str) -> dict[str, Any]:
        left_meta, left_nodes, left_services, left_topo, left_node_stats, left_svc_stats = self._read_compare_bundle(left_id)
        right_meta, right_nodes, right_services, right_topo, right_node_stats, right_svc_stats = self._read_compare_bundle(right_id)
        return compute_snapshot_diff(
            left_meta=left_meta,
            right_meta=right_meta,
            left_nodes=left_nodes,
            right_nodes=right_nodes,
            left_services=left_services,
            right_services=right_services,
            left_topo=left_topo,
            right_topo=right_topo,
            left_node_stats=left_node_stats,
            right_node_stats=right_node_stats,
            left_svc_stats=left_svc_stats,
            right_svc_stats=right_svc_stats,
        )
