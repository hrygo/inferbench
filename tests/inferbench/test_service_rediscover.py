"""Tests for manual-URL rediscovery routing probe hints and credential boundary."""

from __future__ import annotations

import json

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
