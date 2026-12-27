-- 008_mirror_batches_and_instance_metrics.sql
-- 1. 镜像导入批次注册表（幂等去重 + B 机多时间切片单激活约束 + 落盘目录记录）
CREATE TABLE IF NOT EXISTS mirror_batches (
    batch_id TEXT PRIMARY KEY,
    source_export_id TEXT NOT NULL DEFAULT '',
    archive_sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL DEFAULT '',
    bundle_label TEXT NOT NULL DEFAULT '',
    schema_version TEXT NOT NULL DEFAULT 'inferbench.mirror.v2',
    profile TEXT NOT NULL DEFAULT 'standard',
    artifact_dir TEXT NOT NULL DEFAULT '',
    source_generated_at TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    domains_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    cluster_state_json TEXT NOT NULL DEFAULT '{}',
    analysis_summary_json TEXT NOT NULL DEFAULT '{}',
    warnings_json TEXT NOT NULL DEFAULT '[]'
);

-- 2. Upload-Once 导入暂存状态与 24h 幂等结果表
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

-- 3. 分实例高维指标汇总持久表（与 summary.csv 对齐，覆盖 prefill / decode / 投机解码）
CREATE TABLE IF NOT EXISTS mirror_instance_metrics_summary (
    batch_id TEXT NOT NULL REFERENCES mirror_batches(batch_id) ON DELETE CASCADE,
    service_id TEXT NOT NULL DEFAULT '',
    service_name TEXT NOT NULL DEFAULT '',
    instance_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    model TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT '',
    card_count INTEGER NOT NULL DEFAULT 0,
    card_ownership TEXT NOT NULL DEFAULT 'node_fallback'
        CHECK (card_ownership IN ('exclusive', 'shared', 'node_fallback')),
    window_start_ns INTEGER NOT NULL DEFAULT 0,
    window_end_ns INTEGER NOT NULL DEFAULT 0,
    prompt_tokens_total INTEGER,
    generation_tokens_total INTEGER,
    cached_tokens_total INTEGER,
    total_tokens_total INTEGER,
    input_tok_s_avg REAL,
    input_tok_s_peak REAL,
    output_tok_s_avg REAL,
    output_tok_s_peak REAL,
    output_tok_s_per_gpu_avg REAL,
    goodput_tok_s_per_gpu_avg REAL,
    spec_accept_rate REAL,
    hbm_used_gib_peak REAL,
    hbm_pct_avg REAL,
    hbm_pct_peak REAL,
    kv_cache_pct_peak REAL,
    ttft_p50_ms REAL,
    ttft_p95_ms REAL,
    tpot_p95_ms REAL,
    engine_ttft_win_avg_ms REAL,
    engine_tpot_win_avg_ms REAL,
    engine_prefill_time_avg_ms REAL,
    engine_decode_time_avg_ms REAL,
    retracted_delta INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, service_id, instance_id, node_id, role)
);

-- DB 级强制至多一个激活镜像批次
CREATE UNIQUE INDEX IF NOT EXISTS idx_mirror_batches_single_active
    ON mirror_batches(is_active) WHERE is_active = 1;
CREATE INDEX IF NOT EXISTS idx_mirror_batches_imported ON mirror_batches(imported_at DESC);
CREATE INDEX IF NOT EXISTS idx_mirror_import_stages_status ON mirror_import_stages(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_mirror_inst_metrics_batch ON mirror_instance_metrics_summary(batch_id, service_id, role);
