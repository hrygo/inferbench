"""Tests for manual-URL rediscovery routing probe hints and credential boundary."""

from __future__ import annotations

import json
from dataclasses import replace

from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe
from inferbench.domain.inference_service import InferenceService, ServiceSource, TargetKind
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.routing_probe import RoutingProbeResult


class _ServiceRepo:
    def __init__(self, svc: InferenceService) -> None:
        self.svc = svc
        self.upserted: list[InferenceService] = []

    def get_service(self, service_id: str) -> InferenceService | None:
        return self.svc if self.svc.service_id == service_id else None

    def upsert_service(self, svc: InferenceService) -> InferenceService:
        self.svc = svc
        self.upserted.append(svc)
        return svc


class _Registry:
    def __init__(self, repo: _ServiceRepo) -> None:
        self.repo = repo

    def get_service(self, service_id: str) -> dict:
        return self.repo.svc.to_dict()


def _service(svc: InferenceService) -> ControlPlaneService:
    repo = _ServiceRepo(svc)
    service = ControlPlaneService.__new__(ControlPlaneService)
    service.service_repo = repo
    service.service_registry = _Registry(repo)
    service._publish_event = lambda event: None
    return service


def _manual_service() -> InferenceService:
    return InferenceService(
        service_id="svc-manual",
        display_name="manual",
        source=ServiceSource.EXTERNAL_GATEWAY,
        target_kind=TargetKind.DIRECT,
        entry_urls=("http://203.0.113.10:30000",),
        discovered_snapshot={"engine": "sglang"},
        dp_routing_owner="unknown",
        effective_dp_size=1,
        attn_dp_size=1,
    )


