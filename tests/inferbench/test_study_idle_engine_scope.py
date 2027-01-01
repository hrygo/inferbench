"""Service-scoped Study preflight idle checks for multi-pod K8s nodes (#240, phase 1)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from inferbench.domain.engine_scope import (
    build_node_endpoint_index,
    normalize_metrics_url,
    resolve_endpoint_identity,
    resolve_service_engine_usage,
)
from inferbench.domain.models import CardTelemetry, TelemetrySample, Vendor
from inferbench.domain.topology import K8sContext, NodeTopologySnapshot
from inferbench.interfaces.control_api.service import ControlPlaneService

_NODE_ID = "node-k8s-1"
_NODE_IP = "198.51.100.70"


def _metrics_ep(instance_id: str, url: str, port: int = 8000, *, fmt: str = "vllm") -> dict[str, Any]:
    return {
        "endpoint_id": f"{instance_id}:metrics:{port}",
        "kind": "metrics",
        "url": url,
        "port": port,
        "path": "/metrics",
        "protocol": "http",
        "reachable": True,
        "is_loadgen_target": False,
        "is_metrics_target": True,
        "metrics_format": fmt,
        "sample_metrics": (),
    }


def _service(
    instance_id: str,
    endpoints: list[dict[str, Any]],
    *,
    container_id: str = "",
    listen_ports: tuple[int, ...] = (8000,),
    pod_name: str = "",
    namespace: str = "llm",
) -> dict[str, Any]:
    return {
        "instance_id": instance_id,
        "node_id": _NODE_ID,
        "engine": "vllm",
        "role": "unified",
        "models": ("qwen4-35b-a3b",),
        "served_model_names": ("qwen4-35b-a3b",),
        "container_id": container_id,
        "k8s_namespace": namespace,
        "k8s_pod_name": pod_name,
        "listen_ports": list(listen_ports),
        "endpoints": endpoints,
        "health_status": "healthy",
    }


def _container(
    container_id: str,
    pod_ip: str,
    ports: tuple[dict[str, Any], ...],
    *,
    host_network: bool = False,
    pod_name: str = "",
) -> dict[str, Any]:
    return {
        "container_id": container_id,
        "runtime": "kubernetes",
        "name": container_id,
        "k8s_namespace": "llm",
        "k8s_pod_name": pod_name or container_id,
        "k8s_pod_ip": pod_ip,
        "host_network": host_network,
        "ports": [dict(p) for p in ports],
        "allocated_devices": (),
        "ext": {},
    }


def _snapshot(
    services: list[dict[str, Any]],
    containers: list[dict[str, Any]],
    *,
    host_ip: str = _NODE_IP,
    hostname: str = "node-k8s-1",
) -> dict[str, Any]:
    base = NodeTopologySnapshot(
        node_id=_NODE_ID,
        hostname=hostname,
        host_ip=host_ip,
        k8s=K8sContext(in_kubernetes=True, runtime_name="containerd"),
    ).to_dict()
    base["services"] = services
    base["containers"] = containers
    return base


def _sample(
    per_instance: list[dict[str, Any]],
    *,
    running: int = 0,
    queue: int = 0,
    hbm: float = 30.0,
) -> dict[str, Any]:
    return {
        "ts_ns": 1,
        "node_id": _NODE_ID,
        "vendor": "hygon",
        "hbm_peak_pct": hbm,
        "engine_running_requests": running,
        "engine_queue_depth": queue,
        "per_instance": [dict(item) for item in per_instance],
    }


def _entry(url: str, running: int, queue: int = 0) -> dict[str, Any]:
    return {"metrics_url": url, "running_requests": running, "queue_depth": queue}


class TestEngineScopeResolution(unittest.TestCase):
    def test_pod_ip_direct_same_container_port_isolates_cotenant(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", "http://10.244.1.11:8000/metrics")],
                    container_id="pod-a",
                    pod_name="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", "http://10.244.1.12:8000/metrics")],
                    container_id="pod-b",
                    pod_name="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "host_port": None},)),
                _container("pod-b", "10.244.1.12", ({"container_port": 8000, "host_port": None},)),
            ],
        )
        sample = _sample(
            [
                _entry("http://10.244.1.11:8000/metrics", 4, 1),
                _entry("http://10.244.1.12:8000/metrics", 0, 0),
            ],
            running=4,
            queue=1,
        )
        scope_b = {
            "instance_ids": ["inst-b"],
            "metrics_urls": ["http://10.244.1.12:8000/metrics"],
        }
        usage_b = resolve_service_engine_usage(
            sample, node={"host_ip": _NODE_IP}, scope=scope_b, topology_snapshot=snapshot
        )
        self.assertTrue(usage_b.scoped)
        self.assertEqual(usage_b.running_requests, 0)
        self.assertEqual(usage_b.queue_depth, 0)
        self.assertEqual(usage_b.matched_instance_ids, ("inst-b",))
        self.assertEqual(usage_b.matched_metrics_urls, ("http://10.244.1.12:8000/metrics",))

        scope_a = {
            "instance_ids": ["inst-a"],
            "metrics_urls": ["http://10.244.1.11:8000/metrics"],
        }
        usage_a = resolve_service_engine_usage(
            sample, node={"host_ip": _NODE_IP}, scope=scope_a, topology_snapshot=snapshot
        )
        self.assertTrue(usage_a.scoped)
        self.assertEqual(usage_a.running_requests, 4)
        self.assertEqual(usage_a.queue_depth, 1)

    def test_pod_ip_and_hostport_aliases_are_deduped_per_instance(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:30001/metrics")],
                    container_id="pod-a",
                    pod_name="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:30002/metrics")],
                    container_id="pod-b",
                    pod_name="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "host_port": 30001},)),
                _container("pod-b", "10.244.1.12", ({"container_port": 8000, "host_port": 30002},)),
            ],
        )
        sample = _sample(
            [
                _entry("http://127.0.0.1:30001/metrics", 5, 0),
                _entry("http://127.0.0.1:30002/metrics", 2, 1),
                _entry(f"http://{_NODE_IP}:30002/metrics", 2, 1),
                _entry("http://10.244.1.12:8000/metrics", 2, 1),
            ],
            running=7,
            queue=1,
        )
        usage = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={
                "instance_ids": ["inst-b"],
                "metrics_urls": ["http://node-k8s-1:30002/metrics"],
            },
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage.scoped)
        self.assertEqual(usage.running_requests, 2)
        self.assertEqual(usage.queue_depth, 1)
        self.assertEqual(usage.matched_instance_ids, ("inst-b",))
        self.assertEqual(len(usage.matched_metrics_urls), 3)
        self.assertEqual(len(usage.matched_instances), 1)
        self.assertEqual(len(usage.matched_instances[0]["alias_urls"]), 3)

    def test_hostport_forwarding_selects_physical_port_only(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:30001/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:30002/metrics")],
                    container_id="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "host_port": 30001},)),
                _container("pod-b", "10.244.1.12", ({"container_port": 8000, "host_port": 30002},)),
            ],
        )
        sample = _sample(
            [
                _entry("http://127.0.0.1:30001/metrics", 5, 2),
                _entry("http://127.0.0.1:30002/metrics", 0, 0),
            ],
            running=5,
            queue=2,
        )
        usage_b = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": ["http://node-k8s-1:30002/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_b.scoped)
        self.assertEqual(usage_b.running_requests, 0)
        self.assertEqual(usage_b.queue_depth, 0)
        self.assertEqual(usage_b.matched_instance_ids, ("inst-b",))

        usage_a = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": [f"http://{_NODE_IP}:30001/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_a.scoped)
        self.assertEqual(usage_a.running_requests, 5)
        self.assertEqual(usage_a.queue_depth, 2)

    def test_nodeport_mapping_resolves_and_ambiguity_falls_back(self) -> None:
        unique_snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:31001/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:31002/metrics")],
                    container_id="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "node_port": 31001},)),
                _container("pod-b", "10.244.1.12", ({"container_port": 8000, "node_port": 31002},)),
            ],
        )
        sample = _sample(
            [
                _entry("http://127.0.0.1:31001/metrics", 4, 0),
                _entry("http://127.0.0.1:31002/metrics", 0, 0),
            ],
            running=4,
        )
        usage = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": ["http://node-k8s-1:31002/metrics"]},
            topology_snapshot=unique_snapshot,
        )
        self.assertTrue(usage.scoped)
        self.assertEqual(usage.running_requests, 0)
        self.assertEqual(usage.matched_instance_ids, ("inst-b",))

        # Same NodePort on both pods is ambiguous; both services publish the same
        # URL and the physical port maps to two instances -> fail-closed.
        ambiguous_snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:31002/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:31002/metrics")],
                    container_id="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "node_port": 31002},)),
                _container("pod-b", "10.244.1.12", ({"container_port": 8000, "node_port": 31002},)),
            ],
        )
        ambiguous = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": ["http://node-k8s-1:31002/metrics"]},
            topology_snapshot=ambiguous_snapshot,
        )
        self.assertFalse(ambiguous.scoped)
        self.assertEqual(ambiguous.fallback_reason, "ambiguous_per_instance:host_port_ambiguous")

        index = build_node_endpoint_index(ambiguous_snapshot, [_NODE_IP])
        self.assertEqual(len(index.host_port_index[31002]), 2)

    def test_ext_k8s_node_ports_mapping_resolves_physical_port(self) -> None:
        cont_a = _container("pod-a", "10.244.1.11", ({"container_port": 8000, "host_port": None},))
        cont_a["ext"] = {"k8s": {"node_ports": {"8000": 31001}}}
        cont_b = _container("pod-b", "10.244.1.12", ({"container_port": 8000, "host_port": None},))
        cont_b["ext"] = {"k8s": {"node_ports": {"8000": 31002}}}
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:31001/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:31002/metrics")],
                    container_id="pod-b",
                ),
            ],
            containers=[cont_a, cont_b],
        )
        sample = _sample(
            [
                _entry("http://127.0.0.1:31001/metrics", 4, 0),
                _entry("http://127.0.0.1:31002/metrics", 0, 0),
            ],
            running=4,
        )
        usage = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": [f"http://{_NODE_IP}:31002/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage.scoped)
        self.assertEqual(usage.running_requests, 0)
        self.assertEqual(usage.matched_instance_ids, ("inst-b",))

    def test_host_network_pod_aliases_share_identity(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", f"http://{_NODE_IP}:8000/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:8001/metrics")],
                    container_id="pod-b",
                    listen_ports=(8001,),
                ),
            ],
            containers=[
                _container("pod-a", _NODE_IP, ({"container_port": 8000},), host_network=True),
                _container("pod-b", _NODE_IP, ({"container_port": 8001},), host_network=True),
            ],
        )
        sample = _sample(
            [
                _entry("http://127.0.0.1:8000/metrics", 2, 0),
                _entry(f"http://{_NODE_IP}:8000/metrics", 2, 0),
                _entry("http://127.0.0.1:8001/metrics", 0, 0),
            ],
            running=2,
        )
        usage_a = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP, "hostname": "node-k8s-1"},
            scope={"metrics_urls": [f"http://{_NODE_IP}:8000/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_a.scoped)
        self.assertEqual(usage_a.running_requests, 2)
        self.assertEqual(len(usage_a.matched_metrics_urls), 2)

        usage_b = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP, "hostname": "node-k8s-1"},
            scope={"metrics_urls": [f"http://{_NODE_IP}:8001/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_b.scoped)
        self.assertEqual(usage_b.running_requests, 0)
        self.assertEqual(usage_b.matched_instance_ids, ("inst-b",))

    def test_pod_ip_and_hostport_with_same_number_do_not_cross_match(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", "http://10.244.1.11:8000/metrics")],
                    container_id="pod-a",
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", f"http://{_NODE_IP}:8000/metrics")],
                    container_id="pod-b",
                ),
            ],
            containers=[
                _container("pod-a", "10.244.1.11", ({"container_port": 8000, "host_port": None},)),
                _container("pod-b", "10.244.2.12", ({"container_port": 8000, "host_port": 8000},)),
            ],
        )
        sample = _sample(
            [
                _entry("http://10.244.1.11:8000/metrics", 0, 0),
                _entry(f"http://{_NODE_IP}:8000/metrics", 3, 1),
                _entry("http://10.244.2.12:8000/metrics", 3, 1),
            ],
            running=3,
            queue=1,
        )
        usage_a = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": ["http://10.244.1.11:8000/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_a.scoped)
        self.assertEqual(usage_a.running_requests, 0)
        self.assertEqual(usage_a.queue_depth, 0)
        self.assertEqual(usage_a.matched_instance_ids, ("inst-a",))

        usage_b = resolve_service_engine_usage(
            sample,
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": [f"http://{_NODE_IP}:8000/metrics"]},
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage_b.scoped)
        self.assertEqual(usage_b.running_requests, 3)
        self.assertEqual(usage_b.queue_depth, 1)
        self.assertEqual(usage_b.matched_instance_ids, ("inst-b",))

    def test_multi_instance_and_same_pod_instances_require_all_entries(self) -> None:
        snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", "http://10.244.1.11:8000/metrics", 8000)],
                    container_id="pod-a",
                    listen_ports=(8000, 8001),
                ),
                _service(
                    "inst-b",
                    [_metrics_ep("inst-b", "http://10.244.1.11:8001/metrics", 8001)],
                    container_id="pod-a",
                    listen_ports=(8001,),
                ),
            ],
            containers=[
                _container(
                    "pod-a",
                    "10.244.1.11",
                    (
                        {"container_port": 8000, "host_port": None},
                        {"container_port": 8001, "host_port": None},
                    ),
                )
            ],
        )
        scope_both = {
            "instance_ids": ["inst-a", "inst-b"],
            "metrics_urls": [
                "http://10.244.1.11:8000/metrics",
                "http://10.244.1.11:8001/metrics",
            ],
        }
        busy_sample = _sample(
            [
                _entry("http://10.244.1.11:8000/metrics", 0, 0),
                _entry("http://10.244.1.11:8001/metrics", 2, 1),
            ],
            running=2,
            queue=1,
        )
        usage = resolve_service_engine_usage(
            busy_sample,
            node={"host_ip": _NODE_IP},
            scope=scope_both,
            topology_snapshot=snapshot,
        )
        self.assertTrue(usage.scoped)
        self.assertEqual(usage.running_requests, 2)
        self.assertEqual(usage.queue_depth, 1)
        self.assertEqual(usage.matched_instance_ids, ("inst-a", "inst-b"))

        # One member's scrape missing -> never report partially idle, fall back.
        partial = resolve_service_engine_usage(
            _sample([_entry("http://10.244.1.11:8000/metrics", 0, 0)], running=2),
            node={"host_ip": _NODE_IP},
            scope=scope_both,
            topology_snapshot=snapshot,
        )
        self.assertFalse(partial.scoped)
        self.assertEqual(partial.fallback_reason, "missing_service_instance")
        self.assertIn("http://10.244.1.11:8001/metrics", partial.unmatched_targets)

    def test_legacy_samples_and_missing_topology_fall_back_safely(self) -> None:
        no_scope = resolve_service_engine_usage(_sample([_entry("http://127.0.0.1:8000/metrics", 0)]))
        self.assertFalse(no_scope.scoped)
        self.assertEqual(no_scope.fallback_reason, "no_service_scope")

        no_per_instance = resolve_service_engine_usage(
            {"engine_running_requests": 2}, scope={"metrics_urls": ["http://127.0.0.1:8000/metrics"]}
        )
        self.assertFalse(no_per_instance.scoped)
        self.assertEqual(no_per_instance.fallback_reason, "no_per_instance")

        # Node-IP vs 127.0.0.1 spelling matches via local physical port without topology.
        node_ip_alias = resolve_service_engine_usage(
            _sample(
                [
                    _entry("http://127.0.0.1:8001/metrics", 0, 0),
                    _entry("http://10.99.0.5:8001/metrics", 7, 0),
                ],
                running=7,
            ),
            node={"host_ip": "198.51.100.60", "hostname": "node-shared-1"},
            scope={"metrics_urls": ["http://node-shared-1:8001/metrics"]},
        )
        self.assertTrue(node_ip_alias.scoped)
        self.assertEqual(node_ip_alias.running_requests, 0)
        self.assertEqual(node_ip_alias.matched_metrics_urls, ("http://127.0.0.1:8001/metrics",))

        # Local-host URL on a pod container port without hostPort mapping is ambiguous.
        pod_port_snapshot = _snapshot(
            services=[
                _service(
                    "inst-a",
                    [_metrics_ep("inst-a", "http://10.244.1.11:8000/metrics")],
                    container_id="pod-a",
                )
            ],
            containers=[_container("pod-a", "10.244.1.11", ({"container_port": 8000},))],
        )
        unmapped = resolve_service_engine_usage(
            _sample([_entry("http://127.0.0.1:8000/metrics", 0)]),
            node={"host_ip": _NODE_IP},
            scope={"metrics_urls": [f"http://{_NODE_IP}:8000/metrics"]},
            topology_snapshot=pod_port_snapshot,
        )
        self.assertFalse(unmapped.scoped)
        self.assertEqual(unmapped.fallback_reason, "ambiguous_per_instance:host_port_unmapped")

        # Exact URL match works even when the host is unknown (manual URL service).
        exact = resolve_service_engine_usage(
            _sample([_entry("http://203.0.113.5:9000/metrics", 2, 1)], running=2, queue=1),
            scope={"metrics_urls": ["http://203.0.113.5:9000/metrics"]},
        )
        self.assertTrue(exact.scoped)
        self.assertEqual(exact.running_requests, 2)
        self.assertEqual(exact.queue_depth, 1)

        # Target missing from per_instance data and incomplete entries fall back.
        missing_target = resolve_service_engine_usage(
            _sample([_entry("http://203.0.113.6:9000/metrics", 0, 0)]),
            scope={"metrics_urls": ["http://203.0.113.5:9000/metrics"]},
        )
        self.assertFalse(missing_target.scoped)
        self.assertEqual(missing_target.fallback_reason, "missing_service_instance")

        incomplete = resolve_service_engine_usage(
            _sample([{"metrics_url": "http://203.0.113.5:9000/metrics", "running_requests": 0}]),
            scope={"metrics_urls": ["http://203.0.113.5:9000/metrics"]},
        )
        self.assertFalse(incomplete.scoped)
        self.assertEqual(incomplete.fallback_reason, "missing_service_instance")

    def test_url_normalization_and_explicit_instance_hint(self) -> None:
        self.assertEqual(
            normalize_metrics_url("HTTP://[2001:DB8::1]:8000/metrics/"),
            "http://[2001:db8::1]:8000/metrics",
        )
        self.assertEqual(
            normalize_metrics_url("http://Example.COM:80/metrics"),
            "http://example.com:80/metrics",
        )
        index = build_node_endpoint_index(None, ["198.51.100.70"])
        hint = resolve_endpoint_identity("http://127.0.0.1:9999/metrics", index, instance_id="inst-x")
        self.assertEqual(hint.identity, "instance:inst-x")
        local = resolve_endpoint_identity("http://127.0.0.1:9999/metrics", index)
        self.assertEqual(local.identity, "local:9999")
        self.assertFalse(local.ambiguous)


class TestStudyIdleServiceScopeWiring(unittest.TestCase):
    def test_lookup_idle_and_preflight_use_service_scope_and_report_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td) / "cp", cluster_token="tok_issue240")
            try:
                svc.register_node(
                    {
                        "node_id": _NODE_ID,
                        "hostname": "node-k8s-1",
                        "host_ip": _NODE_IP,
                        "vendor": "hygon",
                        "arch": "x86_64",
                        "card_count": 4,
                    }
                )
                svc.create_service(
                    {
                        "service_id": "svc-pod-b",
                        "display_name": "pod-b",
                        "engine": "vllm",
                        "model_id": "qwen4-35b-a3b",
                        "source": "composite",
                        "target_kind": "direct",
                        "entry_urls": ["http://10.244.1.12:8000"],
                        "members": [
                            {
                                "node_id": _NODE_ID,
                                "instance_id": "inst-b",
                                "role": "unified",
                                "physical_device_indices": [0, 1],
                                "metrics_urls": ["http://10.244.1.12:8000/metrics"],
                            }
                        ],
                    }
                )
                snapshot = _snapshot(
                    services=[
                        _service(
                            "inst-a",
                            [_metrics_ep("inst-a", "http://10.244.1.11:8000/metrics")],
                            container_id="pod-a",
                        ),
                        _service(
                            "inst-b",
                            [_metrics_ep("inst-b", "http://10.244.1.12:8000/metrics")],
                            container_id="pod-b",
                        ),
                    ],
                    containers=[
                        _container("pod-a", "10.244.1.11", ({"container_port": 8000},)),
                        _container("pod-b", "10.244.1.12", ({"container_port": 8000},)),
                    ],
                )
                svc.ingest_node_topology(_NODE_ID, snapshot, sync_services=False)

                now_ns = time.time_ns()
                sample = TelemetrySample(
                    ts_ns=now_ns,
                    node_id=_NODE_ID,
                    vendor=Vendor.HYGON,
                    hbm_peak_pct=96.0,
                    engine_running_requests=4,
                    engine_queue_depth=1,
                    cards=(
                        CardTelemetry(card_index=0, hbm_pct=45.0, util_pct=4.0),
                        CardTelemetry(card_index=1, hbm_pct=50.0, util_pct=5.0),
                        CardTelemetry(card_index=2, hbm_pct=96.0, util_pct=88.0),
                    ),
                    per_instance=(
                        {
                            "metrics_url": "http://10.244.1.11:8000/metrics",
                            "running_requests": 4,
                            "queue_depth": 1,
                        },
                        {
                            "metrics_url": "http://10.244.1.12:8000/metrics",
                            "running_requests": 0,
                            "queue_depth": 0,
                        },
                    ),
                )
                svc.telemetry_store.upsert_node_snapshot(_NODE_ID, ts_ns=now_ns, sample=sample.to_dict())

                topo = svc._lookup_study_service_topology("svc-pod-b")
                assert topo is not None
                self.assertEqual(topo["device_indices"], [0, 1])
                self.assertEqual(
                    topo["member_engine_scopes"],
                    {
                        _NODE_ID: {
                            "metrics_urls": ["http://10.244.1.12:8000/metrics"],
                            "instance_ids": ["inst-b"],
                        }
                    },
                )
                node_scope = topo["member_engine_scopes"][_NODE_ID]

                # Co-tenant pod A is busy and card 2 is hot; service B is idle on cards 0/1.
                scoped = svc._check_study_node_idle(
                    _NODE_ID, device_indices=(0, 1), service_scope=node_scope
                )
                self.assertTrue(scoped["idle"])
                self.assertEqual(scoped["engine_scope"], "service")
                self.assertEqual(scoped["engine_fallback_reason"], "")
                self.assertEqual(scoped["engine_running_requests"], 0)
                self.assertEqual(scoped["engine_queue_depth"], 0)
                self.assertEqual(scoped["matched_instance_ids"], ["inst-b"])
                self.assertEqual(
                    scoped["matched_metrics_urls"], ["http://10.244.1.12:8000/metrics"]
                )
                self.assertEqual(scoped["unmatched_targets"], [])
                self.assertAlmostEqual(scoped["hbm_peak_pct"], 50.0, places=2)

                # No scope (manual service / old caller) keeps node-level fail-closed behavior.
                legacy = svc._check_study_node_idle(_NODE_ID, device_indices=(0, 1))
                self.assertFalse(legacy["idle"])
                self.assertEqual(legacy["engine_scope"], "node")
                self.assertEqual(legacy["engine_fallback_reason"], "no_service_scope")
                self.assertEqual(legacy["engine_running_requests"], 4)
                self.assertEqual(legacy["reason"], "engine_busy")

                preflight = svc.study_orchestrator.preflight
                pf_ok = preflight.check_online_idle(
                    [_NODE_ID],
                    device_indices=(0, 1),
                    service_scopes_by_node=topo["member_engine_scopes"],
                )
                self.assertTrue(pf_ok.passed)

                probe = preflight.probe_arm_readonly(
                    {"service_id": "svc-pod-b", "engine": "vllm"},
                    node_ids=[_NODE_ID],
                    service_meta=topo,
                )
                cooldown = next(c for c in probe["checks"] if c["name"] == "cooldown")
                self.assertTrue(cooldown["passed"], cooldown)

                checks = preflight.run_preflight(
                    {"service_id": "svc-pod-b", "engine": "vllm"},
                    node_ids=[_NODE_ID],
                    endpoint="",
                )
                self.assertEqual(checks[0].name, "cooldown")
                self.assertTrue(checks[0].passed, checks[0])

                # Own instance busy -> still blocked, detail carries scope/running/queue.
                busy_sample = sample.to_dict()
                busy_sample["per_instance"][1] = {
                    "metrics_url": "http://10.244.1.12:8000/metrics",
                    "running_requests": 2,
                    "queue_depth": 1,
                }
                svc.telemetry_store.upsert_node_snapshot(
                    _NODE_ID, ts_ns=now_ns + 1, sample=busy_sample
                )
                own_busy = svc._check_study_node_idle(
                    _NODE_ID, device_indices=(0, 1), service_scope=node_scope
                )
                self.assertFalse(own_busy["idle"])
                self.assertEqual(own_busy["engine_scope"], "service")
                self.assertEqual(own_busy["engine_running_requests"], 2)
                self.assertEqual(own_busy["engine_queue_depth"], 1)
                self.assertEqual(own_busy["reason"], "engine_busy")
                pf_busy = preflight.check_online_idle(
                    [_NODE_ID],
                    device_indices=(0, 1),
                    service_scopes_by_node=topo["member_engine_scopes"],
                )
                self.assertFalse(pf_busy.passed)
                self.assertEqual(pf_busy.code, "COOLDOWN_SERVICE_BUSY")
                self.assertIn(
                    f"{_NODE_ID}(engine_busy,scope=service,running=2,queue=1)", pf_busy.detail
                )

                # Missing per-instance data falls back to node totals (fail-closed).
                fallback_sample = sample.to_dict()
                fallback_sample["per_instance"] = [fallback_sample["per_instance"][0]]
                svc.telemetry_store.upsert_node_snapshot(
                    _NODE_ID, ts_ns=now_ns + 2, sample=fallback_sample
                )
                fallback = svc._check_study_node_idle(
                    _NODE_ID, device_indices=(0, 1), service_scope=node_scope
                )
                self.assertFalse(fallback["idle"])
                self.assertEqual(fallback["engine_scope"], "node")
                self.assertEqual(fallback["engine_fallback_reason"], "missing_service_instance")
                self.assertEqual(fallback["engine_running_requests"], 4)
                pf_fallback = preflight.check_online_idle(
                    [_NODE_ID],
                    device_indices=(0, 1),
                    service_scopes_by_node=topo["member_engine_scopes"],
                )
                self.assertFalse(pf_fallback.passed)
                self.assertIn(f"{_NODE_ID}(engine_busy,scope=node,running=4,queue=1)", pf_fallback.detail)
            finally:
                svc.shutdown()

    def test_missing_instance_ids_and_partial_busy_aliases_fail_closed_and_two_arg_checker_compat(self) -> None:
        from inferbench.adapters.collectors.arm_preflight import ArmPreflight

        proto = "http"
        url_a = f"{proto}://10.244.1.11:8000/metrics"
        url_b_pod = f"{proto}://10.244.1.12:8000/metrics"
        url_b_host = f"{proto}://{_NODE_IP}:30002/metrics"

        snapshot = _snapshot(
            services=[_service("inst-a", [_metrics_ep("inst-a", url_a)], container_id="pod-a")],
            containers=[_container("pod-a", "10.244.1.11", ({"container_port": 8000},))],
        )
        missing_inst = resolve_service_engine_usage(
            _sample([_entry(url_a, 0, 0)], running=5, queue=2),
            node={"host_ip": _NODE_IP},
            scope={"instance_ids": ["inst-ghost"], "metrics_urls": [url_a]},
            topology_snapshot=snapshot,
        )
        self.assertFalse(missing_inst.scoped)
        self.assertEqual(missing_inst.fallback_reason, "missing_service_instance")
        self.assertIn("inst-ghost", missing_inst.unmatched_targets)

        alias_snapshot = _snapshot(
            services=[_service("inst-b", [_metrics_ep("inst-b", url_b_host)], container_id="pod-b")],
            containers=[_container("pod-b", "10.244.1.12", ({"container_port": 8000, "host_port": 30002},))],
        )
        partial_busy_sample = _sample(
            [
                {"metrics_url": url_b_pod, "running_requests": 4, "queue_depth": None},
                {"metrics_url": url_b_host, "running_requests": 0, "queue_depth": 0},
            ],
            running=4,
            queue=0,
        )
        partial_busy = resolve_service_engine_usage(
            partial_busy_sample,
            node={"host_ip": _NODE_IP},
            scope={"instance_ids": ["inst-b"], "metrics_urls": [url_b_host]},
            topology_snapshot=alias_snapshot,
        )
        self.assertFalse(partial_busy.scoped)
        self.assertEqual(partial_busy.fallback_reason, "missing_service_instance")

        called_args: list[tuple[str, tuple[int, ...]]] = []

        def _legacy_two_arg_checker(nid: str, dev_idx: tuple[int, ...]) -> dict[str, Any]:
            called_args.append((nid, tuple(dev_idx)))
            return {"idle": True, "engine_running_requests": 0, "engine_queue_depth": 0}

        pf = ArmPreflight(service_idle_checker=_legacy_two_arg_checker)  # type: ignore[arg-type]
        chk = pf.check_online_idle(
            [_NODE_ID],
            device_indices=(0, 1),
            service_scopes_by_node={_NODE_ID: {"instance_ids": ["inst-b"], "metrics_urls": [url_b_host]}},
        )
        self.assertTrue(chk.passed)
        self.assertEqual(called_args, [(_NODE_ID, (0, 1))])


if __name__ == "__main__":
    unittest.main()
