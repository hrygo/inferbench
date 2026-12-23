-- 006: native multi-arm studies (idempotent additive migration).
CREATE TABLE IF NOT EXISTS studies (
    study_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    topology_mode TEXT NOT NULL CHECK (topology_mode IN ('two_arm_ab','multi_arm_matrix','ofat_orthogonal','multi_track_tournament')),
    status TEXT NOT NULL CHECK (status IN ('DRAFT','PREFLIGHT','RUNNING','WAITING_GATE','ANALYZING','COMPLETED','PROMOTED','ROLLED_BACK','FAILED','ABORTED','ARCHIVED')),
    pending_gate_kind TEXT NOT NULL DEFAULT 'none' CHECK (pending_gate_kind IN ('none','arm_switch','wave_approval','track_winner','waiver_required','s4_fallback')),
    pending_target_id TEXT,
    gate_token_hash TEXT,
    resource_version INTEGER NOT NULL DEFAULT 1 CHECK (resource_version >= 1),
    owner_name TEXT NOT NULL DEFAULT '',
    default_switch_mode TEXT NOT NULL DEFAULT 'manual_gate' CHECK (default_switch_mode IN ('manual_gate','managed_k8s','managed_ssh')),
    hardware_alignment TEXT NOT NULL DEFAULT 'same_host_serial' CHECK (hardware_alignment IN ('same_host_serial','parallel_explore_serial_finals','matched_node_parallel')),
    common_invariants_json TEXT NOT NULL DEFAULT '{}',
    suite_spec_json TEXT NOT NULL DEFAULT '{}',
    suite_checksum TEXT NOT NULL DEFAULT '',
    guardrail_policy_json TEXT NOT NULL DEFAULT '{}',
    comparability_policy_json TEXT NOT NULL DEFAULT '{}',
    pareto_axes_json TEXT NOT NULL DEFAULT '[]',
    final_verdict_type TEXT NOT NULL DEFAULT 'PENDING' CHECK (final_verdict_type IN ('PENDING','SINGLE_WINNER','DUAL_POOL_COMPLEMENTARY','INCONCLUSIVE')),
    winner_arm_ids_json TEXT NOT NULL DEFAULT '[]',
    routing_split_policy_json TEXT NOT NULL DEFAULT '{}',
    verdict_rationale TEXT NOT NULL DEFAULT '',
    rollback_baseline_arm_id TEXT,
    s4_verification_status TEXT NOT NULL DEFAULT 'NOT_REQUIRED' CHECK (s4_verification_status IN ('NOT_REQUIRED','PENDING','PASSED','FAILED')),
    publication_status TEXT NOT NULL DEFAULT 'UNSEALED' CHECK (publication_status IN ('UNSEALED','SEALED','PUBLISHED','FAILED')),
    sealed_summary_sha256 TEXT,
    supersedes_summary_sha256 TEXT,
    publish_idempotency_key TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS study_tracks (
    track_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    seq_no INTEGER NOT NULL CHECK (seq_no >= 1),
    name TEXT NOT NULL,
    track_kind TEXT NOT NULL DEFAULT 'exploration' CHECK (track_kind IN ('exploration','finals')),
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','RUNNING','COMPLETED','SKIPPED','FAILED','ABORTED')),
    winner_arm_id TEXT,
    policy_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(study_id, seq_no),
    UNIQUE(study_id, name)
);

CREATE TABLE IF NOT EXISTS study_waves (
    wave_id TEXT PRIMARY KEY,
    track_id TEXT NOT NULL REFERENCES study_tracks(track_id) ON DELETE RESTRICT,
    wave_no INTEGER NOT NULL CHECK (wave_no >= 1),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','PROPOSED','RUNNING','COMPLETED','SKIPPED','FAILED','ABORTED')),
    spawn_rules_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(track_id, wave_no)
);

CREATE TABLE IF NOT EXISTS study_arms (
    arm_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    wave_id TEXT NOT NULL REFERENCES study_waves(wave_id) ON DELETE RESTRICT,
    seq_no INTEGER NOT NULL CHECK (seq_no >= 1),
    label TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('control','challenger','quality_anchor','finalist')),
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SWITCHING','PREFLIGHT','BLOCKED','EXECUTING','COMPLETED','FAILED','SKIPPED','ABORTED')),
    switch_mode TEXT CHECK (switch_mode IS NULL OR switch_mode IN ('manual_gate','managed_k8s','managed_ssh')),
    parent_arm_id TEXT REFERENCES study_arms(arm_id) ON DELETE SET NULL,
    parent_ref_json TEXT,
    service_id TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'sglang',
    cli_params_json TEXT NOT NULL DEFAULT '{}',
    effective_server_info_json TEXT NOT NULL DEFAULT '{}',
    routing_policy_json TEXT,
    routing_sensitivity_override TEXT CHECK (routing_sensitivity_override IS NULL OR routing_sensitivity_override IN ('session_affinity_required','stateless_load','functional_only')),
    lightweight_atoms_json TEXT NOT NULL DEFAULT '[]',
    backfill_run_id TEXT,
    purpose TEXT NOT NULL DEFAULT '',
    expected_goal TEXT NOT NULL DEFAULT '',
    experiment_id TEXT,
    preflight_report_json TEXT NOT NULL DEFAULT '{}',
    verdict TEXT NOT NULL DEFAULT 'PENDING' CHECK (verdict IN ('PENDING','PASS_GREEN','PASS_YELLOW','DISQUALIFIED','INCOMPARABLE')),
    verdict_detail_json TEXT NOT NULL DEFAULT '{}',
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(study_id, label)
);

