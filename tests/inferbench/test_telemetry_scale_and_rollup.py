"""Scale, query-plan, backfill, connection-pool, parallel sync, and Study idle regression tests (#209)."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from inferbench.adapters.storage.telemetry_maintenance import (
    DELETE_EXP_RAW_SQL,
    DELETE_IDLE_RAW_SQL,
    NS_PER_15M,
    NS_PER_MIN,
    NS_PER_SEC,
    ROLLUP_1M_SQL,
    ROLLUP_15M_SQL,
    rollup_1m_params,
    rollup_15m_params,
)
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.domain.models import (
    CardTelemetry,
    Node,
    NodeCapabilities,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


class _ParallelBenchmarkTransport:
    """Fake node transport supporting per-node latency injection and RPC call counting."""

    def __init__(
        self,
        *,
        samples_by_node: dict[str, list[dict[str, Any]]],
        slow_nodes: set[str] | None = None,
        slow_delay_sec: float = 0.22,
        failing_nodes: set[str] | None = None,
    ) -> None:
        self._samples_by_node = samples_by_node
        self._slow_nodes = set(slow_nodes or ())
        self._slow_delay_sec = slow_delay_sec
        self._failing_nodes = set(failing_nodes or ())
        self._lock = threading.Lock()
        self.history_calls = 0
        self.status_calls = 0
        self.process_calls = 0
        self.model_calls = 0

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True, "node_id": node.node_id}

    def capabilities(self, node: Node) -> NodeCapabilities:
        return NodeCapabilities(arch=node.arch, vendor=node.vendor, card_count=node.card_count)

    def collect_preflight(self, node: Node) -> bytes:
        _ = node
        return b"preflight"

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        _ = ports
        with self._lock:
            self.model_calls += 1
        return {"node_id": node.node_id, "endpoints": [{"port": 30000, "ok": True, "models": ["Qwen3-32B"]}]}

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        _ = ports
        with self._lock:
            self.process_calls += 1
        return {"node_id": node.node_id, "processes": [{"port": 30000, "pid": 1001, "engine_hint": "sglang"}]}

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        _ = metrics_urls
        return TelemetrySample(
            ts_ns=time.time_ns(),
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=40.0,
            cpu_util_pct=15.0,
        )

    def telemetry_history(
        self,
        node: Node,
        *,
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        _ = until_ts_ns
        with self._lock:
            self.history_calls += 1
        if node.node_id in self._failing_nodes:
            raise TimeoutError(f"simulated timeout on {node.node_id}")
        if node.node_id in self._slow_nodes:
            time.sleep(self._slow_delay_sec)
        items = [
            s
            for s in self._samples_by_node.get(node.node_id, [])
            if int(s["ts_ns"]) >= since_ts_ns
        ][:limit]
        return {"samples": items, "count": len(items), "has_more": False}

    def telemetry_status(self, node: Node) -> dict[str, Any]:
        with self._lock:
            self.status_calls += 1
        return {"node_id": node.node_id, "running": True, "interval_sec": 5.0}

    def start_telemetry_sampler(
        self,
        node: Node,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        _ = metrics_urls
        return {"node_id": node.node_id, "running": True, "interval_sec": interval_sec or 5.0}

    def stop_telemetry_sampler(self, node: Node) -> dict[str, Any]:
        return {"node_id": node.node_id, "running": False, "interval_sec": 5.0}


class TestTelemetryScaleAndRollup(unittest.TestCase):
    def test_incremental_rollup_query_plan_hits_primary_key_and_partial_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry.db"
            # Verify legacy telemetry.db (without telemetry_meta or partial idle index) upgrades cleanly.
            legacy = sqlite3.connect(str(db_path))
            legacy.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE node_runtime_snapshot (
                    node_id TEXT PRIMARY KEY,
                    ts_ns INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT '',
                    source_mode TEXT NOT NULL DEFAULT 'idle',
                    active_run_id TEXT NOT NULL DEFAULT '',
                    sample_json TEXT NOT NULL DEFAULT '{}',
                    processes_json TEXT NOT NULL DEFAULT '[]',
                    models_json TEXT NOT NULL DEFAULT '[]',
                    sampler_status_json TEXT NOT NULL DEFAULT '{}',
                    last_synced_ts_ns INTEGER NOT NULL DEFAULT 0,
                    health_summary_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE node_telemetry_raw (
                    node_id TEXT NOT NULL,
                    ts_ns INTEGER NOT NULL,
                    vendor TEXT NOT NULL DEFAULT 'hygon',
                    source_mode TEXT NOT NULL DEFAULT 'idle',
                    run_id TEXT,
                    stage_id TEXT,
                    seq_no INTEGER,
                    hbm_used_gib REAL,
                    hbm_total_gib REAL,
                    hbm_peak_pct REAL,
                    card_util_avg_pct REAL,
                    card_util_min_pct REAL,
                    card_util_max_pct REAL,
                    card_util_imbalance_pct REAL,
                    card_temp_max_c REAL,
                    card_power_total_w REAL,
                    card_clock_avg_mhz REAL,
                    hw_health_ok INTEGER,
                    host_ram_used_gib REAL,
                    host_ram_total_gib REAL,
                    host_ram_pct REAL,
                    cpu_util_pct REAL,
                    net_err_total INTEGER,
                    net_drop_total INTEGER,
                    engine_retracted_total INTEGER,
                    engine_cache_hit_rate REAL,
                    engine_queue_depth INTEGER,
                    engine_running_requests INTEGER,
                    engine_kv_cache_usage_pct REAL,
                    engine_prompt_tokens_total INTEGER,
                    engine_cached_tokens_total INTEGER,
                    engine_hicache_host_used_tokens INTEGER,
                    engine_hicache_load_back_tokens_total INTEGER,
                    engine_queue_time_avg_ms REAL,
                    engine_prefill_time_avg_ms REAL,
                    engine_decode_time_avg_ms REAL,
                    collector_status TEXT NOT NULL DEFAULT 'ok',
                    collector_error TEXT NOT NULL DEFAULT '',
                    cards_json TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (node_id, ts_ns)
                ) WITHOUT ROWID;
                """
            )
            legacy.close()

            store = SqliteTelemetryStore(db_path)
            try:
                since_ns = 1_700_000_000 * NS_PER_SEC
                with store._pool.read_conn() as conn:
                    plan_1m = [
                        str(row["detail"])
                        for row in conn.execute(
                            "EXPLAIN QUERY PLAN " + ROLLUP_1M_SQL,
                            rollup_1m_params(since_ns),
                        ).fetchall()
                    ]
                    plan_15m = [
                        str(row["detail"])
                        for row in conn.execute(
                            "EXPLAIN QUERY PLAN " + ROLLUP_15M_SQL,
                            rollup_15m_params(since_ns),
                        ).fetchall()
                    ]
                    plan_del_idle = [
                        str(row["detail"])
                        for row in conn.execute(
                            "EXPLAIN QUERY PLAN " + DELETE_IDLE_RAW_SQL,
                            (since_ns,),
                        ).fetchall()
                    ]
                    plan_del_exp = [
                        str(row["detail"])
                        for row in conn.execute(
                            "EXPLAIN QUERY PLAN " + DELETE_EXP_RAW_SQL,
                            (since_ns,),
                        ).fetchall()
                    ]

                for label, details in (("1m", plan_1m), ("15m", plan_15m)):
                    joined = "\n".join(details)
                    self.assertIn(
                        "SEARCH node_telemetry_raw USING PRIMARY KEY (node_id=? AND ts_ns>?)",
                        joined,
                        f"{label} rollup plan missed PRIMARY KEY range search:\n{joined}",
                    )
                    self.assertNotIn(
                        "SCAN node_telemetry_raw",
                        joined,
                        f"{label} rollup plan regressed to full table scan:\n{joined}",
                    )
                    inst_idx = next(
                        (i for i, line in enumerate(details) if "MATERIALIZE inst_agg" in line),
                        len(details),
                    )
                    self.assertLess(
                        inst_idx,
                        len(details),
                        f"{label} plan missing MATERIALIZE inst_agg boundary:\n{joined}",
                    )
                    scalar_joined = "\n".join(details[:inst_idx])
                    self.assertNotIn(
                        "TEMP B-TREE FOR ORDER BY",
                        scalar_joined,
                        f"{label} scalar rollup plan regressed to TEMP B-TREE ORDER BY:\n{scalar_joined}",
                    )
                    self.assertNotIn(
                        "TEMP B-TREE FOR LAST",
                        scalar_joined,
                        f"{label} scalar rollup plan regressed to TEMP B-TREE LAST:\n{scalar_joined}",
                    )

                idle_joined = "\n".join(plan_del_idle)
                self.assertIn("idx_node_telemetry_raw_idle_ts", idle_joined)
                self.assertNotIn("SCAN node_telemetry_raw", idle_joined)

                exp_joined = "\n".join(plan_del_exp)
                self.assertIn("idx_node_telemetry_raw_exp_ts", exp_joined)
                self.assertNotIn("SCAN node_telemetry_raw", exp_joined)
            finally:
                store.close()

    def test_incremental_rollup_preserves_open_15m_bucket_and_4h_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry.db"
            store = SqliteTelemetryStore(db_path)
            try:
                # Align t_12_00 cleanly to a 15-minute boundary.
                t_12_00 = (1_700_000_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M

                # Phase 1: insert [12:00, 12:05) -> 60 samples (5s interval), hbm=40.0
                # Minute 0 bursts at 1000 tok/s (5000 tokens per 5s), minutes 1..4 run at 200 tok/s (1000 tokens per 5s).
                gen_tokens = 10_000
                batch_1 = []
                for i in range(60):
                    ts = t_12_00 + i * 5 * NS_PER_SEC
                    if i > 0:
                        gen_tokens += 5000 if i < 12 else 1000
                    batch_1.append(
                        (
                            TelemetrySample(
                                ts_ns=ts,
                                node_id="node-01",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=40.0,
                                cpu_util_pct=20.0,
                                engine_generation_tokens_total=gen_tokens,
                            ),
                            {"node_id": "node-01", "source_mode": "idle"},
                        )
                    )
                store.insert_node_samples(batch_1)
                store.run_rollup_and_retention(now_ns=t_12_00 + 5 * NS_PER_MIN)

                r15_first = store.query_node_telemetry(
                    "node-01",
                    since_ts_ns=t_12_00,
                    until_ts_ns=t_12_00 + NS_PER_15M - 1,
                    granularity="15m",
                )["samples"]
                self.assertEqual(len(r15_first), 1)
                self.assertEqual(r15_first[0]["sample_count"], 60)
                self.assertAlmostEqual(r15_first[0]["hbm_peak_pct_avg"], 40.0, places=3)
                self.assertGreater(
                    r15_first[0]["engine_output_tok_s_max"],
                    r15_first[0]["engine_output_tok_s_avg"],
                )

                # Phase 2: insert [12:05, 12:10) -> 60 more samples in the SAME open 15m bucket, hbm=80.0
                batch_2 = []
                for i in range(60, 120):
                    ts = t_12_00 + i * 5 * NS_PER_SEC
                    gen_tokens += 1000
                    batch_2.append(
                        (
                            TelemetrySample(
                                ts_ns=ts,
                                node_id="node-01",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=80.0,
                                cpu_util_pct=30.0,
                                engine_generation_tokens_total=gen_tokens,
                            ),
                            {"node_id": "node-01", "source_mode": "idle"},
                        )
                    )
                store.insert_node_samples(batch_2)
                store.run_rollup_and_retention(now_ns=t_12_00 + 10 * NS_PER_MIN)

                r15_second = store.query_node_telemetry(
                    "node-01",
                    since_ts_ns=t_12_00,
                    until_ts_ns=t_12_00 + NS_PER_15M - 1,
                    granularity="15m",
                )["samples"]
                self.assertEqual(len(r15_second), 1)
                # Must retain all 120 samples in [12:00, 12:10) with exact 60.0 mean!
                self.assertEqual(r15_second[0]["sample_count"], 120)
                self.assertAlmostEqual(r15_second[0]["hbm_peak_pct_avg"], 60.0, places=3)
                self.assertAlmostEqual(r15_second[0]["hbm_peak_pct_min"], 40.0, places=3)
                self.assertAlmostEqual(r15_second[0]["hbm_peak_pct_max"], 80.0, places=3)
                self.assertAlmostEqual(r15_second[0]["engine_output_tok_s_max"], 1000.0, places=1)
                self.assertGreater(
                    r15_second[0]["engine_output_tok_s_max"],
                    r15_second[0]["engine_output_tok_s_avg"],
                )

                # Phase 3: simulate node reconnecting after 4h outage and backfilling 08:15..08:18 samples.
                t_08_15 = t_12_00 - 4 * 3600 * NS_PER_SEC + NS_PER_15M
                backfill_tok = 500
                backfill_batch = []
                for i in range(36):  # 3 minutes (36 samples @ 5s)
                    ts = t_08_15 + i * 5 * NS_PER_SEC
                    if i > 0:
                        # Within minute 0, burst 4000 tokens in one 5s step (800 tok/s) vs 500 tokens (100 tok/s)
                        backfill_tok += 4000 if i in (2, 3) else 500
                    backfill_batch.append(
                        (
                            TelemetrySample(
                                ts_ns=ts,
                                node_id="node-01",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=72.5,
                                cpu_util_pct=45.0,
                                engine_generation_tokens_total=backfill_tok,
                            ),
                            {"node_id": "node-01", "source_mode": "idle"},
                        )
                    )
                store.insert_node_samples(backfill_batch)
            finally:
                # Close before rollup to verify crash/restart persistence of min_dirty_ts_ns in telemetry_meta!
                store.close()

            reopened = SqliteTelemetryStore(db_path)
            try:
                reopened.run_rollup_and_retention(now_ns=t_12_00 + 15 * NS_PER_MIN)

                bf_1m = reopened.query_node_telemetry(
                    "node-01",
                    since_ts_ns=t_08_15,
                    until_ts_ns=t_08_15 + 3 * NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(bf_1m), 3)
                self.assertEqual(sum(b["sample_count"] for b in bf_1m), 36)
                self.assertGreaterEqual(
                    bf_1m[0]["engine_output_tok_s_max"],
                    bf_1m[0]["engine_output_tok_s_avg"],
                )
                self.assertAlmostEqual(bf_1m[0]["engine_output_tok_s_max"], 800.0, places=1)
                self.assertGreater(
                    bf_1m[0]["engine_output_tok_s_max"],
                    bf_1m[0]["engine_output_tok_s_avg"],
                )

                bf_15m = reopened.query_node_telemetry(
                    "node-01",
                    since_ts_ns=t_08_15,
                    until_ts_ns=t_08_15 + NS_PER_15M - 1,
                    granularity="15m",
                )["samples"]
                self.assertEqual(len(bf_15m), 1)
                self.assertEqual(bf_15m[0]["sample_count"], 36)
                self.assertAlmostEqual(bf_15m[0]["hbm_peak_pct_avg"], 72.5, places=3)
                self.assertAlmostEqual(bf_15m[0]["engine_output_tok_s_max"], 800.0, places=1)
                self.assertGreaterEqual(
                    bf_15m[0]["engine_output_tok_s_max"],
                    bf_15m[0]["engine_output_tok_s_avg"],
                )
            finally:
                reopened.close()

    def test_ro_conn_pool_pragmas_and_million_row_100_node_rollup_under_500ms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry_1m.db"
            store = SqliteTelemetryStore(db_path, max_ro_conns=6)
            try:
                # 1. Verify RO connection PRAGMAs: query_only=ON, write blocked, zero journal_mode=WAL on RO open.
                ro_statements: list[str] = []
                orig_connect = sqlite3.connect

                def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                    conn = orig_connect(*args, **kwargs)
                    if kwargs.get("uri") and "mode=ro" in str(args[0]):
                        conn.set_trace_callback(ro_statements.append)
                    return conn

                with mock.patch("inferbench.adapters.storage._telemetry_conn_pool.sqlite3.connect", side_effect=_traced_connect):
                    for _ in range(10):
                        store.list_node_snapshots()

                self.assertEqual(store._pool.ro_pool.opened_total, 1)
                self.assertTrue(any("query_only" in s.lower() for s in ro_statements))
                self.assertFalse(
                    any("journal_mode" in s.lower() for s in ro_statements),
                    f"Read-only pool unexpectedly executed journal_mode PRAGMA: {ro_statements}",
                )

                with store._pool.read_conn() as ro_conn:
                    qo = ro_conn.execute("PRAGMA query_only;").fetchone()[0]
                    self.assertEqual(int(qo), 1)
                    with self.assertRaises(sqlite3.OperationalError):
                        ro_conn.execute("DELETE FROM telemetry_meta")

                # 2. Seed 1,000,000 baseline rows (100 nodes x 10,000 samples) via pure SQLite recursive CTE.
                base_ns = (1_700_000_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
                step_ns = 5 * NS_PER_SEC
                with store._pool.write_tx() as conn:
                    conn.execute(
                        """
                        WITH RECURSIVE nodes(n) AS (
                            SELECT 0 UNION ALL SELECT n + 1 FROM nodes WHERE n < 99
                        )
                        INSERT INTO node_runtime_snapshot (node_id, ts_ns, updated_at, last_synced_ts_ns)
                        SELECT printf('node-%03d', n), ?, '2026-12-29T00:00:00+00:00', ?
                        FROM nodes
                        """,
                        (base_ns, base_ns + 9999 * step_ns),
                    )
                    conn.execute(
                        """
                        WITH RECURSIVE
                        nodes(n) AS (
                            SELECT 0 UNION ALL SELECT n + 1 FROM nodes WHERE n < 99
                        ),
                        seq(i) AS (
                            SELECT 0 UNION ALL SELECT i + 1 FROM seq WHERE i < 9999
                        )
                        INSERT INTO node_telemetry_raw (
                            node_id, ts_ns, vendor, source_mode, run_id,
                            hbm_peak_pct, cpu_util_pct, engine_generation_tokens_total,
                            collector_status
                        )
                        SELECT
                            printf('node-%03d', nodes.n),
                            ? + seq.i * ?,
                            'hygon',
                            CASE WHEN seq.i % 20 = 0 THEN 'experiment' ELSE 'idle' END,
                            CASE WHEN seq.i % 20 = 0 THEN 'run-bench' ELSE NULL END,
                            50.0 + (seq.i % 35),
                            25.0 + (nodes.n % 20),
                            seq.i * 120,
                            'ok'
                        FROM nodes CROSS JOIN seq
                        """,
                        (base_ns, step_ns),
                    )

                with store._pool.read_conn() as ro_conn:
                    total_rows = int(ro_conn.execute("SELECT COUNT(*) FROM node_telemetry_raw").fetchone()[0])
                self.assertEqual(total_rows, 1_000_000)

                # Establish initial watermark over the 1M-row baseline.
                baseline_end_ns = base_ns + 9999 * step_ns
                store.run_rollup_and_retention(
                    now_ns=baseline_end_ns,
                    raw_idle_ttl_sec=30 * 86400,
                    raw_exp_ttl_sec=30 * 86400,
                )

                # Append a 5-minute incremental window (100 nodes x 60 rows = 6,000 rows) via SQLite
                # and update watermark dirty floor through a real insert_node_samples call.
                inc_start_ns = base_ns + 10000 * step_ns
                with store._pool.write_tx() as conn:
                    conn.execute(
                        """
                        WITH RECURSIVE
                        nodes(n) AS (
                            SELECT 0 UNION ALL SELECT n + 1 FROM nodes WHERE n < 99
                        ),
                        seq(i) AS (
                            SELECT 0 UNION ALL SELECT i + 1 FROM seq WHERE i < 58
                        )
                        INSERT INTO node_telemetry_raw (
                            node_id, ts_ns, vendor, source_mode, run_id,
                            hbm_peak_pct, cpu_util_pct, engine_generation_tokens_total,
                            collector_status
                        )
                        SELECT
                            printf('node-%03d', nodes.n),
                            ? + seq.i * ?,
                            'hygon',
                            'idle',
                            NULL,
                            62.5,
                            31.0,
                            (10000 + seq.i) * 120,
                            'ok'
                        FROM nodes CROSS JOIN seq
                        """,
                        (inc_start_ns, step_ns),
                    )

                tail_ts_ns = inc_start_ns + 59 * step_ns
                tail_batch = [
                    (
                        TelemetrySample(
                            ts_ns=tail_ts_ns,
                            node_id=f"node-{n:03d}",
                            vendor=Vendor.HYGON,
                            hbm_peak_pct=64.0,
                            cpu_util_pct=33.0,
                            engine_generation_tokens_total=10059 * 120,
                        ),
                        {"node_id": f"node-{n:03d}", "source_mode": "idle"},
                    )
                    for n in range(100)
                ]
                store.insert_node_samples(tail_batch)

                # Launch 4 concurrent reader threads hammering RO queries during incremental rollup.
                stop_readers = threading.Event()
                reader_errors: list[Exception] = []
                read_ops = [0]
                read_lock = threading.Lock()

                def _reader_worker(idx: int) -> None:
                    nid = f"node-{(idx * 17) % 100:03d}"
                    local_count = 0
                    while not stop_readers.is_set():
                        try:
                            store.list_node_snapshots()
                            store.query_node_telemetry(
                                nid,
                                since_ts_ns=tail_ts_ns - 15 * NS_PER_MIN,
                                until_ts_ns=tail_ts_ns,
                                granularity="auto",
                                limit=120,
                            )
                            local_count += 2
                        except Exception as exc:  # pragma: no cover - asserted empty
                            reader_errors.append(exc)
                            break
                    with read_lock:
                        read_ops[0] += local_count

                threads = [threading.Thread(target=_reader_worker, args=(i,), daemon=True) for i in range(4)]
                for t in threads:
                    t.start()

                try:
                    t0 = time.perf_counter()
                    stats = store.run_rollup_and_retention(
                        now_ns=tail_ts_ns,
                        raw_idle_ttl_sec=30 * 86400,
                        raw_exp_ttl_sec=30 * 86400,
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                finally:
                    stop_readers.set()
                    for t in threads:
                        t.join(timeout=3.0)

                self.assertEqual(reader_errors, [], f"Concurrent RO queries raised errors: {reader_errors}")
                self.assertGreater(read_ops[0], 0)
                self.assertGreater(stats["rollup_1m_rows"], 0)
                self.assertGreater(stats["rollup_15m_rows"], 0)
                self.assertLess(
                    elapsed_ms,
                    500.0,
                    f"1M-row incremental rollup exceeded 500ms budget: {elapsed_ms:.2f}ms",
                )
            finally:
                store.close()
                self.assertEqual(store._pool.ro_pool.idle_count, 0)

    def test_fleet_observer_parallel_sync_isolates_slow_node_and_batches_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_ts = time.time_ns() - 10 * NS_PER_SEC
            samples_by_node: dict[str, list[dict[str, Any]]] = {}
            all_node_ids = [f"node-{i:02d}" for i in range(23)]
            for idx, nid in enumerate(all_node_ids):
                samples_by_node[nid] = [
                    {
                        "ts_ns": base_ts + step * 5 * NS_PER_SEC,
                        "node_id": nid,
                        "vendor": "hygon",
                        "hbm_peak_pct": 45.0 + (idx % 20),
                        "cpu_util_pct": 22.0,
                    }
                    for step in range(3)
                ]

            slow_nodes = {"node-02", "node-09", "node-17"}
            transport = _ParallelBenchmarkTransport(
                samples_by_node=samples_by_node,
                slow_nodes=slow_nodes,
                slow_delay_sec=0.22,
                failing_nodes={"node-22"},
            )
            svc = ControlPlaneService(
                state_dir=Path(td) / "cp",
                cluster_token="tok_scale",
                transport=transport,  # type: ignore[arg-type]
            )
            try:
                for idx, nid in enumerate(all_node_ids):
                    svc.register_node(
                        {
                            "node_id": nid,
                            "host_ip": f"198.51.100.{10 + idx}",
                            "vendor": "hygon",
                            "arch": "x86_64",
                        }
                    )

                insert_calls = 0
                batch_snap_calls = 0
                orig_insert = svc.telemetry_store.insert_node_samples
                orig_batch_snap = svc.telemetry_store.upsert_node_snapshots_batch

                def _spy_insert(samples: Any) -> int:
                    nonlocal insert_calls
                    insert_calls += 1
                    return orig_insert(samples)

                def _spy_batch_snap(items: Any) -> int:
                    nonlocal batch_snap_calls
                    batch_snap_calls += 1
                    return orig_batch_snap(items)

                with (
                    mock.patch.object(svc.telemetry_store, "insert_node_samples", side_effect=_spy_insert),
                    mock.patch.object(
                        svc.telemetry_store,
                        "upsert_node_snapshots_batch",
                        side_effect=_spy_batch_snap,
                    ),
                ):
                    t0 = time.perf_counter()
                    res1 = svc.fleet_observer.sync_once()
                    elapsed_s = time.perf_counter() - t0

                    self.assertEqual(res1["synced_nodes"], 22)
                    self.assertEqual(res1["ingested_samples"], 22 * 3)
                    self.assertIn("node-22", res1["errors"])
                    # 3 slow nodes @ 0.22s serially would take >= 0.66s; parallel pool completes in ~0.25s.
                    self.assertLess(elapsed_s, 0.55)
                    self.assertEqual(insert_calls, 1)
                    self.assertEqual(batch_snap_calls, 1)
                    first_round_status_calls = transport.status_calls
                    self.assertEqual(first_round_status_calls, 22)

                    # Round 2 immediately after: snapshots already carry fresh sampler_status,
                    # so redundant telemetry_status RPCs must be skipped!
                    res2 = svc.fleet_observer.sync_once()
                    self.assertEqual(res2["synced_nodes"], 22)
                    self.assertEqual(res2["ingested_samples"], 0)
                    self.assertEqual(transport.status_calls, first_round_status_calls)

                    # Heartbeat piggyback carrying an already-synced timestamp skips duplicate raw insert.
                    pre_insert_calls = insert_calls
                    svc.heartbeat_node(
                        "node-00",
                        {
                            "latest_telemetry": {
                                "ts_ns": base_ts + 2 * 5 * NS_PER_SEC,
                                "node_id": "node-00",
                                "vendor": "hygon",
                                "hbm_peak_pct": 45.0,
                            },
                            "sampler_status": {"node_id": "node-00", "running": True, "interval_sec": 5.0},
                        },
                    )
                    self.assertEqual(insert_calls, pre_insert_calls)
            finally:
                svc.shutdown()

    def test_check_study_node_idle_blocks_busy_engine_and_high_hbm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td) / "cp", cluster_token="tok_study")
            try:
                svc.register_node(
                    {
                        "node_id": "node-study-1",
                        "host_ip": "198.51.100.50",
                        "vendor": "hygon",
                        "arch": "x86_64",
                        "card_count": 4,
                    }
                )
                now_ns = time.time_ns()

                # 1. Idle telemetry snapshot -> passes
                svc.telemetry_store.upsert_node_snapshot(
                    "node-study-1",
                    ts_ns=now_ns,
                    sample={
                        "ts_ns": now_ns,
                        "node_id": "node-study-1",
                        "vendor": "hygon",
                        "hbm_peak_pct": 62.0,
                        "engine_running_requests": 0,
                        "engine_queue_depth": 0,
                    },
                )
                idle_ok = svc._check_study_node_idle("node-study-1")
                self.assertTrue(idle_ok["idle"])
                self.assertEqual(idle_ok["source"], "telemetry")
                pf_ok = svc.study_orchestrator.preflight.check_online_idle(["node-study-1"])
                self.assertTrue(pf_ok.passed)

                # 2. Busy engine (running_requests > 0) -> blocked
                svc.telemetry_store.upsert_node_snapshot(
                    "node-study-1",
                    ts_ns=now_ns + 1000,
                    sample={
                        "ts_ns": now_ns + 1000,
                        "node_id": "node-study-1",
                        "vendor": "hygon",
                        "hbm_peak_pct": 65.0,
                        "engine_running_requests": 2,
                        "engine_queue_depth": 0,
                    },
                )
                busy_run = svc._check_study_node_idle("node-study-1")
                self.assertFalse(busy_run["idle"])
                self.assertEqual(busy_run["reason"], "engine_busy")
                self.assertEqual(busy_run["engine_running_requests"], 2)
                pf_busy = svc.study_orchestrator.preflight.check_online_idle(["node-study-1"])
                self.assertFalse(pf_busy.passed)
                self.assertEqual(pf_busy.code, "COOLDOWN_SERVICE_BUSY")

                # 3. High whole-node HBM (>= 95%) -> blocked
                svc.telemetry_store.upsert_node_snapshot(
                    "node-study-1",
                    ts_ns=now_ns + 2000,
                    sample={
                        "ts_ns": now_ns + 2000,
                        "node_id": "node-study-1",
                        "vendor": "hygon",
                        "hbm_peak_pct": 96.5,
                        "engine_running_requests": 0,
                        "engine_queue_depth": 0,
                    },
                )
                busy_hbm = svc._check_study_node_idle("node-study-1")
                self.assertFalse(busy_hbm["idle"])
                self.assertEqual(busy_hbm["reason"], "hbm_high")

                # 4. Device-scoped HBM check: cards [0, 1] idle at 48%, card 2 at 97%
                scoped_sample = TelemetrySample(
                    ts_ns=now_ns + 3000,
                    node_id="node-study-1",
                    vendor=Vendor.HYGON,
                    hbm_peak_pct=97.0,
                    engine_running_requests=0,
                    engine_queue_depth=0,
                    cards=(
                        CardTelemetry(card_index=0, hbm_pct=45.0, util_pct=5.0),
                        CardTelemetry(card_index=1, hbm_pct=48.0, util_pct=5.0),
                        CardTelemetry(card_index=2, hbm_pct=97.0, util_pct=90.0),
                    ),
                )
                svc.telemetry_store.upsert_node_snapshot(
                    "node-study-1",
                    ts_ns=now_ns + 3000,
                    sample=scoped_sample.to_dict(),
                )
                scoped_idle = svc._check_study_node_idle("node-study-1", device_indices=(0, 1))
                self.assertTrue(scoped_idle["idle"])
                self.assertAlmostEqual(scoped_idle["hbm_peak_pct"], 48.0, places=2)

                scoped_hot = svc._check_study_node_idle("node-study-1", device_indices=(2,))
                self.assertFalse(scoped_hot["idle"])
                self.assertEqual(scoped_hot["reason"], "hbm_high")

                # 4b. Device-scoped missing card metrics fail closed (never coerce None -> 0.0 idle)
                scoped_missing = svc._check_study_node_idle("node-study-1", device_indices=(3,))
                self.assertFalse(scoped_missing["idle"])
                self.assertTrue(scoped_missing["stale"])
                self.assertEqual(scoped_missing["reason"], "device_telemetry_missing")
                self.assertIsNone(scoped_missing["hbm_peak_pct"])
                pf_missing = svc.study_orchestrator.preflight.check_online_idle(
                    ["node-study-1"],
                    device_indices=(3,),
                )
                self.assertFalse(pf_missing.passed)
                self.assertEqual(pf_missing.code, "COOLDOWN_UNKNOWN")

                # 5. Missing snapshot falls back to query_node_telemetry(granularity="raw")
                svc.telemetry_store.delete_node_snapshot("node-study-1")
                svc.telemetry_store.insert_node_samples(
                    [
                        (
                            TelemetrySample(
                                ts_ns=time.time_ns(),
                                node_id="node-study-1",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=55.0,
                                engine_running_requests=0,
                                engine_queue_depth=3,
                            ),
                            {"node_id": "node-study-1", "source_mode": "idle"},
                        )
                    ]
                )
                raw_fallback = svc._check_study_node_idle("node-study-1")
                self.assertFalse(raw_fallback["idle"])
                self.assertEqual(raw_fallback["reason"], "engine_busy")
                self.assertEqual(raw_fallback["engine_queue_depth"], 3)
            finally:
                svc.shutdown()

    def test_egm_review_hardening_guards(self) -> None:
        from inferbench.adapters.storage.telemetry_maintenance import (
            MAX_BACKFILL_WINDOW_NS,
            META_KEY_MIN_DIRTY_TS,
            read_telemetry_meta_int,
        )
        from inferbench.application.fleet_observer_helpers import is_recent_iso

        # 1. is_recent_iso rejects far-future timestamps (> 5s clock skew) while accepting fresh past timestamps.
        now_epoch = 1_766_995_200.0  # 2025-12-29T08:00:00Z
        self.assertTrue(is_recent_iso("2025-12-29T07:59:45+00:00", now_epoch_s=now_epoch, max_age_sec=30.0))
        self.assertFalse(is_recent_iso("2025-12-29T09:00:00+00:00", now_epoch_s=now_epoch, max_age_sec=30.0))

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry_hardening.db"
            store = SqliteTelemetryStore(db_path, max_ro_conns=4)
            try:
                t_now = (1_700_000_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
                store.insert_node_samples(
                    [
                        (
                            TelemetrySample(ts_ns=t_now, node_id="node-live", vendor=Vendor.HYGON, hbm_peak_pct=42.0),
                            {"node_id": "node-live", "source_mode": "idle"},
                        ),
                        (
                            TelemetrySample(
                                ts_ns=t_now - 2 * 86400 * NS_PER_SEC,
                                node_id="node-dead",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=30.0,
                            ),
                            {"node_id": "node-dead", "source_mode": "idle"},
                        ),
                    ]
                )
                store.upsert_node_snapshot("node-live", ts_ns=t_now)
                store.run_rollup_and_retention(now_ns=t_now)

                # 2. Failed write_tx rolls back cleanly without polluting in-memory _min_dirty_ts_ns.
                self.assertIsNone(store._min_dirty_ts_ns)
                with (
                    mock.patch(
                        "inferbench.adapters.storage.telemetry_sqlite.persist_min_dirty_ts_if_behind",
                        side_effect=sqlite3.OperationalError("simulated disk error"),
                    ),
                    self.assertRaises(sqlite3.OperationalError),
                ):
                    store.insert_node_samples(
                        [
                            (
                                TelemetrySample(
                                    ts_ns=t_now - 10 * NS_PER_MIN,
                                    node_id="node-live",
                                    vendor=Vendor.HYGON,
                                    hbm_peak_pct=50.0,
                                ),
                                {"node_id": "node-live", "source_mode": "idle"},
                            )
                        ]
                    )
                self.assertIsNone(store._min_dirty_ts_ns)

                # 3. Ancient/1970 sample (ts_ns = 1_000) is clamped to 5h MAX_BACKFILL_WINDOW_NS in telemetry_meta.
                store.insert_node_samples(
                    [
                        (
                            TelemetrySample(ts_ns=1_000, node_id="node-live", vendor=Vendor.HYGON, hbm_peak_pct=50.0),
                            {"node_id": "node-live", "source_mode": "idle"},
                        )
                    ]
                )
                with store._pool.read_conn() as ro_conn:
                    persisted_dirty = read_telemetry_meta_int(ro_conn, META_KEY_MIN_DIRTY_TS, 0)
                self.assertEqual(persisted_dirty, t_now - MAX_BACKFILL_WINDOW_NS)

                # 4. Deleted orphan node is pruned from telemetry_known_nodes once its raw rows age out.
                stats = store.run_rollup_and_retention(now_ns=t_now + NS_PER_MIN, raw_idle_ttl_sec=3600)
                self.assertGreaterEqual(stats["pruned_known_nodes"], 1)
                with store._pool.read_conn() as ro_conn:
                    known = {
                        str(r["node_id"])
                        for r in ro_conn.execute("SELECT node_id FROM telemetry_known_nodes").fetchall()
                    }
                self.assertIn("node-live", known)
                self.assertNotIn("node-dead", known)
            finally:
                store.close()

            # 5. Post-close read does not resurrect pooled idle connections.
            store.list_node_snapshots()
            self.assertEqual(store._pool.ro_pool.idle_count, 0)

            # 6. Out-of-order historical pull after a newer heartbeat never regresses _last_samples[node_id].
            samples_by_node = {
                "node-order": [
                    {
                        "ts_ns": t_now - 10 * NS_PER_SEC,
                        "node_id": "node-order",
                        "vendor": "hygon",
                        "hbm_peak_pct": 40.0,
                    },
                    {
                        "ts_ns": t_now - 5 * NS_PER_SEC,
                        "node_id": "node-order",
                        "vendor": "hygon",
                        "hbm_peak_pct": 45.0,
                    },
                ]
            }
            transport = _ParallelBenchmarkTransport(samples_by_node=samples_by_node)
            svc = ControlPlaneService(
                state_dir=Path(td) / "cp_order",
                cluster_token="tok_order",
                transport=transport,  # type: ignore[arg-type]
            )
            try:
                svc.register_node(
                    {
                        "node_id": "node-order",
                        "host_ip": "198.51.100.88",
                        "vendor": "hygon",
                        "arch": "x86_64",
                    }
                )
                newer_hb_ts = t_now + 5 * NS_PER_SEC
                svc.heartbeat_node(
                    "node-order",
                    {
                        "latest_telemetry": {
                            "ts_ns": newer_hb_ts,
                            "node_id": "node-order",
                            "vendor": "hygon",
                            "hbm_peak_pct": 70.0,
                        }
                    },
                )
                svc.fleet_observer.sync_once()
                self.assertEqual(int(svc.fleet_observer._last_samples["node-order"].ts_ns or 0), newer_hb_ts)
            finally:
                svc.shutdown()

    def test_rollup_mixed_scalar_multi_instance_and_malformed_json_equivalence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry_mixed.db"
            store = SqliteTelemetryStore(db_path)
            try:
                base_ns = (1_700_600_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
                node_id = "node-mixed-01"
                ep_url = "http://127.0.0.1:30000/metrics"
                # Insert 8 rows within one 1m/15m bucket mixing scalar, NULLs, reset, multi-instance,
                # whitespace-padded empty array (' [ ] '), non-object array elements ('[null, 123]'),
                # malformed JSON ('{bad-json'), and non-array JSON ('{}').
                # Scalar path (per_instance_json not a non-empty JSON array):
                #   t=0s  ('[]'):       ret=10, prompt=100, gen=1000, status='ok'
                #   t=5s  (' [ ] '):    ret=NULL, prompt=NULL, gen=1500, status='error'
                #   t=10s ('{bad-json'):ret=14, prompt=400, gen=NULL, status='ok'
                #   t=15s ('{}'):       ret=2,  prompt=200, gen=2500, status='ok'
                #   Scalar deltas:
                #     ret:    (10->14)=+4, (14->2)=reset=>0 => 4
                #     prompt: (100->400)=+300, (400->200)=reset=>0 => 300 (prompt_cnt=2)
                #     gen:    (1000@0s->1500@5s)=+500 (100 tok/s),
                #             (1500@5s->2500@15s)=+1000 (100 tok/s) => 1500 (span 0s..15s)
                # Multi-instance path (per_instance_json is a non-empty JSON array):
                #   t=20s ([ep: ret=5, prompt=1000, gen=5000]): first point, no delta
                #   t=25s ([ep: ret=7, prompt=1600, gen=6000], null, 123): ret +2, prompt +600, gen +1000 (200 tok/s), status='degraded'
                #   t=30s ([ep: ret=7, prompt=2200, gen=7500]): ret +0, prompt +600, gen +1500 (300 tok/s), status='ok'
                #   t=35s ('[]'):       ret=2, prompt=200, gen=2500 -> same as t=15s => +0 deltas (extends gen span to 35s)
                # Combined:
                #   sample_count=8, error_samples=2
                #   ret_delta = 4 + 2 = 6
                #   prompt_delta = 300 + 1200 = 1500
                #   gen_delta = 1500 + 2500 = 4000
                #   active gen span: min_prev=0s, max_curr=35s => avg = round(4000/35, 3) = 114.286
                #   max_step_tok_s = max(100, 300, 114.286) = 300.0
                rows = [
                    (0, 10, 100, 1000, "ok", "[]"),
                    (5, None, None, 1500, "error", " [ ] "),
                    (10, 14, 400, None, "ok", "{bad-json"),
                    (15, 2, 200, 2500, "ok", "{}"),
                    (
                        20,
                        5,
                        1000,
                        5000,
                        "ok",
                        f'[{{"metrics_url":"{ep_url}","retracted_total":5,"prompt_tokens_total":1000,"generation_tokens_total":5000}}]',
                    ),
                    (
                        25,
                        7,
                        1600,
                        6000,
                        "degraded",
                        f'[{{"metrics_url":"{ep_url}","retracted_total":7,"prompt_tokens_total":1600,"generation_tokens_total":6000}}, null, 123]',
                    ),
                    (
                        30,
                        7,
                        2200,
                        7500,
                        "ok",
                        f'[{{"metrics_url":"{ep_url}","retracted_total":7,"prompt_tokens_total":2200,"generation_tokens_total":7500}}]',
                    ),
                    (35, 2, 200, 2500, "ok", "[]"),
                ]
                with store._pool.write_tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO node_runtime_snapshot (node_id, ts_ns, updated_at, last_synced_ts_ns)
                        VALUES (?, ?, '2026-12-31T00:00:00+00:00', ?)
                        """,
                        (node_id, base_ns, base_ns + 35 * NS_PER_SEC),
                    )
                    conn.executemany(
                        """
                        INSERT INTO node_telemetry_raw (
                            node_id, ts_ns, vendor, source_mode,
                            hbm_peak_pct, cpu_util_pct,
                            engine_retracted_total, engine_prompt_tokens_total, engine_generation_tokens_total,
                            collector_status, per_instance_json
                        ) VALUES (?, ?, 'hygon', 'idle', 50.0, 20.0, ?, ?, ?, ?, ?)
                        """,
                        [
                            (node_id, base_ns + sec * NS_PER_SEC, ret, prompt, gen, status, pj)
                            for sec, ret, prompt, gen, status, pj in rows
                        ],
                    )
                store.run_rollup_and_retention(now_ns=base_ns + NS_PER_MIN)

                for gran, span in (("1m", NS_PER_MIN), ("15m", NS_PER_15M)):
                    res = store.query_node_telemetry(
                        node_id,
                        since_ts_ns=base_ns,
                        until_ts_ns=base_ns + span - 1,
                        granularity=gran,
                    )["samples"]
                    self.assertEqual(len(res), 1, f"{gran} expected 1 bucket")
                    bucket = res[0]
                    self.assertEqual(bucket["sample_count"], 8)
                    self.assertEqual(bucket["error_samples"], 2)
                    self.assertEqual(bucket["engine_retracted_delta"], 6)
                    self.assertEqual(bucket["engine_prompt_tokens_delta"], 1500)
                    self.assertEqual(bucket["engine_generation_tokens_delta"], 4000)
                    self.assertAlmostEqual(bucket["engine_output_tok_s_avg"], round(4000.0 / 35.0, 3), places=3)
                    self.assertAlmostEqual(bucket["engine_output_tok_s_max"], 300.0, places=3)
            finally:
                store.close()

    def test_multi_instance_100_node_incremental_rollup_correctness_and_perf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry_multi_100n.db"
            store = SqliteTelemetryStore(db_path)
            try:
                base_ns = (1_700_700_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
                step_ns = 5 * NS_PER_SEC
                with store._pool.write_tx() as conn:
                    conn.execute(
                        """
                        WITH RECURSIVE nodes(n) AS (
                            SELECT 0 UNION ALL SELECT n + 1 FROM nodes WHERE n < 99
                        )
                        INSERT INTO node_runtime_snapshot (node_id, ts_ns, updated_at, last_synced_ts_ns)
                        SELECT printf('node-%03d', n), ?, '2026-12-31T00:00:00+00:00', ?
                        FROM nodes
                        """,
                        (base_ns, base_ns + 29 * step_ns),
                    )
                    conn.execute(
                        """
                        WITH RECURSIVE
                        nodes(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM nodes WHERE n < 99),
                        seq(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM seq WHERE i < 29)
                        INSERT INTO node_telemetry_raw (
                            node_id, ts_ns, vendor, source_mode,
                            hbm_peak_pct, cpu_util_pct,
                            engine_retracted_total, engine_prompt_tokens_total, engine_generation_tokens_total,
                            collector_status, per_instance_json
                        )
                        SELECT
                            printf('node-%03d', nodes.n),
                            ? + seq.i * ?,
                            'hygon',
                            'idle',
                            55.0,
                            30.0,
                            (seq.i / 10) * 2,
                            seq.i * 1000,
                            seq.i * 240,
                            'ok',
                            printf(
                                '[{"metrics_url":"http://127.0.0.1:30000/metrics","retracted_total":%d,"prompt_tokens_total":%d,"generation_tokens_total":%d},{"metrics_url":"http://127.0.0.1:30001/metrics","retracted_total":%d,"prompt_tokens_total":%d,"generation_tokens_total":%d}]',
                                seq.i / 10, seq.i * 500, seq.i * 120,
                                seq.i / 10, seq.i * 500, seq.i * 120
                            )
                        FROM nodes CROSS JOIN seq
                        """,
                        (base_ns, step_ns),
                    )

                t0 = time.perf_counter()
                stats = store.run_rollup_and_retention(
                    now_ns=base_ns + 29 * step_ns,
                    raw_idle_ttl_sec=30 * 86400,
                    raw_exp_ttl_sec=30 * 86400,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0

                self.assertEqual(stats["rollup_1m_rows"], 300)
                self.assertEqual(stats["rollup_15m_rows"], 100)
                self.assertLess(
                    elapsed_ms,
                    1500.0,
                    f"100-node multi-instance rollup exceeded 1500ms budget: {elapsed_ms:.2f}ms",
                )

                r1m = store.query_node_telemetry(
                    "node-042",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + 3 * NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(r1m), 3)
                self.assertEqual(r1m[0]["engine_retracted_delta"], 2)
                self.assertEqual(r1m[0]["engine_prompt_tokens_delta"], 11_000)
                self.assertEqual(r1m[0]["engine_generation_tokens_delta"], 2_640)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_avg"], 48.0, places=3)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_max"], 48.0, places=3)
                self.assertEqual(r1m[2]["engine_retracted_delta"], 0)
                self.assertEqual(r1m[2]["engine_generation_tokens_delta"], 1_200)

                r15m = store.query_node_telemetry(
                    "node-042",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + NS_PER_15M - 1,
                    granularity="15m",
                )["samples"]
                self.assertEqual(len(r15m), 1)
                self.assertEqual(r15m[0]["sample_count"], 30)
                self.assertEqual(r15m[0]["engine_retracted_delta"], 4)
                self.assertEqual(r15m[0]["engine_prompt_tokens_delta"], 29_000)
                self.assertEqual(r15m[0]["engine_generation_tokens_delta"], 6_960)
                self.assertAlmostEqual(r15m[0]["engine_output_tok_s_avg"], 48.0, places=3)
                self.assertAlmostEqual(r15m[0]["engine_output_tok_s_max"], 48.0, places=3)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
