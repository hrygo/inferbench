"""Regression & performance tests for Offline Mirror Issues 01-04 (routing, multi-engine latency, clustered series, single-pass stage)."""

from __future__ import annotations

import gzip
import json
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from inferbench.adapters.collectors.engine_prom import parse_prometheus_text
from inferbench.adapters.export.cluster_metrics_mirror import (
    _match_per_instance,
    _parse_metrics_endpoint,
    compute_window_histogram_quantile_ms,
    materialize_instance_metrics_stream,
)
from inferbench.adapters.storage._mirror_ro_pool import MirrorReadOnlyConnPool
from inferbench.adapters.storage.mirror_stage_repo import SqliteMirrorStageRepo
from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.domain.models import Arch, CardTelemetry, Node, NodeCapabilities, NodeStatus, TelemetrySample, Vendor
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_UI_DIR = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def test_p1_multi_engine_prom_latency_unit_scaling_and_rfc8259_buckets(tmp_path: Path) -> None:
    """Issue 02: vLLM V1, Ascend MindIE (ms -> s), and TRT-LLM (us -> s) latency + histogram buckets."""
    vllm_v1_text = """
vllm:prompt_tokens_total 5000
vllm:generation_tokens_total 2000
vllm:request_time_to_first_token_seconds_bucket{le="0.1"} 8
vllm:request_time_to_first_token_seconds_bucket{le="0.5"} 19
vllm:request_time_to_first_token_seconds_bucket{le="+Inf"} 20
vllm:request_time_to_first_token_seconds_sum 3.2
vllm:request_time_to_first_token_seconds_count 20
vllm:inter_token_latency_seconds_bucket{le="0.02"} 90
vllm:inter_token_latency_seconds_bucket{le="0.05"} 100
vllm:inter_token_latency_seconds_bucket{le="+Inf"} 100
vllm:inter_token_latency_seconds_sum 1.8
vllm:inter_token_latency_seconds_count 100
"""
    snap_v1 = parse_prometheus_text(vllm_v1_text)
    assert snap_v1.ttft_sum_s == pytest.approx(3.2)
    assert snap_v1.ttft_count == 20
    assert snap_v1.tpot_sum_s == pytest.approx(1.8)
    assert snap_v1.tpot_count == 100
    assert snap_v1.ttft_buckets == [[0.1, 8.0], [0.5, 19.0], ["+Inf", 20.0]]

    mindie_ms_text = """
mindie_llm_prompt_tokens_total 4000
mindie_llm_generation_tokens_total 1600
mindie_llm_first_token_latency_milliseconds_bucket{le="100"} 12
mindie_llm_first_token_latency_milliseconds_bucket{le="300"} 19
mindie_llm_first_token_latency_milliseconds_bucket{le="+Inf"} 20
mindie_llm_first_token_latency_milliseconds_sum 2400.0
mindie_llm_first_token_latency_milliseconds_count 20
mindie_llm_decode_latency_milliseconds_bucket{le="20"} 70
mindie_llm_decode_latency_milliseconds_bucket{le="40"} 80
mindie_llm_decode_latency_milliseconds_bucket{le="+Inf"} 80
mindie_llm_decode_latency_milliseconds_sum 1600.0
mindie_llm_decode_latency_milliseconds_count 80
"""
    snap_mindie = parse_prometheus_text(mindie_ms_text)
    # _sum and finite bucket `le` scaled from ms -> s; _count and +Inf count untouched!
    assert snap_mindie.ttft_sum_s == pytest.approx(2.4)
    assert snap_mindie.ttft_count == 20
    assert snap_mindie.tpot_sum_s == pytest.approx(1.6)
    assert snap_mindie.tpot_count == 80
    assert snap_mindie.ttft_buckets == [[0.1, 12.0], [0.3, 19.0], ["+Inf", 20.0]]
    assert snap_mindie.tpot_buckets == [[0.02, 70.0], [0.04, 80.0], ["+Inf", 80.0]]

    trtllm_us_text = """
trtllm_time_to_first_token_us_bucket{dp="0",le="100000"} 5
trtllm_time_to_first_token_us_bucket{dp="1",le="100000"} 7
trtllm_time_to_first_token_us_bucket{dp="0",le="+Inf"} 6
trtllm_time_to_first_token_us_bucket{dp="1",le="+Inf"} 8
trtllm_time_to_first_token_us_sum{dp="0"} 500000
trtllm_time_to_first_token_us_sum{dp="1"} 700000
trtllm_time_to_first_token_us_count{dp="0"} 6
trtllm_time_to_first_token_us_count{dp="1"} 8
nv_trt_llm_inter_token_latency_us_sum 900000
nv_trt_llm_inter_token_latency_us_count 45
"""
    snap_trt = parse_prometheus_text(trtllm_us_text)
    assert snap_trt.ttft_sum_s == pytest.approx(1.2)
    assert snap_trt.ttft_count == 14
    assert snap_trt.tpot_sum_s == pytest.approx(0.9)
    assert snap_trt.tpot_count == 45
    assert snap_trt.ttft_buckets == [[0.1, 12.0], ["+Inf", 14.0]]
    # Strict RFC 8259 JSON check (allow_nan=False must never raise on "+Inf")
    encoded = json.dumps({"metrics_url": "metrics://127.0.0.1:8000/metrics", **snap_trt.to_dict()}, allow_nan=False)
    assert '"+Inf"' in encoded

    # TelemetrySample + SqliteTelemetryStore top-level engine latency persistence round-trip
    sample = TelemetrySample(
        ts_ns=1_700_000_000_000_000_000,
        node_id="node-01",
        vendor=Vendor.ASCEND,
        engine_generation_tokens_total=1600,
        engine_ttft_sum_s=2.4,
        engine_ttft_count=20,
        engine_tpot_sum_s=1.6,
        engine_tpot_count=80,
        cards=(CardTelemetry(card_index=0, hbm_used_gib=30.0, hbm_total_gib=64.0, hbm_pct=46.8),),
        per_instance=({"metrics_url": "metrics://127.0.0.1:30001/metrics", **snap_mindie.to_dict()},),
    )
    tstore = SqliteTelemetryStore(tmp_path / "telemetry.db")
    tstore.insert_node_samples([(sample, {"node_id": "node-01"})])
    rows = tstore.query_node_telemetry(
        "node-01",
        since_ts_ns=1_699_999_000_000_000_000,
        until_ts_ns=1_700_001_000_000_000_000,
        granularity="raw",
    )["samples"]
    assert len(rows) == 1
    assert rows[0]["engine_ttft_sum_s"] == pytest.approx(2.4)
    assert rows[0]["engine_ttft_count"] == 20
    assert rows[0]["engine_tpot_sum_s"] == pytest.approx(1.6)
    assert rows[0]["engine_tpot_count"] == 80


