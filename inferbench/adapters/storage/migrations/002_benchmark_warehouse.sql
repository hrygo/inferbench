PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_artifacts (
    sha256                    TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    storage_scope             TEXT NOT NULL DEFAULT 'vault' CHECK (storage_scope = 'vault'),
    storage_key               TEXT NOT NULL UNIQUE,
    media_type                TEXT NOT NULL DEFAULT 'application/octet-stream',
    byte_size                 INTEGER NOT NULL CHECK (byte_size >= 0),
    redaction_policy_version  TEXT NOT NULL DEFAULT '',
    created_at                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingestion_batches (
    batch_id                  TEXT PRIMARY KEY,
    source_archive_sha256     TEXT NOT NULL CHECK (length(source_archive_sha256) = 64),
    manifest_sha256           TEXT NOT NULL DEFAULT '',
    importer_version          TEXT NOT NULL,
    status                    TEXT NOT NULL CHECK (status IN ('RECEIVED', 'PARSED', 'COMMITTED', 'QUARANTINED', 'FAILED')),
    started_at                TEXT NOT NULL,
    completed_at              TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS hw_observations (
    observation_sha256        TEXT PRIMARY KEY CHECK (length(observation_sha256) = 64),
    server_code               TEXT NOT NULL,
    hardware_spec_id          TEXT NOT NULL DEFAULT '',
    catalog_version           TEXT NOT NULL DEFAULT '',
    observed_vendor           TEXT NOT NULL DEFAULT '',
    observed_model            TEXT NOT NULL DEFAULT '',
    card_count                INTEGER NOT NULL DEFAULT 0 CHECK (card_count >= 0),
    vram_per_card_gb          REAL,
    total_vram_gb             REAL,
    cpu_model                 TEXT NOT NULL DEFAULT '',
    cpu_cores                 INTEGER,
    ram_gb                    REAL,
    interconnect_type         TEXT NOT NULL DEFAULT '',
    os_release                TEXT NOT NULL DEFAULT '',
    kernel_version            TEXT NOT NULL DEFAULT '',
    driver_version            TEXT NOT NULL DEFAULT '',
    firmware_version          TEXT NOT NULL DEFAULT '',
    topology_json             TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(topology_json) AND json_type(topology_json) = 'object'),
    source_artifact_sha256    TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    captured_at               TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sw_stack_versions (
    stack_sha256              TEXT PRIMARY KEY CHECK (length(stack_sha256) = 64),
    engine_name               TEXT NOT NULL,
    engine_version            TEXT NOT NULL DEFAULT 'unknown',
    version_status            TEXT NOT NULL CHECK (version_status IN ('verified', 'missing', 'inferred')),
    image_ref                 TEXT NOT NULL DEFAULT '',
    image_digest              TEXT NOT NULL DEFAULT '',
    python_version            TEXT NOT NULL DEFAULT '',
    torch_version             TEXT NOT NULL DEFAULT '',
    runtime_sdk               TEXT NOT NULL DEFAULT '',
    runtime_sdk_version       TEXT NOT NULL DEFAULT '',
    model_name                TEXT NOT NULL DEFAULT '',
    model_path                TEXT NOT NULL DEFAULT '',
    model_quant               TEXT NOT NULL DEFAULT '',
    extra_versions_json       TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(extra_versions_json) AND json_type(extra_versions_json) = 'object'),
    source_artifact_sha256    TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    created_at                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instance_config_snapshots (
    config_sha256                 TEXT PRIMARY KEY CHECK (length(config_sha256) = 64),
    config_hash_version           TEXT NOT NULL DEFAULT 'config-v1',
    served_model_name             TEXT NOT NULL DEFAULT '',
    tp_size                       INTEGER NOT NULL DEFAULT 1 CHECK (tp_size >= 1),
    dp_size                       INTEGER NOT NULL DEFAULT 1 CHECK (dp_size >= 1),
    ep_size                       INTEGER NOT NULL DEFAULT 1 CHECK (ep_size >= 1),
    pp_size                       INTEGER NOT NULL DEFAULT 1 CHECK (pp_size >= 1),
    context_length                INTEGER NOT NULL DEFAULT 0 CHECK (context_length >= 0),
    kv_cache_dtype                TEXT NOT NULL DEFAULT '',
    chunked_prefill_size          INTEGER,
    max_running_requests          INTEGER,
    mem_fraction_static           REAL,
    cuda_graph_max_bs             INTEGER,
    chat_template                 TEXT,
    reasoning_parser              TEXT,
    tool_call_parser              TEXT,
    speculative_algorithm         TEXT,
    speculative_num_draft_tokens  INTEGER,
    speculative_block_size        INTEGER,
    moe_a2a_backend               TEXT,
    argv_sanitized_json           TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(argv_sanitized_json) AND json_type(argv_sanitized_json) = 'array'),
    env_sanitized_json            TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(env_sanitized_json) AND json_type(env_sanitized_json) = 'object'),
    source_artifact_sha256        TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    created_at                    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bench_campaigns (
    campaign_id               TEXT PRIMARY KEY,
    week_code                 TEXT NOT NULL DEFAULT '',
    resource_id               TEXT NOT NULL DEFAULT '',
    analysis_label            TEXT NOT NULL DEFAULT '',
    created_at                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bench_rounds (
    round_uid                 TEXT PRIMARY KEY CHECK (length(round_uid) = 64),
    campaign_id               TEXT NOT NULL REFERENCES bench_campaigns(campaign_id) ON DELETE RESTRICT,
    arm_code                  TEXT NOT NULL,
    round_code                TEXT NOT NULL,
    round_scope               TEXT NOT NULL CHECK (round_scope IN ('full', 'perf_only', 'ext_intel_only', 'partial')),
    server_observation_sha256 TEXT REFERENCES hw_observations(observation_sha256),
    stack_sha256              TEXT NOT NULL REFERENCES sw_stack_versions(stack_sha256),
    config_sha256             TEXT NOT NULL REFERENCES instance_config_snapshots(config_sha256),
    source_artifact_sha256    TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    source_member_path        TEXT NOT NULL,
    batch_id                  TEXT NOT NULL REFERENCES ingestion_batches(batch_id),
    importer_version          TEXT NOT NULL,
    spec_decode_counters_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(spec_decode_counters_json) AND json_type(spec_decode_counters_json) = 'object'),
    declared_variations_json  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(declared_variations_json) AND json_type(declared_variations_json) = 'array'),
    spec_rank_metrics_json    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(spec_rank_metrics_json) AND json_type(spec_rank_metrics_json) = 'array'),
    started_at                TEXT,
    ended_at                  TEXT,
    ingested_at               TEXT NOT NULL,
    UNIQUE (campaign_id, arm_code, round_code)
);

