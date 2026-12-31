"""Incremental watermark-driven rollup & indexed TTL retention for control-plane telemetry.db."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from inferbench.adapters.storage._telemetry_conn_pool import TelemetryConnManager

NS_PER_SEC = 1_000_000_000
NS_PER_MIN = 60 * NS_PER_SEC
NS_PER_15M = 15 * NS_PER_MIN
# Bounds out-of-order dirty floor rewinds to the 5-hour Node Agent ring-buffer window (3600 x 5s)
# so a single corrupt/1970 clock sample cannot trigger a multi-GB full-table scan under write_tx.
MAX_BACKFILL_WINDOW_NS = 5 * 3600 * NS_PER_SEC

META_KEY_ROLLUP_WATERMARK = "rollup_watermark_ns"
META_KEY_MIN_DIRTY_TS = "min_dirty_ts_ns"

def _sql_nonneg_json_int(path: str) -> str:
    val = f"json_extract(je.value, '{path}')"
    jtype = f"json_type(je.value, '{path}')"
    return (
        f"CASE WHEN ({jtype} = 'integer' AND {val} >= 0) "
        f"OR ({jtype} = 'real' AND {val} >= 0 AND {val} = CAST({val} AS INTEGER)) "
        f"THEN CAST({val} AS INTEGER) ELSE NULL END"
    )


def _sql_coalesce_nonneg_json_int(*paths: str) -> str:
    checks = ", ".join(_sql_nonneg_json_int(p) for p in paths)
    return f"COALESCE({checks})"


_INST_RET_EXPR = _sql_coalesce_nonneg_json_int("$.retracted_total", "$.engine_retracted_total")
_INST_PROMPT_EXPR = _sql_coalesce_nonneg_json_int("$.prompt_tokens_total", "$.engine_prompt_tokens_total")
_INST_GEN_EXPR = _sql_coalesce_nonneg_json_int("$.generation_tokens_total", "$.engine_generation_tokens_total")


def _sql_has_instances_expr(col: str = "per_instance_json") -> str:
    return (
        f"CASE WHEN {col} IS NULL OR {col} IN ('', '[]', 'null') THEN 0 "
        f"WHEN substr(ltrim({col}, ' ' || char(9, 10, 13)), 1, 1) = '[' "
        f"AND json_valid({col}) THEN CASE WHEN json_array_length({col}) > 0 THEN 1 ELSE 0 END "
        f"ELSE 0 END"
    )


_HAS_INSTANCES_EXPR = _sql_has_instances_expr("per_instance_json")
_HAS_INSTANCES_B_EXPR = _sql_has_instances_expr("b.per_instance_json")

# Deterministic primary-key range scan over WITHOUT ROWID node_telemetry_raw(node_id, ts_ns).
# Known node_ids come exclusively from tiny 1-page lookup tables (telemetry_known_nodes +
# node_runtime_snapshot), so node_telemetry_raw is NEVER full-scanned on any SQLite version.
# Splitting gauge/hardware aggregation (hw_agg) from narrow, pre-filtered scalar counter CTEs
# (PARTITION BY node_id ORDER BY ts_ns) lets SQLite stream directly from PRIMARY KEY order with
# zero TEMP B-TREE FOR ORDER BY sorts on the scalar path.
# Cumulative engine counters (retracted, prompt_tokens, generation_tokens) are diffed per
# scraped endpoint identity (metrics_url / instance_id from per_instance_json) with non-negative
# counter-reset clamping so a single missed/recovered endpoint scrape or container restart
# never pollutes 1m/15m Rollup deltas or throughput rates.
_COMBINED_ROLLUP_CTE_SQL = f"""
WITH target_nodes(node_id) AS (
    SELECT node_id FROM telemetry_known_nodes
    UNION
    SELECT node_id FROM node_runtime_snapshot
),
hw_agg AS (
    SELECT
        node_id,
        (ts_ns / ?1) * ?2 AS bucket_ts_ns,
        COUNT(*) AS sample_count,
        AVG(hbm_peak_pct) AS hbm_peak_pct_avg,
        MAX(hbm_peak_pct) AS hbm_peak_pct_max,
        MIN(hbm_peak_pct) AS hbm_peak_pct_min,
        AVG(hbm_used_gib) AS hbm_used_gib_avg,
        MAX(hbm_used_gib) AS hbm_used_gib_max,
        AVG(card_util_avg_pct) AS card_util_avg_pct_avg,
        MAX(card_util_avg_pct) AS card_util_avg_pct_max,
        MAX(card_util_imbalance_pct) AS card_util_imbalance_pct_max,
        MAX(card_temp_max_c) AS card_temp_max_c_max,
        AVG(card_power_total_w) AS card_power_total_w_avg,
        MAX(card_power_total_w) AS card_power_total_w_max,
        AVG(host_ram_pct) AS host_ram_pct_avg,
        MAX(host_ram_pct) AS host_ram_pct_max,
        AVG(cpu_util_pct) AS cpu_util_pct_avg,
        MAX(cpu_util_pct) AS cpu_util_pct_max,
        AVG(engine_kv_cache_usage_pct) AS engine_kv_cache_usage_pct_avg,
        MAX(engine_kv_cache_usage_pct) AS engine_kv_cache_usage_pct_max,
        AVG(engine_cache_hit_rate) AS engine_cache_hit_rate_avg,
        MAX(engine_queue_depth) AS engine_queue_depth_max,
        AVG(engine_running_requests) AS engine_running_requests_avg,
        MAX(engine_running_requests) AS engine_running_requests_max,
        SUM(CASE WHEN collector_status != 'ok' THEN 1 ELSE 0 END) AS error_samples
    FROM node_telemetry_raw
    WHERE node_id IN (SELECT node_id FROM target_nodes)
      AND ts_ns >= ?3
    GROUP BY node_id, bucket_ts_ns
),
scalar_ret_step AS (
    SELECT
        node_id,
        (ts_ns / ?1) * ?2 AS bucket_ts_ns,
        engine_retracted_total AS val,
        LAG(engine_retracted_total) OVER w AS prev_val,
        (LAG(ts_ns) OVER w / ?1) * ?2 AS prev_bucket
    FROM node_telemetry_raw
    WHERE node_id IN (SELECT node_id FROM target_nodes)
      AND ts_ns >= ?3
      AND engine_retracted_total IS NOT NULL
      AND ({_HAS_INSTANCES_EXPR}) = 0
    WINDOW w AS (PARTITION BY node_id ORDER BY ts_ns)
),
scalar_ret_agg AS (
    SELECT
        node_id, bucket_ts_ns,
        SUM(CASE WHEN val >= prev_val THEN val - prev_val ELSE 0 END) AS ret_delta
    FROM scalar_ret_step
    WHERE prev_val IS NOT NULL AND prev_bucket = bucket_ts_ns
    GROUP BY node_id, bucket_ts_ns
),
scalar_prompt_step AS (
    SELECT
        node_id,
        (ts_ns / ?1) * ?2 AS bucket_ts_ns,
        engine_prompt_tokens_total AS val,
        LAG(engine_prompt_tokens_total) OVER w AS prev_val,
        (LAG(ts_ns) OVER w / ?1) * ?2 AS prev_bucket
    FROM node_telemetry_raw
    WHERE node_id IN (SELECT node_id FROM target_nodes)
      AND ts_ns >= ?3
      AND engine_prompt_tokens_total IS NOT NULL
      AND ({_HAS_INSTANCES_EXPR}) = 0
    WINDOW w AS (PARTITION BY node_id ORDER BY ts_ns)
),
scalar_prompt_agg AS (
    SELECT
        node_id, bucket_ts_ns,
        COUNT(*) AS prompt_cnt,
        SUM(MAX(val - prev_val, 0)) AS prompt_delta
    FROM scalar_prompt_step
    WHERE prev_val IS NOT NULL AND prev_bucket = bucket_ts_ns
    GROUP BY node_id, bucket_ts_ns
),
scalar_gen_step AS (
    SELECT
        node_id,
        ts_ns,
        (ts_ns / ?1) * ?2 AS bucket_ts_ns,
        engine_generation_tokens_total AS val,
        LAG(engine_generation_tokens_total) OVER w AS prev_val,
        LAG(ts_ns) OVER w AS prev_ts_ns
    FROM node_telemetry_raw
    WHERE node_id IN (SELECT node_id FROM target_nodes)
      AND ts_ns >= ?3
      AND engine_generation_tokens_total IS NOT NULL
      AND ({_HAS_INSTANCES_EXPR}) = 0
    WINDOW w AS (PARTITION BY node_id ORDER BY ts_ns)
),
scalar_gen_agg AS (
    SELECT
        node_id, bucket_ts_ns,
        COUNT(*) AS gen_cnt,
        SUM(MAX(val - prev_val, 0)) AS gen_delta,
        MIN(prev_ts_ns) AS min_prev_gen_ts_ns,
        MAX(ts_ns) AS max_curr_gen_ts_ns,
        MAX(CASE WHEN val >= prev_val AND ts_ns > prev_ts_ns
                 THEN ROUND(((val - prev_val) * 1e9) / (ts_ns - prev_ts_ns), 3)
                 ELSE NULL END) AS max_step_tok_s
    FROM scalar_gen_step
    WHERE prev_val IS NOT NULL AND (prev_ts_ns / ?1) * ?2 = bucket_ts_ns
    GROUP BY node_id, bucket_ts_ns
),
inst_raw AS (
    SELECT
        b.node_id,
        b.ts_ns,
        (b.ts_ns / ?1) * ?2 AS bucket_ts_ns,
        COALESCE(
            NULLIF(TRIM(CAST(json_extract(je.value, '$.metrics_url') AS TEXT)), ''),
            NULLIF(TRIM(CAST(json_extract(je.value, '$.instance_id') AS TEXT)), ''),
            NULLIF(TRIM(CAST(json_extract(je.value, '$.url') AS TEXT)), ''),
            NULLIF(TRIM(CAST(json_extract(je.value, '$.endpoint') AS TEXT)), ''),
            CAST(je.key AS TEXT)
        ) AS inst_key,
        {_INST_RET_EXPR} AS inst_ret,
        {_INST_PROMPT_EXPR} AS inst_prompt,
        {_INST_GEN_EXPR} AS inst_gen
    FROM node_telemetry_raw AS b, json_each(b.per_instance_json) AS je
    WHERE b.node_id IN (SELECT node_id FROM target_nodes)
      AND b.ts_ns >= ?3
      AND ({_HAS_INSTANCES_B_EXPR}) = 1
      AND je.type = 'object'
),
inst_points AS (
    SELECT
        node_id,
        ts_ns,
        bucket_ts_ns,
        inst_key,
        MAX(inst_ret) AS inst_ret,
        MAX(inst_prompt) AS inst_prompt,
        MAX(inst_gen) AS inst_gen
    FROM inst_raw
    GROUP BY node_id, ts_ns, bucket_ts_ns, inst_key
),
inst_stepped AS (
    SELECT
        node_id, ts_ns, bucket_ts_ns, inst_key,
        inst_ret, inst_prompt, inst_gen,
        LAG(inst_ret) OVER w_iret AS prev_inst_ret,
        LAG(bucket_ts_ns) OVER w_iret AS prev_inst_ret_bucket,
        LAG(inst_prompt) OVER w_iprompt AS prev_inst_prompt,
        LAG(bucket_ts_ns) OVER w_iprompt AS prev_inst_prompt_bucket,
        LAG(inst_gen) OVER w_igen AS prev_inst_gen,
        LAG(ts_ns) OVER w_igen AS prev_inst_gen_ts_ns,
        LAG(bucket_ts_ns) OVER w_igen AS prev_inst_gen_bucket
    FROM inst_points
    WINDOW
        w_iret AS (PARTITION BY node_id, inst_key, (inst_ret IS NOT NULL) ORDER BY ts_ns),
        w_iprompt AS (PARTITION BY node_id, inst_key, (inst_prompt IS NOT NULL) ORDER BY ts_ns),
        w_igen AS (PARTITION BY node_id, inst_key, (inst_gen IS NOT NULL) ORDER BY ts_ns)
),
inst_per_ts AS (
    SELECT
        node_id,
        ts_ns,
        bucket_ts_ns,
        SUM(
            CASE WHEN inst_ret IS NOT NULL AND prev_inst_ret IS NOT NULL
                  AND prev_inst_ret_bucket = bucket_ts_ns
                  AND inst_ret >= prev_inst_ret
                 THEN inst_ret - prev_inst_ret ELSE 0 END
        ) AS step_ret_delta,
        CASE WHEN COUNT(
                 CASE WHEN inst_prompt IS NOT NULL AND prev_inst_prompt IS NOT NULL
                       AND prev_inst_prompt_bucket = bucket_ts_ns
                      THEN 1 END
             ) > 0
             THEN SUM(
                 CASE WHEN inst_prompt IS NOT NULL AND prev_inst_prompt IS NOT NULL
                       AND prev_inst_prompt_bucket = bucket_ts_ns
                       AND inst_prompt >= prev_inst_prompt
                      THEN inst_prompt - prev_inst_prompt ELSE 0 END
             )
             ELSE NULL END AS step_prompt_delta,
        CASE WHEN COUNT(
                 CASE WHEN inst_gen IS NOT NULL AND prev_inst_gen IS NOT NULL
                       AND prev_inst_gen_bucket = bucket_ts_ns
                      THEN 1 END
             ) > 0
             THEN SUM(
                 CASE WHEN inst_gen IS NOT NULL AND prev_inst_gen IS NOT NULL
                       AND prev_inst_gen_bucket = bucket_ts_ns
                       AND inst_gen >= prev_inst_gen
                      THEN inst_gen - prev_inst_gen ELSE 0 END
             )
             ELSE NULL END AS step_gen_delta,
        MIN(
            CASE WHEN inst_gen IS NOT NULL AND prev_inst_gen IS NOT NULL
                  AND prev_inst_gen_bucket = bucket_ts_ns
                 THEN prev_inst_gen_ts_ns END
        ) AS step_prev_gen_ts_ns,
        CASE WHEN COUNT(
                 CASE WHEN inst_gen IS NOT NULL AND prev_inst_gen IS NOT NULL
                       AND prev_inst_gen_bucket = bucket_ts_ns
                       AND inst_gen >= prev_inst_gen
                       AND ts_ns > prev_inst_gen_ts_ns
                      THEN 1 END
             ) > 0
             THEN ROUND(SUM(
                 CASE WHEN inst_gen IS NOT NULL AND prev_inst_gen IS NOT NULL
                       AND prev_inst_gen_bucket = bucket_ts_ns
                       AND inst_gen >= prev_inst_gen
                       AND ts_ns > prev_inst_gen_ts_ns
                      THEN ((inst_gen - prev_inst_gen) * 1e9) / (ts_ns - prev_inst_gen_ts_ns)
                      ELSE 0.0 END
             ), 3)
             ELSE NULL END AS step_output_tok_s
    FROM inst_stepped
    GROUP BY node_id, ts_ns, bucket_ts_ns
),
inst_agg AS (
    SELECT
        node_id, bucket_ts_ns,
        SUM(COALESCE(step_ret_delta, 0)) AS ret_delta,
        COUNT(step_prompt_delta) AS prompt_cnt,
        SUM(step_prompt_delta) AS prompt_delta,
        COUNT(step_gen_delta) AS gen_cnt,
        SUM(step_gen_delta) AS gen_delta,
        MIN(CASE WHEN step_gen_delta IS NOT NULL THEN step_prev_gen_ts_ns END) AS min_prev_gen_ts_ns,
        MAX(CASE WHEN step_gen_delta IS NOT NULL THEN ts_ns END) AS max_curr_gen_ts_ns,
        MAX(step_output_tok_s) AS max_step_tok_s
    FROM inst_per_ts
    GROUP BY node_id, bucket_ts_ns
),
combined_agg AS (
    SELECT
        h.*,
        MAX(COALESCE(sr.ret_delta, 0) + COALESCE(ia.ret_delta, 0), 0) AS eff_ret_delta,
        (COALESCE(sp.prompt_cnt, 0) + COALESCE(ia.prompt_cnt, 0)) AS eff_prompt_cnt,
        MAX(COALESCE(sp.prompt_delta, 0) + COALESCE(ia.prompt_delta, 0), 0) AS eff_prompt_delta,
        (COALESCE(sg.gen_cnt, 0) + COALESCE(ia.gen_cnt, 0)) AS eff_gen_cnt,
        MAX(COALESCE(sg.gen_delta, 0) + COALESCE(ia.gen_delta, 0), 0) AS eff_gen_delta,
        CASE WHEN sg.min_prev_gen_ts_ns IS NULL THEN ia.min_prev_gen_ts_ns
             WHEN ia.min_prev_gen_ts_ns IS NULL THEN sg.min_prev_gen_ts_ns
             ELSE MIN(sg.min_prev_gen_ts_ns, ia.min_prev_gen_ts_ns) END AS min_prev_gen_ts_ns,
        CASE WHEN sg.max_curr_gen_ts_ns IS NULL THEN ia.max_curr_gen_ts_ns
             WHEN ia.max_curr_gen_ts_ns IS NULL THEN sg.max_curr_gen_ts_ns
             ELSE MAX(sg.max_curr_gen_ts_ns, ia.max_curr_gen_ts_ns) END AS max_curr_gen_ts_ns,
        CASE WHEN sg.max_step_tok_s IS NULL THEN ia.max_step_tok_s
             WHEN ia.max_step_tok_s IS NULL THEN sg.max_step_tok_s
             ELSE MAX(sg.max_step_tok_s, ia.max_step_tok_s) END AS max_step_tok_s
    FROM hw_agg AS h
    LEFT JOIN scalar_ret_agg AS sr ON sr.node_id = h.node_id AND sr.bucket_ts_ns = h.bucket_ts_ns
    LEFT JOIN scalar_prompt_agg AS sp ON sp.node_id = h.node_id AND sp.bucket_ts_ns = h.bucket_ts_ns
    LEFT JOIN scalar_gen_agg AS sg ON sg.node_id = h.node_id AND sg.bucket_ts_ns = h.bucket_ts_ns
    LEFT JOIN inst_agg AS ia ON ia.node_id = h.node_id AND ia.bucket_ts_ns = h.bucket_ts_ns
)
"""

_ROLLUP_UPSERT_TAIL_SQL = """
ON CONFLICT(granularity, node_id, bucket_ts_ns) DO UPDATE SET
    sample_count = excluded.sample_count,
    hbm_peak_pct_avg = excluded.hbm_peak_pct_avg,
    hbm_peak_pct_max = excluded.hbm_peak_pct_max,
    hbm_peak_pct_min = excluded.hbm_peak_pct_min,
    hbm_used_gib_avg = excluded.hbm_used_gib_avg,
    hbm_used_gib_max = excluded.hbm_used_gib_max,
    card_util_avg_pct_avg = excluded.card_util_avg_pct_avg,
    card_util_avg_pct_max = excluded.card_util_avg_pct_max,
    card_util_imbalance_pct_max = excluded.card_util_imbalance_pct_max,
    card_temp_max_c_max = excluded.card_temp_max_c_max,
    card_power_total_w_avg = excluded.card_power_total_w_avg,
    card_power_total_w_max = excluded.card_power_total_w_max,
    host_ram_pct_avg = excluded.host_ram_pct_avg,
    host_ram_pct_max = excluded.host_ram_pct_max,
    cpu_util_pct_avg = excluded.cpu_util_pct_avg,
    cpu_util_pct_max = excluded.cpu_util_pct_max,
    engine_kv_cache_usage_pct_avg = excluded.engine_kv_cache_usage_pct_avg,
    engine_kv_cache_usage_pct_max = excluded.engine_kv_cache_usage_pct_max,
    engine_cache_hit_rate_avg = excluded.engine_cache_hit_rate_avg,
    engine_queue_depth_max = excluded.engine_queue_depth_max,
    engine_running_requests_avg = excluded.engine_running_requests_avg,
    engine_running_requests_max = excluded.engine_running_requests_max,
    engine_retracted_delta = excluded.engine_retracted_delta,
    engine_prompt_tokens_delta = excluded.engine_prompt_tokens_delta,
    engine_generation_tokens_delta = excluded.engine_generation_tokens_delta,
    engine_output_tok_s_avg = excluded.engine_output_tok_s_avg,
    engine_output_tok_s_max = excluded.engine_output_tok_s_max,
    error_samples = excluded.error_samples
