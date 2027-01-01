"""Kubernetes API topology discovery regressions (RBAC, sanitization, dedupe)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.inference_discovery import collect_node_topology
from inferbench.adapters.collectors.k8s_workloads import discover_k8s_inference_workloads


def _mock_pod(
    name: str,
    *,
    uid: str,
    pod_ip: str,
    node_name: str = "desktop-control-plane",
    labels: dict[str, str] | None = None,
    annotations: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "namespace": "inferbench-lab",
            "uid": uid,
            "labels": {
                "app": "mock-llm",
                "inferbench.io/inference": "true",
                "inferbench.io/engine": "mock",
                "inferbench.io/role": "unified",
                "inferbench.io/model": "mock-model",
                "inferbench.io/cluster": "mock-llm",
                "inferbench.io/discovery-node-id": "NODE-0",
                "secret.example/token": "must-not-leak",
                **(labels or {}),
            },
            "annotations": {"secret.example/note": "must-not-leak", **(annotations or {})},
        },
        "spec": {
            "nodeName": node_name,
            "containers": [
                {
                    "name": "mock-llm",
                    "image": "inferbench-local:dev",
                    "command": ["python3", "-B", "/app/mock_llm_server.py"],
                    "ports": [{"containerPort": 30000, "protocol": "TCP"}],
                }
            ],
        },
        "status": {
            "phase": "Running",
            "podIP": pod_ip,
            "startTime": "2026-12-22T00:00:00Z",
            "containerStatuses": [
                {
                    "name": "mock-llm",
                    "restartCount": 1,
                    "startedAt": "2026-12-22T00:00:01Z",
                    "state": {"running": {"startedAt": "2026-12-22T00:00:01Z"}},
                }
            ],
        },
    }


def _vllm_pod() -> dict[str, Any]:
    return {
        "metadata": {
            "name": "vllm-0",
            "namespace": "inferbench-lab",
            "uid": "22222222-2222-2222-2222-222222222222",
            "labels": {"app": "vllm"},
        },
        "spec": {
            "nodeName": "gpu-node-1",
            "containers": [
                {
                    "name": "vllm",
                    "image": "vllm/vllm-openai:latest",
                    "args": [
                        "--model",
                        "Qwen3-235B",
                        "--port",
                        "8000",
                        "--tensor-parallel-size",
                        "4",
                    ],
                    "ports": [{"containerPort": 8000}],
                    "resources": {"limits": {"nvidia.com/gpu": "4"}},
                }
            ],
        },
        "status": {"phase": "Running", "podIP": "10.244.1.50"},
    }


def _discovery_payloads(pods: list[dict[str, Any]]) -> dict[str, str]:
    return {
        "/api/v1/namespaces/inferbench-lab/pods": json.dumps({"items": pods}),
        "/api/v1/namespaces/inferbench-lab/services": json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "mock-llm", "namespace": "inferbench-lab"},
                        "spec": {"selector": {"app": "mock-llm"}, "ports": [{"port": 30000, "targetPort": 30000}]},
                    },
                    {
                        "metadata": {"name": "vllm", "namespace": "inferbench-lab"},
                        "spec": {"selector": {"app": "vllm"}, "ports": [{"port": 8000, "targetPort": 8000}]},
                    },
                ]
            }
        ),
        "/api/v1/namespaces/inferbench-lab/endpoints": json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "mock-llm", "namespace": "inferbench-lab"},
                        "subsets": [{"addresses": [{"ip": "10.244.0.142"}], "ports": [{"port": 30000}]}],
                    },
                    {
                        "metadata": {"name": "vllm", "namespace": "inferbench-lab"},
                        "subsets": [{"addresses": [{"ip": "10.244.1.50"}], "ports": [{"port": 8000}]}],
                    },
                ]
            }
        ),
    }


class TestKubernetesWorkloadDiscovery(unittest.TestCase):
    def _getter(self, payloads: dict[str, str]):
        calls: list[tuple[str, float]] = []

        def _get(path: str, timeout_sec: float) -> tuple[int, str]:
            calls.append((path, timeout_sec))
            return 200, payloads[path]

        return _get, calls

    def test_discovers_only_owned_inference_workloads_and_sanitizes_metadata(self) -> None:
        agent_pod = {
            "metadata": {
                "name": "inferbench-agent-hg230-abc",
                "namespace": "inferbench-lab",
                "uid": "33333333-3333-3333-3333-333333333333",
                "labels": {"app": "inferbench-agent-hg230"},
            },
            "spec": {
                "nodeName": "desktop-control-plane",
                "containers": [
                    {
                        "name": "agent",
                        "image": "inferbench-local:dev",
                        "command": ["python3", "-m", "inferbench.interfaces.cli.main", "agent"],
                        "ports": [{"containerPort": 8810}],
                    }
                ],
            },
            "status": {"phase": "Running", "podIP": "10.244.0.134"},
        }
        pods = [
            _mock_pod("mock-llm-abc", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142"),
            agent_pod,
            _vllm_pod(),
        ]
        getter, calls = self._getter(_discovery_payloads(pods))
        result = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )

        self.assertEqual(len(calls), 3)
        self.assertEqual({path.rsplit("/", 1)[-1] for path, _ in calls}, {"pods", "services", "endpoints"})
        self.assertEqual(len(result.workloads), 2)
        self.assertEqual(result.summary["pods_scanned"], 3)
        self.assertEqual(result.summary["pods_claimed"], 2)
        self.assertEqual(result.summary["containers_discovered"], 2)
        self.assertEqual(result.summary["services_scanned"], 2)
        self.assertEqual(result.summary["endpoints_scanned"], 2)
        self.assertEqual(result.summary["services_matched"], 2)

        by_name = {w.container.k8s_pod_name: w for w in result.workloads}
        mock = by_name["mock-llm-abc"]
        self.assertEqual(mock.primary_port, 30000)
        self.assertEqual(mock.engine_hint, "mock")
        self.assertEqual(mock.role_hint, "unified")
        self.assertEqual(mock.model_hints, ("mock-model",))
        self.assertEqual(mock.cluster_hint, "mock-llm")
        self.assertEqual(mock.container.ext["k8s"]["services"], ["mock-llm"])
        self.assertEqual(mock.container.k8s_workload_kind, "Deployment")
        self.assertEqual(mock.container.k8s_workload_name, "mock-llm")
        self.assertNotIn("must-not-leak", json.dumps(mock.container.to_dict()))

        vllm = by_name["vllm-0"]
        self.assertEqual(vllm.primary_port, 8000)
        self.assertEqual(vllm.container.allocated_devices, ("k8s:nvidia.com/gpu:0", "k8s:nvidia.com/gpu:1", "k8s:nvidia.com/gpu:2", "k8s:nvidia.com/gpu:3"))
        self.assertEqual(vllm.container.ext["k8s"]["services"], ["vllm"])

    def test_ownership_is_strict_and_partial_api_denial_does_not_leak(self) -> None:
        pods = [_mock_pod("mock-llm-abc", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142")]
        payloads = _discovery_payloads(pods)

        def _get(path: str, timeout_sec: float) -> tuple[int, str]:
            if path.endswith("/pods"):
                return 200, payloads[path]
            return 403, '{"message":"must-not-leak"}'

        result = discover_k8s_inference_workloads(
            node_id="NODE-1",
            k8s_node_name="other-node",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=_get,
        )
        self.assertEqual(result.workloads, ())
        self.assertEqual(result.containers, ())

        visible = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="other-node",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=_get,
        )
        self.assertEqual(len(visible.workloads), 1)
        self.assertIn("k8s_services_list_http_403", visible.warnings)
        self.assertIn("k8s_endpoints_list_http_403", visible.warnings)
        self.assertNotIn("must-not-leak", repr(visible))

    def test_agent_derives_own_node_from_its_pod_and_scopes_workloads(self) -> None:
        agent_pod = {
            "metadata": {"name": "agent-a", "namespace": "inferbench-lab", "uid": "44444444-4444-4444-4444-444444444444"},
            "spec": {"nodeName": "node-a", "containers": [{"name": "agent", "image": "inferbench-agent:dev", "ports": [{"containerPort": 8810}]}]},
            "status": {"phase": "Running", "podIP": "10.0.0.10"},
        }
        vllm_a = _vllm_pod()
        vllm_a["spec"]["nodeName"] = "node-a"
        vllm_b = _vllm_pod()
        vllm_b["metadata"]["name"] = "vllm-b"
        vllm_b["metadata"]["uid"] = "55555555-5555-5555-5555-555555555555"
        vllm_b["spec"]["nodeName"] = "node-b"
        vllm_b["status"]["podIP"] = "10.244.1.51"
        pods = [agent_pod, vllm_a, vllm_b]
        getter, _calls = self._getter(_discovery_payloads(pods))
        result = discover_k8s_inference_workloads(
            node_id="NODE-0",
            agent_pod_name="agent-a",
            agent_pod_ip="10.0.0.10",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        self.assertEqual([w.container.k8s_pod_name for w in result.workloads], ["vllm-0"])
        self.assertEqual(result.summary["pods_claimed"], 2)

    def test_collect_node_topology_probes_pod_ips_and_uses_pod_scoped_ids(self) -> None:
        pods = [
            _mock_pod("mock-llm-a", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142"),
            _mock_pod("mock-llm-b", uid="22222222-2222-2222-2222-222222222222", pod_ip="10.244.0.143"),
        ]
        payloads = _discovery_payloads(pods)

        def _api_get(path: str, timeout_sec: float) -> tuple[int, str]:
            return 200, payloads[path]

        probed_urls: list[str] = []

        def _http_get(url: str, timeout_sec: float) -> tuple[int, str]:
            probed_urls.append(url)
            if url.endswith("/v1/models"):
                return 200, json.dumps({"data": [{"id": "mock-model"}]})
            if url.endswith("/health"):
                return 200, "{}"
            if url.endswith("/metrics"):
                return 200, "sglang:num_running_reqs 0\nsglang:num_queue_reqs 0\n"
            raise ConnectionRefusedError(url)

        with tempfile.TemporaryDirectory() as td:
            snap = collect_node_topology(
                node_id="NODE-0",
                host_ip="10.244.0.134",
                process_entries=[],
                k8s_api_get=_api_get,
                http_get=_http_get,
                fs_root=Path(td),
                env={
                    "KUBERNETES_SERVICE_HOST": "10.96.0.1",
                    "KUBERNETES_SERVICE_PORT": "443",
                    "NODE_NAME": "desktop-control-plane",
                    "POD_NAMESPACE": "inferbench-lab",
                },
            )

        self.assertTrue(snap.k8s.in_kubernetes)
        self.assertEqual(len(snap.containers), 2)
        self.assertEqual(len(snap.services), 2)
        self.assertEqual(len({s.instance_id for s in snap.services}), 2)
        for svc in snap.services:
            self.assertEqual(svc.engine, "mock")
            self.assertEqual(svc.role, "unified")
            self.assertEqual(svc.models, ("mock-model",))
            self.assertEqual(svc.health_status, "healthy")
            self.assertTrue(svc.k8s_pod_name.startswith("mock-llm-"))
            api_eps = [ep for ep in svc.endpoints if ep.is_loadgen_target]
            self.assertEqual(len(api_eps), 1)
            self.assertTrue(api_eps[0].url.startswith("http://10.244.0.14"))
            self.assertTrue(any(ep.is_metrics_target and ep.metrics_format == "sglang" for ep in svc.endpoints))
        self.assertTrue(any(url.startswith("http://10.244.0.142:30000") for url in probed_urls))
        self.assertTrue(any(url.startswith("http://10.244.0.143:30000") for url in probed_urls))

    def test_nodeport_mapping_is_written_for_unambiguous_service_port(self) -> None:
        pod = _mock_pod("mock-llm-abc", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142")
        pod["spec"]["containers"][0]["ports"][0]["name"] = "http"
        payloads = _discovery_payloads([pod])
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [
                    {"name": "http", "port": 80, "targetPort": "http", "nodePort": 31000}
                ]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        getter, _calls = self._getter(payloads)
        result = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        self.assertEqual(len(result.workloads), 1)
        container = result.workloads[0].container
        self.assertEqual(container.ext["k8s"]["node_ports"], {"30000": 31000})

    def test_nodeport_mapping_is_skipped_when_shared_or_conflicting(self) -> None:
        pods = [
            _mock_pod("mock-llm-a", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142"),
            _mock_pod("mock-llm-b", uid="22222222-2222-2222-2222-222222222222", pod_ip="10.244.0.143"),
        ]
        payloads = _discovery_payloads(pods)
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        endpoints = json.loads(payloads["/api/v1/namespaces/inferbench-lab/endpoints"])
        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [{"port": 30000, "targetPort": 30000, "nodePort": 31000}]
        for item in endpoints["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["subsets"][0]["addresses"] = [{"ip": "10.244.0.142"}, {"ip": "10.244.0.143"}]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        payloads["/api/v1/namespaces/inferbench-lab/endpoints"] = json.dumps(endpoints)
        getter, _calls = self._getter(payloads)
        shared = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        self.assertEqual(len(shared.workloads), 2)
        for workload in shared.workloads:
            self.assertNotIn("node_ports", workload.container.ext["k8s"])

        # One pod, one container port, two services exposing different NodePorts:
        # attribution is ambiguous and must not be written.
        single = [_mock_pod("mock-llm-abc", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142")]
        payloads = _discovery_payloads(single)
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        services["items"] = [
            {
                "metadata": {"name": "mock-llm-a", "namespace": "inferbench-lab"},
                "spec": {
                    "selector": {"app": "mock-llm"},
                    "ports": [{"port": 30000, "targetPort": 30000, "nodePort": 31000}],
                },
            },
            {
                "metadata": {"name": "mock-llm-b", "namespace": "inferbench-lab"},
                "spec": {
                    "selector": {"app": "mock-llm"},
                    "ports": [{"port": 30000, "targetPort": 30000, "nodePort": 31001}],
                },
            },
        ]
        endpoints = json.loads(payloads["/api/v1/namespaces/inferbench-lab/endpoints"])
        endpoints["items"] = [
            {
                "metadata": {"name": name, "namespace": "inferbench-lab"},
                "subsets": [{"addresses": [{"ip": "10.244.0.142"}], "ports": [{"port": 30000}]}],
            }
            for name in ("mock-llm-a", "mock-llm-b")
        ]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        payloads["/api/v1/namespaces/inferbench-lab/endpoints"] = json.dumps(endpoints)
        getter, _calls = self._getter(payloads)
        conflicting = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        self.assertEqual(len(conflicting.workloads), 1)
        self.assertNotIn("node_ports", conflicting.workloads[0].container.ext["k8s"])

    def test_collect_node_topology_falls_back_to_nodeport_when_pod_ip_unreachable(self) -> None:
        pods = [_mock_pod("mock-llm-abc", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142")]
        payloads = _discovery_payloads(pods)
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [{"port": 30000, "targetPort": 30000, "nodePort": 31000}]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        probed_urls: list[str] = []

        def _api_get(path: str, timeout_sec: float) -> tuple[int, str]:
            return 200, payloads[path]

        def _http_get(url: str, timeout_sec: float) -> tuple[int, str]:
            probed_urls.append(url)
            if ":31000/" in url:
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "mock-model"}]})
                if url.endswith("/health"):
                    return 200, "{}"
                if url.endswith("/metrics"):
                    return 200, "sglang:num_running_reqs 0\nsglang:num_queue_reqs 0\n"
            raise ConnectionRefusedError(url)

        with tempfile.TemporaryDirectory() as td:
            snap = collect_node_topology(
                node_id="NODE-0",
                host_ip="10.244.0.134",
                process_entries=[],
                k8s_api_get=_api_get,
                http_get=_http_get,
                fs_root=Path(td),
                env={
                    "KUBERNETES_SERVICE_HOST": "10.96.0.1",
                    "KUBERNETES_SERVICE_PORT": "443",
                    "NODE_NAME": "desktop-control-plane",
                    "POD_NAMESPACE": "inferbench-lab",
                },
            )

        self.assertEqual(len(snap.services), 1)
        svc = snap.services[0]
        self.assertEqual(svc.container_id, snap.containers[0].container_id)
        self.assertEqual(snap.containers[0].ext["k8s"]["node_ports"], {"30000": 31000})
        api_eps = [ep for ep in svc.endpoints if ep.kind == "openai_api"]
        self.assertEqual(len(api_eps), 1)
        self.assertEqual(api_eps[0].url, "http://10.244.0.134:31000")
        metrics_eps = [ep for ep in svc.endpoints if ep.is_metrics_target]
        self.assertEqual(len(metrics_eps), 1)
        self.assertEqual(metrics_eps[0].url, "http://10.244.0.134:31000/metrics")
        pod_probe = probed_urls.index("http://10.244.0.142:30000/v1/models")
        nodeport_probe = probed_urls.index("http://10.244.0.134:31000/v1/models")
        self.assertLess(pod_probe, nodeport_probe)

    def test_sgl_router_container_is_discovered_without_sglang_args(self) -> None:
        pod = {
            "metadata": {
                "name": "sgl-router-0",
                "namespace": "inferbench-lab",
                "uid": "66666666-6666-6666-6666-666666666666",
                "labels": {"app": "sgl-router"},
            },
            "spec": {
                "nodeName": "gpu-node-1",
                "containers": [
                    {
                        "name": "sgl-router",
                        "image": "<registry>/sgl-router:<verified-tag>",
                        "args": [
                            "--host",
                            "0.0.0.0",
                            "--port",
                            "8000",
                            "--worker-urls",
                            "http://127.0.0.1:8001",
                        ],
                        "ports": [{"containerPort": 8000}, {"containerPort": 29000}],
                    }
                ],
            },
            "status": {"phase": "Running", "podIP": "10.244.2.60"},
        }
        payloads = {
            "/api/v1/namespaces/inferbench-lab/pods": json.dumps({"items": [pod]}),
            "/api/v1/namespaces/inferbench-lab/services": json.dumps({"items": []}),
            "/api/v1/namespaces/inferbench-lab/endpoints": json.dumps({"items": []}),
        }
        getter, _calls = self._getter(payloads)
        result = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        self.assertEqual(len(result.workloads), 1)
        workload = result.workloads[0]
        self.assertEqual(workload.primary_port, 8000)
        self.assertEqual(workload.extra_ports, (29000,))
        self.assertEqual(workload.engine_hint, "sglang_router")
        self.assertEqual(workload.role_hint, "router")

    def test_multi_namespace_and_cluster_wide_403_fallback(self) -> None:
        pod_ns_b = _vllm_pod()
        pod_ns_b["metadata"]["namespace"] = "llm-prod"
        pod_ns_b["metadata"]["name"] = "vllm-prod-0"
        pod_ns_b["metadata"]["uid"] = "99999999-9999-9999-9999-999999999999"
        payloads = {
            "/api/v1/namespaces/inferbench-lab/pods": json.dumps({"items": [_mock_pod("mock-a", uid="11111111-1111-1111-1111-111111111111", pod_ip="10.244.0.142")]}),
            "/api/v1/namespaces/inferbench-lab/services": json.dumps({"items": []}),
            "/api/v1/namespaces/inferbench-lab/endpoints": json.dumps({"items": []}),
            "/api/v1/namespaces/llm-prod/pods": json.dumps({"items": [pod_ns_b]}),
            "/api/v1/namespaces/llm-prod/services": json.dumps({"items": []}),
            "/api/v1/namespaces/llm-prod/endpoints": json.dumps({"items": []}),
        }

        def _multi_get(path: str, _t: float) -> tuple[int, str]:
            if path in payloads:
                return 200, payloads[path]
            return 403, '{"message":"forbidden"}'

        res = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            watch_ports=(8000, 30000),
            api_get=_multi_get,
            env={"POD_NAMESPACE": "inferbench-lab", "INFERBENCH_K8S_NAMESPACES": "inferbench-lab,llm-prod"},
        )
        self.assertEqual(len(res.workloads), 2)
        by_pod = {w.container.k8s_pod_name: w for w in res.workloads}
        # Low-confidence `app: vllm` must NOT pollute cluster_hint (Rule D guard)
        self.assertEqual(by_pod["vllm-prod-0"].cluster_hint, "")
        self.assertEqual(by_pod["mock-a"].cluster_hint, "mock-llm")

        # Cluster-wide `*` hitting RBAC 403 falls back cleanly to own namespace
        res_fb = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            watch_ports=(8000, 30000),
            api_get=_multi_get,
            env={"POD_NAMESPACE": "inferbench-lab", "INFERBENCH_K8S_NAMESPACES": "*"},
        )
        self.assertEqual([w.container.k8s_pod_name for w in res_fb.workloads], ["mock-a"])
        self.assertIn("k8s_cluster_wide_403_fallback:inferbench-lab", res_fb.warnings)

    def test_pd_bootstrap_port_is_resolved_independently_of_serve_nodeport_fallback(self) -> None:
        proto = "http"
        pod = _mock_pod(
            "sgl-prefill-0",
            uid="77777777-7777-7777-7777-777777777777",
            pod_ip="10.244.0.142",
            labels={"inferbench.io/engine": "sglang", "inferbench.io/role": "prefill"},
        )
        pod["spec"]["containers"][0]["args"] = [
            "--model-path",
            "DeepSeek-V4-Flash",
            "--port",
            "30000",
            "--disaggregation-mode",
            "prefill",
            "--disaggregation-bootstrap-port",
            "8998",
        ]
        pod["spec"]["containers"][0]["ports"] = [
            {"name": "http", "containerPort": 30000, "protocol": "TCP"},
            {"name": "bootstrap", "containerPort": 8998, "protocol": "TCP"},
        ]

        payloads = _discovery_payloads([pod])
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [{"name": "http", "port": 30000, "targetPort": 30000, "nodePort": 31000}]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)

        def _http_get(url: str, _timeout: float) -> tuple[int, str]:
            if ":31000/" in url:
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "DeepSeek-V4-Flash"}]})
                if url.endswith("/health"):
                    return 200, "{}"
                if url.endswith("/metrics"):
                    return 200, "sglang:num_running_reqs 0\n"
            raise ConnectionRefusedError(url)

        with tempfile.TemporaryDirectory() as td:
            snap = collect_node_topology(
                node_id="NODE-0",
                host_ip="10.244.0.134",
                process_entries=[],
                k8s_api_get=lambda path, _t: (200, payloads[path]),
                http_get=_http_get,
                fs_root=Path(td),
                env={
                    "KUBERNETES_SERVICE_HOST": "10.96.0.1",
                    "KUBERNETES_SERVICE_PORT": "443",
                    "NODE_NAME": "desktop-control-plane",
                    "POD_NAMESPACE": "inferbench-lab",
                },
            )
        self.assertEqual(len(snap.services), 1)
        svc = snap.services[0]
        api_ep = next(ep for ep in svc.endpoints if ep.kind == "openai_api")
        self.assertEqual(api_ep.url, f"{proto}://10.244.0.134:31000")
        boot_ep = next(ep for ep in svc.endpoints if ep.kind == "bootstrap")
        self.assertEqual(boot_ep.url, f"{proto}://10.244.0.142:8998")
        self.assertEqual(boot_ep.port, 8998)
        self.assertFalse(boot_ep.reachable)

        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [
                    {"name": "http", "port": 30000, "targetPort": 30000, "nodePort": 31000},
                    {"name": "bootstrap", "port": 8998, "targetPort": 8998, "nodePort": 31998, "protocol": "TCP"},
                ]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        endpoints = json.loads(payloads["/api/v1/namespaces/inferbench-lab/endpoints"])
        for item in endpoints["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["subsets"][0]["ports"] = [{"port": 30000}, {"port": 8998}]
        payloads["/api/v1/namespaces/inferbench-lab/endpoints"] = json.dumps(endpoints)

        def _http_get_with_server_info(url: str, timeout: float) -> tuple[int, str]:
            if ":31000/server_info" in url:
                return 200, json.dumps({"disaggregation_mode": "prefill", "disaggregation_bootstrap_port": 8998})
            return _http_get(url, timeout)

        with tempfile.TemporaryDirectory() as td:
            snap2 = collect_node_topology(
                node_id="NODE-0",
                host_ip="10.244.0.134",
                process_entries=[],
                k8s_api_get=lambda path, _t: (200, payloads[path]),
                http_get=_http_get_with_server_info,
                fs_root=Path(td),
                env={
                    "KUBERNETES_SERVICE_HOST": "10.96.0.1",
                    "KUBERNETES_SERVICE_PORT": "443",
                    "NODE_NAME": "desktop-control-plane",
                    "POD_NAMESPACE": "inferbench-lab",
                },
            )
        boot_ep2 = next(ep for ep in snap2.services[0].endpoints if ep.kind == "bootstrap")
        self.assertEqual(boot_ep2.url, f"{proto}://10.244.0.134:31998")
        self.assertEqual(boot_ep2.port, 31998)
        self.assertTrue(boot_ep2.reachable)

    def test_non_tcp_service_and_container_ports_are_filtered_out(self) -> None:
        pod = _mock_pod("mock-llm-udp", uid="88888888-8888-8888-8888-888888888888", pod_ip="10.244.0.142")
        pod["spec"]["containers"][0]["ports"] = [
            {"name": "gossip-udp", "containerPort": 30000, "hostPort": 39999, "protocol": "UDP"},
            {"name": "http-tcp", "containerPort": 30000, "hostPort": 30080, "protocol": "TCP"},
            {"name": "telemetry-udp", "containerPort": 9105, "protocol": "UDP"},
        ]
        payloads = _discovery_payloads([pod])
        services = json.loads(payloads["/api/v1/namespaces/inferbench-lab/services"])
        for item in services["items"]:
            if item["metadata"]["name"] == "mock-llm":
                item["spec"]["ports"] = [
                    {"name": "udp-port", "port": 30000, "targetPort": 30000, "nodePort": 31999, "protocol": "UDP"},
                    {"name": "tcp-port", "port": 30000, "targetPort": "http-tcp", "nodePort": 31000, "protocol": "TCP"},
                ]
        payloads["/api/v1/namespaces/inferbench-lab/services"] = json.dumps(services)
        getter, _calls = self._getter(payloads)
        res = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(30000,),
            api_get=getter,
        )
        self.assertEqual(len(res.workloads), 1)
        workload = res.workloads[0]
        self.assertEqual(workload.primary_port, 30000)
        self.assertEqual(workload.extra_ports, ())
        self.assertEqual(workload.container.ext["k8s"]["node_ports"], {"30000": 31000})


    def test_k8s_discovery_extracts_memory_limits_shm_and_oomkilled(self) -> None:
        pod_limited = _vllm_pod()
        pod_limited["metadata"]["name"] = "vllm-limited-0"
        pod_limited["metadata"]["uid"] = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        pod_limited["spec"]["volumes"] = [
            {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "32Gi"}},
        ]
        pod_limited["spec"]["containers"][0]["resources"] = {
            "requests": {"memory": "96Gi", "hygon.com/dcu": "4"},
            "limits": {"memory": "128Gi", "hygon.com/dcu": "4"},
        }
        pod_limited["spec"]["containers"][0]["volumeMounts"] = [
            {"name": "dshm", "mountPath": "/dev/shm"},
        ]
        pod_limited["status"]["qosClass"] = "Burstable"
        pod_limited["status"]["containerStatuses"] = [
            {
                "name": "vllm",
                "restartCount": 2,
                "state": {"running": {"startedAt": "2026-12-30T10:20:00Z"}},
                "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}},
            }
        ]

        pod_unbounded = _vllm_pod()
        pod_unbounded["metadata"]["name"] = "vllm-unbounded-0"
        pod_unbounded["metadata"]["uid"] = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        pod_unbounded["spec"]["volumes"] = [
            {"name": "shm", "emptyDir": {"medium": "Memory"}},
        ]
        pod_unbounded["spec"]["containers"][0]["volumeMounts"] = [
            {"name": "shm", "mountPath": "/dev/shm/"},
        ]
        pod_unbounded["status"]["qosClass"] = "BestEffort"

        getter, _calls = self._getter(_discovery_payloads([pod_limited, pod_unbounded]))
        res = discover_k8s_inference_workloads(
            node_id="NODE-0",
            k8s_node_name="gpu-node-1",
            namespace="inferbench-lab",
            watch_ports=(8000, 30000),
            api_get=getter,
        )
        by_pod = {w.container.k8s_pod_name: w.container for w in res.workloads}

        lim_k8s = by_pod["vllm-limited-0"].ext["k8s"]
        self.assertEqual(lim_k8s["qos_class"], "Burstable")
        self.assertEqual(lim_k8s["memory_request"], "96Gi")
        self.assertEqual(lim_k8s["memory_limit"], "128Gi")
        self.assertEqual(lim_k8s["shm_size_limit"], "32Gi")
        self.assertEqual(lim_k8s["last_terminated_reason"], "OOMKilled")
        self.assertEqual(lim_k8s["last_terminated_exit_code"], 137)
        self.assertEqual(by_pod["vllm-limited-0"].restart_count, 2)

        unb_k8s = by_pod["vllm-unbounded-0"].ext["k8s"]
        self.assertEqual(unb_k8s["qos_class"], "BestEffort")
        self.assertEqual(unb_k8s["memory_request"], "")
        self.assertEqual(unb_k8s["memory_limit"], "")
        self.assertEqual(unb_k8s["shm_size_limit"], "unbounded")
        self.assertNotIn("last_terminated_reason", unb_k8s)



if __name__ == "__main__":
    unittest.main()
