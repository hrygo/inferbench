"""Gate-0 routing declaration parsing and opt-in wire-mode probe tests."""

from __future__ import annotations

import json

import pytest

from inferbench.adapters.loadgen import dp_routing_probe as probe_mod
from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe


def _install_http(monkeypatch, responses):
    calls: list[dict] = []

    def fake(base_url, method, path, *, headers=None, body=None, timeout_sec=3.0):
        calls.append({
            "base_url": base_url, "method": method, "path": path,
            "headers": dict(headers or {}), "body": body, "timeout_sec": timeout_sec,
        })
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(probe_mod, "_http_request", fake)
    return calls


def test_wire_probe_200_accepts_json_body_with_minimal_request(monkeypatch) -> None:
    calls = _install_http(monkeypatch, [(200, {}, b"{}")])
    wire, warnings = HttpRoutingProbe().probe_wire_mode(
        "http://203.0.113.5:30000/v1", model="unit-model", api_key="unit-key",
        timeout_sec=1.5, preferred="json_body",
    )
    assert (wire, warnings) == ("json_body", ())
    assert len(calls) == 1
    call = calls[0]
    assert call["base_url"] == "http://203.0.113.5:30000"
    assert (call["method"], call["path"]) == ("POST", "/v1/chat/completions")
    payload = json.loads(call["body"])
    assert payload["model"] == "unit-model" and payload["max_tokens"] == 1
    assert payload["stream"] is False and payload["routed_dp_rank"] == 0
    assert call["headers"]["Authorization"] == "Bearer unit-key"
    assert call["timeout_sec"] == 1.5


def test_wire_probe_falls_back_to_http_header_after_classified_rejection(monkeypatch) -> None:
    calls = _install_http(monkeypatch, [
        (422, {}, b'{"detail":{"code":"DPRoutingUnavailable","message":"routed_dp_rank not supported"}}'),
        (200, {}, b"{}"),
    ])
    wire, warnings = HttpRoutingProbe().probe_wire_mode("http://203.0.113.5:30000/v1")
    assert wire == "http_header" and len(calls) == 2
    first = json.loads(calls[0]["body"])
    second = json.loads(calls[1]["body"])
    assert "routed_dp_rank" in first and "routed_dp_rank" not in second
    assert calls[1]["headers"]["X-Data-Parallel-Rank"] == "0"
    assert any("json_body rejected" in w for w in warnings)


def test_wire_probe_honors_preferred_http_header(monkeypatch) -> None:
    calls = _install_http(monkeypatch, [(200, {}, b"{}")])
    wire, warnings = HttpRoutingProbe().probe_wire_mode(
        "http://203.0.113.5:30000/v1", preferred="http_header",
    )
    assert wire == "http_header" and warnings == () and len(calls) == 1
    assert "routed_dp_rank" not in json.loads(calls[0]["body"])
    assert calls[0]["headers"]["X-Data-Parallel-Rank"] == "0"


@pytest.mark.parametrize("status", [401, 403])
def test_wire_probe_stops_immediately_on_auth_failure(monkeypatch, status) -> None:
    calls = _install_http(monkeypatch, [(status, {}, b"denied"), (200, {}, b"{}")])
    wire, warnings = HttpRoutingProbe().probe_wire_mode("http://203.0.113.5:30000/v1")
    assert wire == "none" and len(calls) == 1
    assert any(str(status) in w and "stopping active wire probing" in w for w in warnings)


@pytest.mark.parametrize(
    ("url", "fragment"),
    [("http:///v1", "invalid URL"), ("//203.0.113.5:30000/v1", "missing scheme")],
)
def test_wire_probe_rejects_invalid_url_without_network(monkeypatch, url, fragment) -> None:
    calls = _install_http(monkeypatch, [])
    wire, warnings = HttpRoutingProbe().probe_wire_mode(url)
    assert wire == "none" and calls == []
    assert any(fragment in w for w in warnings)


def test_wire_probe_timeout_returns_none_with_warning(monkeypatch) -> None:
    calls = _install_http(monkeypatch, [(None, {}, b"")])
    wire, warnings = HttpRoutingProbe().probe_wire_mode("http://203.0.113.5:30000/v1")
    assert wire == "none" and len(calls) == 1
    assert any("status=None" in w for w in warnings)


def test_probe_marks_only_explicit_wire_mode_declaration() -> None:
    def request_fn(base_url, method, path, *, headers=None, timeout_sec=3.0):
        return (200, json.dumps({"dp_size": 4, "routing_wire_protocol": "http_header"}))

    declared = HttpRoutingProbe(request_fn=request_fn).probe(
        "http://203.0.113.5:30000", engine="vllm",
    )
    assert declared.reachable and declared.wire_mode == "http_header"
    assert declared.wire_mode_declared is True
    assert declared.to_dict()["wire_mode_declared"] is True

    def undeclared_request(base_url, method, path, *, headers=None, timeout_sec=3.0):
        return (200, json.dumps({"dp_size": 4}))

    undeclared = HttpRoutingProbe(request_fn=undeclared_request).probe(
        "http://203.0.113.5:30000", engine="vllm", wire_mode="json_body",
    )
    assert undeclared.wire_mode == "json_body"
    assert undeclared.wire_mode_declared is False
    assert undeclared.to_dict()["wire_mode_declared"] is False


def test_single_dp_probe_does_not_report_wire_declaration() -> None:
    def request_fn(base_url, method, path, *, headers=None, timeout_sec=3.0):
        return (200, json.dumps({"dp_size": 1, "routing_wire_protocol": "http_header"}))

    result = HttpRoutingProbe(request_fn=request_fn).probe(
        "http://203.0.113.5:30000", engine="vllm",
    )
    assert result.reachable and result.effective_dp_size == 1
    assert result.dp_routing_owner == "none"
    assert result.wire_mode == "none"
    assert result.wire_mode_declared is False
    assert result.to_dict()["wire_mode_declared"] is False