CREATE TABLE IF NOT EXISTS bench_round_artifacts (
    round_uid                 TEXT NOT NULL REFERENCES bench_rounds(round_uid) ON DELETE RESTRICT,
    artifact_sha256           TEXT NOT NULL REFERENCES evidence_artifacts(sha256) ON DELETE RESTRICT,
    member_path               TEXT NOT NULL,
    artifact_role             TEXT NOT NULL,
    PRIMARY KEY (round_uid, artifact_sha256, member_path)
);

CREATE TABLE IF NOT EXISTS bench_perf_stages (
    stage_uid                 TEXT PRIMARY KEY CHECK (length(stage_uid) = 64),
    round_uid                 TEXT NOT NULL REFERENCES bench_rounds(round_uid) ON DELETE RESTRICT,
    calculation_key           TEXT NOT NULL CHECK (length(calculation_key) = 64),
    processor_version         TEXT NOT NULL,
    formula_version           TEXT NOT NULL,
    suite_name                TEXT NOT NULL,
    stage_name                TEXT NOT NULL,
    concurrency               INTEGER NOT NULL CHECK (concurrency >= 1),
    ok_count                  INTEGER NOT NULL CHECK (ok_count >= 0),
    total_count               INTEGER NOT NULL CHECK (total_count >= ok_count),
    error_count               INTEGER NOT NULL CHECK (error_count >= 0),
    wall_sec                  REAL,
    ttft_p50_ms               REAL,
    ttft_p95_ms               REAL,
    ttft_avg_ms               REAL,
    tpot_p50_ms               REAL,
    tpot_p95_ms               REAL,
    cold_ttft_avg_ms          REAL,
    warm_ttft_p50_ms          REAL,
    warm_tpot_p50_ms          REAL,
    wall_tps                  REAL,
    avg_prompt_tokens         REAL,
    avg_output_tokens         REAL,
    med_output_tokens         REAL,
    cache_hit_rate            REAL CHECK (cache_hit_rate IS NULL OR cache_hit_rate BETWEEN 0 AND 1),
    warm_cache_hit_rate       REAL CHECK (warm_cache_hit_rate IS NULL OR warm_cache_hit_rate BETWEEN 0 AND 1),
    token_events_zero_count   INTEGER NOT NULL DEFAULT 0 CHECK (token_events_zero_count >= 0),
    tpot_reliability          TEXT NOT NULL CHECK (tpot_reliability IN ('reliable', 'buffered_distorted', 'insufficient')),
    h1_tpot_p50_ms            REAL,
    h2_tpot_p50_ms            REAL,
    finish_reason_json        TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(finish_reason_json) AND json_type(finish_reason_json) = 'object'),
    errors_summary_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(errors_summary_json) AND json_type(errors_summary_json) = 'array'),
    source_artifact_sha256    TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    computed_at               TEXT NOT NULL,
    UNIQUE (round_uid, calculation_key, suite_name, stage_name, concurrency)
);

