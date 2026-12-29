-- 008_mirror_batches_and_instance_metrics.sql
-- Unified offline mirror.v2 schema: single catalog table + Upload-Once staging state.
-- Cluster state and telemetry NEVER enter production tables: each imported mirror uses an isolated read-only mirror.db.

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
    notes TEXT NOT NULL DEFAULT '',
    schema_version TEXT NOT NULL DEFAULT 'inferbench.mirror.v2',
    profile TEXT NOT NULL DEFAULT 'standard',
    source_export_id TEXT NOT NULL DEFAULT '',
    domains_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    role_owner TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_offline_snapshots_imported ON offline_snapshots(imported_at DESC);
CREATE INDEX IF NOT EXISTS idx_offline_snapshots_sha256 ON offline_snapshots(archive_sha256);
CREATE UNIQUE INDEX IF NOT EXISTS idx_offline_snapshots_single_active ON offline_snapshots(is_active) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS mirror_import_stages (
    staged_token TEXT PRIMARY KEY,
    archive_sha256 TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'staged'
        CHECK (status IN ('staged', 'committing', 'committed', 'expired')),
    expires_at TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mirror_import_stages_status ON mirror_import_stages(status, expires_at);