def test_p1_endpoint_matching_port_ambiguity_guard_and_histogram_p95(tmp_path: Path) -> None:
    """Issue 02: schemeless host:port parsing, loopback->node IP matching, shared-port refusal, and histogram P95."""
    assert _parse_metrics_endpoint("127.0.0.1:30001") == ("127.0.0.1", 30001, "/metrics")
    assert _parse_metrics_endpoint("metrics://198.51.100.10:30001/metrics/") == (
        "198.51.100.10",
        30001,
        "/metrics",
    )

    # Level 3 unique port fold: service member registered with node IP, agent scraped via 127.0.0.1
    per_inst = [{"metrics_url": "metrics://127.0.0.1:30001/metrics", "generation_tokens_total": 999}]
    matched = _match_per_instance(
        per_inst,
        ["198.51.100.10:30001/metrics"],
        instance_id="node-01:ns-infer/pod-a:pod-a:::",
        node_member_count=2,
        member_port_counts={(30001, "/metrics"): 1},
    )
    assert matched is not None and matched.get("generation_tokens_total") == 999

    # Refuses port folding when 2 K8s pods on the same node share port 8000 (member_port_counts == 2)
    ambiguous = _match_per_instance(
        [{"metrics_url": "metrics://127.0.0.1:8000/metrics", "generation_tokens_total": 555}],
        ["198.51.100.21:8000/metrics"],
        instance_id="node-01:ns-infer/pod-1:pod-1:::",
        node_member_count=2,
        member_port_counts={(8000, "/metrics"): 2},
    )
    assert ambiguous is None

    # Histogram differential quantile P95 calculation
    prev_b = [[0.1, 10], [0.2, 20], [0.5, 20], ["+Inf", 20]]
    curr_b = [[0.1, 20], [0.2, 100], [0.5, 120], ["+Inf", 120]]
    # Cumulative deltas: <=0.1s: 10, <=0.2s: 80, <=0.5s: 100 (total=100, rank=95 -> 0.2 + (15/20)*0.3 = 0.425s = 425.0ms)
    p95_ms = compute_window_histogram_quantile_ms(prev_b, curr_b, dt_sec=30.0, quantile=0.95)
    assert p95_ms == pytest.approx(425.0)

    # Single-member node top-level fallback + histogram P95 materialization
    base_ns = 1_700_000_000_000_000_000
    members = [
        {
            "service_id": "svc-single",
            "service_name": "SingleNodeSvc",
            "instance_id": "node-01:ns-infer/pod-single:pod-single:::",
            "node_id": "node-01",
            "role": "unified",
            "model": "Model-A",
            "engine": "mindie",
            "physical_device_indices": [0, 1],
            "metrics_urls": ["198.51.100.10:30001/metrics"],
        }
    ]
    raw_rows = [
        {
            "node_id": "node-01",
            "ts_ns": base_ns,
            "hbm_peak_pct": 60.0,
            "engine_kv_cache_usage_pct": 42.0,
            "engine_prompt_tokens_total": 1000,
            "engine_generation_tokens_total": 500,
            "engine_ttft_sum_s": 1.0,
            "engine_ttft_count": 10,
            "engine_tpot_sum_s": 0.4,
            "engine_tpot_count": 20,
            "per_instance": [],
        },
        {
            "node_id": "node-01",
            "ts_ns": base_ns + 10_000_000_000,
            "hbm_peak_pct": 64.0,
            "engine_kv_cache_usage_pct": 45.0,
            "engine_prompt_tokens_total": 1500,
            "engine_generation_tokens_total": 900,
            "engine_ttft_sum_s": 2.2,
            "engine_ttft_count": 20,
            "engine_tpot_sum_s": 0.9,
            "engine_tpot_count": 40,
            "per_instance": [],
        },
    ]
    summaries, wide_cnt = materialize_instance_metrics_stream(
        iter(raw_rows),
        service_members=members,
        wide_gz_path=tmp_path / "wide.jsonl.gz",
        summary_csv_path=tmp_path / "summary.csv",
    )
    assert wide_cnt == 2
    assert len(summaries) == 1
    assert summaries[0]["output_tok_s_avg"] == pytest.approx(40.0)
    assert summaries[0]["engine_ttft_win_avg_ms"] == pytest.approx(120.0)
    assert summaries[0]["engine_tpot_win_avg_ms"] == pytest.approx(25.0)


