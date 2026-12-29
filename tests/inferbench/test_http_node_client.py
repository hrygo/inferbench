"""Unit tests for HttpNodeClient telemetry deserialization and P0/P2 Node Agent client methods."""

from __future__ import annotations

import unittest
from typing import Any

from inferbench.adapters.transport.http_node_client import HttpNodeClient
from inferbench.domain.models import Lease, Node, NodeCapabilities, TelemetrySample, Vendor


class TestHttpNodeClient(unittest.TestCase):
    def _node(self) -> Node:
        return Node(node_id="node-0", hostname="node-0", host_ip="203.0.113.230", agent_port=8810, vendor=Vendor.HYGON)

    def test_collect_metrics_preserves_all_telemetry_sample_fields(self) -> None:
        client = HttpNodeClient(cluster_token="tok")
        expected = TelemetrySample(
            ts_ns=123456789,
            node_id="node-0",
            vendor=Vendor.HYGON,
            hbm_used_gib=100.5,
            hbm_total_gib=512.0,
            hbm_peak_pct=42.3,
            card_util_avg_pct=71.2,
            card_util_min_pct=60.0,
            card_util_max_pct=85.5,
            card_util_imbalance_pct=25.5,
            card_temp_max_c=68.0,
            card_power_total_w=1850.5,
            card_clock_avg_mhz=1420.0,
            hw_health_ok=True,
            host_ram_used_gib=256.0,
            host_ram_total_gib=1024.0,
            host_ram_pct=25.0,
            cpu_util_pct=33.3,
            net_err_total=2,
            net_drop_total=5,
            engine_retracted_total=3,
            engine_cache_hit_rate=0.87,
            engine_queue_depth=4,
            engine_running_requests=12,
            engine_kv_cache_usage_pct=55.5,
            engine_prompt_tokens_total=100000,
            engine_cached_tokens_total=87000,
            engine_hicache_host_used_tokens=4096,
            engine_hicache_load_back_tokens_total=2048,
            engine_queue_time_avg_ms=11.1,
            engine_prefill_time_avg_ms=22.2,
            engine_decode_time_avg_ms=33.3,
            collector_status="ok",
            collector_error="",
        )
        client._request_json = lambda node, method, path, payload=None: expected.to_dict()  # type: ignore[method-assign]
        actual = client.collect_metrics(self._node())
        self.assertEqual(actual, expected)

    def test_p0_p2_client_routes_and_query_params(self) -> None:
        calls: list[tuple[str, str, dict[str, Any] | None]] = []
        client = HttpNodeClient(cluster_token="tok")

        def _fake_req(node: Node, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((method, path, payload))
            return {"ok": True}

        client._request_json = _fake_req  # type: ignore[method-assign]
        node = self._node()

        client.probe_processes(node, ports=(8000, 30000))
        client.telemetry_history(node, since_ts_ns=100, until_ts_ns=200, limit=50)
        client.telemetry_status(node)
        client.start_telemetry_sampler(node, interval_sec=2.0, metrics_urls=("u0",))
        client.stop_telemetry_sampler(node)

        self.assertEqual(
            calls,
            [
                ("GET", "/v1/processes/probe?ports=8000,30000", None),
                ("GET", "/v1/telemetry/history?since_ts_ns=100&limit=50&until_ts_ns=200", None),
                ("GET", "/v1/telemetry/status", None),
                ("POST", "/v1/telemetry/sampler/start", {"interval_sec": 2.0, "metrics_urls": ["u0"]}),
                ("POST", "/v1/telemetry/sampler/stop", None),
            ],
        )

    def test_capabilities_uses_node_fallback_for_missing_fields(self) -> None:
        client = HttpNodeClient(cluster_token="tok")
        node = self._node()
        client._request_json = lambda node, method, path, payload=None: {  # type: ignore[method-assign]
            "card_model": "BW1100",
            "card_count": "4",
            "unknown_future": 1,
        }
        self.assertEqual(
            client.capabilities(node),
            NodeCapabilities(
                arch=node.arch,
                vendor=node.vendor,
                card_model="BW1100",
                card_count=4,
            ),
        )

    def test_collect_metrics_uses_node_fallback_for_missing_identity_fields(self) -> None:
        client = HttpNodeClient(cluster_token="tok")
        node = self._node()
        client._request_json = lambda node, method, path, payload=None: {  # type: ignore[method-assign]
            "hbm_peak_pct": 88.0,
            "unknown_future": 1,
        }
        self.assertEqual(
            client.collect_metrics(node),
            TelemetrySample(ts_ns=0, node_id=node.node_id, vendor=node.vendor, hbm_peak_pct=88.0),
        )

    def test_lease_requests_fall_back_to_request_identity(self) -> None:
        client = HttpNodeClient(cluster_token="tok")
        node = self._node()
        client._request_json = lambda node, method, path, payload=None: {}  # type: ignore[method-assign]
        acquired = client.acquire_lease(node, run_id="run-1", idempotency_key="idem-1", ttl_sec=30)
        self.assertEqual(acquired, Lease(node.node_id, "run-1", "idem-1", "control_plane", "", ""))
        renewed = client.renew_lease(node, run_id="run-2", ttl_sec=30)
        self.assertEqual(renewed, Lease(node.node_id, "run-2", "run-2", "control_plane", "", ""))

    def test_http_error_surfaces_agent_detail_message(self) -> None:
        import io
        import json
        import urllib.error
        from unittest import mock

        from inferbench.ports.transport import NodeTransportError

        client = HttpNodeClient(cluster_token="tok")
        node = self._node()
        remote_host = "198.51.100.99"
        req_url = f"http://{node.host_ip}:{node.agent_port}/v1/collect/metrics"
        bad_metrics = f"http://{remote_host}:8000/metrics"
        payload = json.dumps({"detail": f"Disallowed metrics_url: {bad_metrics}"}).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url=req_url,
            code=400,
            msg="Bad Request",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(payload),
        )
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=http_err):
            with self.assertRaises(NodeTransportError) as ctx:
                client.collect_metrics(node, metrics_urls=(bad_metrics,))
        self.assertEqual(ctx.exception.envelope.code, "AGENT_HTTP_400")
        self.assertIn("HTTP 400 on /v1/collect/metrics", ctx.exception.envelope.message)
        self.assertIn("Disallowed metrics_url", ctx.exception.envelope.message)


if __name__ == "__main__":
    unittest.main()