def test_manual_url_rediscover_forwards_engine_and_in_memory_api_key(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_probe(self, base_url: str, **kwargs):
        calls.append({"base_url": base_url, **kwargs})
        return RoutingProbeResult(
            reachable=True, status_code=200, dp_routing_owner="client_routed",
            effective_dp_size=4, attn_dp_size=4, wire_mode="json_body",
            detection_source="server_info",
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    service = _service(_manual_service())
    result = service.rediscover_service("svc-manual", api_key="unit-test-key")

    assert calls == [{
        "base_url": "http://203.0.113.10:30000", "timeout_sec": 3.0,
        "engine": "sglang", "api_key": "unit-test-key",
    }]
    assert result["rediscovery"]["performed"] is True
    assert result["dp_routing_owner"] == "client_routed"
    assert result["effective_dp_size"] == 4 and result["attn_dp_size"] == 4
    assert result["routing_wire_protocol"] == "json_body"
    assert "unit-test-key" not in json.dumps(result, ensure_ascii=False)
    assert "unit-test-key" not in json.dumps(service.service_repo.svc.to_dict(), ensure_ascii=False)


def test_manual_url_rediscover_auth_warning_explains_missing_credentials(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_probe(self, base_url: str, **kwargs):
        calls.append(kwargs)
        return RoutingProbeResult(
            reachable=True, status_code=403, dp_routing_owner="unknown",
            effective_dp_size=1, attn_dp_size=1, wire_mode="none",
            detection_source="unknown", skipped_due_auth=True,
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    service = _service(_manual_service())
    result = service.rediscover_service("svc-manual")

    assert calls[0]["api_key"] == "" and calls[0]["engine"] == "sglang"
    assert result["rediscovery"]["performed"] is False
    assert any("no inference credentials" in w for w in result["rediscovery"]["warnings"])
    assert result["dp_routing_owner"] == "unknown"
    assert service.service_repo.upserted == []


def test_manual_url_rediscover_locks_gateway_owner_to_external_router(monkeypatch) -> None:
    def fake_probe(self, base_url: str, **kwargs):
        return RoutingProbeResult(
            reachable=True, status_code=200, dp_routing_owner="client_routed",
            effective_dp_size=4, attn_dp_size=1, wire_mode="json_body",
            wire_mode_declared=True, detection_source="server_info",
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    svc = replace(
        _manual_service(),
        target_kind=TargetKind.GATEWAY,
    )
    result = _service(svc).rediscover_service("svc-manual")
    assert result["dp_routing_owner"] == "external_router"
    assert result["routing_wire_protocol"] == "session_header"
    assert result["needs_rediscovery"] is False


def test_manual_url_rediscover_preserves_explicit_service_routing_overrides(monkeypatch) -> None:
    def fake_probe(self, base_url: str, **kwargs):
        return RoutingProbeResult(
            reachable=True, status_code=200, dp_routing_owner="service_internal",
            effective_dp_size=4, attn_dp_size=1, wire_mode="session_header",
            wire_mode_declared=True, detection_source="server_info",
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    svc = replace(
        _manual_service(),
        target_kind=TargetKind.GATEWAY,
        user_overrides={"dp_routing_owner": "client_routed", "routing_wire_protocol": "json_body"},
    )
    result = _service(svc).rediscover_service("svc-manual")
    assert result["dp_routing_owner"] == "client_routed"
    assert result["routing_wire_protocol"] == "json_body"


def test_member_rediscover_locks_gateway_owner_to_external_router(monkeypatch) -> None:
    from types import SimpleNamespace

    from inferbench.domain.inference_service import ServiceMember

    svc = replace(
        _manual_service(),
        source=ServiceSource.COMPOSITE,
        target_kind=TargetKind.GATEWAY,
        architecture="direct",
        dp_size=4,
        members=(ServiceMember(node_id="node-a", instance_id="inst-a", role="unified"),),
    )
    service = _service(svc)
    service.repo = SimpleNamespace(get_node=lambda nid: SimpleNamespace(node_id=nid))
    service.transport = SimpleNamespace(probe_topology=lambda node, refresh=True: {})
    service.topology = SimpleNamespace(
        build_global_topology=lambda: {
            "instances": [
                {
                    "instance_id": "inst-a",
                    "engine": "sglang",
                    "role": "unified",
                    "parallelism": {"dp_size": 4, "attn_dp_size": 1},
                    "ext": {"dp_detection_source": "cli_flags"},
                }
            ]
        }
    )
    monkeypatch.setattr(service, "ingest_node_topology", lambda *args, **kwargs: None)
    result = service.rediscover_service("svc-manual")
    assert result["dp_routing_owner"] == "external_router"
    assert result["routing_wire_protocol"] == "session_header"
    assert result["effective_dp_size"] == 4


def test_created_manual_service_explicit_routing_override_survives_rediscover(tmp_path, monkeypatch) -> None:
    from inferbench.interfaces.control_api.service import ControlPlaneService

    ctrl = ControlPlaneService(state_dir=tmp_path / "ctrl", cluster_token="test-token")
    created = ctrl.service_registry.create_service(
        {
            "display_name": "Manual External LB",
            "source": "external_gateway",
            "target_kind": "direct",
            "entry_urls": ["http://203.0.113.10:30000"],
            "architecture": "vllm",
            "dp_size": 4,
            "effective_dp_size": 4,
            "dp_routing_owner": "client_routed",
            "routing_wire_protocol": "json_body",
            "dp_detection_source": "manual",
        }
    )

    def fake_probe(self, base_url: str, **kwargs):
        return RoutingProbeResult(
            reachable=True, status_code=200, dp_routing_owner="service_internal",
            effective_dp_size=4, attn_dp_size=1, wire_mode="session_header",
            wire_mode_declared=True, detection_source="server_info",
        )

    monkeypatch.setattr(HttpRoutingProbe, "probe", fake_probe)
    result = ctrl.rediscover_service(created["service_id"])
    assert result["dp_routing_owner"] == "client_routed"
    assert result["routing_wire_protocol"] == "json_body"


def test_sync_gateway_write_side_preserves_explicit_owner_override(tmp_path) -> None:
    from inferbench.domain.inference_service import ServiceMember, canonical_service_id

    ctrl = ControlPlaneService(state_dir=tmp_path / "ctrl", cluster_token="test-token")
    service_id = canonical_service_id(ServiceSource.DISCOVERED, "cluster-gw")
    ctrl.topology.build_global_topology = lambda: {
        "clusters": [
            {
                "cluster_id": "cluster-gw",
                "member_instance_ids": ["inst-1"],
                "entry_urls": ["http://203.0.113.10:30000"],
                "models": ["unit-model"],
                "architecture": "direct",
            }
        ],
        "instances": [
            {
                "instance_id": "inst-1", "node_id": "node-1", "engine": "sglang",
                "role": "unified", "parallelism": {"dp_size": 4, "attn_dp_size": 1},
                "ext": {"dp_detection_source": "cli_flags"},
            }
        ],
    }
    base = InferenceService(
        service_id=service_id, display_name="Gateway", source=ServiceSource.DISCOVERED,
        target_kind=TargetKind.GATEWAY, entry_urls=("http://203.0.113.10:30000",),
        models=("unit-model",), architecture="direct", dp_size=4,
        members=(ServiceMember(node_id="node-1", instance_id="inst-1", role="unified"),),
        user_overrides={"target_kind": "gateway"},
    )
    ctrl.service_repo.upsert_service(base)
    ctrl.service_registry.sync_from_global_topology()
    locked = ctrl.service_repo.get_service(service_id)
    assert locked is not None and locked.target_kind == TargetKind.GATEWAY
    assert locked.dp_routing_owner == "external_router"
    assert locked.routing_wire_protocol == "session_header"

    ctrl.service_repo.upsert_service(
        replace(
            locked,
            user_overrides={
                "target_kind": "gateway",
                "dp_routing_owner": "client_routed",
                "routing_wire_protocol": "json_body",
            },
        )
    )
    ctrl.service_registry.sync_from_global_topology()
    overridden = ctrl.service_repo.get_service(service_id)
    assert overridden is not None and overridden.target_kind == TargetKind.GATEWAY
    assert overridden.dp_routing_owner == "client_routed"
    assert overridden.routing_wire_protocol == "json_body"