CREATE TABLE IF NOT EXISTS bench_intel_results (
    result_uid                TEXT PRIMARY KEY CHECK (length(result_uid) = 64),
    round_uid                 TEXT NOT NULL REFERENCES bench_rounds(round_uid) ON DELETE RESTRICT,
    calculation_key           TEXT NOT NULL CHECK (length(calculation_key) = 64),
    suite_name                TEXT NOT NULL,
    scorer_version            TEXT NOT NULL,
    total_count               INTEGER NOT NULL CHECK (total_count >= 0),
    http_ok_count             INTEGER NOT NULL CHECK (http_ok_count BETWEEN 0 AND total_count),
    passed_count              INTEGER NOT NULL CHECK (passed_count BETWEEN 0 AND total_count),
    pass_rate                 REAL CHECK (pass_rate IS NULL OR pass_rate BETWEEN 0 AND 1),
    intel_score               REAL CHECK (intel_score IS NULL OR intel_score BETWEEN 0 AND 100),
    coded_count               INTEGER,
    coded_pass_rate           REAL CHECK (coded_pass_rate IS NULL OR coded_pass_rate BETWEEN 0 AND 1),
    truncated_count           INTEGER NOT NULL DEFAULT 0 CHECK (truncated_count >= 0),
    empty_content_count       INTEGER NOT NULL DEFAULT 0 CHECK (empty_content_count >= 0),
    think_tag_leak_count      INTEGER NOT NULL DEFAULT 0 CHECK (think_tag_leak_count >= 0),
    avg_output_tokens         REAL,
    breakdown_json            TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(breakdown_json) AND json_type(breakdown_json) = 'object'),
    threshold_policy_version  TEXT NOT NULL DEFAULT '',
    verdict                   TEXT NOT NULL CHECK (verdict IN ('PASS', 'EQUIVALENT', 'WARN', 'FAIL', 'INCONCLUSIVE')),
    source_artifact_sha256    TEXT NOT NULL REFERENCES evidence_artifacts(sha256),
    scored_at                 TEXT NOT NULL,
    UNIQUE (round_uid, calculation_key, suite_name, scorer_version)
);

CREATE TABLE IF NOT EXISTS bench_evidence_revisions (
    revision_id               TEXT PRIMARY KEY,
    campaign_id               TEXT NOT NULL REFERENCES bench_campaigns(campaign_id) ON DELETE RESTRICT,
    revision_no               INTEGER NOT NULL CHECK (revision_no >= 1),
    supersedes_revision_id    TEXT REFERENCES bench_evidence_revisions(revision_id),
    gate_status               TEXT NOT NULL CHECK (gate_status IN ('PASS', 'CONDITIONAL', 'FAIL', 'INCONCLUSIVE')),
    gate_policy_version       TEXT NOT NULL,
    comparison_basis_json     TEXT NOT NULL CHECK (json_valid(comparison_basis_json) AND json_type(comparison_basis_json) = 'object'),
    technical_findings_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(technical_findings_json) AND json_type(technical_findings_json) = 'array'),
    report_artifact_sha256    TEXT REFERENCES evidence_artifacts(sha256),
    sealed_at                 TEXT NOT NULL,
    UNIQUE (campaign_id, revision_no)
);