WHERE excluded.sample_count >= node_telemetry_rollup.sample_count
"""

ROLLUP_1M_SQL = (
    _COMBINED_ROLLUP_CTE_SQL
    + """
INSERT INTO node_telemetry_rollup (
    granularity, node_id, bucket_ts_ns, sample_count,
    hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
    hbm_used_gib_avg, hbm_used_gib_max,
    card_util_avg_pct_avg, card_util_avg_pct_max,
    card_util_imbalance_pct_max, card_temp_max_c_max,
    card_power_total_w_avg, card_power_total_w_max,
    host_ram_pct_avg, host_ram_pct_max,
    cpu_util_pct_avg, cpu_util_pct_max,
    engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
    engine_cache_hit_rate_avg, engine_queue_depth_max,
    engine_running_requests_avg, engine_running_requests_max,
    engine_retracted_delta, engine_prompt_tokens_delta,
    engine_generation_tokens_delta, engine_output_tok_s_avg,
    engine_output_tok_s_max, error_samples
)
SELECT
    '1m', node_id, bucket_ts_ns, sample_count,
    hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
    hbm_used_gib_avg, hbm_used_gib_max,
    card_util_avg_pct_avg, card_util_avg_pct_max,
    card_util_imbalance_pct_max, card_temp_max_c_max,
    card_power_total_w_avg, card_power_total_w_max,
    host_ram_pct_avg, host_ram_pct_max,
    cpu_util_pct_avg, cpu_util_pct_max,
    engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
    engine_cache_hit_rate_avg, engine_queue_depth_max,
    engine_running_requests_avg, engine_running_requests_max,
    eff_ret_delta,
    CASE WHEN eff_prompt_cnt >= 1 THEN eff_prompt_delta ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 THEN eff_gen_delta ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 AND max_curr_gen_ts_ns > min_prev_gen_ts_ns
         THEN ROUND((eff_gen_delta * 1e9) / (max_curr_gen_ts_ns - min_prev_gen_ts_ns), 3)
         ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 AND max_curr_gen_ts_ns > min_prev_gen_ts_ns
         THEN MAX(
             COALESCE(max_step_tok_s, 0.0),
             ROUND((eff_gen_delta * 1e9) / (max_curr_gen_ts_ns - min_prev_gen_ts_ns), 3)
         )
         ELSE NULL END,
    error_samples
