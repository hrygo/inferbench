"""Offline unit & integration acceptance tests for control-plane storage lifecycle governance (Issue #210)."""

from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import tarfile
import time
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inferbench.domain.models import (
    ActorKind,
    Arch,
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
    Vendor,
)
from inferbench.domain.retention_policy import (
    StorageRetentionPolicy,
    attribute_preflight_filename,
)
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

_ADMIN_TOKEN = "test-admin-token-210"
_HEADERS = {"X-Cluster-Token": _ADMIN_TOKEN}
_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _iso(epoch_sec: float) -> str:
    return datetime.fromtimestamp(epoch_sec, tz=timezone.utc).isoformat(timespec="seconds")


def _new_service(
    state_dir: Path,
    *,
    policy: StorageRetentionPolicy | None = None,
    runtime_mode: str = "online",
) -> ControlPlaneService:
    return ControlPlaneService(
        state_dir=state_dir,
        cluster_token=_ADMIN_TOKEN,
        runtime_mode=runtime_mode,
        auto_start_fleet_observer=False,
        auto_start_study_gate_watcher=False,
        auto_start_upgrade_workers=False,
        storage_retention_policy=policy,
    )


def _register_node(
    svc: ControlPlaneService,
    node_id: str,
    host_ip: str = "203.0.113.11",
    *,
    status: NodeStatus = NodeStatus.ONLINE,
) -> Node:
    node = Node(
        node_id=node_id,
        hostname=f"{node_id}.local",
        host_ip=host_ip,
        agent_port=8810,
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        status=status,
        capabilities=NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=8,
            card_model="BW1100",
            hbm_per_card_gib=64.0,
        ),
    )
    svc.repo.upsert_node(node)
    return node


def _seed_run(
    svc: ControlPlaneService,
    *,
    exp_id: str,
    run_id: str,
    node_id: str = "node-1",
    exp_status: ExperimentStatus = ExperimentStatus.COMPLETED,
    run_status: ExperimentStatus = ExperimentStatus.COMPLETED,
    started_epoch: float,
    ended_epoch: float | None,
    origin: str = "local",
    cold_payload_size: int = 256,
) -> Path:
    started_iso = _iso(started_epoch)
    ended_iso = _iso(ended_epoch) if ended_epoch is not None else None
    exp = Experiment(
        experiment_id=exp_id,
        name=f"Experiment {exp_id}",
        description="Storage lifecycle verification",
        status=exp_status,
        created_by=ActorKind.HUMAN,
        owner_name="admin",
        created_at=started_iso,
        finished_at=ended_iso,
    )
    plan = ExperimentPlan(
        plan_id=f"plan-{exp_id}",
        experiment_id=exp_id,
        plan_version=1,
        stages=(
            StageSpec(
                seq_no=1,
                stage_name="s1_ab",
                node_id=node_id,
                profile="ab",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                target_urls=(f"metrics://{node_id}:30001",),
                model="Qwen3-32B",
                concurrency=4,
                num_requests=8,
                prompt_tokens=512,
                max_tokens=64,
            ),
        ),
        estimated_duration_sec=60,
        checksum_sha256="a" * 64,
        created_at=started_iso,
    )
    svc.repo.create_experiment(exp, plan)
    if origin != "local":
        with sqlite3.connect(str(svc.db_path)) as conn:
            conn.execute("UPDATE experiments SET origin = ? WHERE experiment_id = ?", (origin, exp_id))
            conn.commit()

    run_dir = svc.artifacts_dir / exp_id / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    for meta_name, payload in (
        ("environment_snapshot.json", {"node_id": node_id, "host_ip": "203.0.113.11", "kernel": "5.10"}),
        ("plan.json", {"plan_id": plan.plan_id, "experiment_id": exp_id}),
        ("result_summary.json", {"overall_verdict": "PASS", "throughput_tok_s": 512.0}),
    ):
        p = run_dir / meta_name
        p.write_text(json.dumps(payload), encoding="utf-8")

    raw_line = ('{"lat_ms": 12.4, "pad": "' + ("x" * max(16, cold_payload_size)) + '"}\n').encode("utf-8")
    for stream_name in ("requests.jsonl.gz", "telemetry.jsonl.gz", "soak_traces_s1_ab.jsonl.gz"):
        sp = run_dir / stream_name
        with gzip.open(sp, "wb") as gz:
            gz.write(raw_line)
        ts = ended_epoch if ended_epoch is not None else started_epoch
        os.utime(sp, (ts, ts))

    run = Run(
        run_id=run_id,
        experiment_id=exp_id,
        plan_id=plan.plan_id,
        idempotency_key=f"idem-{run_id}",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=run_status,
        started_at=started_iso,
        ended_at=ended_iso,
        artifact_dir=str(run_dir),
        summary={"overall_verdict": "PASS", "throughput_tok_s": 512.0},
    )
    svc.repo.create_run(run)
    return run_dir


