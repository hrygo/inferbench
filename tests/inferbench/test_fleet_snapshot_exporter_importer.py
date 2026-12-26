"""Offline tests for filtered fleet snapshot export, safe import, RO mirror isolation, and diff."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from inferbench.adapters.export.fleet_snapshot_exporter import FleetSnapshotExporter
from inferbench.adapters.export.fleet_snapshot_importer import FleetSnapshotImporter
from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.domain.fleet_snapshot import (
    FLEET_SNAPSHOT_SCHEMA_VERSION,
    FleetExportScope,
)
from inferbench.domain.models import (
    Arch,
    CardTelemetry,
    Node,
    NodeCapabilities,
    NodeStatus,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.observability import ObservabilityEvent, ObservabilitySeverity
from inferbench.ports.fleet_snapshot import (
    FleetSnapshotConflictError,
    FleetSnapshotValidationError,
)


def _seed_prod_env(tmp_path: Path) -> tuple[SqliteExperimentRepo, SqliteTelemetryStore, dict, list[dict], int]:
    db_path = tmp_path / "inferbench.db"
    tel_path = tmp_path / "telemetry.db"
    repo = SqliteExperimentRepo(db_path)
    tel = SqliteTelemetryStore(tel_path)

    # One online node with real RFC 5737 doc IP + one stale offline node.
    n1 = Node(
        node_id="bw1100-01",
        hostname="host-01",
        host_ip="198.51.100.10",
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_model="BW1100", hbm_per_card_gib=128.0),
        agent_version="1.6.4",
        status=NodeStatus.ONLINE,
    )
    n2 = Node(
        node_id="zombie-99",
        hostname="host-99",
        host_ip="198.51.100.99",
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        agent_version="1.0.0",
        status=NodeStatus.OFFLINE,
    )
    repo.upsert_node(n1)
    repo.upsert_node(n2)

    # Historical window anchored 15 days ago so snapshot-anchored queries prove non-empty!
    now_ns = int(datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
    t_base = now_ns - 15 * 86400 * 1_000_000_000
    t_15m = (t_base // (900 * 1_000_000_000)) * (900 * 1_000_000_000)
    t_1m = (t_base // (60 * 1_000_000_000)) * (60 * 1_000_000_000)

    # Raw sample with secret in node sample + high HBM peak (88%) to trigger highlight window.
    raw_sample = TelemetrySample(
        ts_ns=t_1m + 10_000_000_000,
        node_id="bw1100-01",
        vendor=Vendor.HYGON,
        hbm_used_gib=900.0,
        hbm_total_gib=1024.0,
        hbm_peak_pct=88.5,
        card_util_avg_pct=74.0,
        engine_kv_cache_usage_pct=82.0,
        engine_cache_hit_rate=0.62,
        engine_running_requests=18,
        engine_queue_depth=3,
        engine_retracted_total=2,
        cards=(
            CardTelemetry(card_index=0, hbm_pct=88.5, util_pct=75.0, temp_c=64.0),
            CardTelemetry(card_index=1, hbm_pct=86.0, util_pct=73.0, temp_c=62.0),
            CardTelemetry(card_index=4, hbm_pct=20.0, util_pct=10.0, temp_c=40.0),
        ),
    )
    tel.insert_node_samples([(raw_sample, {"node_id": "bw1100-01", "source_mode": "idle"})])
    tel.upsert_node_snapshot(
        node_id="bw1100-01",
        sample=raw_sample.to_dict(),
        processes=[{"cmdline": ["sglang", "--api-key", "sk-supersecret1234567890", "--port", "8000"]}],
        models=[{"id": "qwen4-test"}],
    )
    tel.append_observability_events(
        [
            ObservabilityEvent(
                event_id="ev_high_hbm",
                ts_ns=t_1m + 10_000_000_000,
                severity=ObservabilitySeverity.WARN,
                category="telemetry",
                event_type="hbm_high_water",
                node_id="bw1100-01",
                title="HBM peak 88.5%",
            )
        ]
    )
    # Seed 15m/1m rollups including one empty null bucket that must be pruned.
    with tel._connect() as conn:
        conn.execute(
            """INSERT INTO node_telemetry_rollup (
                granularity, node_id, bucket_ts_ns, sample_count, hbm_peak_pct_avg, hbm_peak_pct_max,
                card_util_avg_pct_avg, engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
                engine_cache_hit_rate_avg, engine_running_requests_avg, engine_queue_depth_max,
                engine_retracted_delta, error_samples
            ) VALUES ('15m', 'bw1100-01', ?, 10, 82.0, 88.5, 72.0, 75.0, 82.0, 0.62, 16.0, 3, 2, 0)""",
            (t_15m,),
        )
        # Empty rollup bucket -> must be pruned!
        conn.execute(
            "INSERT INTO node_telemetry_rollup (granularity, node_id, bucket_ts_ns, sample_count) VALUES ('15m', 'bw1100-01', ?, 0)",
            (t_15m + 900 * 1_000_000_000,),
        )

    global_topology = {
        "generated_at": "2026-12-25T10:00:00Z",
        "nodes": [{"node_id": "bw1100-01", "host_ip": "198.51.100.10", "status": "online"}],
        "instances": [
            {
                "instance_id": "inst_real",
                "node_id": "bw1100-01",
                "host_ip": "198.51.100.10",
                "engine": "sglang",
                "role": "unified",
                "models": ["qwen4-test"],
                "listen_ports": [8000],
                "container_id": "ctr_infer",
                "parallelism": {"tp_size": 2},
                "endpoints": [{"kind": "openai", "url": "http://198.51.100.10:8000/v1", "reachable": True}],
            },
            # False listener (unknown port, no metrics/models) -> MUST be filtered out!
            {
                "instance_id": "inst_fake",
                "node_id": "bw1100-01",
                "host_ip": "198.51.100.10",
                "engine": "unknown",
                "role": "unknown",
                "models": [],
                "listen_ports": [2020],
                "container_id": "ctr_fluentbit",
                "endpoints": [],
            },
        ],
        "containers": [
            {"container_id": "ctr_infer", "node_id": "bw1100-01", "name": "sglang-worker", "image": "sglang:latest"},
            {"container_id": "ctr_fluentbit", "node_id": "bw1100-01", "name": "fluent-bit", "image": "fluent/fluent-bit:3"},
        ],
        "edges": [],
        "clusters": [{"cluster_id": "cl_1", "models": ["qwen4-test"], "member_instance_ids": ["inst_real", "inst_fake"]}],
        "exporters": [],
        "filtered_instance_count": 3,
    }
    services = [
        {
            "service_id": "svc_real",
            "display_name": "Qwen4 Main",
            "status": "active",
            "architecture": "tp2",
            "effective_dp_size": 1,
            "models": ["qwen4-test"],
            "entry_urls": ["http://198.51.100.10:8000/v1"],
            "members": [
                {
                    "node_id": "bw1100-01",
                    "instance_id": "inst_real",
                    "role": "unified",
                    "physical_device_indices": [0, 1],
                }
            ],
        },
        {
            "service_id": "svc_stale",
            "display_name": "Old Ghost Service",
            "status": "stale",
            "architecture": "standalone",
            "models": ["old-model"],
            "members": [],
        },
    ]
    return repo, tel, global_topology, services, now_ns


def test_export_filters_noise_derives_service_metrics_and_isolates_mirror(tmp_path: Path) -> None:
    repo, tel, topo, services, _now_ns = _seed_prod_env(tmp_path)
    exporter = FleetSnapshotExporter(repo, tel)
    scope = FleetExportScope(
        source_cluster="prod-a",
        display_name="Prod A W52",
        window="30d",
        telemetry_preset="high_value",
        sensitivity_mode="internal_raw",
    )

    preview = exporter.preview(scope, global_topology=topo, services=services)
    assert preview.counts["nodes"] == 1
    assert preview.counts["services"] == 1
    assert preview.counts["topology_instances"] == 1
    assert preview.filter_stats["pruned_nodes"] == 1
    assert preview.filter_stats["pruned_services"] == 1
    assert preview.filter_stats["pruned_false_instances"] == 4  # 3 persisted + 1 inst_fake
    assert preview.filter_stats["pruned_noise_containers"] == 1
    assert preview.filter_stats["pruned_empty_rollups"] == 1
    assert preview.contains_real_ips is True

    tar_path, manifest = exporter.export_to_tar(
        scope, tmp_path / "exports", export_id="fltexp_001", global_topology=topo, services=services
    )
    assert manifest.schema_version == FLEET_SNAPSHOT_SCHEMA_VERSION
    assert "_INTERNAL_" in tar_path.name

    # Import into a fresh isolated control-plane directory -> production tables must remain EMPTY.
    iso_dir = tmp_path / "offline_host"
    iso_repo = SqliteExperimentRepo(iso_dir / "inferbench.db")
    store = SqliteOfflineSnapshotStore(catalog_db_path=iso_dir / "inferbench.db", state_dir=iso_dir)
    importer = FleetSnapshotImporter(store)
    res = importer.import_from_tar(tar_path, imported_by="alice", conflict_policy="error")
    assert res["status"] == "imported"
    sid = res["snapshot"]["snapshot_id"]

    # Production tables stay completely empty!
    assert iso_repo.list_nodes() == []

    # Duplicate import obeys conflict_policy.
    with pytest.raises(FleetSnapshotConflictError):
        importer.import_from_tar(tar_path, conflict_policy="error")
    assert importer.import_from_tar(tar_path, conflict_policy="skip")["status"] == "skipped"

    # Real IP retained in internal_raw, secret stripped!
    nodes = store.list_nodes(sid)
    assert len(nodes) == 1
    assert nodes[0]["host_ip"] == "198.51.100.10"
    assert nodes[0]["data_scope"] == "offline_snapshot"
    assert nodes[0]["readonly"] is True
    obs = store.get_node_observability(sid, "bw1100-01")
    assert "sk-supersecret1234567890" not in json.dumps(obs)

    # Snapshot-anchored timeline returns historical 15d-old data automatically!
    ntel = store.query_node_telemetry(sid, "bw1100-01", window="all", granularity="15m")
    assert ntel["total_points"] == 1
    assert ntel["data_scope"] == "offline_snapshot"

    # Service-level long-term metrics & scoped card snapshot derived!
    svcs = store.list_services(sid)
    assert len(svcs) == 1
    assert svcs[0]["service_id"] == "svc_real"
    # Cards 0,1 peak is 88.5% (Card 4 excluded by device scope)
    assert svcs[0]["telemetry_snapshot"]["hbm_peak_pct"] == 88.5
    stel = store.query_service_telemetry(sid, "svc_real", window="all", granularity="15m")
    assert stel["total_points"] == 1
    assert stel["points"][0]["allocated_card_count"] == 2
    assert stel["points"][0]["attribution_basis"] == "node_level_proxy"

    # Mirror DB strictly locked read-only at SQLite engine level!
    mirror_path = iso_dir / res["snapshot"]["db_relpath"]
    ro_conn = sqlite3.connect(f"file:{mirror_path.as_posix()}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro_conn.execute("DELETE FROM mirror_nodes")
    ro_conn.close()

    # Delete removes both catalog row and directory!
    store.delete_snapshot(sid)
    assert store.list_snapshots() == []
    assert not mirror_path.parent.exists()


def test_redacted_mode_and_dual_snapshot_diff(tmp_path: Path) -> None:
    repo, tel, topo, services, _now_ns = _seed_prod_env(tmp_path)
    exporter = FleetSnapshotExporter(repo, tel)
    red_tar, red_manifest = exporter.export_to_tar(
        FleetExportScope(source_cluster="prod-a", sensitivity_mode="redacted", window="30d"),
        tmp_path / "exports",
        export_id="fltexp_red",
        global_topology=topo,
        services=services,
    )
    assert "_REDACTED_" in red_tar.name
    assert red_manifest.contains_real_ips is False

    # Mutate node & export second snapshot for diff verification.
    n1 = repo.get_node("bw1100-01")
    assert n1 is not None
    repo.upsert_node(
        Node(
            node_id=n1.node_id,
            hostname=n1.hostname,
            host_ip=n1.host_ip,
            arch=n1.arch,
            vendor=n1.vendor,
            card_count=n1.card_count,
            capabilities=n1.capabilities,
            agent_version="1.6.5",
            status=n1.status,
        )
    )
    raw_tar_2, _ = exporter.export_to_tar(
        FleetExportScope(source_cluster="prod-a", sensitivity_mode="internal_raw", window="30d"),
        tmp_path / "exports",
        export_id="fltexp_v2",
        global_topology=topo,
        services=services,
    )

    iso_dir = tmp_path / "iso"
    SqliteExperimentRepo(iso_dir / "inferbench.db")
    store = SqliteOfflineSnapshotStore(catalog_db_path=iso_dir / "inferbench.db", state_dir=iso_dir)
    imp = FleetSnapshotImporter(store)
    s1 = imp.import_from_tar(red_tar)["snapshot"]["snapshot_id"]
    s2 = imp.import_from_tar(raw_tar_2)["snapshot"]["snapshot_id"]

    # Redacted snapshot must not contain original node_id "bw1100-01"
    red_nodes = store.list_nodes(s1)
    assert red_nodes[0]["node_id"] != "bw1100-01"

    # Compare two raw snapshots -> version change detected cleanly.
    raw_tar_1, _ = exporter.export_to_tar(
        FleetExportScope(source_cluster="prod-a", sensitivity_mode="internal_raw", window="30d"),
        tmp_path / "exports",
        export_id="fltexp_v1",
        global_topology=topo,
        services=services,
    )
    s3 = imp.import_from_tar(raw_tar_1, conflict_policy="allow_duplicate")["snapshot"]["snapshot_id"]
    diff = store.compare_snapshots(s2, s3)
    assert diff["data_scope"] == "offline_snapshot_diff"
    assert diff["readonly"] is True


def test_importer_rejects_traversal_and_bad_sha256(tmp_path: Path) -> None:
    iso_dir = tmp_path / "iso"
    SqliteExperimentRepo(iso_dir / "inferbench.db")
    store = SqliteOfflineSnapshotStore(catalog_db_path=iso_dir / "inferbench.db", state_dir=iso_dir)
    imp = FleetSnapshotImporter(store)

    trav = tmp_path / "trav.tar.gz"
    with tarfile.open(trav, "w:gz") as tf:
        raw = b"{}"
        info = tarfile.TarInfo(name="../evil.json")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    with pytest.raises(FleetSnapshotValidationError, match="Unsafe archive entry"):
        imp.import_from_tar(trav)

    bad_sha = tmp_path / "badsha.tar.gz"
    with tarfile.open(bad_sha, "w:gz") as tf:
        data = b"[]"
        info = tarfile.TarInfo(name="nodes/nodes.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
        manifest = {
            "schema_version": FLEET_SNAPSHOT_SCHEMA_VERSION,
            "files": [{"path": "nodes/nodes.json", "size": len(data), "sha256": hashlib.sha256(b"tampered").hexdigest()}],
        }
        mbytes = json.dumps(manifest).encode("utf-8")
        minfo = tarfile.TarInfo(name="manifest.json")
        minfo.size = len(mbytes)
        tf.addfile(minfo, io.BytesIO(mbytes))
    with pytest.raises(FleetSnapshotValidationError, match="SHA-256 mismatch"):
        imp.import_from_tar(bad_sha)


def test_service_rollup_dedup_weighted_avg_shared_node_and_node_highlight_isolation(tmp_path: Path) -> None:
    from inferbench.domain.fleet_snapshot import aggregate_service_rollup_bucket, merge_highlight_windows

    # 1. Co-located multi-member on same node must NOT double-count retracted/sample_count,
    #    and multi-node running_requests must SUM across distinct nodes with weighted averages.
    row_n1 = {
        "sample_count": 100,
        "hbm_peak_pct_avg": 80.0,
        "hbm_peak_pct_max": 85.0,
        "card_util_avg_pct_avg": 70.0,
        "engine_kv_cache_usage_pct_avg": 60.0,
        "engine_cache_hit_rate_avg": 0.8,
        "engine_running_requests_avg": 10.0,
        "engine_running_requests_max": 16.0,
        "engine_queue_depth_max": 3,
        "engine_retracted_delta": 2,
        "error_samples": 1,
    }
    row_n2 = {
        "sample_count": 300,
        "hbm_peak_pct_avg": 40.0,
        "hbm_peak_pct_max": 50.0,
        "card_util_avg_pct_avg": 30.0,
        "engine_kv_cache_usage_pct_avg": 20.0,
        "engine_cache_hit_rate_avg": 0.4,
        "engine_running_requests_avg": 14.0,
        "engine_running_requests_max": 20.0,
        "engine_queue_depth_max": 5,
        "engine_retracted_delta": 1,
        "error_samples": 0,
    }
    agg = aggregate_service_rollup_bucket(
        service_id="svc_dp",
        granularity="15m",
        bucket_ts_ns=1_700_000_000_000_000_000,
        member_rows=[
            ("node-1", "prefill", 4, row_n1),
            ("node-1", "decode", 4, row_n1),
            ("node-2", "decode", 4, row_n2),
        ],
        has_explicit_devices=True,
        is_shared_node=True,
    )
    assert agg["attribution_basis"] == "node_level_proxy_shared"
    assert agg["member_node_count"] == 2
    assert agg["allocated_card_count"] == 12
    assert agg["sample_count"] == 400
    assert agg["engine_retracted_delta"] == 3
    assert agg["hbm_peak_pct_avg"] == 50.0
    assert agg["engine_running_requests_avg"] == 24.0
    assert agg["engine_queue_depth_max"] == 8

    # 2. _derive_service_snapshots deduplicates node-level retracted_total across co-located members.
    snaps = FleetSnapshotExporter._derive_service_snapshots(
        services=[
            {
                "service_id": "svc_coloc",
                "members": [
                    {"node_id": "node-1", "role": "prefill", "physical_device_indices": [0, 1]},
                    {"node_id": "node-1", "role": "decode", "physical_device_indices": [2, 3]},
                ],
            }
        ],
        runtime_snapshots=[
            {
                "node_id": "node-1",
                "sample": {
                    "engine_retracted_total": 7,
                    "engine_kv_cache_usage_pct": 55.0,
                    "cards": [
                        {"card_index": 0, "hbm_pct": 82.0, "util_pct": 60.0},
                        {"card_index": 2, "hbm_pct": 74.0, "util_pct": 50.0},
                    ],
                },
            }
        ],
    )
    assert snaps[0]["engine_retracted_total"] == 7
    assert snaps[0]["hbm_peak_pct"] == 82.0

    # 3. _build_analysis_summary falls back to 1m rollup when 15m is absent and uses weighted averages.
    summary = FleetSnapshotExporter._build_analysis_summary(
        selected={"nodes": [{"node_id": "n1", "status": "online", "card_count": 8}], "services": [], "filter_stats": {}},
        tel={
            "rollup_15m": [],
            "rollup_1m": [
                {"sample_count": 10, "hbm_peak_pct_avg": 90.0, "card_util_avg_pct_avg": 80.0, "engine_kv_cache_usage_pct_avg": 70.0, "engine_retracted_delta": 2},
                {"sample_count": 30, "hbm_peak_pct_avg": 50.0, "card_util_avg_pct_avg": 40.0, "engine_kv_cache_usage_pct_avg": 30.0, "engine_retracted_delta": 1},
            ],
            "raw_highlights": [],
            "highlight_windows": [],
            "events": [],
            "pruned_empty_rollups": 0,
        },
    )
    assert summary["summary_granularity"] == "1m"
    assert summary["avg_hbm_peak_pct"] == 60.0
    assert summary["retracted_delta_total"] == 3

    # 4. Highlight windows track triggering node_ids cleanly.
    hw = merge_highlight_windows(
        [(1_000, 2_000, "hbm_peak", "node-a"), (1_500, 2_500, "kv_cache_pressure", "node-b")],
    )
    assert len(hw) == 1
    assert hw[0]["node_ids"] == ["node-a", "node-b"]

    # 5. compute_snapshot_diff preserves 4-decimal precision on cache_hit_avg_delta.
    from inferbench.adapters.storage.offline_snapshot_diff import compute_snapshot_diff

    diff_res = compute_snapshot_diff(
        left_meta={"snapshot_id": "s-left"},
        right_meta={"snapshot_id": "s-right"},
        left_nodes=[],
        right_nodes=[],
        left_services=[{"service_id": "svc_a", "display_name": "Svc A"}],
        right_services=[{"service_id": "svc_a", "display_name": "Svc A"}],
        left_topo={},
        right_topo={},
        left_node_stats={},
        right_node_stats={},
        left_svc_stats={"svc_a": {"cache_hit_avg": 0.8510}},
        right_svc_stats={"svc_a": {"cache_hit_avg": 0.8549}},
    )
    assert diff_res["services"]["metrics"][0]["cache_hit_avg_delta"] == 0.0039

    # 6. _agg_node_stats_conn performs per-entity 15m -> 1m fallback so 1m-only nodes are retained.
    mem_conn = sqlite3.connect(":memory:")
    mem_conn.row_factory = sqlite3.Row
    mem_conn.execute(
        """CREATE TABLE mirror_telemetry_rollup (
            granularity TEXT, node_id TEXT, bucket_ts_ns INTEGER, sample_count INTEGER,
            hbm_peak_pct_avg REAL, hbm_peak_pct_max REAL, card_util_avg_pct_avg REAL,
            engine_kv_cache_usage_pct_avg REAL, engine_retracted_delta INTEGER
        )"""
    )
    mem_conn.executemany(
        "INSERT INTO mirror_telemetry_rollup VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("15m", "n-old", 1000, 10, 60.0, 65.0, 50.0, 40.0, 1),
            ("1m", "n-old", 1000, 2, 99.0, 99.0, 99.0, 99.0, 9),
            ("1m", "n-new", 2000, 5, 72.5, 80.0, 55.0, 45.0, 2),
        ],
    )
    try:
        agg_stats = SqliteOfflineSnapshotStore._agg_node_stats_conn(mem_conn)
    finally:
        mem_conn.close()
    assert agg_stats["n-old"]["granularity"] == "15m"
    assert agg_stats["n-old"]["hbm_peak_avg"] == 60.0
    assert agg_stats["n-new"]["granularity"] == "1m"
    assert agg_stats["n-new"]["hbm_peak_avg"] == 72.5
    assert agg_stats["n-new"]["retracted_sum"] == 2


def test_round3_archive_header_first_per_node_windows_and_diff_extremes(tmp_path: Path) -> None:
    from inferbench.adapters.storage.offline_snapshot_diff import compute_snapshot_diff
    from inferbench.application.fleet_snapshot_uc import _sniff_archive_manifest

    repo, tel, topo, services, now_ns = _seed_prod_env(tmp_path)
    # Add a second online node with a normal raw sample at the exact same timestamp as bw1100-01's anomaly.
    n_quiet = Node(
        node_id="bw1100-02",
        hostname="host-02",
        host_ip="198.51.100.20",
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        agent_version="1.6.4",
        status=NodeStatus.ONLINE,
    )
    repo.upsert_node(n_quiet)
    t_base = now_ns - 15 * 86400 * 1_000_000_000
    t_1m = (t_base // (60 * 1_000_000_000)) * (60 * 1_000_000_000)
    quiet_sample = TelemetrySample(
        ts_ns=t_1m + 10_000_000_000,
        node_id="bw1100-02",
        vendor=Vendor.HYGON,
        hbm_used_gib=100.0,
        hbm_total_gib=1024.0,
        hbm_peak_pct=10.0,
        card_util_avg_pct=5.0,
        engine_kv_cache_usage_pct=5.0,
    )
    tel.insert_node_samples([(quiet_sample, {"node_id": "bw1100-02", "source_mode": "idle"})])

    # 1. Per-node window scoping: anomaly window scoped to bw1100-01 must NOT pull bw1100-02's raw row.
    win_start = t_1m - 60_000_000_000
    win_end = t_1m + 60_000_000_000
    scoped_rows = tel.query_raw_rows_in_windows(
        node_ids=["bw1100-01", "bw1100-02"], windows=[(win_start, win_end, "bw1100-01")]
    )
    assert [r["node_id"] for r in scoped_rows] == ["bw1100-01"]
    assert tel.count_raw_rows_in_windows(
        node_ids=["bw1100-01", "bw1100-02"], windows=[(win_start, win_end, "bw1100-01")]
    ) == 1

    # 2. Preview and export_to_tar agree on raw_highlight_rows, and archive_header.json is the first tar member.
    exporter = FleetSnapshotExporter(repo, tel)
    scope = FleetExportScope(source_cluster="prod-a", window="30d", telemetry_preset="high_value")
    preview = exporter.preview(scope, global_topology=topo, services=services)
    tar_path, manifest = exporter.export_to_tar(
        scope, tmp_path / "exports", export_id="fltexp_r3", global_topology=topo, services=services
    )
    assert preview.counts["raw_highlight_rows"] == manifest.counts["raw_highlight_rows"] == 1
    with tarfile.open(tar_path, "r:gz") as tf:
        first_member = tf.next()
        assert first_member is not None
        assert first_member.name == "archive_header.json"
    sniffed, has_emb = _sniff_archive_manifest(tar_path)
    assert sniffed.get("schema_version") == FLEET_SNAPSHOT_SCHEMA_VERSION
    assert has_emb is False
    assert sniffed.get("export_id") == "fltexp_r3"

    # 3. Raw-only analysis summary marks retracted_delta_total as None rather than misleading 0.
    raw_only_summary = FleetSnapshotExporter._build_analysis_summary(
        selected={"nodes": [{"node_id": "bw1100-01", "status": "online", "card_count": 8}], "services": [], "filter_stats": {}},
        tel={
            "rollup_15m": [],
            "rollup_1m": [],
            "raw_highlights": [{"hbm_peak_pct": 88.5, "card_util_avg_pct": 70.0, "engine_kv_cache_usage_pct": 80.0}],
            "highlight_windows": [],
            "events": [],
            "pruned_empty_rollups": 0,
        },
    )
    assert raw_only_summary["summary_granularity"] == "raw"
    assert raw_only_summary["retracted_delta_total"] is None

    # 4. compute_snapshot_diff exposes granularity_left/right and peak/load deltas.
    diff_res = compute_snapshot_diff(
        left_meta={"snapshot_id": "s-l"},
        right_meta={"snapshot_id": "s-r"},
        left_nodes=[{"node_id": "n1"}],
        right_nodes=[{"node_id": "n1"}],
        left_services=[{"service_id": "svc1", "display_name": "Svc1"}],
        right_services=[{"service_id": "svc1", "display_name": "Svc1"}],
        left_topo={},
        right_topo={},
        left_node_stats={"n1": {"granularity": "15m", "hbm_peak_max": 80.0}},
        right_node_stats={"n1": {"granularity": "1m", "hbm_peak_max": 92.5}},
        left_svc_stats={"svc1": {"granularity": "15m", "running_req_avg": 10.0, "queue_depth_max": 2}},
        right_svc_stats={"svc1": {"granularity": "1m", "running_req_avg": 18.5, "queue_depth_max": 7}},
    )
    nm = diff_res["nodes"]["metrics"][0]
    assert nm["granularity_left"] == "15m"
    assert nm["granularity_right"] == "1m"
    assert nm["hbm_peak_max_delta"] == 12.5
    sm = diff_res["services"]["metrics"][0]
    assert sm["granularity_left"] == "15m"
    assert sm["granularity_right"] == "1m"
    assert sm["running_req_avg_delta"] == 8.5
    assert sm["queue_depth_max_delta"] == 5


def test_round4_highlight_window_scope_diff_retracted_and_precomputed_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inferbench.adapters.export import fleet_snapshot_importer as imp_mod
    from inferbench.adapters.export.fleet_snapshot_exporter import _clip_highlight_interval_tuples
    from inferbench.adapters.storage.offline_snapshot_diff import compute_snapshot_diff
    from inferbench.domain.fleet_snapshot import merge_highlight_windows

    # 1. Global + node-specific overlap preserves global scope (node_ids == []).
    hw = merge_highlight_windows(
        [
            (1_000, 3_000, "linked_run", ""),
            (1_500, 2_500, "hbm_peak", "node-a"),
        ]
    )
    assert len(hw) == 1
    assert hw[0]["node_ids"] == []
    assert hw[0]["reasons"] == ["hbm_peak", "linked_run"]

    # 2. Clipped raw tuples preserve exact per-node intervals without cross-node time inflation.
    clipped = _clip_highlight_interval_tuples(
        [
            (0, 10_000, "hbm_peak", "node-a"),
            (5_000, 15_000, "kv_cache_pressure", "node-b"),
        ],
        min_ts_ns=2_000,
        max_ts_ns=12_000,
    )
    assert clipped == [(2_000, 10_000, "node-a"), (5_000, 12_000, "node-b")]

    # 3. Missing retracted_sum stays None in compute_snapshot_diff instead of coercing to 0.
    diff_res = compute_snapshot_diff(
        left_meta={"snapshot_id": "s-l"},
        right_meta={"snapshot_id": "s-r"},
        left_nodes=[{"node_id": "n1"}],
        right_nodes=[{"node_id": "n1"}],
        left_services=[{"service_id": "svc1", "display_name": "Svc1"}],
        right_services=[{"service_id": "svc1", "display_name": "Svc1"}],
        left_topo={},
        right_topo={},
        left_node_stats={"n1": {"retracted_sum": 5}},
        right_node_stats={"n1": {}},
        left_svc_stats={"svc1": {"retracted_sum": 4}},
        right_svc_stats={"svc1": {}},
    )
    assert diff_res["nodes"]["metrics"][0]["retracted_delta_left"] == 5
    assert diff_res["nodes"]["metrics"][0]["retracted_delta_right"] is None
    assert diff_res["nodes"]["metrics"][0]["retracted_diff"] is None
    assert diff_res["services"]["metrics"][0]["retracted_delta_left"] == 4
    assert diff_res["services"]["metrics"][0]["retracted_delta_right"] is None
    assert diff_res["services"]["metrics"][0]["retracted_diff"] is None

    # 4. Precomputed archive_sha256 bypasses _sha256_file disk re-read.
    repo, tel, topo, services, _now_ns = _seed_prod_env(tmp_path)
    exporter = FleetSnapshotExporter(repo, tel)
    tar_path, _ = exporter.export_to_tar(
        FleetExportScope(source_cluster="prod-a", window="30d"),
        tmp_path / "exports",
        export_id="fltexp_r4",
        global_topology=topo,
        services=services,
    )
    expected_sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    iso_dir = tmp_path / "iso_r4"
    SqliteExperimentRepo(iso_dir / "inferbench.db")
    store = SqliteOfflineSnapshotStore(catalog_db_path=iso_dir / "inferbench.db", state_dir=iso_dir)
    imp = FleetSnapshotImporter(store)

    def _forbid_rehash(_path: Path) -> str:
        raise AssertionError("_sha256_file should not be called when precomputed_archive_sha256 is provided")

    monkeypatch.setattr(imp_mod, "_sha256_file", _forbid_rehash)
    res = imp.import_from_tar(tar_path, precomputed_archive_sha256=expected_sha)
    assert res["status"] == "imported"
    assert res["snapshot"]["archive_sha256"] == expected_sha


def test_round5_auto_granularity_preview_skip_15m_hl_and_cli_flags(tmp_path: Path) -> None:
    import argparse

    from inferbench.interfaces.cli.cmd_api_offline import _scope_payload, register_offline_api_subparsers

    repo, tel, topo, services, now_ns = _seed_prod_env(tmp_path)
    t_base = now_ns - 15 * 86400 * 1_000_000_000
    t_1m = (t_base // (60 * 1_000_000_000)) * (60 * 1_000_000_000)
    # Seed a 1m rollup bucket alongside the sparse raw row.
    with tel._connect() as conn:
        conn.execute(
            """INSERT INTO node_telemetry_rollup (
                granularity, node_id, bucket_ts_ns, sample_count, hbm_peak_pct_avg, hbm_peak_pct_max,
                card_util_avg_pct_avg, engine_kv_cache_usage_pct_avg, engine_kv_cache_usage_pct_max,
                engine_cache_hit_rate_avg, engine_running_requests_avg, engine_queue_depth_max,
                engine_retracted_delta, error_samples
            ) VALUES ('1m', 'bw1100-01', ?, 5, 86.0, 88.5, 73.0, 80.0, 82.0, 0.62, 18.0, 3, 2, 0)""",
            (t_1m,),
        )

    # 1. Preview skips thresholds scan on 15m when 1m rollup rows exist.
    seen_calls: list[tuple[str, bool]] = []
    orig_summary = tel.query_rollup_preview_summary

    def _spy_summary(*args, **kwargs):
        seen_calls.append((str(kwargs.get("granularity")), kwargs.get("thresholds") is not None))
        return orig_summary(*args, **kwargs)

    tel.query_rollup_preview_summary = _spy_summary  # type: ignore[method-assign]
    exporter = FleetSnapshotExporter(repo, tel)
    scope = FleetExportScope(source_cluster="prod-a", window="30d", telemetry_preset="high_value", focus_1m_days=30)
    exporter.preview(scope, global_topology=topo, services=services)
    assert seen_calls == [("1m", True), ("15m", False)]

    # 2. Offline query_node_telemetry(granularity="auto") on <= 6h span prefers 1m over sparse raw,
    #    while explicit granularity="raw" still returns raw points.
    tar_path, _ = exporter.export_to_tar(
        scope, tmp_path / "exports", export_id="fltexp_r5", global_topology=topo, services=services
    )
    iso_dir = tmp_path / "iso_r5"
    SqliteExperimentRepo(iso_dir / "inferbench.db")
    store = SqliteOfflineSnapshotStore(catalog_db_path=iso_dir / "inferbench.db", state_dir=iso_dir)
    sid = FleetSnapshotImporter(store).import_from_tar(tar_path)["snapshot"]["snapshot_id"]

    auto_tel = store.query_node_telemetry(sid, "bw1100-01", window="all", granularity="auto")
    assert auto_tel["granularity"] == "1m"
    raw_tel = store.query_node_telemetry(sid, "bw1100-01", window="all", granularity="raw")
    assert raw_tel["granularity"] == "raw"

    # 3. CLI parses new threshold, --no-linked-experiments, and --service-id flags.
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="api_action")
    register_offline_api_subparsers(sub, lambda *_a, **_k: None)
    ns_exp = parser.parse_args(
        ["fleet-export-preview", "--hbm-threshold", "92.5", "--kv-threshold", "77", "--no-linked-experiments"]
    )
    payload = _scope_payload(ns_exp)
    assert payload["include_linked_experiments"] is False
    assert payload["thresholds"] == {"hbm_peak_pct": 92.5, "kv_cache_pct": 77.0}
    ns_le = parser.parse_args(["offline-linked-experiments", "--snapshot-id", "snap_1", "--service-id", "svc_real"])
    assert ns_le.service_id == "svc_real"
