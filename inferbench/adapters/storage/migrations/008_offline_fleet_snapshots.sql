-- inferbench Offline Fleet Snapshot Catalog schema (008_offline_fleet_snapshots.sql)
-- Purely additive migration: stores ONLY catalog metadata for physically isolated read-only mirror.db files.
-- Production tables (nodes, inference_services, topology, telemetry.db) are NEVER mixed with offline imports.

CREATE TABLE IF NOT EXISTS offline_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    source_cluster TEXT NOT NULL DEFAULT 'production',
    captured_at TEXT NOT NULL DEFAULT '',
    window_start_ns INTEGER NOT NULL DEFAULT 0,
    window_end_ns INTEGER NOT NULL DEFAULT 0,
    data_min_ts_ns INTEGER NOT NULL DEFAULT 0,
    data_max_ts_ns INTEGER NOT NULL DEFAULT 0,
    sensitivity_mode TEXT NOT NULL DEFAULT 'internal_raw',
    contains_real_ips INTEGER NOT NULL DEFAULT 1,
    filter_summary_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    archive_sha256 TEXT NOT NULL,
    source_filename TEXT NOT NULL DEFAULT '',
    db_relpath TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    imported_by TEXT NOT NULL DEFAULT 'human',
    imported_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_offline_snapshots_imported
    ON offline_snapshots(imported_at DESC);
CREATE INDEX IF NOT EXISTS idx_offline_snapshots_sha256
    ON offline_snapshots(archive_sha256);