def _write_fake_preflight(pf_dir: Path, filename: str, *, mtime: float, size: int = 128) -> Path:
    pf_dir.mkdir(parents=True, exist_ok=True)
    target = pf_dir / filename
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"p" * max(32, size)
        ti = tarfile.TarInfo("meta.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    if len(raw) < size:
        raw = raw + (b"\0" * (size - len(raw)))
    target.write_bytes(raw)
    os.utime(target, (mtime, mtime))
    return target


def test_retention_policy_from_env_and_preflight_attribution() -> None:
    policy = StorageRetentionPolicy.from_env(
        {
            "INFERBENCH_STORAGE_GC_ENABLED": "true",
            "INFERBENCH_PREFLIGHT_KEEP_PER_NODE": "4",
            "INFERBENCH_EXPORT_TTL_SEC": "3600",
            "INFERBENCH_EXPORT_MAX_COUNT": "5",
            "INFERBENCH_ARTIFACT_COLD_STREAM_MAX_RUNS": "50",
            "INFERBENCH_OFFLINE_SNAPSHOT_MAX_COUNT": "3",
        }
    )
    assert policy.enabled is True
    assert policy.preflight_keep_per_node == 4
    assert policy.export_ttl_sec == 3600
    assert policy.export_max_count == 5
    assert policy.artifact_cold_stream_max_runs == 50
    assert policy.offline_snapshot_max_count == 3

    with pytest.raises(ValueError, match="non-negative integer"):
        StorageRetentionPolicy(export_max_count=-1)
    with pytest.raises(ValueError, match="non-negative integer"):
        StorageRetentionPolicy(export_max_count=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="export_preflight_keep_per_node"):
        StorageRetentionPolicy(export_preflight_keep_per_node=0)
    with pytest.raises(ValueError, match="INFERBENCH_STORAGE_GC_ENABLED"):
        StorageRetentionPolicy.from_env({"INFERBENCH_STORAGE_GC_ENABLED": "maybe"})

    known = [
        ("node_alpha_1", "203.0.113.10"),
        ("../../escape", "203.0.113.12"),
    ]
    a1 = attribute_preflight_filename("node_alpha_1_203.0.113.10_pf_0123abcd_raw.tar.gz", known)
    assert a1 is not None and a1.matched_node_id == "node_alpha_1" and a1.group_key == "node_alpha_1"

    a2 = attribute_preflight_filename("_.._escape_203.0.113.12_pf_deadbeef_raw.tar.gz", known)
    assert a2 is not None and a2.matched_node_id == "../../escape" and a2.group_key == "../../escape"

    a3 = attribute_preflight_filename("deleted_node_203.0.113.99_pf_cafebabe_raw.tar.gz", known)
    assert a3 is not None and a3.matched_node_id is None and a3.group_key == "deleted_node"

    a4 = attribute_preflight_filename("legacy-node_raw.tar.gz", known)
    assert a4 is not None and a4.is_pf_format is False and a4.group_key == "legacy-node"


def test_preflight_per_node_retention_ttl_quota_tmp_and_active_export_deferral(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    policy = StorageRetentionPolicy(
        preflight_keep_per_node=2,
        preflight_ttl_sec=7 * 86400,
        preflight_max_bytes=10_000_000,
        staging_part_max_age_sec=1800,
    )
    svc = _new_service(tmp_path / "state", policy=policy)
    _register_node(svc, "node-a", "203.0.113.11")
    _register_node(svc, "../../escape", "203.0.113.12")
    pf_dir = svc.artifacts_dir / "_preflight"

    _write_fake_preflight(pf_dir, "node-a_203.0.113.11_pf_000001_raw.tar.gz", mtime=now - 10 * 86400, size=600)
    for idx in (2, 3, 4):
        _write_fake_preflight(
            pf_dir, f"node-a_203.0.113.11_pf_00000{idx}_raw.tar.gz", mtime=now - (5 - idx) * 60, size=600
        )
    for idx in (1, 2, 3):
        _write_fake_preflight(
            pf_dir, f"_.._escape_203.0.113.12_pf_10000{idx}_raw.tar.gz", mtime=now - (4 - idx) * 60, size=600
        )
        _write_fake_preflight(
            pf_dir, f"ghost-node_203.0.113.99_pf_20000{idx}_raw.tar.gz", mtime=now - (4 - idx) * 60, size=600
        )

    stale_tmp = pf_dir / ".node-a_pf.tmp.111"
    stale_tmp.write_bytes(b"stale-tmp")
    os.utime(stale_tmp, (now - 3600, now - 3600))
    fresh_tmp = pf_dir / ".node-a_pf.tmp.222"
    fresh_tmp.write_bytes(b"fresh-tmp")
    os.utime(fresh_tmp, (now - 60, now - 60))

    svc._active_export_scopes["inflight-pf"] = {"mode": "cluster_metrics_only", "include_preflight": True}
    deferred = svc.run_storage_gc(now_epoch=now)
    assert deferred["preflight"]["skipped_active_export"] is True
    assert deferred["preflight"]["files_deleted"] == 0
    assert deferred["preflight"]["temp_files_deleted"] == 1
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()

    svc._active_export_scopes.clear()
    res1 = svc.run_storage_gc(now_epoch=now)
    assert res1["preflight"]["skipped_active_export"] is False
    assert res1["preflight"]["files_deleted"] == 4
    remaining = sorted(p.name for p in pf_dir.iterdir() if p.name.endswith("_raw.tar.gz"))
    assert remaining == [
        "_.._escape_203.0.113.12_pf_100002_raw.tar.gz",
        "_.._escape_203.0.113.12_pf_100003_raw.tar.gz",
        "ghost-node_203.0.113.99_pf_200002_raw.tar.gz",
        "ghost-node_203.0.113.99_pf_200003_raw.tar.gz",
        "node-a_203.0.113.11_pf_000003_raw.tar.gz",
        "node-a_203.0.113.11_pf_000004_raw.tar.gz",
    ]
    assert fresh_tmp.exists()

    one_size = (pf_dir / "node-a_203.0.113.11_pf_000004_raw.tar.gz").stat().st_size
    tight = policy.with_overrides(preflight_max_bytes=one_size * 2)
    res2 = svc.run_storage_gc(now_epoch=now, policy_override=tight)
    assert res2["preflight"]["files_deleted"] == 4
    after_quota = [p.name for p in pf_dir.iterdir() if p.name.endswith("_raw.tar.gz")]
    assert len(after_quota) == 2


def test_mirror_exporter_preflight_node_scoping_and_keep_latest_one_parity(tmp_path: Path) -> None:
    now = time.time()
    svc = _new_service(tmp_path / "src")
    _register_node(svc, "node-1", "203.0.113.21", status=NodeStatus.ONLINE)
    _register_node(svc, "node-2", "203.0.113.22", status=NodeStatus.ONLINE)
    _register_node(svc, "node-3", "203.0.113.23", status=NodeStatus.OFFLINE)

    _seed_run(
        svc,
        exp_id="exp-n1",
        run_id="run-n1",
        node_id="node-1",
        started_epoch=now - 120,
        ended_epoch=now - 60,
    )
    pf_dir = svc.artifacts_dir / "_preflight"
    for nid, ip in (("node-1", "203.0.113.21"), ("node-2", "203.0.113.22"), ("node-3", "203.0.113.23")):
        for seq in (1, 2, 3):
            _write_fake_preflight(
                pf_dir, f"{nid}_{ip}_pf_00000{seq}_raw.tar.gz", mtime=now - (10 - seq) * 10, size=256
            )

    exp_payload = {"mode": "experiments", "experiment_ids": ["exp-n1"], "include_preflight": True}
    prev_exp = svc.preview_mirror_export(exp_payload)
    assert prev_exp["counts"]["preflight_files"] == 1
    created_exp = svc.create_mirror_export(exp_payload)
    with tarfile.open(created_exp["archive_path"], "r:gz") as tf:
        pf_members = sorted(m for m in tf.getnames() if m.startswith("preflight/"))
    assert pf_members == ["preflight/node-1_203.0.113.21_pf_000003_raw.tar.gz"]

    nodes_payload = {
        "mode": "cluster_metrics_only",
        "node_ids": ["node-1", "node-2"],
        "include_preflight": True,
    }
    prev_nodes = svc.preview_mirror_export(nodes_payload)
    assert prev_nodes["counts"]["preflight_files"] == 2
    created_nodes = svc.create_mirror_export(nodes_payload)
    with tarfile.open(created_nodes["archive_path"], "r:gz") as tf:
        pf_members2 = sorted(m for m in tf.getnames() if m.startswith("preflight/"))
    assert pf_members2 == [
        "preflight/node-1_203.0.113.21_pf_000003_raw.tar.gz",
        "preflight/node-2_203.0.113.22_pf_000003_raw.tar.gz",
    ]

    assert (
        svc.preview_mirror_export({"mode": "cluster_metrics_only", "include_preflight": True})["counts"][
            "preflight_files"
        ]
        == 2
    )
    assert (
        svc.preview_mirror_export(
            {"mode": "cluster_metrics_only", "include_preflight": True, "include_offline_nodes": True}
        )["counts"]["preflight_files"]
        == 3
    )


def test_exports_gc_atomic_expired_transition_hardlink_guard_and_http_410_zero_dead_links(tmp_path: Path) -> None:
    svc = _new_service(tmp_path / "ctrl")
    _register_node(svc, "node-1", "203.0.113.31")
    now = time.time()
    _seed_run(svc, exp_id="exp-e1", run_id="run-e1", node_id="node-1", started_epoch=now - 200, ended_epoch=now - 100)
    client = TestClient(create_control_fastapi_app(svc))

    exp_ids: list[str] = []
    for idx in range(3):
        resp = client.post(
            "/v1/mirrors/export",
            headers=_HEADERS,
            json={"mode": "experiments", "experiment_ids": ["exp-e1"], "bundle_label": f"b-{idx}"},
        )
        assert resp.status_code == 200, resp.text
        eid = resp.json()["export_id"]
        exp_ids.append(eid)
        arc = Path(svc.get_mirror_export(eid)["archive_path"])
        os.utime(arc, (now - (3 - idx) * 120, now - (3 - idx) * 120))

    e1, e2, e3 = exp_ids
    st_resp = client.post(f"/v1/mirrors/import/stage?export_id={e1}", headers=_HEADERS)
    assert st_resp.status_code == 200, st_resp.text
    staged_token = st_resp.json()["staged_token"]
    e1_arc = Path(svc.get_mirror_export(e1)["archive_path"])
    assert e1_arc.stat().st_nlink >= 2

    # Even with export_max_count=1 and e1 protected (protected >= max_count), newest e3 is NOT starved!
    gc1 = svc.run_storage_gc(
        now_epoch=now,
        policy_override=svc.storage_retention_policy.with_overrides(export_max_count=1),
    )
    assert gc1["exports"]["expired"] == 1
    assert gc1["exports"]["protected"] >= 1
    assert e2 in gc1["details"]["expired_export_ids"]
    assert e1_arc.is_file()
    assert Path(svc.get_mirror_export(e3)["archive_path"]).is_file()
    assert not Path(svc.exports_dir / svc.get_mirror_export(e2)["filename"]).exists()

    meta2 = client.get(f"/v1/mirrors/exports/{e2}", headers=_HEADERS)
    assert meta2.status_code == 200
    assert meta2.json()["status"] == "expired"
    assert "download_url" not in meta2.json()
    assert meta2.json()["archive_path"] == ""

    listing = client.get("/v1/mirrors?kind=export", headers=_HEADERS)
    assert listing.status_code == 200
    by_id = {item["export_id"]: item for item in listing.json()["items"]}
    assert by_id[e2]["status"] == "expired"
    assert by_id[e2]["download_url"] == ""
    assert by_id[e3]["status"] == "completed"
    assert by_id[e3]["download_url"] == f"/v1/mirrors/exports/{e3}/download"

    dl_expired = client.get(f"/v1/mirrors/exports/{e2}/download", headers=_HEADERS)
    assert dl_expired.status_code == 410

    restage_expired = client.post(f"/v1/mirrors/import/stage?export_id={e2}", headers=_HEADERS)
    assert restage_expired.status_code == 410

    future_epoch = now + 26 * 3600
    gc2 = svc.run_storage_gc(
        now_epoch=future_epoch,
        policy_override=svc.storage_retention_policy.with_overrides(export_max_count=1, export_ttl_sec=0),
    )
    assert gc2["staging"]["files_reaped"] >= 1
    assert e1 in gc2["details"]["expired_export_ids"]
    assert not e1_arc.exists()
    stage_row = svc.mirror_repo.get_stage(staged_token)
    assert stage_row is not None and stage_row["status"] == "expired"

    e3_arc = Path(svc.get_mirror_export(e3)["archive_path"])
    e3_arc.unlink()
    dl_missing = client.get(f"/v1/mirrors/exports/{e3}/download", headers=_HEADERS)
    assert dl_missing.status_code == 410
    listing_after = client.get("/v1/mirrors?kind=export", headers=_HEADERS).json()["items"]
    e3_item = next(item for item in listing_after if item["export_id"] == e3)
    assert e3_item["status"] == "expired"
    assert e3_item["download_url"] == ""


def test_run_artifacts_cold_stream_slimming_preserves_ledger_and_four_way_reference_guard(tmp_path: Path) -> None:
    now = 1_800_500_000.0
    old_start = now - 45 * 86400
    old_end = now - 44 * 86400
    svc = _new_service(tmp_path / "artifacts_state")
    _register_node(svc, "node-1", "203.0.113.41")
    _register_node(svc, "node-2", "203.0.113.42")
    client = TestClient(create_control_fastapi_app(svc))

    dir_running = _seed_run(
        svc,
        exp_id="exp-running",
        run_id="run-running",
        exp_status=ExperimentStatus.RUNNING,
        run_status=ExperimentStatus.RUNNING,
        started_epoch=old_start,
        ended_epoch=None,
    )
    dir_leased = _seed_run(
        svc, exp_id="exp-leased", run_id="run-leased", started_epoch=old_start, ended_epoch=old_end
    )
    dir_scope_leased = _seed_run(
        svc,
        exp_id="exp-scope-leased",
        run_id="run-scope-leased",
        node_id="node-2",
        started_epoch=old_start,
        ended_epoch=old_end,
    )
    dir_stu_backfill = _seed_run(
        svc, exp_id="exp-stu-bf", run_id="run-stu-bf", started_epoch=old_start, ended_epoch=old_end
    )
    dir_stu_exp = _seed_run(
        svc, exp_id="exp-stu-arm", run_id="run-stu-arm", started_epoch=old_start, ended_epoch=old_end
    )
    dir_stu_sar = _seed_run(
        svc, exp_id="exp-stu-sar", run_id="run-stu-sar", started_epoch=old_start, ended_epoch=old_end
    )
    future_exp_iso = _iso(now + 3600)
    with sqlite3.connect(str(svc.db_path)) as conn:
        conn.execute(
            "INSERT INTO leases (node_id, run_id, idempotency_key, holder, owner_name, experiment_id, acquired_at, expires_at) "
            "VALUES ('node-1', 'run-leased', 'k1', 'ctrl', 'admin', 'exp-leased', ?, ?)",
            (_iso(now), future_exp_iso),
        )
        conn.execute(
            "INSERT INTO lease_scopes (scope_id, node_id, service_id, run_id, experiment_id, idempotency_key, holder, owner_name, device_scope_json, acquired_at, expires_at) "
            "VALUES ('sc-1', 'node-2', '', 'run-scope-leased', 'exp-scope-leased', 'k2', 'ctrl', 'admin', '[0,1]', ?, ?)",
            (_iso(now), future_exp_iso),
        )
        conn.execute(
            "INSERT INTO studies (study_id, name, topology_mode, status, created_at, updated_at) "
            "VALUES ('STU-ACTIVE', 'Active Study', 'two_arm_ab', 'COMPLETED', ?, ?)",
            (_iso(old_start), _iso(old_end)),
        )
        conn.execute(
            "INSERT INTO study_arms (arm_id, study_id, wave_id, seq_no, label, role, status, switch_mode, backfill_run_id, experiment_id, updated_at) "
            "VALUES ('ARM-1', 'STU-ACTIVE', 'W1', 1, 'A0', 'control', 'COMPLETED', 'manual_gate', 'run-stu-bf', '', ?),"
            "       ('ARM-2', 'STU-ACTIVE', 'W1', 2, 'B0', 'challenger', 'COMPLETED', 'manual_gate', '', 'exp-stu-arm', ?),"
            "       ('ARM-3', 'STU-ACTIVE', 'W1', 3, 'B1', 'challenger', 'COMPLETED', 'manual_gate', '', '', ?)",
            (_iso(old_end), _iso(old_end), _iso(old_end)),
        )
        conn.execute(
            "INSERT INTO study_arm_runs (arm_id, run_id, attempt_no, replicate_idx, run_kind, status, is_active, created_at) "
            "VALUES ('ARM-3', 'run-stu-sar', 1, 1, 'primary', 'COMPLETED', 1, ?)",
            (_iso(old_end),),
        )
        conn.commit()

    dir_exporting = _seed_run(
        svc, exp_id="exp-exporting", run_id="run-exporting", started_epoch=old_start, ended_epoch=old_end
    )
    svc._active_export_scopes["exp-inflight-1"] = {
        "mode": "experiments",
        "experiment_ids": ["exp-exporting"],
        "include_experiments": True,
    }

    dir_imported = _seed_run(
        svc,
        exp_id="exp-imported",
        run_id="run-imported",
        started_epoch=old_start,
        ended_epoch=old_end,
        origin="imported",
    )
    dir_unprotected = _seed_run(
        svc, exp_id="exp-cold", run_id="run-cold", started_epoch=old_start, ended_epoch=old_end
    )

    policy = StorageRetentionPolicy(
        artifact_cold_stream_ttl_sec=30 * 86400,
        artifact_cold_stream_max_runs=100,
        artifact_max_bytes=0,
    )
    gc_res = svc.run_storage_gc(now_epoch=now, policy_override=policy)
    assert gc_res["artifacts"]["runs_slimmed"] == 1
    assert gc_res["details"]["slimmed_run_ids"] == ["run-cold"]
    assert gc_res["artifacts"]["cold_files_deleted"] == 3

    assert not list(dir_unprotected.glob("*.jsonl.gz"))
    for kept_json in ("environment_snapshot.json", "plan.json", "result_summary.json"):
        assert (dir_unprotected / kept_json).is_file()
    assert client.get("/v1/experiments/exp-cold", headers=_HEADERS).status_code == 200
    assert client.get("/v1/runs/run-cold", headers=_HEADERS).status_code == 200
    assert client.get("/v1/runs/run-cold/environment", headers=_HEADERS).status_code == 200

    for guarded_dir in (
        dir_running,
        dir_leased,
        dir_scope_leased,
        dir_stu_backfill,
        dir_stu_exp,
        dir_stu_sar,
        dir_exporting,
        dir_imported,
    ):
        assert len(list(guarded_dir.glob("*.jsonl.gz"))) == 3

    with sqlite3.connect(str(svc.db_path)) as conn:
        conn.execute("UPDATE studies SET status = 'ARCHIVED' WHERE study_id = 'STU-ACTIVE'")
        conn.execute("DELETE FROM leases")
        conn.execute("DELETE FROM lease_scopes")
        conn.commit()
    svc._active_export_scopes.clear()

    gc_res2 = svc.run_storage_gc(now_epoch=now, policy_override=policy)
    assert set(gc_res2["details"]["slimmed_run_ids"]) == {
        "run-leased",
        "run-scope-leased",
        "run-stu-bf",
        "run-stu-arm",
        "run-stu-sar",
        "run-exporting",
    }
    assert len(list(dir_running.glob("*.jsonl.gz"))) == 3
    assert len(list(dir_imported.glob("*.jsonl.gz"))) == 3


def test_installers_offline_snapshots_dry_run_low_disk_fleet_observer_and_cli(tmp_path: Path) -> None:
    now = 1_801_000_000.0
    state_dir = tmp_path / "ops_state"
    policy = StorageRetentionPolicy(
        installer_keep_per_arch=1,
        offline_snapshot_max_count=1,
        min_free_disk_bytes=5 * 1024 * 1024 * 1024,
    )
    svc = _new_service(state_dir, policy=policy)
    svc.storage_gc._disk_usage_fn = lambda _p: _DiskUsage(
        total=100 * 1024**3, used=99 * 1024**3, free=1 * 1024**3
    )

    inst_dir = state_dir / "installers"
    inst_dir.mkdir(parents=True, exist_ok=True)
    active_pkg = "inferbench-installer-x86_64-1.5.0.tar.gz"
    mid_pkg = "inferbench-installer-x86_64-1.6.0.tar.gz"
    newest_pkg = "inferbench-installer-x86_64-1.7.0.tar.gz"
    for idx, name in enumerate((active_pkg, mid_pkg, newest_pkg)):
        p = inst_dir / name
        p.write_bytes(b"i" * 512)
        os.utime(p, (now - (3 - idx) * 100, now - (3 - idx) * 100))
    (state_dir / "platform_upgrade_state.json").write_text(
        json.dumps({"status": "running", "package_filename": active_pkg}),
        encoding="utf-8",
    )

    snaps_root = state_dir / "offline_snapshots"
    snaps_root.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(svc.db_path)) as conn:
        for idx, (sid, is_act) in enumerate((("batch-active-old", 1), ("batch-mid", 0), ("batch-new", 0))):
            bdir = snaps_root / sid
            bdir.mkdir(parents=True, exist_ok=True)
            db_file = bdir / "mirror.db"
            db_file.write_bytes(b"s" * 1024)
            imp_at = (datetime.fromtimestamp(now - (3 - idx) * 3600, tz=timezone.utc)).isoformat()
            conn.execute(
                """
                INSERT INTO offline_snapshots (
                    snapshot_id, display_name, source_cluster, captured_at, window_start_ns, window_end_ns,
                    data_min_ts_ns, data_max_ts_ns, sensitivity_mode, contains_real_ips, filter_summary_json,
                    stats_json, archive_sha256, source_filename, db_relpath, size_bytes, imported_by,
                    imported_at, notes, schema_version, profile, source_export_id, domains_json,
                    warnings_json, is_active, role_owner
                ) VALUES (?, ?, 'src', ?, 0, 0, 0, 0, 'redacted', 0, '{}', '{}', ?, 'm.tar.gz', ?, 1024, 'admin', ?, '', 'inferbench.mirror.v2', 'standard', '', '[]', '[]', ?, 'admin')
                """,
                (sid, sid, imp_at, f"{idx}" * 64, f"offline_snapshots/{sid}/mirror.db", imp_at, is_act),
            )
        conn.commit()

    dry = svc.run_storage_gc(dry_run=True, now_epoch=now)
    assert dry["dry_run"] is True
    assert dry["low_disk_warning"] is True
    assert dry["installers"]["files_deleted"] == 1
    assert dry["offline_snapshots"]["evicted"] == 2
    assert (inst_dir / mid_pkg).is_file()
    assert len(svc.mirror_store.list_snapshots()) == 3

    svc.fleet_observer._last_maintenance_mono = -1e9
    sync_out = svc.fleet_observer.sync_once()
    assert "storage_gc" in sync_out["maintenance"]
    assert (inst_dir / active_pkg).is_file()
    assert (inst_dir / newest_pkg).is_file()
    assert not (inst_dir / mid_pkg).exists()
    remaining_snaps = [s["batch_id"] for s in svc.mirror_store.list_snapshots()]
    assert remaining_snaps == ["batch-active-old"]

    assert cli_main(["storage", "status", "--state-dir", str(state_dir)]) == 0
    assert cli_main(["storage", "gc", "--state-dir", str(state_dir), "--dry-run", "--export-max-count", "5", "--artifact-max-bytes", "1048576"]) == 0


def test_artifact_max_runs_byte_quota_persisted_running_export_guard_and_disabled_skip(tmp_path: Path) -> None:
    now = 1_802_000_000.0
    disabled_svc = _new_service(tmp_path / "disabled_state", policy=StorageRetentionPolicy(enabled=False))
    skipped = disabled_svc.run_storage_gc(now_epoch=now)
    assert skipped["skipped_disabled"] is True and skipped["total_reclaimed_bytes"] == 0

    svc = _new_service(tmp_path / "quota_state")
    _register_node(svc, "node-1", "203.0.113.51")
    dirs = {
        f"run-q{idx}": _seed_run(
            svc, exp_id=f"exp-q{idx}", run_id=f"run-q{idx}",
            started_epoch=now - (10 - idx) * 60, ended_epoch=now - (9 - idx) * 60, cold_payload_size=2048,
        )
        for idx in (1, 2, 3, 4)
    }

    with sqlite3.connect(str(svc.db_path)) as conn:
        running_payload = json.dumps({"export_id": "mirror-running-q1", "status": "running", "scope": {"mode": "experiments", "experiment_ids": ["exp-q1"]}})
        conn.execute("INSERT INTO control_exports (export_id, status, payload_json, updated_at) VALUES (?, 'running', ?, ?)", ("mirror-running-q1", running_payload, _iso(now)))
        conn.commit()

    gc1 = svc.run_storage_gc(
        now_epoch=now,
        policy_override=StorageRetentionPolicy(artifact_cold_stream_ttl_sec=0, artifact_cold_stream_max_runs=2, artifact_max_bytes=0),
    )
    assert gc1["details"]["slimmed_run_ids"] == ["run-q2"]
    assert len(list(dirs["run-q1"].glob("*.jsonl.gz"))) == 3
    assert len(list(dirs["run-q4"].glob("*.jsonl.gz"))) == 3
    assert len(list(dirs["run-q3"].glob("*.jsonl.gz"))) == 3
    assert not list(dirs["run-q2"].glob("*.jsonl.gz"))

    q4_bytes = sum(f.stat().st_size for f in dirs["run-q4"].rglob("*") if f.is_file())
    q1_meta = sum(f.stat().st_size for f in dirs["run-q1"].rglob("*") if f.is_file() and not f.name.endswith(".jsonl.gz"))
    q2_meta = sum(f.stat().st_size for f in dirs["run-q2"].rglob("*") if f.is_file())
    q3_meta = sum(f.stat().st_size for f in dirs["run-q3"].rglob("*") if f.is_file() and not f.name.endswith(".jsonl.gz"))
    budget = q1_meta + q2_meta + q3_meta + q4_bytes + 64
    gc2 = svc.run_storage_gc(
        now_epoch=now,
        policy_override=StorageRetentionPolicy(
            artifact_cold_stream_ttl_sec=0,
            artifact_cold_stream_max_runs=0,
            artifact_max_bytes=budget,
        ),
    )
    assert gc2["details"]["slimmed_run_ids"] == ["run-q3"]
    assert len(list(dirs["run-q1"].glob("*.jsonl.gz"))) == 3
    assert len(list(dirs["run-q4"].glob("*.jsonl.gz"))) == 3
    assert not list(dirs["run-q3"].glob("*.jsonl.gz"))


def test_egm_review_hardening_service_preflight_fail_closed_orphan_and_dry_run(tmp_path: Path) -> None:
    now = time.time()
    svc = _new_service(tmp_path / "hardening_state")
    _register_node(svc, "node-1", "203.0.113.61")
    _register_node(svc, "node-2", "203.0.113.62")
    pf_dir = svc.artifacts_dir / "_preflight"
    _write_fake_preflight(pf_dir, "node-1_203.0.113.61_pf_aaaa11_raw.tar.gz", mtime=now - 20)
    _write_fake_preflight(pf_dir, "node-2_203.0.113.62_pf_bbbb22_raw.tar.gz", mtime=now - 10)

    now_iso = _iso(now)
    with sqlite3.connect(str(svc.db_path)) as conn:
        conn.execute(
            "INSERT INTO inference_services (service_id, display_name, source, target_kind, architecture, status, models_json, entry_urls_json, topology_fingerprint, discovered_snapshot_json, user_overrides_json, created_at, updated_at) "
            "VALUES ('svc-pd-210', 'SVC', 'discovered', 'direct', 'single', 'active', '[]', '[]', 'fp', '{}', '{}', ?, ?)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO inference_service_members (service_id, node_id, instance_id, role, physical_device_indices_json, device_attribution_source, metrics_urls_json) "
            "VALUES ('svc-pd-210', 'node-2', 'inst-0', 'unified', '[0]', 'proc_env', '[]')"
        )
        conn.execute(
            "INSERT INTO studies (study_id, name, topology_mode, status, created_at, updated_at) VALUES ('STU-SVC', 'Svc Study', 'two_arm_ab', 'DRAFT', ?, ?)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO study_arms (arm_id, study_id, wave_id, seq_no, label, role, status, switch_mode, service_id, updated_at) "
            "VALUES ('ARM-SVC', 'STU-SVC', 'W1', 1, 'A0', 'control', 'PENDING', 'manual_gate', 'svc-pd-210', ?)",
            (now_iso,),
        )
        conn.commit()
    assert svc.preview_mirror_export({"mode": "studies", "study_ids": ["STU-SVC"], "include_preflight": True})["counts"]["preflight_files"] == 1
    exp_stu = svc.create_mirror_export({"mode": "studies", "study_ids": ["STU-SVC"], "include_preflight": True})
    arc_path = Path(exp_stu["archive_path"])
    with tarfile.open(arc_path, "r:gz") as tf:
        assert [m for m in tf.getnames() if m.startswith("preflight/")] == ["preflight/node-2_203.0.113.62_pf_bbbb22_raw.tar.gz"]

    fresh_orphan = svc.exports_dir / "inferbench_mirror_inflight_orphan.tar.gz"
    fresh_orphan.write_bytes(b"o" * 128)
    os.utime(fresh_orphan, (now - 30, now - 30))
    stg_dir = svc.artifacts_dir / ".staging"
    stg_dir.mkdir(parents=True, exist_ok=True)
    (stg_dir / "tok-rel-only.tar.gz").write_bytes(b"s" * 64)
    svc.mirror_repo.create_stage(
        staged_token="tok-rel-only", archive_sha256="c" * 64, filename="m.tar.gz",
        file_path="", size_bytes=64, expires_at=_iso(now + 1800), now_iso=now_iso,
    )
    assert svc.run_storage_gc(dry_run=True, now_epoch=now, policy_override=StorageRetentionPolicy(export_max_count=1))["staging"]["files_reaped"] == 0
    svc.run_storage_gc(now_epoch=now, policy_override=StorageRetentionPolicy(export_max_count=1))
    assert fresh_orphan.is_file() and arc_path.is_file()

    with pytest.raises(ValueError, match="export_preflight_keep_per_node"):
        StorageRetentionPolicy.from_env({"INFERBENCH_EXPORT_PREFLIGHT_KEEP_PER_NODE": "0"})

    # 1) Fresh unrecorded .staging/<token>.tar.gz is protected against TOCTOU unlink during live GC,
    #    while stale orphans or startup recovery (part_max_age_sec=0) are reaped cleanly.
    fresh_stg_orphan = stg_dir / "tok-inflight-toctou.tar.gz"
    fresh_stg_orphan.write_bytes(b"z" * 96)
    os.utime(fresh_stg_orphan, (now - 20, now - 20))
    assert svc.run_storage_gc(dry_run=True, now_epoch=now)["staging"]["files_reaped"] == 0
    svc.run_storage_gc(now_epoch=now)
    assert fresh_stg_orphan.is_file()
    os.utime(fresh_stg_orphan, (now - 3600, now - 3600))
    assert svc.run_storage_gc(dry_run=True, now_epoch=now)["staging"]["files_reaped"] == 1
    svc.run_storage_gc(now_epoch=now)
    assert not fresh_stg_orphan.exists()

    # 2) Symlinks inside _preflight/ and exports/ are ignored without touching external targets.
    ext_target = tmp_path / "external_keep.tar.gz"
    ext_target.write_bytes(b"keep-me")
    os.utime(ext_target, (now - 60 * 86400, now - 60 * 86400))
    pf_link = pf_dir / "ghost-link_203.0.113.77_pf_123456_raw.tar.gz"
    exp_link = svc.exports_dir / "inferbench_mirror_symlink.tar.gz"
    pf_link.symlink_to(ext_target)
    exp_link.symlink_to(ext_target)
    svc.run_storage_gc(now_epoch=now, policy_override=StorageRetentionPolicy(preflight_ttl_sec=60, export_ttl_sec=60))
    assert ext_target.is_file()

    # 3) Registered active node retains its 1 newest preflight snapshot across TTL-only eviction,
    #    whereas unregistered/deleted node's expired snapshot is reclaimed.
    pf_link.unlink(missing_ok=True)
    exp_link.unlink(missing_ok=True)
    old_reg = _write_fake_preflight(pf_dir, "node-1_203.0.113.61_pf_eeee99_raw.tar.gz", mtime=now - 10)
    old_deleted = _write_fake_preflight(pf_dir, "retired-node_203.0.113.99_pf_ffff00_raw.tar.gz", mtime=now - 5000)
    os.utime(pf_dir / "node-1_203.0.113.61_pf_aaaa11_raw.tar.gz", (now - 6000, now - 6000))
    os.utime(old_reg, (now - 5000, now - 5000))
    svc.run_storage_gc(
        now_epoch=now,
        policy_override=StorageRetentionPolicy(preflight_ttl_sec=300, preflight_keep_per_node=3, preflight_max_bytes=0),
    )
    assert old_reg.is_file()
    assert not (pf_dir / "node-1_203.0.113.61_pf_aaaa11_raw.tar.gz").exists()
    assert not old_deleted.exists()

    os.utime(arc_path, (now - 10 * 86400, now - 10 * 86400))
    orig_mark = svc.storage_gc._lifecycle_repo.mark_export_expired
    svc.storage_gc._lifecycle_repo.mark_export_expired = lambda *_a, **_kw: None  # type: ignore[method-assign]
    try:
        svc.run_storage_gc(now_epoch=now, policy_override=StorageRetentionPolicy(export_ttl_sec=3600))
        assert arc_path.is_file()
    finally:
        svc.storage_gc._lifecycle_repo.mark_export_expired = orig_mark  # type: ignore[method-assign]
    svc._exports["mirror-run-guard"] = {"export_id": "mirror-run-guard", "status": "running"}
    assert svc.expire_missing_mirror_export("mirror-run-guard")["status"] == "running"