FROM combined_agg
WHERE 1
"""
    + _ROLLUP_UPSERT_TAIL_SQL
)

ROLLUP_15M_SQL = (
    _COMBINED_ROLLUP_CTE_SQL
    + """
INSERT INTO node_telemetry_rollup (
    granularity, node_id, bucket_ts_ns, sample_count,
    hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
    hbm_used_gib_avg, hbm_used_gib_max,
    card_util_avg_pct_avg, card_util_avg_pct_max,
    card_util_imbalance_pct_max, card_temp_max_c_max,
    card_power_total_w_avg, card_power_total_w_max,
    host_ram_pct_avg, host_ram_pct_max,
    cpu_util_pct_avg, cpu_util_pct_max,
    engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
    engine_cache_hit_rate_avg, engine_queue_depth_max,
    engine_running_requests_avg, engine_running_requests_max,
    engine_retracted_delta, engine_prompt_tokens_delta,
    engine_generation_tokens_delta, engine_output_tok_s_avg,
    engine_output_tok_s_max, error_samples
)
SELECT
    '15m', combined_agg.node_id, combined_agg.bucket_ts_ns, sample_count,
    hbm_peak_pct_avg, hbm_peak_pct_max, hbm_peak_pct_min,
    hbm_used_gib_avg, hbm_used_gib_max,
    card_util_avg_pct_avg, card_util_avg_pct_max,
    card_util_imbalance_pct_max, card_temp_max_c_max,
    card_power_total_w_avg, card_power_total_w_max,
    host_ram_pct_avg, host_ram_pct_max,
    cpu_util_pct_avg, cpu_util_pct_max,
    engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
    engine_cache_hit_rate_avg, engine_queue_depth_max,
    engine_running_requests_avg, engine_running_requests_max,
    eff_ret_delta,
    CASE WHEN eff_prompt_cnt >= 1 THEN eff_prompt_delta ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 THEN eff_gen_delta ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 AND max_curr_gen_ts_ns > min_prev_gen_ts_ns
         THEN ROUND((eff_gen_delta * 1e9) / (max_curr_gen_ts_ns - min_prev_gen_ts_ns), 3)
         ELSE NULL END,
    CASE WHEN eff_gen_cnt >= 1 AND max_curr_gen_ts_ns > min_prev_gen_ts_ns
         THEN MAX(
             COALESCE(
                 (SELECT MAX(r1m.engine_output_tok_s_max)
                  FROM node_telemetry_rollup AS r1m
                  WHERE r1m.granularity = '1m'
                    AND r1m.node_id = combined_agg.node_id
                    AND r1m.bucket_ts_ns >= combined_agg.bucket_ts_ns
                    AND r1m.bucket_ts_ns < (combined_agg.bucket_ts_ns + ?4)),
                 0.0
             ),
             MAX(
                 COALESCE(max_step_tok_s, 0.0),
                 ROUND((eff_gen_delta * 1e9) / (max_curr_gen_ts_ns - min_prev_gen_ts_ns), 3)
             )
         )
         ELSE (
             SELECT MAX(r1m.engine_output_tok_s_max)
             FROM node_telemetry_rollup AS r1m
             WHERE r1m.granularity = '1m'
               AND r1m.node_id = combined_agg.node_id
               AND r1m.bucket_ts_ns >= combined_agg.bucket_ts_ns
               AND r1m.bucket_ts_ns < (combined_agg.bucket_ts_ns + ?5)
         ) END,
    error_samples
