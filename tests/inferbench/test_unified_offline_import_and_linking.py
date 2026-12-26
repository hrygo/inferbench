"""End-to-end tests for unified offline import gateway, combo bundles, and bidirectional linking."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from inferbench.domain.models import (
    ActorKind,
    Arch,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
    Vendor,
)
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_UI_DIR = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _make_svc(state_dir: Path) -> ControlPlaneService:
    return ControlPlaneService(
        state_dir=state_dir,
        cluster_token="admin-tok-0001",
        user_tokens={"user-tok-alice-0002": "alice"},
        auto_start_fleet_observer=False,
        auto_start_upgrade_workers=False,
    )


def _seed_prod_with_experiment(svc: ControlPlaneService) -> tuple[str, str]:
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    svc.repo.upsert_node(
        Node(
            node_id="n-combo-01",
            hostname="combo-host-01",
            host_ip="198.51.100.42",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=4,
            agent_version="1.6.4",
            status=NodeStatus.ONLINE,
        )
    )
    exp_id = "exp_combo_01"
    run_id = "run_combo_01"
    plan_id = "plan_combo_01"
    stage_spec = StageSpec(
        seq_no=1,
        stage_name="s1_smoke",
        node_id="n-combo-01",
        profile="smoke",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        model="qwen4-combo",
        target_urls=("http://198.51.100.42:8000/v1",),
        concurrency=2,
        num_requests=4,
    )
    exp = Experiment(
        experiment_id=exp_id,
        name="Combo Linked Experiment",
        created_by=ActorKind.HUMAN,
        status=ExperimentStatus.COMPLETED,
        created_at=now_iso,
        confirmed_at=now_iso,
        finished_at=now_iso,
        owner_name="alice",
    )
    plan = ExperimentPlan(
        plan_id=plan_id,
        experiment_id=exp_id,
        plan_version=1,
        stages=(stage_spec,),
        estimated_duration_sec=30,
        checksum_sha256="a" * 64,
        created_at=now_iso,
    )
    svc.repo.create_experiment(exp, plan)
    run = Run(
        run_id=run_id,
        experiment_id=exp_id,
        plan_id=plan_id,
        idempotency_key="idem-combo-01",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=ExperimentStatus.COMPLETED,
        artifact_dir="",
        summary={"throughput_tok_s": 512.0},
        started_at=now_iso,
        ended_at=now_iso,
    )
    svc.repo.create_run(run)
    svc.repo.upsert_run_stage(
        RunStage(
            stage_id="stg_combo_01",
            run_id=run_id,
            seq_no=1,
            stage_name="s1_smoke",
            node_id="n-combo-01",
            status=StageStatus.COMPLETED,
            gate_verdict=GateVerdict.PASS,
            started_at=now_iso,
            ended_at=now_iso,
        )
    )
    return exp_id, run_id


def test_unified_import_auto_routes_all_three_bundle_kinds(tmp_path: Path) -> None:
    prod_svc = _make_svc(tmp_path / "prod")
    exp_id, run_id = _seed_prod_with_experiment(prod_svc)
    prod_client = TestClient(create_control_fastapi_app(prod_svc))
    user_headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}

    # 1. Pure experiment export bundle
    exp_resp = prod_client.post("/v1/exports", headers=user_headers, json={"experiment_ids": [exp_id]})
    assert exp_resp.status_code == 200, exp_resp.text
    exp_bytes = prod_client.get(f"/v1/exports/{exp_resp.json()['export_id']}/download", headers=user_headers).content

    # 2. Pure fleet mirror (no embedded experiment bundle)
    fleet_resp = prod_client.post(
        "/v1/fleet-exports?async=false",
        headers=user_headers,
        json={"source_cluster": "prod-main", "window": "7d", "embed_linked_experiments_bundle": False},
    )
    assert fleet_resp.status_code == 200, fleet_resp.text
    fleet_bytes = prod_client.get(
        f"/v1/fleet-exports/{fleet_resp.json()['export_id']}/download", headers=user_headers
    ).content

    # 3. Unified combo bundle (fleet mirror + embedded_experiments.tar.gz)
    combo_resp = prod_client.post(
        "/v1/fleet-exports?async=false",
        headers=user_headers,
        json={"source_cluster": "prod-main", "window": "7d", "embed_linked_experiments_bundle": True},
    )
    assert combo_resp.status_code == 200, combo_resp.text
    assert combo_resp.json()["counts"]["embedded_experiment_archive"] == 1
    combo_bytes = prod_client.get(
        f"/v1/fleet-exports/{combo_resp.json()['export_id']}/download", headers=user_headers
    ).content

    # Target host A: pure experiment import routes to experiments ONLY.
    host_a = _make_svc(tmp_path / "host_a")
    client_a = TestClient(create_control_fastapi_app(host_a))
    r_exp = client_a.post("/v1/offline/import?filename=exp.tar.gz", headers=user_headers, content=exp_bytes)
    assert r_exp.status_code == 200, r_exp.text
    assert r_exp.json()["bundle_kind"] == "experiment_snapshot"
    assert r_exp.json()["snapshot"] is None
    assert host_a.repo.get_experiment(exp_id) is not None
    assert host_a.repo.get_experiment(exp_id).origin == "imported"  # type: ignore[union-attr]
    assert host_a.fleet_snapshots.list_snapshots() == []

    # Target host B: pure fleet mirror routes to isolated mirror.db ONLY.
    host_b = _make_svc(tmp_path / "host_b")
    client_b = TestClient(create_control_fastapi_app(host_b))
    r_flt = client_b.post("/v1/offline/import?filename=fleet.tar.gz", headers=user_headers, content=fleet_bytes)
    assert r_flt.status_code == 200, r_flt.text
    assert r_flt.json()["bundle_kind"] == "fleet_mirror"
    assert host_b.repo.list_nodes() == []
    assert host_b.repo.list_experiments() == []
    assert len(host_b.fleet_snapshots.list_snapshots()) == 1

    # Target host C: unified combo bundle imports BOTH AND bidirectionally links them!
    host_c = _make_svc(tmp_path / "host_c")
    client_c = TestClient(create_control_fastapi_app(host_c))
    r_cmb = client_c.post("/v1/offline/import?filename=combo.tar.gz", headers=user_headers, content=combo_bytes)
    assert r_cmb.status_code == 200, r_cmb.text
    body = r_cmb.json()
    assert body["bundle_kind"] == "unified_bundle"
    sid = body["snapshot"]["snapshot_id"]
    assert host_c.repo.list_nodes() == []  # Production nodes stay strictly empty!

    # Imported experiment carries link back to the isolated offline mirror!
    imp_exp = host_c.repo.get_experiment(exp_id)
    assert imp_exp is not None
    assert imp_exp.origin == "imported"
    assert imp_exp.import_meta.get("linked_offline_snapshot_id") == sid
    assert imp_exp.import_meta.get("linked_source_cluster") == "prod-main"

    # Both environment endpoint and isolated offline node endpoint work seamlessly.
    env_resp = client_c.get(f"/v1/runs/{run_id}/environment", headers=user_headers)
    assert env_resp.status_code == 200
    nodes_resp = client_c.get(f"/v1/offline-snapshots/{sid}/nodes", headers=user_headers)
    assert nodes_resp.status_code == 200
    assert nodes_resp.json()["nodes"][0]["node_id"] == "n-combo-01"


def test_unified_web_ui_fusion_contract() -> None:
    html = (WEB_UI_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="batch-export-dialog"' in html
    assert 'id="fleet-export-dialog" class="action-dialog modal--lg"' in html
    assert 'id="fleet-export-embed-exps"' in html
    assert 'id="offline-active-kpis"' in html
    assert 'id="offline-isolation-banner"' in html

    snap_js = (WEB_UI_DIR / "app-offline-snapshots.js").read_text(encoding="utf-8")
    assert "/v1/offline/import" in snap_js
    assert "renderOfflineActiveKpis" in snap_js

    svc_js = (WEB_UI_DIR / "app-offline-services.js").read_text(encoding="utf-8")
    assert "data-off-open-exp" in svc_js
    assert "loadExperimentDetail" in svc_js

    helpers_js = (WEB_UI_DIR / "app-runs-helpers.js").read_text(encoding="utf-8")
    assert "renderLinkedOfflineMirrorBar" in helpers_js
    assert "linked_offline_snapshot_id" in helpers_js
    assert "/v1/offline/import" in helpers_js

    runs_js = (WEB_UI_DIR / "app-runs.js").read_text(encoding="utf-8")
    assert "loadOfflineSnapshots" in runs_js

    fe_js = (WEB_UI_DIR / "app-fleet-export.js").read_text(encoding="utf-8")
    assert "validateFleetExportSelection" in fe_js
    assert "data-fe-node-offline" in fe_js
    assert "data-fe-svc-stale" in fe_js

    assert "service_id=" in svc_js
    assert "exists_locally" in svc_js


def test_isolation_abort_imported_and_exclude_imported_from_fleet_export(tmp_path: Path) -> None:
    """Imported experiments cannot be aborted and never leak into production fleet exports."""
    prod_svc = _make_svc(tmp_path / "prod")
    exp_id, _ = _seed_prod_with_experiment(prod_svc)
    prod_client = TestClient(create_control_fastapi_app(prod_svc))
    user_headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}

    # Export pure experiment and import it onto a second host that ALSO has a local node with same id.
    exp_resp = prod_client.post("/v1/exports", headers=user_headers, json={"experiment_ids": [exp_id]})
    assert exp_resp.status_code == 200
    exp_bytes = prod_client.get(f"/v1/exports/{exp_resp.json()['export_id']}/download", headers=user_headers).content

    host_b = _make_svc(tmp_path / "host_b")
    # Seed a local node with the same node_id so any naive join would falsely pick up the imported exp.
    host_b.repo.upsert_node(
        Node(
            node_id="n-combo-01",
            hostname="local-b-01",
            host_ip="10.0.0.10",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=4,
            agent_version="1.6.4",
            status=NodeStatus.ONLINE,
        )
    )
    client_b = TestClient(create_control_fastapi_app(host_b))
    imp_resp = client_b.post("/v1/offline/import?filename=exp.tar.gz", headers=user_headers, content=exp_bytes)
    assert imp_resp.status_code == 200

    # 1. Aborting an imported experiment must be blocked (409 Conflict).
    abort_resp = client_b.post(f"/v1/experiments/{exp_id}/abort", headers=user_headers, json={"reason": "test"})
    assert abort_resp.status_code == 409
    assert "read-only" in abort_resp.text

    # 2. Fleet export on host_b must NOT include the imported experiment in linked_experiments or embedded archive.
    flt_resp = client_b.post(
        "/v1/fleet-exports?async=false",
        headers=user_headers,
        json={"source_cluster": "host-b", "window": "7d", "embed_linked_experiments_bundle": True},
    )
    assert flt_resp.status_code == 200, flt_resp.text
    counts = flt_resp.json()["counts"]
    assert counts["linked_experiments"] == 0
    assert counts["embedded_experiment_archive"] == 0


def test_offline_snapshot_rbac_linked_experiments_filter_and_schema_indexes(tmp_path: Path) -> None:
    """Verify PATCH/DELETE RBAC, service_id + exists_locally filtering, and no redundant WITHOUT ROWID indexes."""
    import sqlite3

    prod_svc = _make_svc(tmp_path / "prod")
    exp_id, _ = _seed_prod_with_experiment(prod_svc)
    prod_client = TestClient(create_control_fastapi_app(prod_svc))
    alice_headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}

    combo_resp = prod_client.post(
        "/v1/fleet-exports?async=false",
        headers=alice_headers,
        json={"source_cluster": "prod-rbac", "window": "7d", "embed_linked_experiments_bundle": True},
    )
    assert combo_resp.status_code == 200
    combo_bytes = prod_client.get(
        f"/v1/fleet-exports/{combo_resp.json()['export_id']}/download", headers=alice_headers
    ).content

    target_svc = ControlPlaneService(
        state_dir=tmp_path / "target",
        cluster_token="admin-tok-0001",
        user_tokens={"user-tok-alice-0002": "alice", "user-tok-bob-0003": "bob"},
        auto_start_fleet_observer=False,
        auto_start_upgrade_workers=False,
    )
    client = TestClient(create_control_fastapi_app(target_svc))
    bob_headers = {"X-Cluster-Token": "user-tok-bob-0003", "X-Actor": "human"}
    admin_headers = {"X-Cluster-Token": "admin-tok-0001", "X-Actor": "human"}

    imp = client.post("/v1/offline/import?filename=combo.tar.gz", headers=alice_headers, content=combo_bytes)
    assert imp.status_code == 200
    sid = imp.json()["snapshot"]["snapshot_id"]

    # 1. Non-owner non-admin (bob) cannot PATCH or DELETE alice's snapshot.
    assert client.patch(f"/v1/offline-snapshots/{sid}", headers=bob_headers, json={"display_name": "hijack"}).status_code == 403
    assert client.delete(f"/v1/offline-snapshots/{sid}", headers=bob_headers).status_code == 403

    # 2. Importer (alice) CAN PATCH.
    ok_patch = client.patch(f"/v1/offline-snapshots/{sid}", headers=alice_headers, json={"display_name": "alice-renamed"})
    assert ok_patch.status_code == 200
    assert ok_patch.json()["display_name"] == "alice-renamed"

    # 3. linked-experiments returns exists_locally=True and respects service_id filter.
    le_all = client.get(f"/v1/offline-snapshots/{sid}/linked-experiments", headers=alice_headers)
    assert le_all.status_code == 200
    items = le_all.json()["experiments"]
    assert len(items) == 1
    assert items[0]["experiment_id"] == exp_id
    assert items[0]["exists_locally"] is True

    le_miss = client.get(
        f"/v1/offline-snapshots/{sid}/linked-experiments?service_id=nonexistent-svc",
        headers=alice_headers,
    )
    assert le_miss.status_code == 200
    assert le_miss.json()["experiments"] == []

    # 4. mirror.db should NOT have the 3 redundant WITHOUT ROWID indexes.
    mirror_db = tmp_path / "target" / "offline_snapshots" / sid / "mirror.db"
    conn = sqlite3.connect(str(mirror_db))
    try:
        idx_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    finally:
        conn.close()
    assert "idx_m_rollup_node" not in idx_names
    assert "idx_m_raw_node" not in idx_names
    assert "idx_m_svc_rollup" not in idx_names

    # 5. Admin CAN DELETE alice's snapshot.
    assert client.delete(f"/v1/offline-snapshots/{sid}", headers=admin_headers).status_code == 200


def test_streaming_gzip_bomb_guard_and_cli_embed_flag(tmp_path: Path, monkeypatch) -> None:
    """Verify bounded gzip reader rejects oversized uncompressed payloads and CLI exposes --embed-linked-experiments."""
    import argparse
    import gzip

    import pytest

    from inferbench.adapters.export import fleet_snapshot_importer as imp_mod
    from inferbench.interfaces.cli.cmd_api_offline import _add_scope_args, _scope_payload
    from inferbench.ports.fleet_snapshot import FleetSnapshotValidationError

    # 1. Gzip bomb guard triggers when decompressed bytes exceed MAX_DECOMPRESSED_TELEMETRY_BYTES.
    gz_path = tmp_path / "big.jsonl.gz"
    with gzip.open(gz_path, "wb") as fh:
        fh.write((b'{"k":"' + b"x" * 1000 + b'"}\n') * 20)

    monkeypatch.setattr(imp_mod, "MAX_DECOMPRESSED_TELEMETRY_BYTES", 4096)
    with pytest.raises(FleetSnapshotValidationError):
        list(imp_mod._iter_jsonl_gz_file(gz_path))

    # Oversized single line (exceeds min(cap, MAX_JSON_FILE_BYTES)) is also rejected.
    one_line_gz = tmp_path / "huge_line.jsonl.gz"
    with gzip.open(one_line_gz, "wb") as fh:
        fh.write(b'{"k":"' + b"x" * 5000 + b'"}\n')
    with pytest.raises(FleetSnapshotValidationError):
        list(imp_mod._iter_jsonl_gz_file(one_line_gz))

    # 2. CLI scope parser supports --embed-linked-experiments and maps it into scope payload.
    parser = argparse.ArgumentParser()
    _add_scope_args(parser)
    args = parser.parse_args(["--source-cluster", "c1", "--embed-linked-experiments"])
    assert args.embed_linked_experiments is True
    payload = _scope_payload(args)
    assert payload["embed_linked_experiments_bundle"] is True


def test_redacted_rejects_embedded_experiments_bundle(tmp_path: Path) -> None:
    """Redacted fleet export must reject embed_linked_experiments_bundle=True in domain & API."""
    import pytest

    from inferbench.domain.fleet_snapshot import FleetExportScope

    with pytest.raises(ValueError, match="redacted"):
        FleetExportScope(
            source_cluster="prod-redacted",
            sensitivity_mode="redacted",
            embed_linked_experiments_bundle=True,
        )

    svc = _make_svc(tmp_path / "prod")
    _seed_prod_with_experiment(svc)
    client = TestClient(create_control_fastapi_app(svc))
    headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}

    prev_resp = client.post(
        "/v1/fleet-exports/preview",
        headers=headers,
        json={
            "source_cluster": "prod-redacted",
            "window": "7d",
            "sensitivity_mode": "redacted",
            "embed_linked_experiments_bundle": True,
        },
    )
    assert prev_resp.status_code == 400

    exp_resp = client.post(
        "/v1/fleet-exports?async=false",
        headers=headers,
        json={
            "source_cluster": "prod-redacted",
            "window": "7d",
            "sensitivity_mode": "redacted",
            "embed_linked_experiments_bundle": True,
        },
    )
    assert exp_resp.status_code == 400


def test_lightweight_preview_skips_raw_row_materialization_and_matches_export(tmp_path: Path, monkeypatch) -> None:
    """preview() must use lightweight SQL counting without calling query_raw_rows_in_windows()."""
    from inferbench.domain.models import TelemetrySample

    svc = _make_svc(tmp_path / "prod")
    _seed_prod_with_experiment(svc)
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    sample = TelemetrySample(
        ts_ns=now_ns - 60_000_000_000,
        node_id="n-combo-01",
        vendor=Vendor.HYGON,
        hbm_peak_pct=92.5,
        card_util_avg_pct=75.0,
        engine_kv_cache_usage_pct=85.0,
        engine_queue_depth=4,
        engine_running_requests=8,
        engine_retracted_total=1,
        card_temp_max_c=71.0,
    )
    svc.telemetry_store.insert_node_samples([(sample, {"node_id": "n-combo-01"})])
    svc.telemetry_store.run_rollup_and_retention(now_ns=now_ns)

    def _forbid_raw_query(*args, **kwargs):
        raise AssertionError("preview() must not call query_raw_rows_in_windows()")

    monkeypatch.setattr(svc.telemetry_store, "query_raw_rows_in_windows", _forbid_raw_query)

    preview = svc.fleet_snapshots.preview_export(
        {"source_cluster": "prod-light", "window": "7d", "embed_linked_experiments_bundle": False}
    )
    assert preview["counts"]["rollup_1m_rows"] == 1
    assert preview["counts"]["highlight_windows"] >= 1
    assert preview["counts"]["raw_highlight_rows"] == 1


def test_offline_telemetry_sql_stride_downsampling_and_health_readiness(tmp_path: Path) -> None:
    """Verify SQLite ROW_NUMBER() stride downsampling, health() origin breakdown, disk pruning, and upgrade_readiness()."""
    import os
    import sqlite3

    svc = _make_svc(tmp_path / "prod")
    exp_id, run_id = _seed_prod_with_experiment(svc)
    client = TestClient(create_control_fastapi_app(svc))
    headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}

    # Verify batch repo helpers
    assert svc.repo.list_existing_experiment_ids([exp_id, "exp_nonexistent"]) == {exp_id}
    assert svc.repo.list_run_node_ids([run_id, "run_nonexistent"]) == {run_id: ["n-combo-01"], "run_nonexistent": []}

    # Verify health() exposes local vs imported experiment counts
    health = svc.health()
    assert health["experiment_count"] == 1
    assert health["local_experiment_count"] == 1
    assert health["imported_experiment_count"] == 0

    # Verify upgrade_readiness() includes active running fleet exports
    svc.fleet_snapshots._exports["fexp_running_test"] = {
        "export_id": "fexp_running_test",
        "status": "running",
        "archive_path": "",
    }
    readiness = svc.upgrade_readiness()
    assert "fexp_running_test" in readiness["active_exports"]
    assert readiness["ready"] is False
    svc.fleet_snapshots._exports.pop("fexp_running_test", None)

    # Verify fleet_exports disk retention pruning keeps newest N files
    for idx in range(5):
        p = svc.fleet_snapshots.exports_dir / f"old_export_{idx}.tar.gz"
        p.write_bytes(b"x")
        os.utime(p, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
    with svc.fleet_snapshots._lock:
        svc.fleet_snapshots._prune_export_files_on_disk_locked(keep_latest=2)
    remaining = sorted(p.name for p in svc.fleet_snapshots.exports_dir.glob("*.tar.gz"))
    assert remaining == ["old_export_3.tar.gz", "old_export_4.tar.gz"]

    # Export a fleet snapshot, import it, and inject 500 rollup_1m rows to test SQL stride downsampling
    flt = client.post(
        "/v1/fleet-exports?async=false",
        headers=headers,
        json={"source_cluster": "prod-ds", "window": "7d", "embed_linked_experiments_bundle": False},
    )
    assert flt.status_code == 200
    flt_bytes = client.get(f"/v1/fleet-exports/{flt.json()['export_id']}/download", headers=headers).content

    target_svc = _make_svc(tmp_path / "target")
    t_client = TestClient(create_control_fastapi_app(target_svc))
    imp = t_client.post("/v1/offline/import?filename=flt.tar.gz", headers=headers, content=flt_bytes)
    assert imp.status_code == 200
    sid = imp.json()["snapshot"]["snapshot_id"]

    mirror_db = tmp_path / "target" / "offline_snapshots" / sid / "mirror.db"
    conn = sqlite3.connect(str(mirror_db))
    try:
        base_ns = 1_700_000_000_000_000_000
        end_ns = base_ns + 499 * 60_000_000_000
        rows = [
            ("1m", "n-combo-01", base_ns + i * 60_000_000_000, 12, 50.0, 55.0, 40.0, 30.0, 1, 2.0, 0, 60.0)
            for i in range(500)
        ]
        conn.executemany(
            """
            INSERT OR REPLACE INTO mirror_telemetry_rollup (
                granularity, node_id, bucket_ts_ns, sample_count, hbm_peak_pct_avg, hbm_peak_pct_max,
                card_util_avg_pct_avg, engine_kv_cache_usage_pct_max, engine_queue_depth_max,
                engine_running_requests_avg, engine_retracted_delta, card_temp_max_c_max
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        svc_rows = [
            ("1m", "svc-ds-01", base_ns + i * 60_000_000_000, 12, 50.0, 55.0, 40.0, 30.0, 1, 2.0, 0, 0.8)
            for i in range(500)
        ]
        conn.executemany(
            """
            INSERT OR REPLACE INTO mirror_service_telemetry_rollup (
                granularity, service_id, bucket_ts_ns, sample_count, hbm_peak_pct_avg, hbm_peak_pct_max,
                card_util_avg_pct_avg, engine_kv_cache_usage_pct_max, engine_queue_depth_max,
                engine_running_requests_avg, engine_retracted_delta, engine_cache_hit_rate_avg
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            svc_rows,
        )
        conn.commit()
    finally:
        conn.close()

    res_node = target_svc.fleet_snapshots.query_node_telemetry(
        sid, "n-combo-01", granularity="1m", since_ts_ns=base_ns, until_ts_ns=end_ns, limit=50
    )
    assert res_node["total_points"] == 500
    assert len(res_node["points"]) == 50
    assert res_node["points"][0]["bucket_ts_ns"] == base_ns
    assert res_node["points"][-1]["bucket_ts_ns"] == end_ns
    assert "_ib_rn" not in res_node["points"][0]

    res_svc = target_svc.fleet_snapshots.query_service_telemetry(
        sid, "svc-ds-01", granularity="1m", since_ts_ns=base_ns, until_ts_ns=end_ns, limit=50
    )
    assert res_svc["total_points"] == 500
    assert len(res_svc["points"]) == 50
    assert res_svc["points"][0]["bucket_ts_ns"] == base_ns
    assert res_svc["points"][-1]["bucket_ts_ns"] == end_ns
    assert "_ib_rn" not in res_svc["points"][0]


def test_pr157_frontend_hardening_contract() -> None:
    """Verify PR 157 review fixes in frontend JS modules."""
    fe_js = (WEB_UI_DIR / "app-fleet-export.js").read_text(encoding="utf-8")
    assert "SVC_STATE.items" in fe_js
    assert "_syncFleetExportSensitivityUi" in fe_js
    assert "fleetExportState.pollTimer" in fe_js

    snap_js = (WEB_UI_DIR / "app-offline-snapshots.js").read_text(encoding="utf-8")
    assert "_offSnapshotsLoadPromise" in snap_js
    assert "data-off-jump-imported-runs" in snap_js

    nodes_js = (WEB_UI_DIR / "app-offline-nodes.js").read_text(encoding="utf-8")
    assert "loadOfflineSnapshots" in nodes_js
    assert "setOfflineActiveNodeId" in nodes_js

    svc_js = (WEB_UI_DIR / "app-offline-services.js").read_text(encoding="utf-8")
    assert "loadOfflineSnapshots" in svc_js

    topo_js = (WEB_UI_DIR / "app-offline-topology.js").read_text(encoding="utf-8")
    assert "loadOfflineSnapshots" in topo_js

    runs_js = (WEB_UI_DIR / "app-runs.js").read_text(encoding="utf-8")
    assert "setOfflineActiveNodeId" in runs_js


def test_symlink_state_dir_and_raw_table_storage_layout(tmp_path: Path) -> None:
    """Symlinked state_dir imports cleanly; mirror_telemetry_raw uses ROWID + 8 KiB pages."""
    import json
    import sqlite3

    prod_svc = _make_svc(tmp_path / "prod")
    _seed_prod_with_experiment(prod_svc)
    headers = {"X-Cluster-Token": "user-tok-alice-0002", "X-Actor": "human"}
    p_client = TestClient(create_control_fastapi_app(prod_svc))

    flt = p_client.post(
        "/v1/fleet-exports?async=false",
        headers=headers,
        json={"source_cluster": "prod-sym", "window": "7d", "telemetry_preset": "long_term_summary"},
    )
    assert flt.status_code == 200
    flt_bytes = p_client.get(f"/v1/fleet-exports/{flt.json()['export_id']}/download", headers=headers).content

    real_dir = tmp_path / "real_target"
    real_dir.mkdir(parents=True)
    link_dir = tmp_path / "link_target"
    link_dir.symlink_to(real_dir)

    target_svc = _make_svc(link_dir)
    t_client = TestClient(create_control_fastapi_app(target_svc))
    imp = t_client.post("/v1/offline/import?filename=sym.tar.gz", headers=headers, content=flt_bytes)
    assert imp.status_code == 200, imp.text
    sid = imp.json()["snapshot"]["snapshot_id"]

    ov = target_svc.fleet_snapshots.get_overview(sid)
    assert ov["snapshot_id"] == sid

    mirror_db = real_dir / "offline_snapshots" / sid / "mirror.db"
    conn = sqlite3.connect(str(mirror_db))
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        raw_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='mirror_telemetry_raw'"
        ).fetchone()[0]
        idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        ts_ns = 1_700_000_000_000_000_000
        conn.execute(
            """
            INSERT INTO mirror_telemetry_raw (
                node_id, ts_ns, vendor, source_mode, hbm_peak_pct, card_util_avg_pct, collector_status, cards_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "n-combo-01",
                ts_ns,
                "hygon",
                "idle",
                88.5,
                64.2,
                "ok",
                json.dumps([{"card_index": 0, "hbm_pct": 88.5, "util_pct": 64.2}], separators=(",", ":")),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    assert page_size == 8192
    assert "WITHOUT ROWID" not in raw_sql.upper()
    assert "idx_m_raw_node" not in idx_names

    raw_res = target_svc.fleet_snapshots.query_node_telemetry(
        sid, "n-combo-01", granularity="raw", since_ts_ns=ts_ns, until_ts_ns=ts_ns, limit=10
    )
    assert raw_res["total_points"] == 1
    assert raw_res["points"][0]["cards"] == [{"card_index": 0, "hbm_pct": 88.5, "util_pct": 64.2}]


def test_sanitize_telemetry_row_security_equivalence_and_preview_warning(tmp_path: Path) -> None:
    """Fast-path telemetry sanitizer must match full credential stripping & anonymization."""
    from inferbench.domain.fleet_snapshot import (
        DeterministicAnonymizer,
        sanitize_telemetry_row,
        strip_credentials_from_value,
    )

    sample_row = {
        "node_id": "prod-hygon-01",
        "ts_ns": 1_700_000_000_000_000_000,
        "granularity": "1m",
        "vendor": "hygon",
        "source_mode": "idle",
        "collector_status": "ok",
        "hbm_peak_pct": 91.2,
        "card_util_avg_pct": 75.5,
        "api_key": "sk-secret-value-1234567890",
        "password": "super-secret-password",
        "prompt": "raw user prompt must be dropped",
        "collector_error": "Authorization: Bearer tok-abcdef1234567890",
        "cards": [
            {
                "card_index": 0,
                "hbm_pct": 91.2,
                "util_pct": 75.5,
                "api_key": "sk-card-secret-1234567890",
                "prompt": "drop me",
            }
        ],
        "role_breakdown": {
            "prefill": {"hbm_peak_pct_max": 92.0, "engine_retracted_delta": 1, "secret_note": "drop-or-redact"}
        },
    }

    fast = sanitize_telemetry_row(sample_row)
    full = strip_credentials_from_value(sample_row)
    assert fast == full
    assert "prompt" not in fast
    assert fast["api_key"] == "[REDACTED]"
    assert fast["password"] == "[REDACTED]"
    assert "tok-abcdef1234567890" not in fast["collector_error"]
    assert "prompt" not in fast["cards"][0]
    assert fast["cards"][0]["api_key"] == "[REDACTED]"

    # Redacted anonymizer mode preserves node_id mapping and numeric values.
    anon = DeterministicAnonymizer(node_ids=["prod-hygon-01"], ips=["198.51.100.10"])
    fast_red = sanitize_telemetry_row(sample_row, anonymizer=anon)
    assert fast_red["node_id"] == "node-01"
    assert fast_red["hbm_peak_pct"] == 91.2
    assert "prompt" not in fast_red

    # Preview warns when embedded_experiments.tar.gz is enabled with linked experiments.
    svc = _make_svc(tmp_path / "prod_warn")
    _seed_prod_with_experiment(svc)
    prev = svc.fleet_snapshots.preview_export(
        {
            "source_cluster": "prod-warn",
            "window": "7d",
            "sensitivity_mode": "internal_raw",
            "embed_linked_experiments_bundle": True,
        }
    )
    assert prev["counts"]["linked_experiments"] >= 1
    assert any("excludes embedded_experiments.tar.gz" in w for w in prev["warnings"])


