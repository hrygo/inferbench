-- inferbench Control Plane Telemetry & Observability SQLite WAL schema (003_control_telemetry.sql)
PRAGMA auto_vacuum = INCREMENTAL;
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS telemetry_meta (
    key TEXT PRIMARY KEY,
    int_val INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS telemetry_known_nodes (
    node_id TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS node_runtime_snapshot (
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

CREATE TABLE IF NOT EXISTS node_telemetry_raw (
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
    engine_generation_tokens_total INTEGER,
    engine_cached_tokens_total INTEGER,
    engine_hicache_host_used_tokens INTEGER,
    engine_hicache_load_back_tokens_total INTEGER,
    engine_queue_time_avg_ms REAL,
    engine_prefill_time_avg_ms REAL,
    engine_decode_time_avg_ms REAL,
    engine_ttft_sum_s REAL,
    engine_ttft_count INTEGER,
    engine_tpot_sum_s REAL,
    engine_tpot_count INTEGER,
    collector_status TEXT NOT NULL DEFAULT 'ok',
    collector_error TEXT NOT NULL DEFAULT '',
    cards_json TEXT NOT NULL DEFAULT '[]',
    per_instance_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (node_id, ts_ns)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_run
    ON node_telemetry_raw(run_id, ts_ns)
    WHERE run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_ts
    ON node_telemetry_raw(ts_ns);
CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_idle_ts
    ON node_telemetry_raw(ts_ns)
    WHERE run_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_node_telemetry_raw_exp_ts
    ON node_telemetry_raw(ts_ns)
    WHERE run_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS node_telemetry_rollup (
    granularity TEXT NOT NULL,
    node_id TEXT NOT NULL,
    bucket_ts_ns INTEGER NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    hbm_peak_pct_avg REAL,
    hbm_peak_pct_max REAL,
    hbm_peak_pct_min REAL,
    hbm_used_gib_avg REAL,
    hbm_used_gib_max REAL,
    card_util_avg_pct_avg REAL,
    card_util_avg_pct_max REAL,
    card_util_imbalance_pct_max REAL,
    card_temp_max_c_max REAL,
    card_power_total_w_avg REAL,
    card_power_total_w_max REAL,
    host_ram_pct_avg REAL,
    host_ram_pct_max REAL,
    cpu_util_pct_avg REAL,
    cpu_util_pct_max REAL,
    engine_kv_cache_usage_pct_avg REAL,
    engine_kv_cache_usage_pct_max REAL,
    engine_cache_hit_rate_avg REAL,
    engine_queue_depth_max INTEGER,
    engine_running_requests_avg REAL,
    engine_running_requests_max INTEGER,
    engine_retracted_delta INTEGER NOT NULL DEFAULT 0,
    engine_prompt_tokens_delta INTEGER,
    engine_generation_tokens_delta INTEGER,
    engine_output_tok_s_avg REAL,
    engine_output_tok_s_max REAL,
    error_samples INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (granularity, node_id, bucket_ts_ns)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_node_telemetry_rollup_bucket
    ON node_telemetry_rollup(granularity, bucket_ts_ns);

CREATE TABLE IF NOT EXISTS run_progress_samples (
    run_id TEXT NOT NULL,
    ts_ns INTEGER NOT NULL,
    experiment_id TEXT NOT NULL DEFAULT '',
    stage_id TEXT NOT NULL DEFAULT '',
    seq_no INTEGER,
    stage_name TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    load_mode TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT '',
    completed INTEGER,
    total INTEGER,
    ok_count INTEGER,
    error_count INTEGER,
    in_flight INTEGER,
    elapsed_sec REAL,
    eta_sec REAL,
    cum_rps REAL,
    cum_tps REAL,
    win_rps REAL,
    win_tps REAL,
    ttft_p50_ms REAL,
    ttft_p95_ms REAL,
    tpot_p95_ms REAL,
    itl_p95_ms REAL,
    win_ttft_p95_ms REAL,
    win_tpot_p95_ms REAL,
    win_error_rate REAL,
    phase TEXT NOT NULL DEFAULT 'running',
    PRIMARY KEY (run_id, ts_ns)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_run_progress_exp
    ON run_progress_samples(experiment_id, ts_ns);

CREATE TABLE IF NOT EXISTS observability_events (
    event_id TEXT PRIMARY KEY,
    ts_ns INTEGER NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    category TEXT NOT NULL DEFAULT 'telemetry',
    event_type TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    experiment_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    stage_id TEXT NOT NULL DEFAULT '',
    seq_no INTEGER,
    title TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_obs_events_node
    ON observability_events(node_id, ts_ns);
CREATE INDEX IF NOT EXISTS idx_obs_events_run
    ON observability_events(run_id, ts_ns);
CREATE INDEX IF NOT EXISTS idx_obs_events_ts
    ON observability_events(ts_ns);
