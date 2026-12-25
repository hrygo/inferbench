CREATE TABLE IF NOT EXISTS upgrade_rollouts (
    rollout_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    request_hash TEXT NOT NULL DEFAULT '',
    target_version TEXT NOT NULL,
    status TEXT NOT NULL,
    canary_first INTEGER NOT NULL DEFAULT 1,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    busy_policy TEXT NOT NULL DEFAULT 'skip',
    drain_timeout_sec INTEGER NOT NULL DEFAULT 1800,
    failure_threshold INTEGER NOT NULL DEFAULT 1,
    allow_downgrade INTEGER NOT NULL DEFAULT 0,
    actor_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS upgrade_node_tasks (
    task_id TEXT PRIMARY KEY,
    rollout_id TEXT NOT NULL REFERENCES upgrade_rollouts(rollout_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    upgrade_id TEXT NOT NULL DEFAULT '',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    arch TEXT NOT NULL,
    from_version TEXT NOT NULL DEFAULT '',
    to_version TEXT NOT NULL,
    package_name TEXT NOT NULL DEFAULT '',
    package_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    phase_message TEXT NOT NULL DEFAULT '',
    rolled_back INTEGER NOT NULL DEFAULT 0,
    output_tail TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(rollout_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_upgrade_node_tasks_rollout
    ON upgrade_node_tasks(rollout_id, status);

CREATE INDEX IF NOT EXISTS idx_upgrade_rollouts_status
    ON upgrade_rollouts(status, updated_at);
