-- inferbench Control Plane SQLite WAL schema (001_init.sql)
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    host_ip TEXT NOT NULL,
    agent_port INTEGER NOT NULL DEFAULT 8810,
    arch TEXT NOT NULL,
    vendor TEXT NOT NULL,
    card_count INTEGER NOT NULL DEFAULT 0,
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    protocol_version TEXT NOT NULL DEFAULT '1.0',
    agent_version TEXT NOT NULL DEFAULT '0.1.0',
    clock_skew_ms REAL NOT NULL DEFAULT 0.0,
    last_seen_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'online'
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'human',
    status TEXT NOT NULL DEFAULT 'DRAFT',
    resource_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS experiment_plans (
    plan_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id) ON DELETE CASCADE,
    plan_version INTEGER NOT NULL DEFAULT 1,
    plan_json TEXT NOT NULL,
    estimated_duration_sec INTEGER NOT NULL DEFAULT 0,
    checksum_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_experiment_plans_exp ON experiment_plans(experiment_id, plan_version);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES experiment_plans(plan_id),
    idempotency_key TEXT NOT NULL UNIQUE,
    load_mode TEXT NOT NULL,
    engine TEXT NOT NULL,
    status TEXT NOT NULL,
    artifact_dir TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_exp ON runs(experiment_id, started_at);

CREATE TABLE IF NOT EXISTS run_stages (
    stage_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq_no INTEGER NOT NULL,
    stage_name TEXT NOT NULL,
    node_id TEXT NOT NULL,
    status TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    gate_verdict TEXT NOT NULL DEFAULT 'PENDING',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    error_json TEXT,
    started_at TEXT,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_stages_run ON run_stages(run_id, seq_no);

CREATE TABLE IF NOT EXISTS leases (
    node_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    holder TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'ok',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_events_target ON audit_events(target_id, ts);

CREATE TABLE IF NOT EXISTS control_jobs (
    job_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS control_exports (
    export_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
