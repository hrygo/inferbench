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
