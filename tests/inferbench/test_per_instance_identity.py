"""Agent per-instance identity annotation and gauge dedup (#243, phase 3 of #240)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from inferbench.adapters.collectors import engine_prom, telemetry_assembly
from inferbench.adapters.collectors.engine_prom import EngineMetricsSnapshot, aggregate_engine_metrics
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain.engine_scope import build_node_endpoint_index, resolve_endpoint_identities
from inferbench.domain.models import (
    Arch,
    CardTelemetry,
    NodeCapabilities,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.agent_api.app import NodeAgentService
from inferbench.ports.runner import CommandResult

_NODE_IP = "198.51.100.10"
_POD_A_IP = "10.244.1.11"
_POD_B_IP = "10.244.1.12"
_INST_A = "inst-a"
_INST_B = "inst-b"
_POD_B_METRICS = f"http://{_POD_B_IP}:8000/metrics"
_POD_B_HOSTPORT = "http://127.0.0.1:30002/metrics"
_POD_B_NODEPORT = f"http://{_NODE_IP}:31002/metrics"
_POD_A_METRICS = f"http://{_POD_A_IP}:8000/metrics"


def _metrics_ep(instance_id: str, url: str, port: int = 8000) -> dict[str, Any]:
    return {
        "endpoint_id": f"{instance_id}:metrics:{port}",
        "kind": "metrics",
        "url": url,
        "port": port,
        "path": "/metrics",
        "reachable": True,
        "is_metrics_target": True,
    }


def _snapshot(*, include_node_ports: bool = True) -> dict[str, Any]:
    cont_a: dict[str, Any] = {
        "container_id": "pod-a",
        "k8s_pod_name": "pod-a",
        "k8s_namespace": "llm",
        "k8s_pod_ip": _POD_A_IP,
        "host_network": False,
        "ports": [{"container_port": 8000, "host_port": 30001, "node_port": 31001}],
        "ext": {"k8s": {"node_ports": {"8000": 31001}}} if include_node_ports else {},
    }
    cont_b: dict[str, Any] = {
        "container_id": "pod-b",
        "k8s_pod_name": "pod-b",
        "k8s_namespace": "llm",
        "k8s_pod_ip": _POD_B_IP,
        "host_network": False,
        "ports": [{"container_port": 8000, "host_port": 30002, "node_port": 31002}],
        "ext": {"k8s": {"node_ports": {"8000": 31002}}} if include_node_ports else {},
    }
    return {
        "node_id": "N-1",
        "hostname": "node-a",
        "host_ip": _NODE_IP,
        "fingerprint": "fp-identity",
        "hardware": {},
        "containers": [cont_a, cont_b],
        "services": [
            {
                "instance_id": _INST_A,
                "container_id": "pod-a",
                "k8s_namespace": "llm",
                "k8s_pod_name": "pod-a",
                "engine": "vllm",
                "role": "unified",
                "listen_ports": [8000],
                "pid": None,
                "endpoints": [_metrics_ep(_INST_A, _POD_A_METRICS)],
            },
            {
                "instance_id": _INST_B,
                "container_id": "pod-b",
                "k8s_namespace": "llm",
                "k8s_pod_name": "pod-b",
                "engine": "vllm",
                "role": "unified",
                "listen_ports": [8000],
                "pid": None,
                "endpoints": [_metrics_ep(_INST_B, _POD_B_METRICS)],
            },
        ],
        "warnings": [],
    }


def _host_metrics_stub() -> SimpleNamespace:
    return SimpleNamespace(
        ram_used_gib=None,
        ram_total_gib=None,
        ram_pct=None,
        cpu_util_pct=None,
        net_err_total=None,
        net_drop_total=None,
    )


class _FakeRunner:
    def run(self, argv: Any, *, timeout_sec: float = 5.0, **_: Any) -> CommandResult:
        key = tuple(str(x) for x in argv)
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


class _IdentityCollector:
    def __init__(self) -> None:
        self.identity_calls: list[dict[str, Any]] = []
        self.collect_calls: list[tuple[tuple[str, ...], dict[str, Any] | None]] = []

    def capabilities(self) -> NodeCapabilities:
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=8,
            listening_ports=(9400,),
        )

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        endpoint_identities: dict[str, Any] | None = None,
    ) -> TelemetrySample:
        self.collect_calls.append((tuple(metrics_urls), endpoint_identities))
        self.identity_calls.append(dict(endpoint_identities or {}))
        return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)


class TestIdentityResolution(unittest.TestCase):
    def test_resolve_endpoint_identities_maps_aliases_and_fields(self) -> None:
        index = build_node_endpoint_index(_snapshot(), [_NODE_IP])
        metas = resolve_endpoint_identities(
            [_POD_B_METRICS, _POD_B_HOSTPORT, _POD_B_NODEPORT, "http://203.0.113.9:9999/metrics"],
            index,
        )
        expected_aliases = [_POD_B_METRICS, _POD_B_HOSTPORT, _POD_B_NODEPORT]
        for url in expected_aliases:
            meta = metas[url]
            self.assertEqual(meta["instance_id"], _INST_B)
            self.assertEqual(meta["pod_ip"], _POD_B_IP)
            self.assertEqual(meta["container_port"], 8000)
            self.assertEqual(meta["alias_urls"], expected_aliases)
        self.assertEqual(metas[_POD_B_METRICS]["host_port"], None)
        self.assertEqual(metas[_POD_B_METRICS]["node_port"], None)
        self.assertEqual(metas[_POD_B_HOSTPORT]["host_port"], 30002)
        self.assertEqual(metas[_POD_B_HOSTPORT]["node_port"], None)
        self.assertEqual(metas[_POD_B_NODEPORT]["host_port"], None)
        self.assertEqual(metas[_POD_B_NODEPORT]["node_port"], 31002)
        unknown = metas["http://203.0.113.9:9999/metrics"]
        self.assertNotIn("instance_id", unknown)
        self.assertEqual(unknown["alias_urls"], ["http://203.0.113.9:9999/metrics"])


class TestAggregateDedup(unittest.TestCase):
    def _fetch_map(self, values: dict[str, EngineMetricsSnapshot]):
        def _fetch(url: str, *, timeout_sec: float = 3.0, netns_pid: int | None = None):
            return values[url]

        return _fetch

    def test_aliases_of_same_instance_are_deduped_with_conservative_max(self) -> None:
        values = {
            _POD_B_METRICS: EngineMetricsSnapshot(running_requests=2, queue_depth=1, prompt_tokens_total=10),
            _POD_B_HOSTPORT: EngineMetricsSnapshot(running_requests=4, queue_depth=3, prompt_tokens_total=10),
            _POD_A_METRICS: EngineMetricsSnapshot(running_requests=3, queue_depth=0, prompt_tokens_total=5),
        }
        identities = {
            _POD_B_METRICS: {"instance_id": _INST_B},
            _POD_B_HOSTPORT: {"instance_id": _INST_B},
            _POD_A_METRICS: {"instance_id": _INST_A},
        }
        with mock.patch.object(engine_prom, "fetch_engine_metrics", side_effect=self._fetch_map(values)):
            result = aggregate_engine_metrics(
                (_POD_B_METRICS, _POD_B_HOSTPORT, _POD_A_METRICS),
                endpoint_identities=identities,
            )
        # inst-b aliases -> max(2,4)=4 / max(1,3)=3; + inst-a 3/0
        self.assertEqual(result.running_requests, 7)
        self.assertEqual(result.queue_depth, 3)
        # Counters keep additive semantics to avoid #235 baseline drops.
        self.assertEqual(result.prompt_tokens_total, 25)
        self.assertEqual(len(result.per_endpoint or {}), 3)

    def test_without_identity_keeps_legacy_per_url_summation(self) -> None:
        values = {
            _POD_B_METRICS: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
            _POD_B_HOSTPORT: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
        }
        with mock.patch.object(engine_prom, "fetch_engine_metrics", side_effect=self._fetch_map(values)):
            legacy = aggregate_engine_metrics((_POD_B_METRICS, _POD_B_HOSTPORT))
            identified = aggregate_engine_metrics(
                (_POD_B_METRICS, _POD_B_HOSTPORT),
                endpoint_identities={
                    _POD_B_METRICS: {"instance_id": _INST_B},
                    _POD_B_HOSTPORT: {"instance_id": _INST_B},
                },
            )
        self.assertEqual(legacy.running_requests, 4)
        self.assertEqual(legacy.queue_depth, 2)
        self.assertEqual(identified.running_requests, 2)
        self.assertEqual(identified.queue_depth, 1)


class TestTelemetryAssemblyIdentity(unittest.TestCase):
    def test_per_instance_rows_carry_identity_fields_and_alias_urls(self) -> None:
        values = {
            _POD_B_METRICS: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
            _POD_B_HOSTPORT: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
        }
        index = build_node_endpoint_index(_snapshot(), [_NODE_IP])
        identities = resolve_endpoint_identities((_POD_B_METRICS, _POD_B_HOSTPORT), index)
        with (
            mock.patch.object(telemetry_assembly, "collect_host_metrics", return_value=_host_metrics_stub()),
            mock.patch.object(
                engine_prom,
                "fetch_engine_metrics",
                side_effect=lambda url, **_: values[url],
            ),
        ):
            sample = telemetry_assembly.build_telemetry_sample(
                node_id="N-1",
                vendor=Vendor.HYGON,
                cards=(CardTelemetry(card_index=0, hbm_pct=10.0),),
                hw_health_ok=True,
                status="ok",
                error="",
                metrics_urls=(_POD_B_METRICS, _POD_B_HOSTPORT),
                endpoint_identities=identities,
            )
        self.assertEqual(sample.engine_running_requests, 2)
        self.assertEqual(sample.engine_queue_depth, 1)
        rows = {row["metrics_url"]: row for row in sample.per_instance}
        self.assertEqual(set(rows), {_POD_B_METRICS, _POD_B_HOSTPORT})
        for row in rows.values():
            self.assertEqual(row["instance_id"], _INST_B)
            self.assertEqual(row["pod_ip"], _POD_B_IP)
            self.assertEqual(row["container_port"], 8000)
            self.assertEqual(row["alias_urls"], [_POD_B_METRICS, _POD_B_HOSTPORT])
        self.assertEqual(rows[_POD_B_HOSTPORT]["host_port"], 30002)
        # Old control-plane code reads only known fields from the serialized payload.
        round_tripped = TelemetrySample.from_dict(sample.to_dict())
        self.assertEqual(round_tripped.per_instance[0]["instance_id"], _INST_B)

    def test_no_identity_map_keeps_legacy_rows_and_sums(self) -> None:
        values = {
            _POD_B_METRICS: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
            _POD_B_HOSTPORT: EngineMetricsSnapshot(running_requests=2, queue_depth=1),
        }
        with (
            mock.patch.object(telemetry_assembly, "collect_host_metrics", return_value=_host_metrics_stub()),
            mock.patch.object(
                engine_prom,
                "fetch_engine_metrics",
                side_effect=lambda url, **_: values[url],
            ),
        ):
            sample = telemetry_assembly.build_telemetry_sample(
                node_id="N-1",
                vendor=Vendor.HYGON,
                cards=(CardTelemetry(card_index=0, hbm_pct=10.0),),
                hw_health_ok=True,
                status="ok",
                error="",
                metrics_urls=(_POD_B_METRICS, _POD_B_HOSTPORT),
            )
        self.assertEqual(sample.engine_running_requests, 4)
        self.assertEqual(sample.engine_queue_depth, 2)
        for row in sample.per_instance:
            self.assertNotIn("instance_id", row)
            self.assertNotIn("alias_urls", row)


class TestAgentIdentityWiring(unittest.TestCase):
    def test_agent_passes_endpoint_identities_built_from_cached_topology(self) -> None:
        collector = _IdentityCollector()
        snapshot = _snapshot()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_identity",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(_FakeRunner()),
                work_root=Path(td),
                topology_collector_fn=lambda node_id, caps: snapshot,
            )
            svc.probe_topology(force_refresh=True)
            svc._collect_sample((_POD_B_METRICS, _POD_B_HOSTPORT, _POD_B_NODEPORT))

        _, passed = collector.collect_calls[-1]
        self.assertIsNotNone(passed)
        assert passed is not None
        self.assertEqual(set(passed), {_POD_B_METRICS, _POD_B_HOSTPORT, _POD_B_NODEPORT})
        for url, meta in passed.items():
            self.assertEqual(meta["instance_id"], _INST_B, url)
        self.assertEqual(passed[_POD_B_NODEPORT]["node_port"], 31002)
        self.assertEqual(passed[_POD_B_HOSTPORT]["host_port"], 30002)
        self.assertEqual(passed[_POD_B_METRICS]["container_port"], 8000)
        self.assertEqual(
            passed[_POD_B_METRICS]["alias_urls"],
            [_POD_B_METRICS, _POD_B_HOSTPORT, _POD_B_NODEPORT],
        )

    def test_agent_without_topology_does_not_pass_identities(self) -> None:
        collector = _IdentityCollector()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_identity",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(_FakeRunner()),
                work_root=Path(td),
            )
            svc._collect_sample((_POD_B_METRICS,))

        _, passed = collector.collect_calls[-1]
        self.assertIsNone(passed)


if __name__ == "__main__":
    unittest.main()
