"""PR-3 Acceptance Tests (I-01 ~ I-03): Unified /v1/mirrors/* HTTP API, Startup Recovery & CLI."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from inferbench.domain.models import (
    ActorKind,
    Arch,
    CardTelemetry,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NodeStatus,
    Run,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


def _seed_source_service(state_dir: Path) -> ControlPlaneService:
    svc = ControlPlaneService(state_dir=state_dir, cluster_token="test-admin-token")
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    node = Node(
        node_id="node-alpha",
        hostname="host-alpha",
        host_ip="10.0.0.11",
        agent_port=8810,
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        status=NodeStatus.ONLINE,
        capabilities=NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=8,
            card_model="DCU-Z100",
            hbm_per_card_gib=64.0,
        ),
    )
    svc.repo.upsert_node(node)

    # Seed an inference service + 2 members (prefill + decode) in SQLite
    conn = sqlite3.connect(str(svc.db_path))
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO inference_services (
                service_id, display_name, source, target_kind, architecture, status,
                models_json, entry_urls_json, topology_fingerprint, discovered_snapshot_json,
                user_overrides_json, created_at, updated_at
            ) VALUES (?, ?, 'discovered', 'direct', 'pd_disagg', 'active', ?, ?, 'fp1', '{}', '{}', ?, ?)
            """,
            (
                "svc-pd-01",
                "Qwen3-PD-Cluster",
                json.dumps(["Qwen3-32B"]),
                json.dumps(["metrics://node-alpha:30001"]),
                now_iso,
                now_iso,
            ),
        )
        for inst_id, role, devs, port in (
            ("inst-prefill-0", "prefill", [0, 1, 2, 3], 30001),
            ("inst-decode-0", "decode", [4, 5, 6, 7], 30002),
        ):
            conn.execute(
                """
                INSERT OR REPLACE INTO inference_service_members (
                    service_id, node_id, instance_id, role,
                    physical_device_indices_json, device_attribution_source, metrics_urls_json
                ) VALUES (?, 'node-alpha', ?, ?, ?, 'proc_env', ?)
                """,
                (
                    "svc-pd-01",
                    inst_id,
                    role,
                    json.dumps(devs),
                    json.dumps([f"metrics://node-alpha:{port}/metrics"]),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    # Seed 1 experiment + 1 completed run
    exp = Experiment(
        experiment_id="exp-pr3-001",
        name="PR3 Mirror Verification Run",
        description="Verify mirror export/import",
        status=ExperimentStatus.COMPLETED,
        created_by=ActorKind.HUMAN,
        owner_name="admin",
        created_at=now_iso,
        finished_at=now_iso,
    )
    plan = ExperimentPlan(
        plan_id="plan-pr3-001",
        experiment_id="exp-pr3-001",
        plan_version=1,
        stages=(
            StageSpec(
                seq_no=1,
                stage_name="s1_ab",
                node_id="node-alpha",
                profile="ab",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                target_urls=("metrics://node-alpha:30001",),
                model="Qwen3-32B",
                concurrency=4,
                num_requests=8,
                prompt_tokens=1024,
                max_tokens=128,
            ),
        ),
        estimated_duration_sec=120,
        checksum_sha256="0" * 64,
        created_at=now_iso,
    )
    svc.repo.create_experiment(exp, plan)
    run_dir = svc.artifacts_dir / "exp-pr3-001" / "run-pr3-001"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "summary.json").write_text(
        json.dumps({"overall_verdict": "PASS", "throughput_tok_s": 512.0}),
        encoding="utf-8",
    )
    run = Run(
        run_id="run-pr3-001",
        experiment_id="exp-pr3-001",
        plan_id="plan-pr3-001",
        idempotency_key="idem-pr3-001",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=ExperimentStatus.COMPLETED,
        started_at=now_iso,
        ended_at=now_iso,
        artifact_dir=str(run_dir),
        summary={"overall_verdict": "PASS", "throughput_tok_s": 512.0},
    )
    svc.repo.create_run(run)

    # Seed telemetry samples with per_instance metrics for both prefill and decode
    base_ns = int(time.time() * 1_000_000_000) - 600 * 1_000_000_000
    rows: list[tuple[TelemetrySample, dict[str, Any]]] = []
    for i in range(12):
        ts_ns = base_ns + i * 30 * 1_000_000_000
        cards = tuple(
            CardTelemetry(
                card_index=c,
                hbm_used_gib=42.0 + (c % 2),
                hbm_total_gib=64.0,
                hbm_pct=66.0 + i * 0.5,
                util_pct=75.0,
                temp_c=61.0,
                power_w=220.0,
            )
            for c in range(8)
        )
        per_inst = (
            {
                "metrics_url": "metrics://node-alpha:30001/metrics",
                "prompt_tokens_total": 10000 + i * 3000,
                "generation_tokens_total": 1000 + i * 300,
                "cached_tokens_total": 2000 + i * 500,
                "kv_cache_usage_pct": 48.0 + i,
                "ttft_sum_s": 1.0 + i * 0.2,
                "ttft_count": 10 + i * 2,
                "tpot_sum_s": 0.5 + i * 0.1,
                "tpot_count": 20 + i * 5,
            },
            {
                "metrics_url": "metrics://node-alpha:30002/metrics",
                "prompt_tokens_total": 1000 + i * 200,
                "generation_tokens_total": 20000 + i * 6000,
                "cached_tokens_total": 500 + i * 100,
                "kv_cache_usage_pct": 55.0 + i,
                "ttft_sum_s": 0.8 + i * 0.1,
                "ttft_count": 10 + i * 2,
                "tpot_sum_s": 0.4 + i * 0.15,
                "tpot_count": 20 + i * 10,
            },
        )
        sample = TelemetrySample(
            ts_ns=ts_ns,
            node_id="node-alpha",
            vendor=Vendor.HYGON,
            cards=cards,
            per_instance=per_inst,
            host_ram_pct=41.0,
            cpu_util_pct=35.0,
        )
        rows.append((sample, {"node_id": "node-alpha"}))
    svc.telemetry_store.insert_node_samples(rows)
    return svc


def test_i01_http_export_upload_once_batches_and_instance_metrics_series(tmp_path: Path) -> None:
    """I-01: Full HTTP closed loop: export(dry_run + async + download) -> stage -> commit -> batches -> metrics -> series."""
    src_svc = _seed_source_service(tmp_path / "src_state")
    src_app = create_control_fastapi_app(src_svc)
    src_client = TestClient(src_app)
    headers = {"X-Cluster-Token": "test-admin-token"}

    # Legacy /v1/exports must be retired (404 or 405 from SPA static mount)
    legacy_resp = src_client.post("/v1/exports", json={}, headers=headers)
    assert legacy_resp.status_code in (404, 405)

    # 1. Dry-run preview
    preview_resp = src_client.post(
        "/v1/mirrors/export",
        json={"mode": "recent_or_all", "profile": "standard", "dry_run": True},
        headers=headers,
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert preview["dry_run"] is True
    assert preview["schema_version"] == "inferbench.mirror.v2"
    assert preview["counts"]["experiments"] == 1

    # 2. Async export + poll + download
    async_resp = src_client.post(
        "/v1/mirrors/export?async=true",
        json={"mode": "recent_or_all", "profile": "standard", "bundle_label": "Weekly-Prod-Snap"},
        headers=headers,
    )
    assert async_resp.status_code == 200, async_resp.text
    export_id = async_resp.json()["export_id"]

    status_data: dict[str, Any] = {}
    for _ in range(100):
        poll = src_client.get(f"/v1/mirrors/exports/{export_id}", headers=headers)
        assert poll.status_code == 200
        status_data = poll.json()
        if status_data["status"] in ("completed", "failed"):
            break
        time.sleep(0.05)
    assert status_data["status"] == "completed", status_data

    list_all = src_client.get("/v1/mirrors?kind=export", headers=headers)
    assert list_all.status_code == 200
    assert any(it["id"] == export_id for it in list_all.json()["items"])

    dl_resp = src_client.get(f"/v1/mirrors/exports/{export_id}/download", headers=headers)
    assert dl_resp.status_code == 200
    assert len(dl_resp.headers.get("X-Mirror-SHA256", "")) == 64
    archive_bytes = dl_resp.content
    assert len(archive_bytes) > 100

    # 3. Offline target: Upload-Once stage -> commit
    dst_svc = ControlPlaneService(state_dir=tmp_path / "dst_state", runtime_mode="offline")
    dst_app = create_control_fastapi_app(dst_svc)
    dst_client = TestClient(dst_app)

    stage_resp = dst_client.post(
        "/v1/mirrors/import/stage?filename=weekly_mirror.tar.gz",
        content=archive_bytes,
    )
    assert stage_resp.status_code == 200, stage_resp.text
    staged = stage_resp.json()
    assert staged["status"] == "staged"
    assert staged["staged_token"]
    assert staged["already_imported"] is False
    assert staged["header"]["bundle_label"] == "Weekly-Prod-Snap"

    commit_resp = dst_client.post(
        "/v1/mirrors/import/commit",
        json={"staged_token": staged["staged_token"], "conflict_policy": "skip"},
    )
    assert commit_resp.status_code == 200, commit_resp.text
    committed = commit_resp.json()
    batch_id = committed["batch_id"]
    assert committed["is_active"] is True
    assert committed["restored_cluster_state"] is True
    assert committed["restored_metrics"] is True

    # 4. Batches list + detail + activate
    list_resp = dst_client.get("/v1/mirrors/batches")
    assert list_resp.status_code == 200
    assert list_resp.json()["active_batch_id"] == batch_id
    assert len(list_resp.json()["items"]) == 1

    get_resp = dst_client.get(f"/v1/mirrors/batches/{batch_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["bundle_label"] == "Weekly-Prod-Snap"

    act_resp = dst_client.post(f"/v1/mirrors/batches/{batch_id}/activate")
    assert act_resp.status_code == 200
    assert act_resp.json()["is_active"] is True

    # 5. Paginated per-instance metrics query + filter + sort
    metrics_resp = dst_client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"sort_by": "output_tok_s_avg", "sort_dir": "desc", "page": 1, "page_size": 10},
    )
    assert metrics_resp.status_code == 200, metrics_resp.text
    mdata = metrics_resp.json()
    assert mdata["total"] == 2
    assert mdata["items"][0]["instance_id"] == "inst-decode-0"
    assert mdata["items"][0]["role"] == "decode"
    assert mdata["items"][1]["instance_id"] == "inst-prefill-0"

    # Role filter + invalid sort returns 400 + CSV format export
    prefill_only = dst_client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"role": "prefill"},
    )
    assert prefill_only.status_code == 200
    assert prefill_only.json()["total"] == 1
    assert prefill_only.json()["items"][0]["instance_id"] == "inst-prefill-0"

    bad_sort = dst_client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"sort": "drop_table_users:desc"},
    )
    assert bad_sort.status_code == 400

    csv_resp = dst_client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances",
        params={"format": "csv"},
    )
    assert csv_resp.status_code == 200
    assert "inst-decode-0" in csv_resp.text

    # 6. Lazy on-demand /series query with downsampling
    series_resp = dst_client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances/inst-decode-0/series",
        params={"service_id": "svc-pd-01", "role": "decode", "max_points": 6},
    )
    assert series_resp.status_code == 200, series_resp.text
    sdata = series_resp.json()
    assert 1 <= sdata["count"] <= 6
    assert "output_tok_s" in sdata["points"][0]
    assert "inst_hbm_peak_pct" in sdata["points"][0]

    # 7. Delete batch
    del_resp = dst_client.delete(f"/v1/mirrors/batches/{batch_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True
    assert dst_client.get(f"/v1/mirrors/batches/{batch_id}").status_code == 404


def test_i02_zombie_recovery_duplicate_short_circuit_error_codes_and_offline_health(tmp_path: Path) -> None:
    """I-02: Startup zombie recovery, duplicate short-circuit, 410/409/413/422 codes, and offline /v1/health."""
    src_svc = _seed_source_service(tmp_path / "src_i02")
    exp_rec = src_svc.create_mirror_export({"mode": "recent_or_all", "profile": "lightweight"})
    archive_bytes = Path(exp_rec["archive_path"]).read_bytes()

    dst_svc = ControlPlaneService(state_dir=tmp_path / "dst_i02", runtime_mode="offline")
    dst_app = create_control_fastapi_app(dst_svc)
    client = TestClient(dst_app)

    # /v1/health reflects runtime_mode="offline" and active_mirror_batch=None initially
    h0 = client.get("/v1/health")
    assert h0.status_code == 200
    assert h0.json()["runtime_mode"] == "offline"
    assert h0.json()["active_mirror_batch"] is None

    # 413 when declared Content-Length > 512 MiB
    oversized = client.post(
        "/v1/mirrors/import/stage?filename=huge.tar.gz",
        content=b"abc",
        headers={"Content-Length": str(600 * 1024 * 1024)},
    )
    assert oversized.status_code == 413

    # 422 on invalid archive payload
    bad_tar = client.post(
        "/v1/mirrors/import/stage?filename=bad.tar.gz",
        content=b"not-a-valid-gzip-archive",
    )
    assert bad_tar.status_code == 422

    # 410 on unknown staged_token
    gone = client.post(
        "/v1/mirrors/import/commit",
        json={"staged_token": "stg_nonexistent"},
    )
    assert gone.status_code == 410

    # Stage & delete stage -> 204, then commit -> 410
    st1 = client.post("/v1/mirrors/import/stage?filename=m1.tar.gz", content=archive_bytes).json()
    del_st = client.delete(f"/v1/mirrors/import/stage/{st1['staged_token']}")
    assert del_st.status_code == 204
    gone_after_del = client.post("/v1/mirrors/import/commit", json={"staged_token": st1["staged_token"]})
    assert gone_after_del.status_code == 410

    # Stage & commit succeeds -> health now exposes active_mirror_batch
    st2 = client.post("/v1/mirrors/import/stage?filename=m2.tar.gz", content=archive_bytes).json()
    cm2 = client.post("/v1/mirrors/import/commit", json={"staged_token": st2["staged_token"]}).json()
    h1 = client.get("/v1/health").json()
    assert h1["active_mirror_batch"] is not None
    assert h1["active_mirror_batch"]["batch_id"] == cm2["batch_id"]

    # Duplicate SHA-256 short-circuit on re-upload
    dup = client.post("/v1/mirrors/import/stage?filename=m2_again.tar.gz", content=archive_bytes)
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"
    assert dup.json()["already_imported"] is True
    assert dup.json()["duplicate_of_batch_id"] == cm2["batch_id"]

    # Startup zombie recovery: seed a running export + a committing stage (valid TTL) + an expired stage
    now_dt = datetime.now(timezone.utc)
    dst_svc.repo.upsert_export(
        "mirror_zombie_1",
        {"export_id": "mirror_zombie_1", "status": "running", "progress_pct": 42},
        updated_at=now_dt.isoformat(timespec="seconds"),
    )
    valid_exp = (now_dt + timedelta(minutes=20)).isoformat(timespec="seconds")
    expired_exp = (now_dt - timedelta(minutes=5)).isoformat(timespec="seconds")
    dst_svc.mirror_repo.create_stage(
        staged_token="stg_zombie_valid",
        archive_sha256="a" * 64,
        filename="z1.tar.gz",
        file_path="",
        size_bytes=123,
        expires_at=valid_exp,
    )
    dst_svc.mirror_repo.update_stage_status("stg_zombie_valid", status="committing")
    dst_svc.mirror_repo.create_stage(
        staged_token="stg_zombie_expired",
        archive_sha256="b" * 64,
        filename="z2.tar.gz",
        file_path="",
        size_bytes=123,
        expires_at=expired_exp,
    )
    dst_svc.mirror_repo.update_stage_status("stg_zombie_expired", status="committing")

    rec = dst_svc.recover_mirror_zombie_tasks()
    assert rec["reconciled_exports"] == 1
    assert rec["reverted_stages"] == 1
    assert rec["expired_stages"] == 1

    z_exp = dst_svc.repo.get_export("mirror_zombie_1")
    assert z_exp is not None
    assert z_exp["status"] == "failed"
    assert z_exp["error_code"] == "SERVER_RESTARTED"
    assert dst_svc.mirror_repo.get_stage("stg_zombie_valid")["status"] == "staged"
    assert dst_svc.mirror_repo.get_stage("stg_zombie_expired")["status"] == "expired"


def test_i03_cli_mirror_export_inspect_import_list_and_offline_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """I-03: CLI `inferbench mirror export|inspect|import|list` and `serve-control --offline`."""
    # Verify --offline argument on serve-control
    parser = build_parser()
    parsed = parser.parse_args(["serve-control", "--offline", "--state-dir", str(tmp_path / "cli_off")])
    assert parsed.offline is True

    src_dir = tmp_path / "cli_src"
    dst_dir = tmp_path / "cli_dst"
    _seed_source_service(src_dir)

    out_tar = tmp_path / "exported_cli.tar.gz"
    rc_exp = cli_main([
        "mirror", "export",
        "--state-dir", str(src_dir),
        "--bundle-label", "CLI-Bundle",
        "--output", str(out_tar),
    ])
    assert rc_exp == 0
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["status"] == "completed"
    assert out_tar.is_file()

    rc_ins = cli_main(["mirror", "inspect", str(out_tar), "--state-dir", str(dst_dir)])
    assert rc_ins == 0
    ins_out = json.loads(capsys.readouterr().out)
    assert ins_out["header"]["bundle_label"] == "CLI-Bundle"

    rc_imp = cli_main(["mirror", "import", str(out_tar), "--state-dir", str(dst_dir)])
    assert rc_imp == 0
    imp_out = json.loads(capsys.readouterr().out)
    assert imp_out["is_active"] is True
    assert imp_out["restored_cluster_state"] is True

    rc_lst = cli_main(["mirror", "list", "--state-dir", str(dst_dir)])
    assert rc_lst == 0
    lst_out = json.loads(capsys.readouterr().out)
    assert lst_out["count"] == 1
    assert lst_out["active_batch_id"] == imp_out["batch_id"]
