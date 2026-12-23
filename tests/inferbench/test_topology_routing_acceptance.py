"""Acceptance coverage: CLI compose routing payload, service API routing fields, legacy migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from inferbench.adapters.storage import service_sqlite_repo as service_repo_module
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo


def test_cli_compose_service_id_only_outputs_routing_payload(capsys) -> None:
    from inferbench.interfaces.cli.main import main

    rc = main(["compose", "--service-id", "svc-cli", "--atom", "baseline_smoke"])
    assert rc == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["target"] == {"node_id": "", "service_id": "svc-cli"}
    assert spec["routing"] == {"topology_auto": True, "explicit_overrides": {}}
    assert spec["stages"]
    for stage in spec["stages"]:
        assert stage["service_id"] == "svc-cli"
        assert stage["node_id"] == ""
        assert stage["extra_params"]["routing_sensitivity"] == "functional_only"


def test_cli_compose_no_topology_auto_records_opt_out(capsys) -> None:
    from inferbench.interfaces.cli.main import main

    rc = main(["compose", "--node-id", "node-1", "--atom", "baseline_smoke", "--no-topology-auto"])
    assert rc == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["target"] == {"node_id": "node-1", "service_id": ""}
    assert spec["routing"] == {"topology_auto": False, "explicit_overrides": {}}
    assert spec["stages"][0]["extra_params"]["topology_auto"] is False


def test_cli_compose_both_node_and_service_keeps_node_as_label(capsys) -> None:
    from inferbench.interfaces.cli.main import main

    rc = main(
        [
            "compose",
            "--node-id", "node-label",
            "--service-id", "svc-anchor",
            "--atom", "baseline_smoke",
        ]
    )
    assert rc == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["target"] == {"node_id": "node-label", "service_id": "svc-anchor"}
    stage = spec["stages"][0]
    assert stage["service_id"] == "svc-anchor" and stage["node_id"] == ""


def test_service_api_exposes_routing_fields_and_admin_rediscover(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe
    from inferbench.domain.inference_service import InferenceService, ServiceSource, TargetKind
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from inferbench.ports.routing_probe import RoutingProbeResult

    ctrl = ControlPlaneService(state_dir=tmp_path / "ctrl", cluster_token="test-token")
    client = TestClient(create_control_fastapi_app(ctrl))
    headers = {"X-Cluster-Token": "test-token"}
    ctrl.service_repo.upsert_service(
        InferenceService(
            service_id="svc-route",
            display_name="Route Service",
            source=ServiceSource.EXTERNAL_GATEWAY,
            target_kind=TargetKind.DIRECT,
            entry_urls=("http://203.0.113.10:30000",),
            models=("DeepSeek-V4-Flash",),
            dp_size=4,
        )
    )

    got = client.get("/v1/services/svc-route", headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["dp_routing_owner"] == "unknown"
    assert body["effective_dp_size"] == 4
    assert body["attn_dp_size"] == 1
    assert body["routing_wire_protocol"] == "none"
    assert body["dp_detection_source"] == "unknown"
    assert body["discovered_at"] is None
    assert body["needs_rediscovery"] is True
    listed = client.get("/v1/services", headers=headers)
    assert listed.status_code == 200
    assert any(
        item["service_id"] == "svc-route" and item["needs_rediscovery"] is True
        for item in listed.json()["services"]
    )

    def fake_probe(self, base_url: str, **kwargs):
        return RoutingProbeResult(
            reachable=True, status_code=200, dp_routing_owner="client_routed",
            effective_dp_size=4, attn_dp_size=2, wire_mode="json_body",
            detection_source="server_info",
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    rediscovered = client.post("/api/v1/services/svc-route/rediscover", headers=headers)
    assert rediscovered.status_code == 200, rediscovered.text
    updated = rediscovered.json()
    assert updated["dp_routing_owner"] == "client_routed"
    assert updated["effective_dp_size"] == 4
    assert updated["attn_dp_size"] == 2
    assert updated["routing_wire_protocol"] == "json_body"
    assert updated["dp_detection_source"] == "server_info"
    assert updated["discovered_at"]
    assert updated["needs_rediscovery"] is False
    assert client.get("/v1/services/svc-route", headers=headers).json()["routing_wire_protocol"] == "json_body"


def test_migration_005_backfills_legacy_service_rows(tmp_path) -> None:
    db_path = tmp_path / "legacy.db"
    legacy_sql = (Path(service_repo_module.__file__).parent / "migrations" / "004_inference_services.sql").read_text(
        encoding="utf-8"
    )
    conn = sqlite3.connect(db_path)
    conn.executescript(legacy_sql)
    conn.execute(
        "INSERT INTO inference_services (service_id, display_name, source, target_kind, "
        "architecture, dp_size, isolation_policy, status, entry_urls_json, models_json, "
        "user_overrides_json, discovered_snapshot_json, topology_fingerprint, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "svc-legacy", "Legacy", "composite", "direct", "direct", 8, "exclusive_nodes", "active",
            json.dumps(["http://203.0.113.10:8000"]), json.dumps(["m"]), "{}", "{}", "",
            "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    repo = SqliteServiceRepo(db_path)
    # Re-opening must be idempotent (no duplicate-column failure).
    repo = SqliteServiceRepo(db_path)
    got = repo.get_service("svc-legacy")
    assert got is not None
    assert got.dp_routing_owner == "unknown"
    assert got.effective_dp_size == 8
    assert got.attn_dp_size == 1
    assert got.routing_wire_protocol == "none"
    assert got.dp_detection_source == "unknown"
    assert got.discovered_at is None
    assert got.needs_rediscovery is True

def test_compose_api_uses_service_topology_for_stage_a_routing(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from inferbench.domain.inference_service import (
        InferenceService,
        ServiceMember,
        ServiceSource,
        TargetKind,
    )
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from tests.inferbench.test_inference_service_registry import _make_node

    ctrl = ControlPlaneService(state_dir=tmp_path / "ctrl", cluster_token="test-token")
    client = TestClient(create_control_fastapi_app(ctrl))
    headers = {"X-Cluster-Token": "test-token"}
    ctrl.repo.upsert_node(_make_node("node-a", "203.0.113.11"))
    ctrl.service_repo.upsert_service(
        InferenceService(
            service_id="svc-topo",
            display_name="Topology Service",
            source=ServiceSource.COMPOSITE,
            target_kind=TargetKind.DIRECT,
            entry_urls=("http://203.0.113.11:30000",),
            models=("DeepSeek-V4-Flash",),
            architecture="direct",
            dp_size=4,
            members=(ServiceMember(node_id="node-a", role="unified"),),
            dp_routing_owner="client_routed",
            effective_dp_size=4,
            attn_dp_size=1,
            routing_wire_protocol="json_body",
            dp_detection_source="server_info",
            discovered_at="2026-01-01T00:00:00+00:00",
        )
    )

    resp = client.post(
        "/v1/experiments/compose",
        json={
            "service_id": "svc-topo",
            "atom_ids": ["baseline_smoke"],
            "engine": "httpx",
            "create_draft": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    stage = body["plan"]["stages"][0]
    assert stage["service_id"] == "svc-topo"
    extra = stage["extra_params"]
    assert extra["routing_resolution_source"] == "service_topology"
    policy = extra["routing_policy"]
    assert policy["dp_routing_owner"] == "client_routed"
    assert policy["effective_dp_size"] == 4
    assert policy["routing_mode"] == "round_robin"
    assert policy["wire_mode"] == "json_body"
    assert policy["injects_dp_rank"] is True