def test_p0_p2_p3_k8s_slash_routing_coalesce_sort_single_pass_stage_and_coverage(tmp_path: Path) -> None:
    """Issues 01, 03, 04: K8s slash instance_id series routing, COALESCE latency sort, single-pass stage, and lightweight unavailable_reason."""
    src_svc = ControlPlaneService(state_dir=tmp_path / "src", cluster_token="tok-admin")
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    src_svc.repo.upsert_node(
        Node(
            node_id="node-01",
            hostname="host-01",
            host_ip="198.51.100.10",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=4,
            status=NodeStatus.ONLINE,
            capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_count=4, hbm_per_card_gib=64.0),
        )
    )
    slash_inst_a = "node-01:ns-infer/infer-pod-a0:infer-pod-a0:::"
    slash_inst_b = "node-01:ns-infer/infer-pod-b1:infer-pod-b1:::"
    with sqlite3.connect(str(src_svc.db_path)) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO inference_services (
                service_id, display_name, source, target_kind, architecture, status,
                models_json, entry_urls_json, topology_fingerprint, discovered_snapshot_json,
                user_overrides_json, created_at, updated_at
            ) VALUES ('svc-k8s', 'K8s-Infer', 'discovered', 'direct', 'standalone', 'active', '["Model-X"]', '[]', 'fp', '{}', '{}', ?, ?)""",
            (now_iso, now_iso),
        )
        for iid, devs, port in ((slash_inst_a, [0, 1], 30001), (slash_inst_b, [2, 3], 30002)):
            conn.execute(
                """INSERT OR REPLACE INTO inference_service_members (
                    service_id, node_id, instance_id, role,
                    physical_device_indices_json, device_attribution_source, metrics_urls_json
                ) VALUES ('svc-k8s', 'node-01', ?, 'unified', ?, 'proc_env', ?)""",
                (iid, json.dumps(devs), json.dumps([f"198.51.100.10:{port}/metrics"])),
            )

    base_ns = int(time.time() * 1_000_000_000) - 300 * 1_000_000_000
    samples: list[tuple[TelemetrySample, dict[str, Any]]] = []
    for i in range(8):
        per_inst = (
            {
                "metrics_url": "metrics://127.0.0.1:30001/metrics",
                "prompt_tokens_total": 1000 + i * 200,
                "generation_tokens_total": 500 + i * 100,
                "kv_cache_usage_pct": 45.0 + i,
                "ttft_sum_s": 1.0 + i * 0.3,
                "ttft_count": 10 + i * 2,
                "tpot_sum_s": 0.4 + i * 0.08,
                "tpot_count": 20 + i * 4,
                "ttft_buckets": [[0.1, 5 + i], [0.25, 10 + i * 2], ["+Inf", 10 + i * 2]],
                "tpot_buckets": [[0.015, 10 + i * 2], [0.035, 20 + i * 4], ["+Inf", 20 + i * 4]],
            },
            {
                "metrics_url": "metrics://127.0.0.1:30002/metrics",
                "prompt_tokens_total": 800 + i * 100,
                "generation_tokens_total": 400 + i * 80,
                "kv_cache_usage_pct": 35.0 + i,
                "ttft_sum_s": 0.5 + i * 0.08,
                "ttft_count": 10 + i * 2,
                "tpot_sum_s": 0.2 + i * 0.03,
                "tpot_count": 20 + i * 4,
            },
        )
        samples.append(
            (
                TelemetrySample(
                    ts_ns=base_ns + i * 20_000_000_000,
                    node_id="node-01",
                    vendor=Vendor.HYGON,
                    cards=tuple(CardTelemetry(card_index=c, hbm_used_gib=40.0, hbm_total_gib=64.0, hbm_pct=62.5) for c in range(4)),
                    per_instance=per_inst,
                ),
                {"node_id": "node-01"},
            )
        )
    src_svc.telemetry_store.insert_node_samples(samples)

    # Export standard + lightweight archives
    std_rec = src_svc.create_mirror_export({"mode": "cluster_metrics_only", "profile": "standard"})
    lw_rec = src_svc.create_mirror_export({"mode": "cluster_metrics_only", "profile": "lightweight"})
    std_bytes = Path(std_rec["archive_path"]).read_bytes()
    lw_bytes = Path(lw_rec["archive_path"]).read_bytes()

    dst_svc = ControlPlaneService(state_dir=tmp_path / "dst", runtime_mode="offline")
    client = TestClient(create_control_fastapi_app(dst_svc))

    # Single-pass HTTP stage -> zero lingering .part files in .staging
    st_resp = client.post("/v1/mirrors/import/stage?filename=std.tar.gz", content=std_bytes)
    assert st_resp.status_code == 200, st_resp.text
    staging_dir = dst_svc.artifacts_dir / ".staging"
    assert list(staging_dir.glob("*.part")) == []
    cm_resp = client.post("/v1/mirrors/import/commit", json={"staged_token": st_resp.json()["staged_token"]})
    assert cm_resp.status_code == 200, cm_resp.text
    batch_id = cm_resp.json()["batch_id"]
    cov = cm_resp.json()["analysis_summary"]["metrics_coverage"]
    assert cov["total_instances"] == 2
    assert cov["engine_p95_covered_instances"] == 1
    assert cov["engine_latency_covered_instances"] == 2
    assert cov["has_wide_series"] is True

    # Query-param series endpoint with K8s slash instance_id -> HTTP 200 (zero 404!)
    q_series = client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances/series",
        params={"instance_id": slash_inst_a, "service_id": "svc-k8s", "max_points": 50},
    )
    assert q_series.status_code == 200, q_series.text
    q_body = q_series.json()
    assert q_body["series_available"] is True
    assert q_body["unavailable_reason"] is None
    assert q_body["count"] >= 2
    assert any(pt.get("engine_ttft_win_p95_ms") is not None for pt in q_body["points"])
    assert any(pt.get("engine_tpot_win_p95_ms") is not None for pt in q_body["points"])

    # Backward-compatible :path endpoint ALSO handles raw slash and %2F slash IDs without 404!
    p_series_raw = client.get(f"/v1/mirrors/batches/{batch_id}/metrics/instances/{slash_inst_a}/series")
    assert p_series_raw.status_code == 200
    assert p_series_raw.json()["count"] == q_body["count"]

    encoded_slash_id = slash_inst_a.replace("/", "%2F")
    p_series_enc = client.get(f"/v1/mirrors/batches/{batch_id}/metrics/instances/{encoded_slash_id}/series")
    assert p_series_enc.status_code == 200
    assert p_series_enc.json()["count"] == q_body["count"]

    # COALESCE latency sort: slash_inst_a has higher engine TTFT (~150ms+) than slash_inst_b (~40ms)
    sorted_desc = client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"sort_by": "ttft_p95_ms", "sort_dir": "desc"},
    ).json()["items"]
    assert [r["instance_id"] for r in sorted_desc] == [slash_inst_a, slash_inst_b]

    sorted_asc = client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"sort_by": "ttft_p95_ms", "sort_dir": "asc"},
    ).json()["items"]
    assert [r["instance_id"] for r in sorted_asc] == [slash_inst_b, slash_inst_a]

    # Lightweight import -> series_available=False, unavailable_reason="lightweight_profile"
    st_lw = client.post("/v1/mirrors/import/stage?filename=lw.tar.gz", content=lw_bytes).json()
    cm_lw = client.post("/v1/mirrors/import/commit", json={"staged_token": st_lw["staged_token"]}).json()
    lw_series = client.get(
        f"/v1/mirrors/batches/{cm_lw['batch_id']}/metrics/instances/series",
        params={"instance_id": slash_inst_a},
    ).json()
    assert lw_series["series_available"] is False
    assert lw_series["unavailable_reason"] == "lightweight_profile"

    # Stale .part cleanup preserves fresh active upload and reaps stale/startup .part files
    fresh_part = staging_dir / ".upload_active.part"
    stale_part = staging_dir / ".upload_stale.part"
    fresh_part.write_bytes(b"active")
    stale_part.write_bytes(b"stale")
    old_ts = time.time() - 3600
    import os
    os.utime(stale_part, (old_ts, old_ts))
    reaped_periodic = dst_svc.mirror_repo.cleanup_staging_dir(staging_dir, part_max_age_sec=1800)
    assert reaped_periodic >= 1
    assert fresh_part.exists() and not stale_part.exists()
    reaped_startup = dst_svc.mirror_repo.recover_zombie_tasks(staging_dir=staging_dir)
    assert reaped_startup["reaped_files"] >= 1
    assert not fresh_part.exists()


def test_p2_clustered_series_perf_ro_pool_concurrency_and_streaming_downsample(tmp_path: Path) -> None:
    """Issue 03: WITHOUT ROWID clustered PK series lookup < 25ms, RO pool exclusive checkout + eviction, and streaming stride."""
    db_path = tmp_path / "catalog.db"
    SqliteMirrorStageRepo(db_path)
    store = SqliteOfflineSnapshotStore(catalog_db_path=db_path, state_dir=tmp_path)

    wide_gz = tmp_path / "wide_5k.jsonl.gz"
    base_ns = 1_700_000_000_000_000_000
    target_inst = "node-02:ns-infer/pod-target-7:pod-target-7:::"
    with gzip.open(wide_gz, "wt", encoding="utf-8", compresslevel=3) as fh:
        for idx in range(5000):
            iid = target_inst if (idx % 25 == 7) else f"node-01:ns-infer/pod-{idx % 25}:pod-{idx % 25}:::"
            fh.write(
                json.dumps(
                    {
                        "ts_ns": base_ns + idx * 1_000_000_000,
                        "instance_id": iid,
                        "service_id": "svc-perf",
                        "node_id": "node-02" if iid == target_inst else "node-01",
                        "role": "unified",
                        "output_tok_s": 120.0 + (idx % 30),
                        "engine_ttft_win_p95_ms": 180.0 + (idx % 20),
                        "engine_tpot_win_p95_ms": 22.0 + (idx % 5),
                        "inst_hbm_peak_pct": 88.5,
                        "engine_kv_cache_usage_pct": 54.0,
                    }
                )
                + "\n"
            )

    raw_rows = [
        {"node_id": "node-01", "ts_ns": base_ns + i * 1_000_000_000, "hbm_peak_pct": float(i % 100)}
        for i in range(1500)
    ]
    store.create_snapshot_from_parsed(
        snapshot_id="MB-PERF01",
        manifest={"schema_version": "inferbench.mirror.v2", "profile": "standard", "data_min_ts_ns": base_ns, "data_max_ts_ns": base_ns + 5000 * 1_000_000_000},
        archive_sha256="f" * 64,
        source_filename="perf.tar.gz",
        imported_by="human",
        nodes=[{"node_id": "node-01"}],
        runtime_snapshots=[],
        services=[],
        service_snapshots=[],
        node_topologies=[],
        topology_revisions=[],
        topology_changes=[],
        global_topology={},
        rollup_rows=[],
        raw_rows=raw_rows,
        service_rollup_rows=[],
        highlight_windows=[],
        events=[],
        linked_experiments=[],
        analysis_summary={},
        instance_metrics_rows=[],
        wide_gz_path=wide_gz,
        make_active=True,
    )
    # Remove source wide_gz to prove queries hit clustered mirror_instance_metrics_series inside mirror.db!
    wide_gz.unlink()

    # Warm once, then measure clustered PK range scan latency
    warm = store.query_instance_series("MB-PERF01", target_inst, max_points=120)
    assert warm["series_available"] is True and warm["count"] == 120

    t0 = time.perf_counter()
    res = store.query_instance_series("MB-PERF01", target_inst, service_id="svc-perf", max_points=120)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res["count"] == 120
    assert elapsed_ms < 25.0, f"Clustered series query took {elapsed_ms:.2f}ms (>= 25ms)"

    # Verify EXPLAIN QUERY PLAN uses clustered PRIMARY KEY without full scan and PRAGMA query_only rejects writes
    mirror_db_path = store.snapshot_dir("MB-PERF01") / "mirror.db"
    pool = MirrorReadOnlyConnPool(max_snapshots=2, max_conns_per_snapshot=2)
    with pool.acquire("MB-PERF01", mirror_db_path) as conn:
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN SELECT ts_ns, output_tok_s FROM mirror_instance_metrics_series WHERE instance_id = ? ORDER BY ts_ns ASC",
            (target_inst,),
        ).fetchall()
        plan_text = " ".join(str(tuple(r)) for r in plan_rows).upper()
        assert "PRIMARY KEY" in plan_text
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM mirror_meta")

    # Concurrent checkout + mid-flight generation eviction safety
    errors: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for step in range(15):
                with pool.acquire("MB-PERF01", mirror_db_path) as c:
                    cnt = c.execute(
                        "SELECT COUNT(*) FROM mirror_instance_metrics_series WHERE instance_id = ?",
                        (target_inst,),
                    ).fetchone()[0]
                    assert cnt == 200
                if tid == 0 and step == 5:
                    pool.evict("MB-PERF01")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    pool.close_all()
    assert errors == []

    # Streaming stride downsampling preserves exact endpoints and cap without _ib_rn window column
    nt = store.query_node_telemetry("MB-PERF01", "node-01", granularity="raw", limit=100)
    assert nt["total_points"] == 1500
    assert len(nt["points"]) == 100
    assert nt["points"][0]["ts_ns"] == base_ns
    assert nt["points"][-1]["ts_ns"] == base_ns + 1499 * 1_000_000_000
    assert "_ib_rn" not in nt["points"][0]
    store.close()


def test_p0_p2_frontend_js_latency_badges_4card_series_and_batch_dedup() -> None:
    """Execute app-offline-metrics.js in Node VM to verify honest basis tags, 4-card series, query-param URL, and batch dedup."""
    node = shutil.which("node") or ("/opt/homebrew/bin/node" if Path("/opt/homebrew/bin/node").is_file() else None)
    if not node:
        pytest.skip("node binary not installed")

    script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

const dom = {
  "offline-instance-tbody": { innerHTML: "", classList: { toggle() {}, remove() {} } },
  "offline-metrics-pager-info": { textContent: "" },
  "btn-offline-metrics-prev": { disabled: false },
  "btn-offline-metrics-next": { disabled: false },
  "offline-metrics-coverage-bar": { hidden: true, innerHTML: "" },
};
const calls = [];
const sandbox = {
  console,
  URLSearchParams,
  Date,
  Math,
  Number,
  String,
  Array,
  Object,
  Promise,
  $: (id) => dom[id] || null,
  esc: (s) => String(s ?? ""),
  friendlyError: (e) => String(e && e.message ? e.message : e),
  offlineState: {
    batches: [{ batch_id: "MB-TEST01", profile: "standard" }],
    metrics: {
      batchId: "MB-TEST01",
      page: 1,
      pageSize: 20,
      total: 3,
      loading: false,
      items: [
        { service_id: "svc-a", instance_id: "node-01:ns-a/pod-0:pod-0:::", node_id: "node-01", role: "unified", output_tok_s_avg: 150.2, ttft_p95_ms: 120.4, tpot_p95_ms: 18.5, kv_cache_pct_peak: 40, hbm_pct_peak: 82 },
        { service_id: "svc-a", instance_id: "node-01:ns-a/pod-1:pod-1:::", node_id: "node-01", role: "unified", output_tok_s_avg: 95.0, ttft_p95_ms: null, engine_ttft_win_p95_ms: 210.6, tpot_p95_ms: null, engine_tpot_win_avg_ms: 26.3, kv_cache_pct_peak: 35, hbm_pct_peak: 80 },
        { service_id: "svc-a", instance_id: "node-01:ns-a/pod-2:pod-2:::", node_id: "node-01", role: "unified", output_tok_s_avg: 50.0, ttft_p95_ms: null, tpot_p95_ms: null, kv_cache_pct_peak: 20, hbm_pct_peak: 75 }
      ],
      expanded: {},
      seriesCache: {}
    }
  },
  fetchJson: async (url) => {
    calls.push(url);
    if (url.includes("/v1/mirrors/batches?")) {
      await new Promise((r) => setTimeout(r, 15));
      return { items: [{ batch_id: "MB-TEST01" }] };
    }
    return {
      series_available: true,
      unavailable_reason: null,
      points: [
        { ts_ns: 1, output_tok_s: 90, engine_ttft_win_p95_ms: 200, engine_tpot_win_avg_ms: 25, engine_kv_cache_usage_pct: 34 },
        { ts_ns: 2, output_tok_s: 100, engine_ttft_win_p95_ms: 220, engine_tpot_win_avg_ms: 27, engine_kv_cache_usage_pct: 36 }
      ]
    };
  }
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {
  sandbox.renderInstanceMetricsTable();
  const html1 = dom["offline-instance-tbody"].innerHTML;
  if (!html1.includes(">P95</em>") || !html1.includes(">引擎P95</em>") || !html1.includes(">均值</em>")) {
    throw new Error("Missing honest latency basis badges: " + html1);
  }
  if (dom["offline-metrics-coverage-bar"].hidden) {
    throw new Error("Expected coverage bar to be visible for partial/fallback coverage");
  }

  // Expand K8s slash instance row and verify query-param URL + 4 sparkline cards
  const key = "svc-a|node-01:ns-a/pod-1:pod-1:::|node-01|unified";
  const btn = {
    getAttribute: (k) => ({
      "data-expand-instance": key,
      "data-inst-id": "node-01:ns-a/pod-1:pod-1:::",
      "data-svc-id": "svc-a",
      "data-node-id": "node-01",
      "data-role": "unified"
    }[k] || "")
  };
  await sandbox.toggleInstanceSeries(btn);
  const seriesUrl = calls.find((u) => u.includes("/series?"));
  if (!seriesUrl || !seriesUrl.includes("/metrics/instances/series?") || !seriesUrl.includes("instance_id=node-01%3Ans-a%2Fpod-1")) {
    throw new Error("Unexpected series URL: " + seriesUrl);
  }
  const html2 = dom["offline-instance-tbody"].innerHTML;
  const cardMatches = html2.match(/class="offline-series-card"/g) || [];
  if (cardMatches.length !== 4 || !html2.includes("TTFT (引擎P95)") || !html2.includes("TPOT (均值)")) {
    throw new Error("Expected 4 sparkline cards with fallback labels, got: " + cardMatches.length);
  }

  // Concurrent fetchMirrorBatchesShared deduplication
  const beforeCnt = calls.filter((u) => u.includes("/v1/mirrors/batches?")).length;
  await Promise.all([sandbox.fetchMirrorBatchesShared(), sandbox.fetchMirrorBatchesShared(), sandbox.fetchMirrorBatchesShared()]);
  const afterCnt = calls.filter((u) => u.includes("/v1/mirrors/batches?")).length;
  if (afterCnt - beforeCnt !== 1) {
    throw new Error("Expected 1 deduplicated batches fetch, got " + (afterCnt - beforeCnt));
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", script, str(WEB_UI_DIR / "app-offline-metrics.js")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Node VM test failed: {proc.stderr}\n{proc.stdout}"


def test_egm_pr200_review_hardening(tmp_path: Path) -> None:
    """EGM PR #200 review fixes: generation-fenced JS cache, banner sync, TPOT coverage, active promotion, RO pool hygiene, CLI stage_file."""
    from inferbench.adapters.export.cluster_metrics_io import compute_metrics_coverage
    from inferbench.interfaces.cli.main import main as cli_main

    # 1. [F-03] Decode-only TPOT fallback coverage counts
    cov = compute_metrics_coverage(
        [
            {
                "output_tok_s_avg": 180.0,
                "ttft_p95_ms": 95.0,
                "tpot_p95_ms": None,
                "engine_tpot_win_p95_ms": 24.5,
                "engine_tpot_win_avg_ms": 19.2,
                "card_ownership": "proc_env",
            },
            {
                "output_tok_s_avg": 140.0,
                "ttft_p95_ms": None,
                "tpot_p95_ms": None,
                "engine_tpot_win_avg_ms": 21.0,
                "card_ownership": "node_fallback",
            },
        ],
        has_wide_series=True,
    )
    assert cov["tpot_engine_p95_count"] == 1
    assert cov["tpot_engine_avg_count"] == 1

    # 2. [F-04] Deleting active snapshot promotes remaining newest snapshot; [F-06] pool hygiene & service.shutdown()
    db_path = tmp_path / "egm_catalog.db"
    SqliteMirrorStageRepo(db_path)
    store = SqliteOfflineSnapshotStore(catalog_db_path=db_path, state_dir=tmp_path)
    for idx, sid in enumerate(("MB-EGM01", "MB-EGM02")):
        store.create_snapshot_from_parsed(
            snapshot_id=sid,
            manifest={"schema_version": "inferbench.mirror.v2", "profile": "lightweight", "generated_at": f"2026-12-28T0{idx}:00:00Z"},
            archive_sha256=f"{idx + 1}" * 64,
            source_filename=f"{sid}.tar.gz",
            imported_by="human",
            nodes=[{"node_id": "node-01"}],
            runtime_snapshots=[],
            services=[],
            service_snapshots=[],
            node_topologies=[],
            topology_revisions=[],
            topology_changes=[],
            global_topology={},
            rollup_rows=[],
            raw_rows=[],
            service_rollup_rows=[],
            highlight_windows=[],
            events=[],
            linked_experiments=[],
            analysis_summary={},
            make_active=(sid == "MB-EGM02"),
        )
    assert store.get_active_snapshot()["snapshot_id"] == "MB-EGM02"
    del_res = store.delete_snapshot("MB-EGM02")
    assert del_res["active_snapshot_id"] == "MB-EGM01"
    promoted = store.get_active_snapshot()
    assert promoted is not None and promoted["snapshot_id"] == "MB-EGM01" and promoted["is_active"] is True

    # [F-06] Pool failed open cleans up empty slot + in_transaction rollback on non-DatabaseError
    pool = MirrorReadOnlyConnPool(max_snapshots=1, max_conns_per_snapshot=2)
    with pytest.raises(sqlite3.OperationalError):
        with pool.acquire("MB-MISSING", tmp_path / "does_not_exist.db"):
            pass
    assert "MB-MISSING" not in pool._pools
    valid_db = store.snapshot_dir("MB-EGM01") / "mirror.db"
    with pytest.raises(RuntimeError, match="caller-abort"):
        with pool.acquire("MB-EGM01", valid_db) as conn:
            conn.execute("BEGIN")
            assert conn.in_transaction
            raise RuntimeError("caller-abort")
    with pool.acquire("MB-EGM01", valid_db) as reused:
        assert not reused.in_transaction
    pool.close_all()
    store.close()

    # [F-06 & F-07] CLI mirror import uses stage_file (preserving user archive) and service.shutdown() closes mirror_store pool
    src_svc = ControlPlaneService(state_dir=tmp_path / "cli_src", auto_start_upgrade_workers=False)
    try:
        exp_rec = src_svc.create_mirror_export({"mode": "cluster_metrics_only", "profile": "lightweight"})
        archive_path = Path(exp_rec["archive_path"])
    finally:
        src_svc.shutdown()
    dst_dir = tmp_path / "cli_dst"
    rc = cli_main(["mirror", "import", str(archive_path), "--state-dir", str(dst_dir)])
    assert rc == 0
    assert archive_path.is_file()

    check_svc = ControlPlaneService(state_dir=dst_dir, runtime_mode="offline", auto_start_upgrade_workers=False)
    batches = check_svc.list_mirror_batches()["items"]
    assert len(batches) == 1
    _ = check_svc.mirror_overview(batches[0]["batch_id"])
    assert len(check_svc.mirror_store._ro_pool._pools) == 1
    check_svc.shutdown()
    assert len(check_svc.mirror_store._ro_pool._pools) == 0

    # 3. [F-01, F-02, F-03] Node VM verification of stale in-flight generation fence, banner sync, and TPOT-only fallback banner
    node = shutil.which("node") or ("/opt/homebrew/bin/node" if Path("/opt/homebrew/bin/node").is_file() else None)
    if not node:
        return
    js_test = r"""
const fs = require("fs");
const vm = require("vm");
const offlineCode = fs.readFileSync(process.argv[1], "utf8");
const metricsCode = fs.readFileSync(process.argv[2], "utf8");

const dom = {
  "mirror-context-banner": { hidden: true, classList: { toggle() {} } },
  "mirror-banner-badge": { textContent: "", classList: { add() {}, remove() {} } },
  "mirror-banner-title": { textContent: "" },
  "mirror-banner-meta": { textContent: "" },
  "mirror-banner-batch-select": { disabled: false, innerHTML: "" },
  "offline-metrics-coverage-bar": { hidden: true, innerHTML: "" },
  "offline-instance-tbody": { innerHTML: "", classList: { toggle() {}, remove() {} } },
};
let pendingResolvers = [];
const sandbox = {
  console, URLSearchParams, Date, Math, Number, String, Array, Object, Set, Promise,
  window: { location: { hash: "#offline", pathname: "/", search: "" }, history: { replaceState() {} }, setTimeout, clearTimeout, setInterval, clearInterval },
  document: { querySelectorAll: () => [] },
  state: { connected: true, health: { runtime_mode: "offline", active_mirror_batch: { batch_id: "MB-OLD", bundle_label: "OldSlice" } }, offline: { cache: {} } },
  ui: {},
  $: (id) => dom[id] || null,
  esc: (s) => String(s ?? ""),
  formatDateTime: (s) => String(s ?? ""),
  friendlyError: (e) => String(e && e.message ? e.message : e),
  showToast() {},
  renderOfflineBatchesList() {},
  fetchJson: (url) => new Promise((resolve) => { pendingResolvers.push({ url, resolve }); }),
};
vm.createContext(sandbox);
vm.runInContext(offlineCode, sandbox);
vm.runInContext(metricsCode, sandbox);
const offState = vm.runInContext("offlineState", sandbox);

(async () => {
  // [F-01] Start Request A, invalidate before A resolves, start Request B, resolve B then stale A
  const pA = sandbox.fetchMirrorBatchesShared();
  sandbox.invalidateMirrorBatchesCache();
  const pB = sandbox.fetchMirrorBatchesShared();
  if (pendingResolvers.length !== 2) throw new Error("Expected 2 in-flight requests");
  pendingResolvers[1].resolve({ items: [{ batch_id: "MB-NEW", is_active: true }] });
  await pB;
  pendingResolvers[0].resolve({ items: [{ batch_id: "MB-STALE", is_active: true }] });
  await pA;
  const cached = await sandbox.fetchMirrorBatchesShared();
  if (cached.items[0].batch_id !== "MB-NEW") {
    throw new Error("Stale in-flight response clobbered cache: " + JSON.stringify(cached));
  }

  // [F-02] Live batchesLoaded overrides unrefreshed state.health.active_mirror_batch immediately
  offState.batches = [{ batch_id: "MB-LIVE", bundle_label: "LiveSlice", is_active: true }];
  offState.batchesLoaded = true;
  sandbox.renderMirrorBanner();
  if (dom["mirror-banner-title"].textContent !== "LiveSlice") {
    throw new Error("Banner still showing stale health batch: " + dom["mirror-banner-title"].textContent);
  }
  offState.batches = [];
  sandbox.renderMirrorBanner();
  if (dom["mirror-banner-badge"].textContent !== "待导入") {
    throw new Error("Banner did not clear after deleting last batch: " + dom["mirror-banner-badge"].textContent);
  }

  // [F-03] TPOT-only fallback triggers coverage explanation + page-scoped legacy label
  offState.batches = [{ batch_id: "MB-LEGACY", profile: "standard" }];
  Object.assign(offState.metrics, {
    batchId: "MB-LEGACY",
    total: 45,
    items: [{ service_id: "s", instance_id: "i", node_id: "n", role: "decode", ttft_p95_ms: 80.0, tpot_p95_ms: null, engine_tpot_win_p95_ms: 23.4 }]
  });
  sandbox.renderMetricsCoverageBanner();
  const barHtml = dom["offline-metrics-coverage-bar"].innerHTML;
  if (dom["offline-metrics-coverage-bar"].hidden || !barHtml.includes("当前页延迟覆盖") || !barHtml.includes("引擎P95")) {
    throw new Error("Expected page-scoped TPOT fallback banner, got: " + barHtml);
  }
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        [node, "-e", js_test, str(WEB_UI_DIR / "app-offline.js"), str(WEB_UI_DIR / "app-offline-metrics.js")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"EGM Node VM test failed: {proc.stderr}\n{proc.stdout}"

