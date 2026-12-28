"""Unified offline mirror platform acceptance tests: isolation, redaction, RBAC, centralized UI."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_mirror_pr3_api_and_cli import _seed_source_service  # noqa: E402

from inferbench.domain.models import Arch, Node, NodeStatus, Vendor  # noqa: E402
from inferbench.interfaces.control_api.app import create_control_fastapi_app  # noqa: E402
from inferbench.interfaces.control_api.service import ControlPlaneService  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_UI_DIR = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _make_target(tmp_path: Path, *, with_users: bool = False) -> ControlPlaneService:
    kwargs = {}
    if with_users:
        kwargs["user_tokens"] = {"user-token-alice": "alice", "user-token-bob": "bob"}
    svc = ControlPlaneService(
        state_dir=tmp_path / "target",
        cluster_token="admin-token-test",
        runtime_mode="offline",
        **kwargs,
    )
    # Pre-existing production node must never be overwritten or removed by an offline import.
    svc.repo.upsert_node(
        Node(
            node_id="prod-local-01",
            hostname="prod-local.invalid",
            host_ip="203.0.113.5",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=4,
            agent_version="1.6.4",
            status=NodeStatus.ONLINE,
        )
    )
    return svc


def _export_archive(src_svc: ControlPlaneService, *, payload: dict | None = None) -> bytes:
    src_client = TestClient(create_control_fastapi_app(src_svc))
    headers = {"X-Cluster-Token": "test-admin-token"}
    body = payload or {"mode": "recent_or_all", "metrics_window": "24h", "experiment_ids": ["exp-pr3-001"]}
    resp = src_client.post("/v1/mirrors/export", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    exp_id = resp.json()["export_id"]
    meta = src_client.get(f"/v1/mirrors/exports/{exp_id}", headers=headers)
    assert meta.status_code == 200
    dl = src_client.get(f"/v1/mirrors/exports/{exp_id}/download", headers=headers)
    assert dl.status_code == 200
    return dl.content


def test_unified_import_isolation_readonly_views_rbac_and_compare(tmp_path: Path) -> None:
    src_svc = _seed_source_service(tmp_path / "src")
    src_svc.study_service.create(
        {
            "study_id": "STU-OFFLINE-1",
            "name": "Offline study snapshot",
            "status": "COMPLETED",
            "suite_spec": {"atoms": ["a"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control"},
                {"label": "B0", "role": "challenger"},
            ]}]}],
        }
    )
    archive = _export_archive(
        src_svc,
        payload={
            "mode": "recent_or_all",
            "metrics_window": "24h",
            "experiment_ids": ["exp-pr3-001"],
            "study_ids": ["STU-OFFLINE-1"],
        },
    )
    dst = _make_target(tmp_path, with_users=True)
    client = TestClient(create_control_fastapi_app(dst))
    alice = {"X-Cluster-Token": "user-token-alice", "X-Actor": "human"}
    bob = {"X-Cluster-Token": "user-token-bob", "X-Actor": "human"}
    admin = {"X-Cluster-Token": "admin-token-test", "X-Actor": "human"}

    # Capture production database state before import.
    prod_nodes_before = [n.node_id for n in dst.repo.list_nodes()]
    tconn = sqlite3.connect(str(dst.telemetry_db_path))
    try:
        tables = {r[0] for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        raw_before = tconn.execute("SELECT COUNT(*) FROM node_telemetry_raw").fetchone()[0] if "node_telemetry_raw" in tables else 0
        rollup_before = tconn.execute("SELECT COUNT(*) FROM node_telemetry_rollup").fetchone()[0] if "node_telemetry_rollup" in tables else 0
    finally:
        tconn.close()

    stage = client.post("/v1/mirrors/import/stage?filename=mirror.tar.gz", headers=alice, content=archive)
    assert stage.status_code == 200, stage.text
    staged = stage.json()
    assert staged["status"] == "staged" and staged["staged_token"]
    committed = client.post(
        "/v1/mirrors/import/commit",
        headers=alice,
        json={"staged_token": staged["staged_token"], "conflict_policy": "skip"},
    )
    assert committed.status_code == 200, committed.text
    batch_id = committed.json()["batch_id"]

    # Four-layer isolation: production nodes / telemetry untouched; isolated read-only mirror.db exists.
    assert [n.node_id for n in dst.repo.list_nodes()] == prod_nodes_before
    tconn = sqlite3.connect(str(dst.telemetry_db_path))
    try:
        raw_after = tconn.execute("SELECT COUNT(*) FROM node_telemetry_raw").fetchone()[0] if "node_telemetry_raw" in tables else 0
        rollup_after = tconn.execute("SELECT COUNT(*) FROM node_telemetry_rollup").fetchone()[0] if "node_telemetry_rollup" in tables else 0
    finally:
        tconn.close()
    assert (raw_after, rollup_after) == (raw_before, rollup_before)
    batch_meta = client.get(f"/v1/mirrors/batches/{batch_id}", headers=admin).json()
    mirror_db = Path(batch_meta["artifact_dir"]) / "mirror.db"
    assert mirror_db.is_file()
    conn = sqlite3.connect(f"file:{mirror_db.as_posix()}?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM mirror_nodes").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM mirror_instance_metrics_summary").fetchone()[0] >= 2
    finally:
        conn.close()

    # Imported experiments are read-only origin=imported and linked to the batch.
    exp = dst.repo.get_experiment("exp-pr3-001")
    assert exp is not None and str(exp.origin) == "imported"
    with pytest.raises(ValueError):
        dst.confirm_experiment_async("exp-pr3-001", expected_version=exp.resource_version, idempotency_key="idem-imported-1")
    # Imported studies are physically isolated inside mirror.db (never polluting online studies table).
    with pytest.raises(KeyError):
        dst.study_service.get("STU-OFFLINE-1")
    mirror_studies = dst.mirror_studies(batch_id)
    assert any(s["study_id"] == "STU-OFFLINE-1" and s["readonly"] is True for s in mirror_studies)
    imported_study = dst.mirror_study(batch_id, "STU-OFFLINE-1")
    assert imported_study["readonly"] is True and imported_study["data_scope"] == "offline_mirror"
    with pytest.raises(ValueError, match="read-only"):
        dst.abort_experiment("exp-pr3-001")

    # Read-only mirror views / metrics / series / compare / studies under the single /v1/mirrors namespace.
    for suffix in (
        "overview", "nodes", "services", "topology/global", "topology/changes", "events",
        "linked-experiments", "studies", "studies/STU-OFFLINE-1", "studies/STU-OFFLINE-1/scorecard",
        "metrics/instances?page=1&page_size=50",
    ):
        resp = client.get(f"/v1/mirrors/batches/{batch_id}/{suffix}", headers=alice)
        assert resp.status_code == 200, (suffix, resp.text)
    nodes = client.get(f"/v1/mirrors/batches/{batch_id}/nodes", headers=alice).json()
    assert any(n["node_id"] == "node-alpha" for n in nodes["nodes"])
    metrics = client.get(f"/v1/mirrors/batches/{batch_id}/metrics/instances", headers=alice).json()
    assert metrics["total"] >= 2
    first = metrics["items"][0]
    series = client.get(
        f"/v1/mirrors/batches/{batch_id}/metrics/instances/{first['instance_id']}/series",
        headers=alice,
        params={"service_id": first["service_id"], "node_id": first["node_id"], "role": first["role"]},
    )
    assert series.status_code == 200, series.text
    assert series.json()["count"] >= 1
    cmp_resp = client.get(f"/v1/mirrors/compare?left={batch_id}&right={batch_id}", headers=alice)
    assert cmp_resp.status_code == 200, cmp_resp.text
    assert cmp_resp.json()["readonly"] is True
    # Legacy endpoints are retired.
    for legacy in ("/v1/exports", "/v1/fleet-exports/preview", "/v1/offline-snapshots"):
        assert client.post(legacy, headers=admin, json={}).status_code in (404, 405)

    # Owner/admin RBAC for batch lifecycle; deletion removes isolated directory.
    assert client.post(f"/v1/mirrors/batches/{batch_id}/activate", headers=bob).status_code == 403
    assert client.delete(f"/v1/mirrors/batches/{batch_id}", headers=bob).status_code == 403
    assert client.post(f"/v1/mirrors/batches/{batch_id}/activate", headers=alice).status_code == 200
    deleted = client.delete(f"/v1/mirrors/batches/{batch_id}", headers=alice)
    assert deleted.status_code == 200, deleted.text
    assert not mirror_db.exists()
    # Deleting a mirror batch removes only its read-only ledger copies.
    assert dst.repo.get_experiment("exp-pr3-001") is None
    with pytest.raises(KeyError):
        dst.study_repo.get_study("STU-OFFLINE-1")
    assert [n.node_id for n in dst.repo.list_nodes()] == prod_nodes_before


def test_redacted_sensitivity_anonymizes_archive_and_env_snapshot(tmp_path: Path) -> None:
    src_svc = _seed_source_service(tmp_path / "src_redacted")
    archive = _export_archive(
        src_svc,
        payload={
            "mode": "recent_or_all",
            "metrics_window": "24h",
            "experiment_ids": ["exp-pr3-001"],
            "sensitivity_mode": "redacted",
        },
    )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
        names = tf.getnames()
        header = json.loads(tf.extractfile("header.json").read())
        assert header["scope"]["sensitivity_mode"] == "redacted"
        nodes = json.loads(tf.extractfile("cluster_state/nodes.json").read())
        assert all(n["node_id"] != "node-alpha" for n in nodes)
        assert all(str(n.get("host_ip") or "") != "10.0.0.11" for n in nodes)
        assert all(str(n.get("hostname") or "") != "host-alpha" for n in nodes)
        assert any(str(n.get("host_ip") or "").startswith("198.51.100.") for n in nodes)
        env_names = [n for n in names if n.endswith("environment_snapshot.json")]
        assert env_names, "environment_snapshot.json fallback must be exported"
        raw_env = tf.extractfile(env_names[0]).read()
        assert b"node-alpha" not in raw_env and b"10.0.0.11" not in raw_env
        for name in names:
            if name.endswith(".json"):
                data = tf.extractfile(name).read()
                assert b"node-alpha" not in data, name
                assert b"10.0.0.11" not in data, name


def test_ui_is_centralized_single_offline_hub_without_scattered_entries() -> None:
    html = (WEB_UI_DIR / "index.html").read_text(encoding="utf-8")
    assert html.count('id="view-offline"') == 1
    for old_target in ("offline-snapshots", "offline-nodes", "offline-services", "offline-topology"):
        assert f'data-view-target="{old_target}"' not in html
        assert f'data-view-panel="{old_target}"' not in html
    for old_id in ("fleet-export-dialog", "batch-export-dialog", "btn-import-snapshot", "btn-export-all", "btn-batch-export-modal"):
        assert f'id="{old_id}"' not in html, old_id
    assert html.count('id="offline-import-file"') == 1
    for token in (
        'data-offline-tab="export"', 'data-offline-tab="import"', 'data-offline-tab="history"',
        'data-offline-detail-tab="metrics"', 'data-offline-detail-tab="nodes"',
        'data-offline-detail-tab="services"', 'data-offline-detail-tab="topology"',
        'data-offline-detail-tab="compare"', 'data-offline-compare-result' if False else 'id="offline-compare-result"',
    ):
        assert token in html, token
    assert "app-offline-readonly.js" in html and "app-offline-metrics.js" in html
    assert "app-export.js" not in html and "app-fleet-export.js" not in html and "app-offline-snapshots.js" not in html
    for old_file in ("app-export.js", "app-fleet-export.js", "app-offline-snapshots.js"):
        assert not (WEB_UI_DIR / old_file).exists(), old_file
    for js_file in WEB_UI_DIR.glob("*.js"):
        text = js_file.read_text(encoding="utf-8")
        for stale in ("/v1/exports", "/v1/fleet-exports", "/v1/offline-snapshots", "/v1/offline/import"):
            assert stale not in text, f"{stale} still referenced in {js_file.name}"
    # entry points outside #offline only navigate with prefill instead of opening own modals
    runs_js = (WEB_UI_DIR / "app-runs.js").read_text(encoding="utf-8")
    studies_js = (WEB_UI_DIR / "app-studies.js").read_text(encoding="utf-8")
    assert "navigateToOffline" in runs_js
    assert "navigateToOffline" in studies_js


def test_legacy_mirror_without_mirror_studies_table_returns_empty_list(tmp_path: Path) -> None:
    import sqlite3

    src_svc = _seed_source_service(tmp_path / "src_legacy_studies")
    archive = _export_archive(
        src_svc,
        payload={
            "mode": "recent_or_all",
            "metrics_window": "24h",
            "experiment_ids": ["exp-pr3-001"],
            "sensitivity_mode": "redacted",
        },
    )
    dst_svc = _make_target(tmp_path / "dst_legacy_studies")
    dst_client = TestClient(create_control_fastapi_app(dst_svc))
    headers = {"X-Cluster-Token": "admin-token-test"}
    st_resp = dst_client.post("/v1/mirrors/import/stage?filename=legacy.tar.gz", headers=headers, content=archive)
    assert st_resp.status_code == 200, st_resp.text
    cm_resp = dst_client.post("/v1/mirrors/import/commit", headers=headers, json={"staged_token": st_resp.json()["staged_token"], "conflict_policy": "skip"})
    assert cm_resp.status_code == 200, cm_resp.text
    batch_id = cm_resp.json()["batch_id"]
    # Simulate an older snapshot whose mirror.db lacks the mirror_studies table
    db_path = dst_svc.mirror_store.snapshot_dir(batch_id) / "mirror.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE IF EXISTS mirror_studies")
        conn.commit()
    assert dst_svc.mirror_studies(batch_id) == []
