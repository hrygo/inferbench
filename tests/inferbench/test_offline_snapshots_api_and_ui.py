"""API end-to-end and Web UI isolation verification tests for offline fleet snapshots."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from inferbench.domain.models import Arch, Node, NodeStatus, Vendor
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_UI_DIR = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def test_offline_fleet_snapshot_api_all_users_and_isolation(tmp_path: Path) -> None:
    svc = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="admin-tok-test-1234",
        user_tokens={"user-tok-alice-5678": "alice"},
        auto_start_fleet_observer=False,
        auto_start_upgrade_workers=False,
    )
    svc.repo.upsert_node(
        Node(
            node_id="n-doc-01",
            hostname="doc-host-01",
            host_ip="203.0.113.21",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=4,
            agent_version="1.6.4",
            status=NodeStatus.ONLINE,
        )
    )
    app = create_control_fastapi_app(svc)
    client = TestClient(app)

    # Regular user (non-admin) MUST be allowed to preview, export, import, query, compare, and delete!
    user_headers = {"X-Cluster-Token": "user-tok-alice-5678", "X-Actor": "human"}

    prev = client.post(
        "/v1/fleet-exports/preview",
        headers=user_headers,
        json={"source_cluster": "prod-lab", "sensitivity_mode": "internal_raw"},
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()["counts"]["nodes"] == 1

    exp = client.post(
        "/v1/fleet-exports?async=false",
        headers=user_headers,
        json={"source_cluster": "prod-lab", "display_name": "Lab Mirror 1"},
    )
    assert exp.status_code == 200, exp.text
    eid = exp.json()["export_id"]

    dl = client.get(f"/v1/fleet-exports/{eid}/download", headers=user_headers)
    assert dl.status_code == 200
    tar_bytes = dl.content

    # Single-use streaming download ticket: succeeds once, rejects replay and wrong export_id.
    tk_resp = client.post(f"/v1/fleet-exports/{eid}/download-ticket", headers=user_headers)
    assert tk_resp.status_code == 200, tk_resp.text
    ticket = tk_resp.json()["ticket"]
    assert ticket
    wrong_stream = client.get(f"/v1/fleet-exports/other_export_id/stream?ticket={ticket}")
    assert wrong_stream.status_code == 401
    # Re-issue a fresh ticket because failed check on wrong_export_id doesn't consume it, or verify valid use:
    tk_resp2 = client.post(f"/v1/fleet-exports/{eid}/download-ticket", headers=user_headers)
    ticket2 = tk_resp2.json()["ticket"]
    stream_ok = client.get(f"/v1/fleet-exports/{eid}/stream?ticket={ticket2}")
    assert stream_ok.status_code == 200
    assert stream_ok.content == tar_bytes
    stream_replay = client.get(f"/v1/fleet-exports/{eid}/stream?ticket={ticket2}")
    assert stream_replay.status_code == 401

    imp = client.post(
        "/v1/offline-snapshots/import?filename=lab.tar.gz&conflict_policy=error",
        headers=user_headers,
        content=tar_bytes,
    )
    assert imp.status_code == 200, imp.text
    sid = imp.json()["snapshot"]["snapshot_id"]

    listed = client.get("/v1/offline-snapshots", headers=user_headers)
    assert listed.status_code == 200
    assert listed.json()["data_scope"] == "offline_snapshot"
    assert listed.json()["readonly"] is True
    assert listed.json()["count"] == 1

    ov = client.get(f"/v1/offline-snapshots/{sid}/overview", headers=user_headers)
    assert ov.status_code == 200
    assert ov.json()["data_scope"] == "offline_snapshot"
    assert ov.json()["readonly"] is True

    nodes = client.get(f"/v1/offline-snapshots/{sid}/nodes", headers=user_headers)
    assert nodes.status_code == 200
    assert nodes.json()["nodes"][0]["host_ip"] == "203.0.113.21"

    topo = client.get(f"/v1/offline-snapshots/{sid}/topology/global", headers=user_headers)
    assert topo.status_code == 200
    assert topo.json()["data_scope"] == "offline_snapshot"

    upd = client.patch(
        f"/v1/offline-snapshots/{sid}",
        headers=user_headers,
        json={"notes": "updated by regular user"},
    )
    assert upd.status_code == 200
    assert upd.json()["notes"] == "updated by regular user"

    cmp_resp = client.get(f"/v1/offline-snapshots/compare?left={sid}&right={sid}", headers=user_headers)
    assert cmp_resp.status_code == 200
    assert cmp_resp.json()["data_scope"] == "offline_snapshot_diff"

    deleted = client.delete(f"/v1/offline-snapshots/{sid}", headers=user_headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    # Original production node remains intact!
    assert len(svc.repo.list_nodes()) == 1


def test_web_ui_offline_views_isolated_and_readonly() -> None:
    html = (WEB_UI_DIR / "index.html").read_text(encoding="utf-8")
    for view in ("offline-snapshots", "offline-nodes", "offline-services", "offline-topology"):
        assert f'data-view-target="{view}"' in html
        assert f'data-view-panel="{view}"' in html
    assert 'id="offline-isolation-banner"' in html
    assert 'id="fleet-export-dialog"' in html
    assert 'id="btn-open-fleet-export"' in html
    # Offline panels must NOT live inside <nav>
    nav_match = re.search(r'<nav class="mobile-tabbar".*?</nav>', html, re.DOTALL)
    assert nav_match is not None
    assert "offline-isolation-banner" not in nav_match.group(0)
    assert "view-offline-snapshots" not in nav_match.group(0)

    # Offline JS modules must NEVER call production mutating routes.
    forbidden_prod_calls = ("/v1/nodes", "/v1/services", "/v1/topology/", "/v1/experiments", "/v1/studies")
    for fname in (
        "app-offline-snapshots.js",
        "app-offline-nodes.js",
        "app-offline-services.js",
        "app-offline-topology.js",
    ):
        code = (WEB_UI_DIR / fname).read_text(encoding="utf-8")
        for bad in forbidden_prod_calls:
            # Allow only /v1/offline-snapshots/{sid}/... which never starts with quoted "/v1/nodes"
            assert f'"{bad}' not in code, f"{fname} must not directly call production endpoint {bad}"
            assert f"'{bad}" not in code, f"{fname} must not directly call production endpoint {bad}"

    # Verify tool_contract.json valid JSON with unified PR #155 + PR #156 + auto-import tools.
    contract = json.loads((REPO_ROOT / "inferbench/interfaces/dsh_skills/tool_contract.json").read_text(encoding="utf-8"))
    assert len(contract["tools"]) == 102
