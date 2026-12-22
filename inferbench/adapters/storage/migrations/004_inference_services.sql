-- inferbench Logical Inference Service & Scoped Lease SQLite WAL schema (004_inference_services.sql)
-- Purely additive migration: preserves full backwards compatibility with 001..003.

CREATE TABLE IF NOT EXISTS inference_services (
    service_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('discovered', 'composite', 'external_gateway')),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('direct', 'router', 'gateway')),
    architecture TEXT NOT NULL DEFAULT 'standalone',
    dp_size INTEGER NOT NULL DEFAULT 1,
    isolation_policy TEXT NOT NULL DEFAULT 'exclusive_nodes'
        CHECK (isolation_policy IN ('exclusive_nodes', 'device_scoped')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'degraded', 'stale', 'archived')),
    entry_urls_json TEXT NOT NULL DEFAULT '[]',
    models_json TEXT NOT NULL DEFAULT '[]',
    user_overrides_json TEXT NOT NULL DEFAULT '{}',
    discovered_snapshot_json TEXT NOT NULL DEFAULT '{}',
    topology_fingerprint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS inference_service_members (
    service_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    instance_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    physical_device_indices_json TEXT NOT NULL DEFAULT '[]',
    device_attribution_source TEXT NOT NULL DEFAULT 'unknown',
    metrics_urls_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (service_id, node_id, instance_id, role),
    FOREIGN KEY (service_id) REFERENCES inference_services(service_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_svc_members_service ON inference_service_members(service_id);
CREATE INDEX IF NOT EXISTS idx_svc_members_node ON inference_service_members(node_id);

CREATE TABLE IF NOT EXISTS lease_scopes (
    scope_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    service_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL,
    holder TEXT NOT NULL,
    owner_name TEXT NOT NULL DEFAULT '',
    device_scope_json TEXT,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lease_scopes_node ON lease_scopes(node_id);
CREATE INDEX IF NOT EXISTS idx_lease_scopes_run ON lease_scopes(run_id);