CREATE TABLE IF NOT EXISTS study_arm_runs (
    arm_id TEXT NOT NULL REFERENCES study_arms(arm_id) ON DELETE RESTRICT,
    run_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    replicate_idx INTEGER NOT NULL DEFAULT 1 CHECK (replicate_idx >= 1),
    run_kind TEXT NOT NULL DEFAULT 'primary' CHECK (run_kind IN ('primary','retry','s4_verification','backfill')),
    status TEXT NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING','COMPLETED','FAILED','ABORTED')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (arm_id, attempt_no, replicate_idx, run_kind)
);

CREATE TABLE IF NOT EXISTS study_waivers (
    waiver_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    arm_id TEXT REFERENCES study_arms(arm_id) ON DELETE SET NULL,
    waiver_code TEXT NOT NULL CHECK (waiver_code IN ('COMPARABILITY_SUITE_MISMATCH','COMPARABILITY_ENV_MISMATCH','GENERIC_SCOPE_OVERRIDE','FINALS_WINDOW_EXPIRED')),
    reason TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_study_arms_wave ON study_arms(wave_id, seq_no);
CREATE INDEX IF NOT EXISTS idx_study_arms_exp ON study_arms(experiment_id);
CREATE INDEX IF NOT EXISTS idx_study_arm_runs_run ON study_arm_runs(run_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_study_arm_runs_active ON study_arm_runs(arm_id, replicate_idx, run_kind) WHERE is_active = 1;
CREATE UNIQUE INDEX IF NOT EXISTS idx_studies_publish_idem ON studies(publish_idempotency_key) WHERE publish_idempotency_key IS NOT NULL AND publish_idempotency_key != '';
CREATE TABLE IF NOT EXISTS study_runtime_secrets (name TEXT PRIMARY KEY, secret TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_study_waivers_study ON study_waivers(study_id);

-- Durable, crash-resumable rollback intent. External baseline/publication actions
-- use stable keys; local terminal transition and journal completion commit together.
CREATE TABLE IF NOT EXISTS study_rollback_journal (
    study_id TEXT PRIMARY KEY REFERENCES studies(study_id) ON DELETE RESTRICT,
    target_version INTEGER NOT NULL,
    baseline_arm_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    stable_key TEXT NOT NULL,
    rollback_key_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('prepared','baseline_switched','published','completed')),
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