FROM combined_agg
WHERE 1
"""
    + _ROLLUP_UPSERT_TAIL_SQL
)

DELETE_IDLE_RAW_SQL = "DELETE FROM node_telemetry_raw WHERE run_id IS NULL AND ts_ns < ?"
DELETE_EXP_RAW_SQL = "DELETE FROM node_telemetry_raw WHERE run_id IS NOT NULL AND ts_ns < ?"
PRUNE_KNOWN_NODES_SQL = """
DELETE FROM telemetry_known_nodes
WHERE NOT EXISTS (
    SELECT 1 FROM node_runtime_snapshot AS s WHERE s.node_id = telemetry_known_nodes.node_id
)
AND NOT EXISTS (
    SELECT 1 FROM node_telemetry_raw AS r WHERE r.node_id = telemetry_known_nodes.node_id
)
"""


def rollup_1m_params(since_1m_ns: int) -> tuple[int, ...]:
    return (NS_PER_MIN, NS_PER_MIN, since_1m_ns)


def rollup_15m_params(since_15m_ns: int) -> tuple[int, ...]:
    return (NS_PER_15M, NS_PER_15M, since_15m_ns, NS_PER_15M, NS_PER_15M)


def _last_changes(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT changes() AS cnt").fetchone()
    return max(0, int(row["cnt"] or 0)) if row is not None else 0


def read_telemetry_meta_int(conn: sqlite3.Connection, key: str, default: int = 0) -> int:
    row = conn.execute("SELECT int_val FROM telemetry_meta WHERE key = ?", (key,)).fetchone()
    return int(row["int_val"]) if row is not None else int(default)


def persist_min_dirty_ts_if_behind(
    conn: sqlite3.Connection,
    *,
    batch_min_ts_ns: int,
    watermark_ns: int,
    updated_at: str,
) -> None:
    if watermark_ns <= 0 or batch_min_ts_ns >= watermark_ns:
        return
    clamped_dirty = max(max(0, watermark_ns - MAX_BACKFILL_WINDOW_NS), int(batch_min_ts_ns))
    conn.execute(
        """
        INSERT INTO telemetry_meta(key, int_val, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            int_val = CASE
                WHEN telemetry_meta.int_val <= 0 THEN excluded.int_val
                ELSE MIN(telemetry_meta.int_val, excluded.int_val)
            END,
            updated_at = excluded.updated_at
        """,
        (META_KEY_MIN_DIRTY_TS, clamped_dirty, updated_at),
    )


def execute_rollup_and_retention(
    pool: TelemetryConnManager,
    *,
    eff_now: int,
    mem_min_dirty_ts_ns: int | None,
    raw_idle_ttl_sec: int,
    raw_exp_ttl_sec: int,
    rollup_1m_ttl_sec: int,
    rollup_15m_ttl_sec: int,
    progress_ttl_sec: int,
    event_ttl_sec: int,
) -> tuple[dict[str, int], int]:
    """Run bucket-aligned incremental 1m/15m rollups, TTL deletes, and incremental vacuum."""
    counts: dict[str, int] = {}
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with pool.write_tx() as conn:
        watermark_ns = read_telemetry_meta_int(conn, META_KEY_ROLLUP_WATERMARK, 0)
        persisted_dirty = read_telemetry_meta_int(conn, META_KEY_MIN_DIRTY_TS, 0)
        dirty_candidates = [
            int(ts) for ts in (persisted_dirty, mem_min_dirty_ts_ns) if ts is not None and int(ts) > 0
        ]

        if watermark_ns <= 0:
            raw_since_ns = 0
        else:
            backfill_floor = max(0, watermark_ns - MAX_BACKFILL_WINDOW_NS)
            overlap_floor = max(0, watermark_ns - NS_PER_MIN)
            raw_since_ns = max(backfill_floor, min([*dirty_candidates, overlap_floor]))

        since_1m_ns = (raw_since_ns // NS_PER_MIN) * NS_PER_MIN
        since_15m_ns = (raw_since_ns // NS_PER_15M) * NS_PER_15M

        conn.execute(ROLLUP_1M_SQL, rollup_1m_params(since_1m_ns))
        counts["rollup_1m_rows"] = _last_changes(conn)

        conn.execute(ROLLUP_15M_SQL, rollup_15m_params(since_15m_ns))
        counts["rollup_15m_rows"] = _last_changes(conn)

        # Hit covering idx_node_telemetry_raw_ts; clamp watermark at eff_now so a forward-skewed
        # node clock cannot pull the watermark ahead of normal nodes.
        max_row = conn.execute("SELECT MAX(ts_ns) AS max_ts FROM node_telemetry_raw").fetchone()
        max_raw_ts_ns = int(max_row["max_ts"] or 0) if max_row is not None else 0
        new_watermark_ns = watermark_ns
        if max_raw_ts_ns > 0:
            new_watermark_ns = max(watermark_ns, min(eff_now, max_raw_ts_ns))
            conn.execute(
                """
                INSERT INTO telemetry_meta(key, int_val, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    int_val = excluded.int_val,
                    updated_at = excluded.updated_at
                """,
                (META_KEY_ROLLUP_WATERMARK, new_watermark_ns, now_iso),
            )
        conn.execute("DELETE FROM telemetry_meta WHERE key = ?", (META_KEY_MIN_DIRTY_TS,))

        idle_cutoff = eff_now - max(0, int(raw_idle_ttl_sec)) * NS_PER_SEC
        exp_cutoff = eff_now - max(0, int(raw_exp_ttl_sec)) * NS_PER_SEC
        r1m_cutoff = eff_now - max(0, int(rollup_1m_ttl_sec)) * NS_PER_SEC
        r15m_cutoff = eff_now - max(0, int(rollup_15m_ttl_sec)) * NS_PER_SEC
        prog_cutoff = eff_now - max(0, int(progress_ttl_sec)) * NS_PER_SEC
        ev_cutoff = eff_now - max(0, int(event_ttl_sec)) * NS_PER_SEC

        conn.execute(DELETE_IDLE_RAW_SQL, (idle_cutoff,))
        counts["pruned_raw_idle"] = _last_changes(conn)
        conn.execute(DELETE_EXP_RAW_SQL, (exp_cutoff,))
        counts["pruned_raw_exp"] = _last_changes(conn)
        conn.execute(PRUNE_KNOWN_NODES_SQL)
        counts["pruned_known_nodes"] = _last_changes(conn)
        conn.execute(
            "DELETE FROM node_telemetry_rollup WHERE granularity = '1m' AND bucket_ts_ns < ?",
            (r1m_cutoff,),
        )
        counts["pruned_rollup_1m"] = _last_changes(conn)
        conn.execute(
            "DELETE FROM node_telemetry_rollup WHERE granularity = '15m' AND bucket_ts_ns < ?",
            (r15m_cutoff,),
        )
        counts["pruned_rollup_15m"] = _last_changes(conn)
        conn.execute("DELETE FROM run_progress_samples WHERE ts_ns < ?", (prog_cutoff,))
        counts["pruned_progress"] = _last_changes(conn)
        conn.execute("DELETE FROM observability_events WHERE ts_ns < ?", (ev_cutoff,))
        counts["pruned_events"] = _last_changes(conn)

    with pool.write_raw() as conn:
        try:
            conn.execute("PRAGMA incremental_vacuum(200);")
        except sqlite3.OperationalError:
            pass

    return counts, new_watermark_ns
