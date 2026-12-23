"""Migration 005 persists orthogonal routing metadata and needs_rediscovery."""

from __future__ import annotations

from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.domain.inference_service import InferenceService, ServiceSource, TargetKind


def test_service_routing_fields_roundtrip(tmp_path) -> None:
    repo = SqliteServiceRepo(tmp_path / "ctrl.db")
    svc = InferenceService(
        service_id="svc_routing", display_name="routing", source=ServiceSource.COMPOSITE,
        target_kind=TargetKind.DIRECT, entry_urls=("http://a.example.invalid:8000",),
        models=("m",), architecture="direct", dp_size=8,
        dp_routing_owner="client_routed", effective_dp_size=4, attn_dp_size=2,
        routing_wire_protocol="json_body",
        dp_detection_source="server_info", discovered_at="2026-01-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
    )
    repo.upsert_service(svc)
    got = repo.get_service("svc_routing")
    assert got is not None
    assert (got.dp_routing_owner, got.effective_dp_size, got.attn_dp_size) == ("client_routed", 4, 2)
    assert got.routing_wire_protocol == "json_body"
    assert got.dp_detection_source == "server_info"
    assert got.discovered_at == "2026-01-01T00:00:00+00:00"
    assert got.needs_rediscovery is False
    d = got.to_dict()
    assert d["effective_dp_size"] == 4 and d["needs_rediscovery"] is False
    # Older payload defaults remain safe and trigger rediscovery guidance.
    legacy = InferenceService.from_dict({"service_id": "old", "display_name": "old", "dp_size": 4})
    assert legacy.dp_routing_owner == "unknown" and legacy.needs_rediscovery is True
