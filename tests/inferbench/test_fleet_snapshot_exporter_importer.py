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
    assert stel["points"][0]["attribution_basis"] == "device_scoped_members"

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
