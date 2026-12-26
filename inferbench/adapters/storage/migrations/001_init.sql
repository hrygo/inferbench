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
    agent_version TEXT NOT NULL,
    clock_skew_ms REAL NOT NULL DEFAULT 0.0,
    last_seen_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'online'
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'human',
    owner_name TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'local',
    import_meta_json TEXT NOT NULL DEFAULT '{}',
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

CREATE TABLE IF NOT EXISTS plan_targets (
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES experiment_plans(plan_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    owner_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (experiment_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_plan_targets_node ON plan_targets(node_id, created_at);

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
    owner_name TEXT NOT NULL DEFAULT '',
    experiment_id TEXT NOT NULL DEFAULT '',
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

CREATE TABLE IF NOT EXISTS node_topology_snapshots (
    node_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL DEFAULT '2.0',
    revision_no INTEGER NOT NULL DEFAULT 1,
    fingerprint TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS node_topology_revisions (
    revision_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    revision_no INTEGER NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    diff_summary_json TEXT NOT NULL DEFAULT '{}',
    snapshot_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_node_topology_rev ON node_topology_revisions(node_id, revision_no DESC);

CREATE TABLE IF NOT EXISTS topology_change_events (
    event_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    node_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    entity_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_topology_changes_ts ON topology_change_events(ts DESC);