CREATE TABLE IF NOT EXISTS bench_revision_arms (
    revision_id               TEXT NOT NULL REFERENCES bench_evidence_revisions(revision_id) ON DELETE RESTRICT,
    arm_role                  TEXT NOT NULL CHECK (arm_role IN ('baseline', 'recommended_candidate', 'context')),
    arm_code                  TEXT NOT NULL,
    segment_role              TEXT NOT NULL DEFAULT 'full' CHECK (segment_role IN ('full', 'perf_only', 'ext_intel_only')),
    round_uid                 TEXT NOT NULL REFERENCES bench_rounds(round_uid) ON DELETE RESTRICT,
    calculation_key           TEXT NOT NULL CHECK (length(calculation_key) = 64),
    PRIMARY KEY (revision_id, arm_role, arm_code, segment_role),
    UNIQUE (revision_id, round_uid)
);

-- 1. segment_role 必须与轮次的 round_scope 严格一致（同时拒绝 partial 轮次进入修订）。
CREATE TRIGGER IF NOT EXISTS trg_rev_arm_scope_match
BEFORE INSERT ON bench_revision_arms
WHEN (SELECT round_scope FROM bench_rounds WHERE round_uid = NEW.round_uid) <> NEW.segment_role
BEGIN
    SELECT RAISE(ABORT, 'REVISION_SEGMENT_SCOPE_MISMATCH');
END;

-- 2. 同一 (revision_id, arm_role, arm_code) 禁止混用 full 与互补分段。
CREATE TRIGGER IF NOT EXISTS trg_rev_arm_no_full_segment_mix
BEFORE INSERT ON bench_revision_arms
WHEN EXISTS (
    SELECT 1 FROM bench_revision_arms
    WHERE revision_id = NEW.revision_id
      AND arm_role = NEW.arm_role
      AND arm_code = NEW.arm_code
      AND ((NEW.segment_role = 'full' AND segment_role <> 'full')
           OR (NEW.segment_role <> 'full' AND segment_role = 'full'))
)
BEGIN
    SELECT RAISE(ABORT, 'REVISION_FULL_SEGMENT_CONFLICT');
END;

-- 3. 同一修订内 baseline 与 recommended_candidate 各自只能绑定单一 arm_code。
CREATE TRIGGER IF NOT EXISTS trg_rev_single_primary_arm
BEFORE INSERT ON bench_revision_arms
WHEN NEW.arm_role IN ('baseline', 'recommended_candidate')
  AND EXISTS (
    SELECT 1 FROM bench_revision_arms
    WHERE revision_id = NEW.revision_id
      AND arm_role = NEW.arm_role
      AND arm_code <> NEW.arm_code
)
BEGIN
    SELECT RAISE(ABORT, 'REVISION_MULTIPLE_PRIMARY_ARMS');
END;

-- 4. 同臂互补分段必须具有完全相同的 config_sha256 与 stack_sha256，防止跨配置拼凑。
CREATE TRIGGER IF NOT EXISTS trg_rev_segment_same_config_stack
BEFORE INSERT ON bench_revision_arms
WHEN NEW.segment_role <> 'full'
  AND EXISTS (
    SELECT 1
    FROM bench_revision_arms a
    JOIN bench_rounds r_existing ON r_existing.round_uid = a.round_uid
    JOIN bench_rounds r_new ON r_new.round_uid = NEW.round_uid
    WHERE a.revision_id = NEW.revision_id
      AND a.arm_role = NEW.arm_role
      AND a.arm_code = NEW.arm_code
      AND a.segment_role <> 'full'
      AND (r_existing.config_sha256 <> r_new.config_sha256
           OR r_existing.stack_sha256 <> r_new.stack_sha256)
)
BEGIN
    SELECT RAISE(ABORT, 'REVISION_SEGMENT_CONFIG_OR_STACK_DRIFT');
END;
