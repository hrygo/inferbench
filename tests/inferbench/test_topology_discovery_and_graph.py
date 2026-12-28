"""Comprehensive tests for node env/K8s/container discovery, PD/DP inference probing,
mutable topology persistence, global cluster stitching, registrar sync, and API routes.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.env_topology import (
    expand_numa_ranges,
    filter_safe_env,
    parse_cgroup_container_id,
    probe_hardware_fabric,
    probe_k8s_and_containers,
)
from inferbench.adapters.collectors.hygon import HygonCollector
from inferbench.adapters.collectors.inference_discovery import (
    analyze_inference_process,
    collect_node_topology,
)
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain.topology import (
    K8sContext,
    NodeTopologySnapshot,
    canonical_topology_fingerprint,
)
from inferbench.interfaces.agent_api.app import NodeAgentService, create_agent_fastapi_app
from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.runner import CommandResult


class _FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], str] | None = None) -> None:
        self._responses = responses or {}

    def run(self, argv: Any, *, timeout_sec: float = 5.0, **_: Any) -> CommandResult:
        key = tuple(str(x) for x in argv)
        if key in self._responses:
            return CommandResult(argv=key, returncode=0, stdout=self._responses[key], stderr="")
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


class TestEnvTopologyProbing(unittest.TestCase):
    def test_expand_numa_and_cgroup_parsing(self) -> None:
        self.assertEqual(expand_numa_ranges("0-1,4,6-7"), (0, 1, 4, 6, 7))
        rt, cid = parse_cgroup_container_id(
            "0::/kubepods.slice/kubepods-besteffort.slice/cri-containerd-abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890.scope"
        )
        self.assertEqual((rt, cid), ("containerd", "abcdef123456"))
        rt2, cid2 = parse_cgroup_container_id("12:pids:/docker/0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
        self.assertEqual((rt2, cid2), ("docker", "0123456789ab"))

    def test_filter_safe_env_redacts_secrets(self) -> None:
        raw = {
            "CUDA_VISIBLE_DEVICES": "0,1,2,3",
            "SGLANG_DP_SIZE": "2",
            "MINDIE_ROLE": "prefill",
            "OPENAI_API_KEY": "sk-secret",
            "HF_TOKEN": "hf_secret",
            "CLUSTER_AUTH_SECRET": "nope",
            "SGLANG_API_KEY": "nope2",
            "PATH": "/usr/bin",
        }
        filtered = filter_safe_env(raw)
        self.assertEqual(
            filtered,
            {"CUDA_VISIBLE_DEVICES": "0,1,2,3", "SGLANG_DP_SIZE": "2", "MINDIE_ROLE": "prefill"},
        )

    def test_hardware_fabric_and_crictl_k8s_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sys/devices/system/node").mkdir(parents=True)
            (root / "sys/devices/system/node/online").write_text("0-1\n", encoding="utf-8")
            (root / "sys/class/infiniband/mlx5_0").mkdir(parents=True)
            (root / "sys/class/infiniband/mlx5_1").mkdir(parents=True)
            (root / "run/containerd").mkdir(parents=True)
            (root / "run/containerd/containerd.sock").write_text("", encoding="utf-8")

            cid = "a" * 64
            crictl_ps = json.dumps(
                {
                    "containers": [
                        {
                            "id": cid,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "sglang-prefill", "attempt": 1},
                            "image": {"image": "lmsysorg/sglang:v0.4.6"},
                            "labels": {
                                "io.kubernetes.pod.namespace": "llm-prod",
                                "io.kubernetes.pod.name": "ds-r1-prefill-0",
                                "io.kubernetes.pod.uid": "uid-1",
                                "leaderworkerset.sigs.k8s.io/name": "deepseek-r1-pd",
                                "secret.example/label": "must-not-leak",
                            },
                            "annotations": {
                                "io.kubernetes.cri.sandbox-port-mappings": json.dumps(
                                    {
                                        "portMappings": [
                                            {
                                                "containerPort": 8000,
                                                "hostPort": 30080,
                                                "protocol": "TCP",
                                            }
                                        ]
                                    }
                                ),
                                "secret.example/annotation": "must-not-leak",
                            },
                        }
                    ]
                }
            )
            crictl_insp = json.dumps(
                {
                    "info": {
                        "pid": 4321,
                        "runtimeSpec": {
                            "process": {
                                "env": [
                                    "ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7",
                                    "SGLANG_API_KEY=must-not-leak",
                                ]
                            },
                            "linux": {
                                "devices": [{"path": "/dev/davinci0"}, {"path": "/dev/davinci1"}],
                                "namespaces": [{"type": "pid"}],
                            },
                        },
                    },
                    "status": {
                        "startedAt": "2026-12-22T01:00:00Z",
                        "annotations": {
                            "cni.projectcalico.org/podIP": "10.244.1.10/32",
                            "secret.example/status": "must-not-leak",
                        },
                    },
                }
            )
            runner = _FakeRunner(
                {
                    ("npu-smi", "info", "-t", "topo"): "HCCS link ok",
                    ("crictl", "ps", "-o", "json"): crictl_ps,
                    ("crictl", "inspect", cid): crictl_insp,
                }
            )
            fabric, _ = probe_hardware_fabric(
                vendor="ascend",
                arch="aarch64",
                card_model="910B3",
                card_count=8,
                hbm_per_card_gib=64.0,
                host_ip="10.0.0.10",
                runner=runner,
                fs_root=root,
            )
            self.assertEqual(fabric.numa_nodes, (0, 1))
            self.assertEqual(fabric.interconnect, "hccs")
            self.assertEqual(fabric.rdma_interfaces, ("mlx5_0", "mlx5_1"))
            self.assertEqual(len(fabric.devices), 8)

            k8s_ctx, containers, _ = probe_k8s_and_containers(
                runner=runner,
                fs_root=root,
                env={"NODE_NAME": "k8s-npu-01", "K8S_CLUSTER_NAME": "prod-a"},
            )
            self.assertTrue(k8s_ctx.in_kubernetes)
            self.assertEqual(k8s_ctx.runtime_name, "containerd")
            self.assertEqual(len(containers), 1)
            c = containers[0]
            self.assertEqual(c.k8s_namespace, "llm-prod")
            self.assertEqual(c.k8s_workload_kind, "LeaderWorkerSet")
            self.assertEqual(c.k8s_pod_ip, "10.244.1.10")
            self.assertEqual(c.allocated_devices, ("/dev/davinci0", "/dev/davinci1"))
            self.assertEqual(
                c.ports,
                ({"container_port": 8000, "host_port": 30080, "protocol": "tcp"},),
            )
            self.assertNotIn("SGLANG_API_KEY", c.ext.get("env", {}))
            self.assertNotIn("must-not-leak", json.dumps(c.to_dict()))
            self.assertNotIn("secret.example", c.labels)
            self.assertNotIn("secret.example", c.annotations)


class TestInferenceDiscoveryAndEndpoints(unittest.TestCase):
    def test_sglang_pd_dp_and_router_and_vllm_kv_parsing(self) -> None:
        sgl_p = analyze_inference_process(
            node_id="n1",
            host_ip="10.0.0.11",
            port=30000,
            pid=101,
            process_name="python3",
            raw_cmdline=[
                "python3", "-m", "sglang.launch_server",
                "--model-path", "/models/DeepSeek-R1",
                "--tp-size", "8", "--dp-size", "2", "--dp-rank", "0",
                "--disaggregation-mode", "prefill",
                "--disaggregation-bootstrap-port", "8998",
                "--disaggregation-transfer-backend", "mooncake",
                "--api-key", "supersecret",
            ],
        )
        self.assertEqual(sgl_p.engine, "sglang")
        self.assertEqual(sgl_p.role, "prefill")
        self.assertEqual(sgl_p.deployment_pattern, "pd_dp_disaggregated")
        self.assertEqual(sgl_p.parallelism.bootstrap_port, 8998)
        self.assertEqual(sgl_p.parallelism.disaggregation_transfer_backend, "mooncake")
        self.assertNotIn("supersecret", json.dumps(sgl_p.to_dict()))

        router = analyze_inference_process(
            node_id="n0",
            host_ip="10.0.0.10",
            port=8000,
            pid=100,
            process_name="sglang-router",
            raw_cmdline=[
                "python3", "-m", "sglang_router.launch_router",
                "--pd-disaggregation",
                "--prefill", "http://10.0.0.11:30000", "8998",
                "--decode", "http://10.0.0.12:30000",
                "--prometheus-port", "29000",
            ],
        )
        self.assertEqual(router.role, "router")
        self.assertIn("prefill:http://10.0.0.11:30000#8998", router.upstream_targets)
        self.assertIn("decode:http://10.0.0.12:30000", router.upstream_targets)
        self.assertIn(29000, router.listen_ports)

        vllm_d = analyze_inference_process(
            node_id="n2",
            host_ip="10.0.0.12",
            port=8000,
            pid=202,
            process_name="vllm",
            raw_cmdline=[
                "vllm", "serve", "/models/Qwen3-235B",
                "--tensor-parallel-size", "4",
                "--data-parallel-size", "2",
                "--data-parallel-rank", "1",
                "--data-parallel-address", "10.0.0.12",
                "--data-parallel-rpc-port", "13345",
                "--kv-transfer-config",
                json.dumps({"kv_connector": "NixlConnector", "kv_role": "kv_consumer"}),
            ],
        )
        self.assertEqual(vllm_d.engine, "vllm")
        self.assertEqual(vllm_d.role, "decode")
        self.assertEqual(vllm_d.parallelism.disaggregation_transfer_backend, "nixl")
        self.assertEqual(vllm_d.parallelism.dist_init_addr, "10.0.0.12:13345")

        mindie = analyze_inference_process(
            node_id="n3",
            host_ip="10.0.0.13",
            port=1025,
            pid=303,
            process_name="mindie-motor-coordinator",
            raw_cmdline=["mindie-motor-coordinator", "--port", "1025"],
        )
        self.assertEqual(mindie.engine, "mindie")
        self.assertEqual(mindie.role, "coordinator")
        self.assertEqual(mindie.parallelism.disaggregation_transfer_backend, "ascend")

    def test_collect_node_topology_probes_http_and_ignores_volatile_timing(self) -> None:
        http_responses = {
            "http://127.0.0.1:30000/v1/models": (200, json.dumps({"data": [{"id": "DeepSeek-R1"}]})),
            "http://127.0.0.1:30000/health": (200, "{}"),
            "http://127.0.0.1:30000/get_server_info": (200, json.dumps({"version": "0.4.6", "dp_size": 2, "tp_size": 8})),
            "http://127.0.0.1:30000/metrics": (200, "# HELP sglang:num_running_reqs r\nsglang:num_running_reqs 4\n"),
        }

        def fake_get(url: str, _timeout: float) -> tuple[int, str]:
            if url in http_responses:
                return http_responses[url]
            raise ConnectionRefusedError(url)

        entries = [
            (
                30000,
                555,
                "python3",
                ["python3", "-m", "sglang.launch_server", "--disaggregation-mode", "prefill", "--dp-size", "2"],
            )
        ]
        s1 = collect_node_topology(
            node_id="HG-01",
            host_ip="10.0.0.1",
            process_entries=entries,
            http_get=fake_get,
            fs_root=Path("/nonexistent-fs-root"),
        )
        s2 = collect_node_topology(
            node_id="HG-01",
            host_ip="10.0.0.1",
            process_entries=entries,
            http_get=fake_get,
            fs_root=Path("/nonexistent-fs-root"),
        )
        self.assertEqual(s1.fingerprint, s2.fingerprint)
        self.assertEqual(canonical_topology_fingerprint(s1.to_dict()), canonical_topology_fingerprint(s2.to_dict()))
        svc = s1.services[0]
        self.assertEqual(svc.engine_version, "0.4.6")
        self.assertEqual(svc.models, ("DeepSeek-R1",))
        self.assertTrue(any(ep.is_loadgen_target for ep in svc.endpoints))
        self.assertTrue(any(ep.is_metrics_target and ep.metrics_format == "sglang" for ep in svc.endpoints))


class TestControlPlaneTopologyAndApi(unittest.TestCase):
    def test_5node_pd_dp_stitching_drift_events_and_fastapi_routes(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_topo_1")
            for idx, nid in enumerate(("R-01", "P-01", "P-02", "D-01", "D-02", "V-01", "V-02")):
                svc.register_node(
                    {"node_id": nid, "host_ip": f"10.10.0.{10 + idx}", "vendor": "hygon", "arch": "x86_64", "card_count": 8}
                )

            def _mk_snap(nid: str, ip: str, services: list[dict[str, Any]], containers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
                return NodeTopologySnapshot(
                    node_id=nid,
                    host_ip=ip,
                    k8s=K8sContext(in_kubernetes=True, runtime_name="containerd"),
                    containers=(),
                    services=(),
                ).to_dict() | {"services": services, "containers": containers or []}

            def _ep(kind: str, url: str, port: int, *, lg: bool = False, met: bool = False, fmt: str = "") -> dict[str, Any]:
                return {
                    "endpoint_id": f"{kind}:{port}",
                    "kind": kind,
                    "url": url,
                    "port": port,
                    "reachable": True,
                    "is_loadgen_target": lg,
                    "is_metrics_target": met,
                    "metrics_format": fmt,
                }

            # 5-node PD+DP disaggregated SGLang cluster
            r_res = svc.ingest_node_topology(
                "R-01",
                _mk_snap(
                    "R-01",
                    "10.10.0.10",
                    [{
                        "instance_id": "R-01:sglang_router:8000", "node_id": "R-01", "engine": "sglang_router", "role": "router",
                        "models": ["DeepSeek-R1"], "listen_ports": [8000], "k8s_namespace": "llm", "cluster_hint": "ds-r1-pd",
                        "upstream_targets": [
                            "prefill:http://10.10.0.11:30000#8998",
                            "prefill:http://10.10.0.12:30000#8998",
                            "decode:http://10.10.0.13:30000",
                            "decode:http://10.10.0.14:30000",
                        ],
                        "endpoints": [_ep("openai_api", "http://10.10.0.10:8000", 8000, lg=True), _ep("metrics", "http://10.10.0.10:29000/metrics", 29000, met=True, fmt="router")],
                        "health_status": "healthy",
                    }],
                ),
            )
            self.assertTrue(r_res["changed"])
            # Idempotent re-ingest must NOT bump revision
            r_dup = svc.ingest_node_topology("R-01", _mk_snap(
                "R-01", "10.10.0.10",
                [{
                    "instance_id": "R-01:sglang_router:8000", "node_id": "R-01", "engine": "sglang_router", "role": "router",
                    "models": ["DeepSeek-R1"], "listen_ports": [8000], "k8s_namespace": "llm", "cluster_hint": "ds-r1-pd",
                    "upstream_targets": [
                        "prefill:http://10.10.0.11:30000#8998",
                        "prefill:http://10.10.0.12:30000#8998",
                        "decode:http://10.10.0.13:30000",
                        "decode:http://10.10.0.14:30000",
                    ],
                    "endpoints": [_ep("openai_api", "http://10.10.0.10:8000", 8000, lg=True), _ep("metrics", "http://10.10.0.10:29000/metrics", 29000, met=True, fmt="router")],
                    "health_status": "healthy",
                }],
            ))
            self.assertFalse(r_dup["changed"])
            self.assertEqual(r_dup["revision_no"], 1)

            for nid, ip, role, rank in (
                ("P-01", "10.10.0.11", "prefill", 0),
                ("P-02", "10.10.0.12", "prefill", 1),
                ("D-01", "10.10.0.13", "decode", 0),
                ("D-02", "10.10.0.14", "decode", 1),
            ):
                svc.ingest_node_topology(
                    nid,
                    _mk_snap(
                        nid,
                        ip,
                        [{
                            "instance_id": f"{nid}:sglang:30000", "node_id": nid, "engine": "sglang", "role": role,
                            "models": ["DeepSeek-R1"], "listen_ports": [30000], "k8s_namespace": "llm", "cluster_hint": "ds-r1-pd",
                            "parallelism": {
                                "tp_size": 8, "dp_size": 2, "dp_rank": rank,
                                "disaggregation_mode": role, "disaggregation_transfer_backend": "mooncake",
                                "bootstrap_port": 8998 if role == "prefill" else None,
                            },
                            "endpoints": [_ep("openai_api", f"http://{ip}:30000", 30000, lg=True)],
                            "health_status": "healthy",
                        }],
                    ),
                )

            # 2-node multi-node vLLM DP cluster
            for nid, ip, rank in (("V-01", "10.10.0.15", 0), ("V-02", "10.10.0.16", 1)):
                svc.ingest_node_topology(
                    nid,
                    _mk_snap(
                        nid,
                        ip,
                        [{
                            "instance_id": f"{nid}:vllm:8000", "node_id": nid, "engine": "vllm", "role": "unified",
                            "models": ["Qwen3-235B"], "listen_ports": [8000],
                            "parallelism": {"tp_size": 4, "dp_size": 2, "dp_rank": rank, "nnodes": 2, "node_rank": rank, "dist_init_addr": "10.10.0.15:29500"},
                            "endpoints": [_ep("openai_api", f"http://{ip}:8000", 8000, lg=True)],
                            "health_status": "healthy",
                        }],
                    ),
                )

            # Test drift event when P-01 changes health
            drift = svc.ingest_node_topology(
                "P-01",
                _mk_snap(
                    "P-01", "10.10.0.11",
                    [{
                        "instance_id": "P-01:sglang:30000", "node_id": "P-01", "engine": "sglang", "role": "prefill",
                        "models": ["DeepSeek-R1"], "listen_ports": [30000], "k8s_namespace": "llm", "cluster_hint": "ds-r1-pd",
                        "parallelism": {"tp_size": 8, "dp_size": 2, "dp_rank": 0, "disaggregation_mode": "prefill", "disaggregation_transfer_backend": "mooncake", "bootstrap_port": 8998},
                        "endpoints": [_ep("openai_api", "http://10.10.0.11:30000", 30000, lg=True)],
                        "health_status": "degraded",
                    }],
                ),
            )
            self.assertTrue(drift["changed"])
            self.assertEqual(drift["revision_no"], 2)

            client = TestClient(create_control_fastapi_app(svc))
            headers = {"X-Cluster-Token": "tok_topo_1"}
            g_resp = client.get("/v1/topology/global", headers=headers)
            self.assertEqual(g_resp.status_code, 200)
            g = g_resp.json()
            self.assertEqual(g["summary"]["cluster_count"], 2)
            by_arch = {c["architecture"]: c for c in g["clusters"]}
            self.assertIn("pd_dp_disaggregated", by_arch)
            self.assertIn("multi_node_dp", by_arch)
            pd_cls = by_arch["pd_dp_disaggregated"]
            rec_eps = [e for e in pd_cls["recommended_loadgen_endpoints"] if e["recommended"]]
            self.assertEqual(len(rec_eps), 1)
            self.assertEqual(rec_eps[0]["url"], "http://10.10.0.10:8000")
            self.assertTrue(any(e["kind"] == "kv_transfer" for e in g["edges"]))
            self.assertTrue(any(e["kind"] == "dp_sync" for e in g["edges"]))

            ch_resp = client.get("/v1/topology/changes", headers=headers)
            self.assertEqual(ch_resp.status_code, 200)
            self.assertTrue(any(ev["change_type"] == "service_changed" for ev in ch_resp.json()["events"]))

    def test_agent_topology_route_and_registrar_dedup_push(self) -> None:
        from fastapi.testclient import TestClient

        runner = _FakeRunner()
        agent_svc = NodeAgentService(
            node_id="HG-09",
            cluster_token="tok_a",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
            topology_collector_fn=lambda node_id, caps: {"node_id": node_id, "fingerprint": "fp1", "services": [], "containers": []},
        )
        client = TestClient(create_agent_fastapi_app(agent_svc))
        r = client.get("/v1/topology", headers={"X-Cluster-Token": "tok_a", "X-Protocol-Version": "1.0"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["fingerprint"], "fp1")

        calls: list[tuple[str, str]] = []
        fp_box = ["fp_v1"]

        def fake_req(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> tuple[int, str]:
            calls.append((method, url))
            return 200, json.dumps({"ok": True, "topology_sync_needed": False})

        reg = ControlPlaneRegistrar(
            control_url="http://127.0.0.1:8800",
            cluster_token="tok_a",
            node_id="HG-09",
            agent_port=8810,
            vendor="hygon",
            capabilities_fn=lambda: {"arch": "x86_64", "vendor": "hygon", "card_count": 8},
            topology_fn=lambda: {"node_id": "HG-09", "fingerprint": fp_box[0], "services": [], "containers": []},
            topology_push_every=1,
            request_fn=fake_req,
        )
        self.assertTrue(reg.register_once())
        topo_pushes = [u for m, u in calls if m == "POST" and u.endswith("/topology")]
        self.assertEqual(len(topo_pushes), 1)
        # Same fingerprint -> skip redundant POST
        self.assertTrue(reg.heartbeat_once())
        topo_pushes = [u for m, u in calls if m == "POST" and u.endswith("/topology")]
        self.assertEqual(len(topo_pushes), 1)
        # Changed fingerprint -> automatic re-push
        fp_box[0] = "fp_v2"
        self.assertTrue(reg.heartbeat_once())
        topo_pushes = [u for m, u in calls if m == "POST" and u.endswith("/topology")]
        self.assertEqual(len(topo_pushes), 2)

    def test_pr3_review_regressions(self) -> None:
        # 1. Multi-port single PID collapses into one instance probing serving port
        probed_urls: list[str] = []

        def fake_multi_get(url: str, _timeout: float) -> tuple[int, str]:
            probed_urls.append(url)
            if url.endswith(":30000/v1/models"):
                return 200, json.dumps({"data": [{"id": "DeepSeek-R1"}]})
            if url.endswith(":30000/health"):
                return 200, "{}"
            raise ConnectionRefusedError(url)

        entries = [
            (8998, 777, "python3", ["python3", "-m", "sglang.launch_server", "--port", "30000", "--disaggregation-mode", "prefill", "--disaggregation-bootstrap-port", "8998"]),
            (30000, 777, "python3", ["python3", "-m", "sglang.launch_server", "--port", "30000", "--disaggregation-mode", "prefill", "--disaggregation-bootstrap-port", "8998"]),
        ]
        snap = collect_node_topology(
            node_id="HG-M1",
            host_ip="10.0.0.21",
            process_entries=entries,
            http_get=fake_multi_get,
            fs_root=Path("/nonexistent-fs-root"),
        )
        self.assertEqual(len(snap.services), 1)
        self.assertEqual(snap.services[0].listen_ports, (8998, 30000))
        self.assertTrue(any(u.endswith(":30000/v1/models") for u in probed_urls))
        self.assertFalse(any(u.endswith(":8998/v1/models") for u in probed_urls))

        # 2. Non-hostNetwork K8s Pod probes and publishes k8s_pod_ip
        pod_cid = "b" * 64
        pod_ps = json.dumps({
            "containers": [{
                "id": pod_cid, "state": "CONTAINER_RUNNING",
                "metadata": {"name": "vllm-pod"}, "image": {"image": "vllm/vllm:latest"},
                "labels": {"io.kubernetes.pod.namespace": "llm", "io.kubernetes.pod.name": "vllm-0"},
            }]
        })
        pod_insp = json.dumps({
            "info": {"pid": 888, "runtimeSpec": {"linux": {"namespaces": [{"type": "network", "path": "/var/run/netns/cni"}]}}},
            "status": {"annotations": {"pod-ip": "10.244.9.5"}},
        })
        pod_runner = _FakeRunner({
            ("crictl", "ps", "-o", "json"): pod_ps,
            ("crictl", "inspect", pod_cid): pod_insp,
        })
        pod_urls: list[str] = []

        def fake_pod_get(url: str, _timeout: float) -> tuple[int, str]:
            pod_urls.append(url)
            if url == "http://10.244.9.5:8000/v1/models":
                return 200, json.dumps({"data": [{"id": "Qwen3"}]})
            raise ConnectionRefusedError(url)

        pod_snap = collect_node_topology(
            node_id="K8S-01",
            host_ip="10.0.0.30",
            runner=pod_runner,
            process_entries=[(8000, 888, "vllm", ["vllm", "serve", "Qwen3", "--port", "8000"])],
            http_get=fake_pod_get,
            fs_root=Path("/nonexistent-fs-root"),
        )
        self.assertTrue(any(u.startswith("http://10.244.9.5:8000") for u in pod_urls))
        api_eps = [ep for ep in pod_snap.services[0].endpoints if ep.is_loadgen_target]
        self.assertEqual(api_eps[0].url, "http://10.244.9.5:8000")

        # 3. Order-insensitive canonical fingerprint
        p_a = {
            "node_id": "n1",
            "containers": [{"container_id": "c1", "name": "a"}, {"container_id": "c2", "name": "b"}],
            "services": [{"instance_id": "s1", "endpoints": [{"endpoint_id": "e1"}, {"endpoint_id": "e2"}]}, {"instance_id": "s2", "endpoints": []}],
        }
        p_b = {
            "node_id": "n1",
            "containers": [{"container_id": "c2", "name": "b"}, {"container_id": "c1", "name": "a"}],
            "services": [{"instance_id": "s2", "endpoints": []}, {"instance_id": "s1", "endpoints": [{"endpoint_id": "e2"}, {"endpoint_id": "e1"}]}],
        }
        self.assertEqual(canonical_topology_fingerprint(p_a), canonical_topology_fingerprint(p_b))

        # 4. Pull-refresh loopback URL normalization + 5. Deterministic event pruning
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_norm")
            svc.register_node({"node_id": "N-LOOP", "host_ip": "10.30.0.55", "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.ingest_node_topology(
                "N-LOOP",
                {
                    "node_id": "N-LOOP",
                    "host_ip": "127.0.0.1",
                    "services": [{
                        "instance_id": "N-LOOP:sglang:30000",
                        "node_id": "N-LOOP",
                        "engine": "sglang",
                        "role": "prefill",
                        "listen_ports": [30000],
                        "parallelism": {
                            "bootstrap_port": 8998,
                            "bootstrap_host": "127.0.0.1",
                            "dist_init_addr": "127.0.0.1:29500",
                            "head_addr": "127.0.0.1",
                            "dp_size": 2,
                        },
                        "upstream_targets": [
                            "prefill:http://localhost:30000#8998",
                            "decode:http://0.0.0.0:30001",
                        ],
                        "endpoints": [
                            {"endpoint_id": "ep1", "kind": "openai_api", "url": "http://127.0.0.1:30000", "host": "127.0.0.1", "port": 30000, "is_loadgen_target": True}
                        ],
                    }],
                },
            )
            topo = svc.get_node_topology("N-LOOP")["snapshot"]
            self.assertEqual(topo["host_ip"], "10.30.0.55")
            self.assertEqual(topo["services"][0]["endpoints"][0]["url"], "http://10.30.0.55:30000")
            self.assertEqual(topo["services"][0]["parallelism"]["bootstrap_host"], "10.30.0.55")
            self.assertEqual(topo["services"][0]["parallelism"]["dist_init_addr"], "10.30.0.55:29500")
            self.assertEqual(topo["services"][0]["parallelism"]["head_addr"], "10.30.0.55")
            self.assertEqual(
                topo["services"][0]["upstream_targets"],
                [
                    "prefill:http://10.30.0.55:30000#8998",
                    "decode:http://10.30.0.55:30001",
                ],
            )

            # Two nodes using the same loopback rendezvous must remain distinct
            # after each address is rewritten to its registered node IP.
            svc.register_node(
                {
                    "node_id": "N-LOOP-2",
                    "host_ip": "10.30.0.56",
                    "vendor": "hygon",
                    "arch": "x86_64",
                    "card_count": 8,
                }
            )
            svc.ingest_node_topology(
                "N-LOOP-2",
                {
                    "node_id": "N-LOOP-2",
                    "host_ip": "127.0.0.1",
                    "services": [
                        {
                            "instance_id": "N-LOOP-2:sglang:30000",
                            "node_id": "N-LOOP-2",
                            "engine": "sglang",
                            "role": "prefill",
                            "listen_ports": [30000],
                            "parallelism": {
                                "dp_size": 2,
                                "dp_rank": 1,
                                "dist_init_addr": "127.0.0.1:29500",
                                "head_addr": "127.0.0.1",
                            },
                            "endpoints": [
                                {
                                    "endpoint_id": "ep1",
                                    "kind": "openai_api",
                                    "url": "http://127.0.0.1:30000",
                                    "host": "127.0.0.1",
                                    "port": 30000,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                },
            )
            global_topo = svc.topology.build_global_topology()
            self.assertEqual(global_topo["summary"]["cluster_count"], 2)

            # Deterministic same-second pruning (keeps highest event_id rows)
            same_ts = "2026-12-22T00:00:00+00:00"
            evs = [
                {"event_id": f"ev_{i:02d}", "ts": same_ts, "node_id": "N-LOOP", "change_type": "service_changed", "entity_id": "e", "summary": f"s{i}", "detail": {}}
                for i in range(15)
            ]
            with tempfile.TemporaryDirectory() as prune_td:
                prune_repo = ControlPlaneService(state_dir=Path(prune_td), cluster_token="tok_prune").repo
                prune_repo.append_topology_change_events(evs, keep_latest=10)
                kept = [r["event_id"] for r in prune_repo.list_topology_change_events(node_id="N-LOOP", limit=20)]
            self.assertEqual(kept, [f"ev_{i:02d}" for i in range(14, 4, -1)])

    def test_phase1_precision_nnodes_rendezvous_pd_cluster_id_and_runtime_config(self) -> None:
        # A1: Single-node WORLD_SIZE=4 must NOT be misclassified as multi-node
        single_4gpu = analyze_inference_process(
            node_id="n1",
            host_ip="203.0.113.11",
            port=30000,
            pid=101,
            process_name="python3",
            raw_cmdline=["python3", "-m", "sglang.launch_server", "--tp-size", "4", "--dp-size", "2"],
            env_vars={"WORLD_SIZE": "4"},
        )
        self.assertEqual(single_4gpu.parallelism.nnodes, 1)
        self.assertEqual(single_4gpu.deployment_pattern, "standalone")

        # A1: WORLD_SIZE=16 + LOCAL_WORLD_SIZE=8 -> nnodes=2
        two_node = analyze_inference_process(
            node_id="n1",
            host_ip="203.0.113.11",
            port=30000,
            pid=102,
            process_name="python3",
            raw_cmdline=["python3", "-m", "sglang.launch_server", "--tp-size", "8"],
            env_vars={"WORLD_SIZE": "16", "LOCAL_WORLD_SIZE": "8"},
        )
        self.assertEqual(two_node.parallelism.nnodes, 2)
        self.assertEqual(two_node.deployment_pattern, "multi_node_tp")

        # A3: Dual-IP same-port dedup + non-K8s Docker bridge container discovery
        docker_id = "c" * 64
        docker_ps = json.dumps({"ID": docker_id}) + "\n"
        docker_insp = json.dumps([
            {
                "Id": docker_id,
                "Name": "/sglang-bridge-arm",
                "Config": {
                    "Image": "lmsysorg/sglang:v0.4.6",
                    "Cmd": ["python3", "-m", "sglang.launch_server", "--model-path", "/models/DS", "--port", "30001"],
                    "Env": ["HIP_VISIBLE_DEVICES=4,5,6,7"],
                },
                "State": {"Status": "running", "Pid": 9001},
                "HostConfig": {"NetworkMode": "bridge", "Devices": []},
                "NetworkSettings": {
                    "IPAddress": "172.17.0.5",
                    "Ports": {"30001/tcp": [{"HostPort": "30001"}]},
                },
            }
        ])
        runner = _FakeRunner({
            ("docker", "ps", "--no-trunc", "--format", "{{json .}}"): docker_ps,
            ("docker", "inspect", docker_id): docker_insp,
        })
        snap = collect_node_topology(
            node_id="N-A3",
            host_ip="203.0.113.20",
            runner=runner,
            process_entries=[
                ("203.0.113.20", 30000, 501, "python3", ["python3", "-m", "sglang.launch_server", "--port", "30000"]),
                ("203.0.113.21", 30000, 502, "python3", ["python3", "-m", "sglang.launch_server", "--port", "30000"]),
            ],
            http_get=lambda url, _t: (
                (200, json.dumps({"version": "0.4.7", "enable_dp_attention": True, "schedule_policy": "lpm", "cuda_graph_max_bs": 64}))
                if url.endswith("/get_server_info")
                else (_ for _ in ()).throw(ConnectionRefusedError(url))
            ),
            fs_root=Path("/nonexistent-fs-root"),
        )
        ids = {s.instance_id for s in snap.services}
        self.assertIn("N-A3:sglang:30000:203.0.113.20", ids)
        self.assertIn("N-A3:sglang:30000:203.0.113.21", ids)
        self.assertIn(f"N-A3:{docker_id[:12]}:30001", ids)
        # A7: runtime_config extracted from /get_server_info
        s0 = next(s for s in snap.services if s.instance_id == "N-A3:sglang:30000:203.0.113.20")
        self.assertEqual(s0.runtime_config.get("enable_dp_attention"), True)
        self.assertEqual(s0.runtime_config.get("schedule_policy"), "lpm")
        self.assertEqual(s0.runtime_config.get("cuda_graph_max_bs"), 64)

        # A2 + A5: Loopback/wildcard rendezvous never merges; unhinted same-model PD emits inferred edge without union; cluster_id stays stable
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_p1")
            for nid, ip in (("N1", "127.0.0.1"), ("N2", "127.0.0.1"), ("P1", "203.0.113.31"), ("D1", "203.0.113.32")):
                svc.register_node({"node_id": nid, "host_ip": ip, "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.ingest_node_topology("N1", {
                "node_id": "N1", "host_ip": "127.0.0.1",
                "services": [{"instance_id": "N1:sglang:30000", "node_id": "N1", "engine": "sglang", "role": "unified", "models": ["M1"], "listen_ports": [30000], "parallelism": {"dist_init_addr": "0.0.0.0:29500"}}],
            })
            svc.ingest_node_topology("N2", {
                "node_id": "N2", "host_ip": "127.0.0.1",
                "services": [{"instance_id": "N2:sglang:30000", "node_id": "N2", "engine": "sglang", "role": "unified", "models": ["M1"], "listen_ports": [30000], "parallelism": {"dist_init_addr": "0.0.0.0:29500"}}],
            })
            svc.ingest_node_topology("P1", {
                "node_id": "P1", "host_ip": "203.0.113.31",
                "services": [{"instance_id": "P1:sglang:30000", "node_id": "P1", "engine": "sglang", "role": "prefill", "models": ["SharedModel"], "listen_ports": [30000], "parallelism": {"disaggregation_mode": "prefill", "disaggregation_transfer_backend": "mooncake"}}],
            })
            svc.ingest_node_topology("D1", {
                "node_id": "D1", "host_ip": "203.0.113.32",
                "services": [{"instance_id": "D1:sglang:30000", "node_id": "D1", "engine": "sglang", "role": "decode", "models": ["SharedModel"], "listen_ports": [30000], "parallelism": {"disaggregation_mode": "decode", "disaggregation_transfer_backend": "mooncake"}}],
            })
            g1 = svc.topology.build_global_topology()
            # All 4 remain separate clusters (no false union on 0.0.0.0 or unhinted PD)
            self.assertEqual(g1["summary"]["cluster_count"], 4)
            kv_edges = [e for e in g1["edges"] if e["kind"] == "kv_transfer"]
            self.assertEqual(len(kv_edges), 1)
            self.assertTrue(kv_edges[0]["inferred"])
            self.assertFalse(kv_edges[0]["verified"])
            p1_cid_before = next(c["cluster_id"] for c in g1["clusters"] if "P1" in c["node_ids"])
            self.assertRegex(p1_cid_before, r"^cls_[0-9a-f]{12}$")

            # Add an unrelated cluster and verify P1's cluster_id does NOT drift
            svc.register_node({"node_id": "N3", "host_ip": "203.0.113.33", "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.ingest_node_topology("N3", {
                "node_id": "N3", "host_ip": "203.0.113.33",
                "services": [{"instance_id": "N3:vllm:8000", "node_id": "N3", "engine": "vllm", "role": "unified", "models": ["Other"], "listen_ports": [8000]}],
            })
            g2 = svc.topology.build_global_topology()
            p1_cid_after = next(c["cluster_id"] for c in g2["clusters"] if "P1" in c["node_ids"])
            self.assertEqual(p1_cid_before, p1_cid_after)

    def test_p0_5_registrar_stores_server_normalized_fingerprint(self) -> None:
        calls: list[tuple[str, str, Any]] = []

        def fake_req(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> tuple[int, str]:
            calls.append((method, url, body))
            if method == "POST" and url.endswith("/topology"):
                return 200, json.dumps({"ok": True, "fingerprint": "fp_server_canonical", "changed": True})
            return 200, json.dumps({"ok": True, "topology_sync_needed": False})

        reg = ControlPlaneRegistrar(
            control_url="http://127.0.0.1:8800",
            cluster_token="tok_a",
            node_id="HG-09",
            agent_port=8810,
            vendor="hygon",
            capabilities_fn=lambda: {"arch": "x86_64", "vendor": "hygon", "card_count": 8},
            topology_fn=lambda: {"node_id": "HG-09", "fingerprint": "fp_local_raw", "services": [], "containers": []},
            topology_push_every=1,
            request_fn=fake_req,
        )
        self.assertTrue(reg.register_once())
        self.assertEqual(reg._last_topology_fingerprint, "fp_server_canonical")
        self.assertTrue(reg.heartbeat_once())
        hb_calls = [b for m, u, b in calls if m == "POST" and u.endswith("/heartbeat")]
        self.assertEqual(len(hb_calls), 1)
        self.assertEqual(hb_calls[0]["topology_fingerprint"], "fp_server_canonical")
        topo_calls = [u for m, u, _b in calls if m == "POST" and u.endswith("/topology")]
        self.assertEqual(len(topo_calls), 1)

    def test_p1_2_refresh_all_topologies_syncs_services_once(self) -> None:
        class _FakeProbeTransport:
            def probe_topology(self, node: Any, *, refresh: bool = True) -> dict[str, Any]:
                return {
                    "node_id": node.node_id,
                    "host_ip": node.host_ip,
                    "services": [
                        {
                            "instance_id": f"{node.node_id}:sglang:30000",
                            "node_id": node.node_id,
                            "engine": "sglang",
                            "role": "unified",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep1",
                                    "kind": "openai_api",
                                    "url": f"http://{node.host_ip}:30000",
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                }

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="tok_batch",
                transport=_FakeProbeTransport(),  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "N-1", "host_ip": "203.0.113.51", "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.register_node({"node_id": "N-2", "host_ip": "203.0.113.52", "vendor": "hygon", "arch": "x86_64", "card_count": 8})

            sync_calls = 0
            orig_sync = svc.sync_services_from_topology

            def _counted_sync() -> dict[str, Any]:
                nonlocal sync_calls
                sync_calls += 1
                return orig_sync()

            svc.sync_services_from_topology = _counted_sync  # type: ignore[method-assign]
            res = svc.refresh_all_topologies()
            self.assertEqual(len(res["refreshed"]), 2)
            self.assertTrue(all(r["ok"] and r["changed"] for r in res["refreshed"]))
            self.assertEqual(sync_calls, 1)
            self.assertIn("services_sync", res)
            self.assertEqual(res["services_sync"]["created"], 2)

    def test_audit_dual_nic_and_docker_host_port_stitching(self) -> None:
        def _ep_url(host: str, port: int) -> str:
            return f"http://{host}:{port}"

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_stitch")
            svc.register_node({"node_id": "R-01", "host_ip": "203.0.113.60", "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.register_node({"node_id": "P-NIC", "host_ip": "203.0.113.61", "vendor": "hygon", "arch": "x86_64", "card_count": 8})
            svc.register_node({"node_id": "D-DOCKER", "host_ip": "203.0.113.62", "vendor": "hygon", "arch": "x86_64", "card_count": 8})

            svc.ingest_node_topology(
                "R-01",
                {
                    "node_id": "R-01",
                    "host_ip": "203.0.113.60",
                    "services": [
                        {
                            "instance_id": "R-01:sglang_router:8000",
                            "node_id": "R-01",
                            "engine": "sglang_router",
                            "role": "router",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [8000],
                            "upstream_targets": [
                                f"prefill:{_ep_url('203.0.113.99', 30000)}",
                                f"decode:{_ep_url('203.0.113.62', 30080)}",
                            ],
                            "endpoints": [
                                {"endpoint_id": "r1", "kind": "openai_api", "url": _ep_url("203.0.113.60", 8000), "is_loadgen_target": True}
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "P-NIC",
                {
                    "node_id": "P-NIC",
                    "host_ip": "203.0.113.61",
                    "services": [
                        {
                            "instance_id": "P-NIC:sglang:30000",
                            "node_id": "P-NIC",
                            "engine": "sglang",
                            "role": "prefill",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "parallelism": {"disaggregation_mode": "prefill", "disaggregation_transfer_backend": "mooncake"},
                            "endpoints": [
                                {"endpoint_id": "p1", "kind": "openai_api", "url": _ep_url("203.0.113.99", 30000), "is_loadgen_target": True}
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "D-DOCKER",
                {
                    "node_id": "D-DOCKER",
                    "host_ip": "203.0.113.62",
                    "containers": [
                        {
                            "container_id": "ctr_decode_01",
                            "name": "sglang-decode",
                            "image": "lmsysorg/sglang:latest",
                            "runtime": "docker",
                            "status": "running",
                            "ports": [{"container_port": 8000, "host_port": 30080, "protocol": "tcp"}],
                        }
                    ],
                    "services": [
                        {
                            "instance_id": "D-DOCKER:sglang:8000",
                            "node_id": "D-DOCKER",
                            "container_id": "ctr_decode_01",
                            "engine": "sglang",
                            "role": "decode",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [8000],
                            "parallelism": {"disaggregation_mode": "decode", "disaggregation_transfer_backend": "mooncake"},
                            "endpoints": [
                                {"endpoint_id": "d1", "kind": "openai_api", "url": _ep_url("172.17.0.5", 8000), "is_loadgen_target": True}
                            ],
                        }
                    ],
                },
            )
            graph = svc.topology.build_global_topology()
            self.assertEqual(graph["summary"]["cluster_count"], 1)
            cls = graph["clusters"][0]
            self.assertEqual(cls["architecture"], "pd_disaggregated")
            self.assertEqual(set(cls["node_ids"]), {"R-01", "P-NIC", "D-DOCKER"})
            edge_kinds = {e["kind"] for e in graph["edges"]}
            self.assertIn("prefill_route", edge_kinds)
            self.assertIn("decode_route", edge_kinds)
            self.assertIn("kv_transfer", edge_kinds)

    def test_egm_r1_loopback_udp_metrics_bootstrap_and_rule_d_ordering(self) -> None:
        def _ep_url(host: str, port: int, path: str = "") -> str:
            return f"http://{host}:{port}{path}"

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_egm_r1")
            for nid, ip in (
                ("R-NEG", "203.0.113.100"),
                ("W-LOOP", "203.0.113.101"),
                ("W-UDP", "203.0.113.102"),
                ("P-BOOT-NIC", "203.0.113.103"),
                ("P-BOOT-DOC", "203.0.113.104"),
                ("R-BOOT", "203.0.113.105"),
                ("R-TRAN", "203.0.113.106"),
                ("P-HINT-1", "203.0.113.107"),
                ("P-HINT-2", "203.0.113.108"),
                ("D-UNHINT", "203.0.113.109"),
            ):
                svc.register_node({"node_id": nid, "host_ip": ip, "vendor": "hygon", "arch": "x86_64", "card_count": 8})

            # 1. Loopback endpoint URL + loopback-only Docker bind + metrics endpoint + UDP Docker port must NOT stitch
            svc.ingest_node_topology(
                "R-NEG",
                {
                    "node_id": "R-NEG",
                    "host_ip": "203.0.113.100",
                    "services": [
                        {
                            "instance_id": "R-NEG:router:8000",
                            "node_id": "R-NEG",
                            "engine": "sglang_router",
                            "role": "router",
                            "listen_ports": [8000],
                            "upstream_targets": [
                                f"prefill:{_ep_url('127.0.0.1', 30000)}",
                                f"decode:{_ep_url('203.0.113.101', 30081)}",
                                f"decode:{_ep_url('203.0.113.102', 29000)}",
                                f"decode:{_ep_url('203.0.113.102', 30082)}",
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "W-LOOP",
                {
                    "node_id": "W-LOOP",
                    "host_ip": "203.0.113.101",
                    "containers": [
                        {
                            "container_id": "ctr_loop_only",
                            "name": "loop-worker",
                            "image": "vllm:latest",
                            "runtime": "docker",
                            "status": "running",
                            "ports": [{"container_port": 8000, "host_port": 30081, "host_ip": "127.0.0.1", "protocol": "tcp"}],
                        }
                    ],
                    "services": [
                        {
                            "instance_id": "W-LOOP:sglang:8000",
                            "node_id": "W-LOOP",
                            "container_id": "ctr_loop_only",
                            "engine": "sglang",
                            "role": "unified",
                            "listen_ports": [8000, "bad-port"],
                            "endpoints": [
                                {"endpoint_id": "e_loop", "kind": "openai_api", "url": _ep_url("127.0.0.1", 30000), "is_loadgen_target": True}
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "W-UDP",
                {
                    "node_id": "W-UDP",
                    "host_ip": "203.0.113.102",
                    "containers": [
                        {
                            "container_id": "ctr_udp_only",
                            "name": "udp-worker",
                            "image": "vllm:latest",
                            "runtime": "docker",
                            "status": "running",
                            "ports": [{"container_port": 8000, "host_port": 30082, "protocol": "udp"}],
                        }
                    ],
                    "services": [
                        {
                            "instance_id": "W-UDP:sglang:8000",
                            "node_id": "W-UDP",
                            "container_id": "ctr_udp_only",
                            "engine": "sglang",
                            "role": "unified",
                            "listen_ports": [8000],
                            "endpoints": [
                                {"endpoint_id": "m_only", "kind": "metrics", "url": _ep_url("203.0.113.102", 29000, "/metrics"), "is_loadgen_target": False, "is_metrics_target": True}
                            ],
                        }
                    ],
                },
            )

            # 2. Secondary NIC + Docker host_port bootstrap_port indexing
            svc.ingest_node_topology(
                "R-BOOT",
                {
                    "node_id": "R-BOOT",
                    "host_ip": "203.0.113.105",
                    "services": [
                        {
                            "instance_id": "R-BOOT:router:8000",
                            "node_id": "R-BOOT",
                            "engine": "sglang_router",
                            "role": "router",
                            "listen_ports": [8000],
                            "upstream_targets": [
                                f"prefill:{_ep_url('203.0.113.199', 39999)}#8998",
                                f"prefill:{_ep_url('203.0.113.104', 39999)}#38998",
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "P-BOOT-NIC",
                {
                    "node_id": "P-BOOT-NIC",
                    "host_ip": "203.0.113.103",
                    "services": [
                        {
                            "instance_id": "P-BOOT-NIC:sglang:30000",
                            "node_id": "P-BOOT-NIC",
                            "engine": "sglang",
                            "role": "prefill",
                            "listen_ports": [30000],
                            "parallelism": {"bootstrap_port": 8998, "disaggregation_mode": "prefill"},
                            "endpoints": [
                                {"endpoint_id": "e_nic", "kind": "openai_api", "url": _ep_url("203.0.113.199", 30000), "is_loadgen_target": True}
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "P-BOOT-DOC",
                {
                    "node_id": "P-BOOT-DOC",
                    "host_ip": "203.0.113.104",
                    "containers": [
                        {
                            "container_id": "ctr_boot_doc",
                            "name": "boot-doc",
                            "image": "sglang:latest",
                            "runtime": "docker",
                            "status": "running",
                            "ports": [{"container_port": 8998, "host_port": 38998, "protocol": "tcp"}],
                        }
                    ],
                    "services": [
                        {
                            "instance_id": "P-BOOT-DOC:sglang:30000",
                            "node_id": "P-BOOT-DOC",
                            "container_id": "ctr_boot_doc",
                            "engine": "sglang",
                            "role": "prefill",
                            "listen_ports": [30000],
                            "parallelism": {"bootstrap_port": 8998, "disaggregation_mode": "prefill"},
                        }
                    ],
                },
            )

            # 3. Rule C before Rule D: P-HINT-2 (same hint as P-HINT-1, no router link) must NOT get transitive kv_transfer to D-UNHINT
            svc.ingest_node_topology(
                "R-TRAN",
                {
                    "node_id": "R-TRAN",
                    "host_ip": "203.0.113.106",
                    "services": [
                        {
                            "instance_id": "R-TRAN:router:8000",
                            "node_id": "R-TRAN",
                            "engine": "sglang_router",
                            "role": "router",
                            "listen_ports": [8000],
                            "upstream_targets": [
                                f"prefill:{_ep_url('203.0.113.107', 30000)}",
                                f"decode:{_ep_url('203.0.113.109', 30000)}",
                            ],
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "P-HINT-1",
                {
                    "node_id": "P-HINT-1",
                    "host_ip": "203.0.113.107",
                    "services": [
                        {
                            "instance_id": "P-HINT-1:sglang:30000",
                            "node_id": "P-HINT-1",
                            "engine": "sglang",
                            "role": "prefill",
                            "models": ["Model-A"],
                            "listen_ports": [30000],
                            "k8s_namespace": " llm ",
                            "cluster_hint": "grp-a",
                            "parallelism": {"disaggregation_mode": "prefill", "disaggregation_transfer_backend": "mooncake"},
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "P-HINT-2",
                {
                    "node_id": "P-HINT-2",
                    "host_ip": "203.0.113.108",
                    "services": [
                        {
                            "instance_id": "P-HINT-2:sglang:30000",
                            "node_id": "P-HINT-2",
                            "engine": "sglang",
                            "role": "prefill",
                            "models": ["Model-B"],
                            "listen_ports": [30000],
                            "k8s_namespace": "llm",
                            "cluster_hint": "grp-a",
                            "parallelism": {"disaggregation_mode": "prefill", "disaggregation_transfer_backend": "mooncake"},
                        }
                    ],
                },
            )
            svc.ingest_node_topology(
                "D-UNHINT",
                {
                    "node_id": "D-UNHINT",
                    "host_ip": "203.0.113.109",
                    "services": [
                        {
                            "instance_id": "D-UNHINT:sglang:30000",
                            "node_id": "D-UNHINT",
                            "engine": "sglang",
                            "role": "decode",
                            "models": ["Model-A"],
                            "listen_ports": [30000],
                            "parallelism": {"disaggregation_mode": "decode", "disaggregation_transfer_backend": "mooncake"},
                        }
                    ],
                },
            )

            graph = svc.topology.build_global_topology()
            edges = graph["edges"]

            # R-NEG must not connect to W-LOOP or W-UDP
            neg_edges = [e for e in edges if e["source_id"] == "R-NEG:router:8000"]
            self.assertEqual(neg_edges, [])

            # R-BOOT must connect to both P-BOOT-NIC (secondary NIC bootstrap) and P-BOOT-DOC (Docker host_port bootstrap)
            boot_targets = {e["target_id"] for e in edges if e["source_id"] == "R-BOOT:router:8000"}
            self.assertEqual(boot_targets, {"P-BOOT-NIC:sglang:30000", "P-BOOT-DOC:sglang:30000"})

            # P-HINT-1 -> D-UNHINT has kv_transfer (router_linked), but P-HINT-2 -> D-UNHINT must NOT have kv_transfer
            kv_pairs = {(e["source_id"], e["target_id"]) for e in edges if e["kind"] == "kv_transfer"}
            self.assertIn(("P-HINT-1:sglang:30000", "D-UNHINT:sglang:30000"), kv_pairs)
            self.assertNotIn(("P-HINT-2:sglang:30000", "D-UNHINT:sglang:30000"), kv_pairs)

    def test_conformance_filtering_rejects_non_openai_200_and_unknown_noise(self) -> None:
        def _ep_url(host: str, port: int, path: str = "") -> str:
            return f"http://{host}:{port}{path}"

        # 1. Collector rejects non-OpenAI HTTP 200 (Fluent Bit JSON, HTML SPA) and unverified unknown/nginx listeners,
        #    while preserving valid unknown wrappers (returning real /v1/models), routers, and exporters.
        http_map = {
            _ep_url("127.0.0.1", 2020, "/v1/models"): (200, json.dumps({"fluent-bit": {"version": "3.0"}})),
            _ep_url("127.0.0.1", 8000, "/v1/models"): (200, "<html><body>Not an LLM</body></html>"),
            _ep_url("127.0.0.1", 8002, "/v1/models"): (200, json.dumps({"object": "list", "data": [{"id": "custom-llm"}]})),
            _ep_url("127.0.0.1", 9400, "/metrics"): (200, "# HELP dcgm_gpu_temp t\ndcgm_gpu_temp 42\n"),
        }

        def fake_get(url: str, _timeout: float) -> tuple[int, str]:
            if url in http_map:
                return http_map[url]
            raise ConnectionRefusedError(url)

        entries = [
            (2020, 101, "fluent-bit", ["fluent-bit", "-c", "/etc/fluent-bit.conf"]),
            (8000, 102, "node", ["node", "web-console.js"]),
            (8001, 103, "python3", ["python3", "unrelated_daemon.py"]),
            (8080, 104, "nginx", ["nginx", "-g", "daemon off;"]),
            (8002, 105, "python3", ["python3", "custom_wrapper.py", "--port", "8002"]),
            (8003, 106, "sglang-router", ["python3", "-m", "sglang_router.launch_router", "--port", "8003"]),
            (9400, 107, "dcgm-exporter", ["dcgm-exporter", "-f", "/etc/dcgm.csv"]),
        ]
        snap = collect_node_topology(
            node_id="HG-CONF",
            host_ip="203.0.113.130",
            process_entries=entries,
            http_get=fake_get,
            fs_root=Path("/nonexistent-fs-root"),
        )
        by_port = {s.listen_ports[0]: s for s in snap.services}
        self.assertNotIn(2020, by_port)
        self.assertNotIn(8000, by_port)
        self.assertNotIn(8001, by_port)
        self.assertNotIn(8080, by_port)
        self.assertIn(8002, by_port)
        self.assertEqual(by_port[8002].models, ("custom-llm",))
        self.assertTrue(any(ep.is_loadgen_target for ep in by_port[8002].endpoints))
        self.assertIn(8003, by_port)
        self.assertEqual(by_port[8003].role, "router")
        self.assertIn(9400, by_port)
        self.assertEqual(by_port[9400].role, "exporter")

        # 2. Control-plane TopologyService also filters non-conforming instances pushed by older node agents
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_conf")
            svc.register_node(
                {"node_id": "N-OLD", "host_ip": "203.0.113.112", "vendor": "hygon", "arch": "x86_64", "card_count": 8}
            )
            svc.ingest_node_topology(
                "N-OLD",
                {
                    "node_id": "N-OLD",
                    "host_ip": "203.0.113.112",
                    "services": [
                        {
                            "instance_id": "N-OLD:unknown:2020",
                            "node_id": "N-OLD",
                            "engine": "unknown",
                            "role": "unknown",
                            "models": [],
                            "listen_ports": [2020],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep_2020",
                                    "kind": "openai_api",
                                    "url": _ep_url("203.0.113.112", 2020),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                        {
                            "instance_id": "N-OLD:unknown:8001",
                            "node_id": "N-OLD",
                            "engine": "unknown",
                            "role": "unknown",
                            "models": [],
                            "listen_ports": [8001],
                            "endpoints": [],
                        },
                        {
                            "instance_id": "N-OLD:sglang_router:8000",
                            "node_id": "N-OLD",
                            "engine": "sglang_router",
                            "role": "router",
                            "models": [],
                            "listen_ports": [8000],
                            "endpoints": [],
                        },
                        {
                            "instance_id": "N-OLD:vllm:8000",
                            "node_id": "N-OLD",
                            "engine": "vllm",
                            "role": "unified",
                            "models": ["qwen4-35b-a3b"],
                            "listen_ports": [8000],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep_vllm",
                                    "kind": "openai_api",
                                    "url": _ep_url("203.0.113.130", 8000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                    ],
                },
            )
            graph = svc.topology.build_global_topology()
            self.assertEqual(graph["summary"]["filtered_instance_count"], 2)
            self.assertEqual(graph["summary"]["instance_count"], 2)
            self.assertEqual(graph["nodes"][0]["service_count"], 2)
            kept_ids = {i["instance_id"] for i in graph["instances"]}
            self.assertEqual(kept_ids, {"N-OLD:sglang_router:8000", "N-OLD:vllm:8000"})

            # Ingest-time filtering keeps node snapshot and change events clean
            node_topo = svc.get_node_topology("N-OLD")
            self.assertEqual(
                {s["instance_id"] for s in node_topo["snapshot"]["services"]},
                {"N-OLD:sglang_router:8000", "N-OLD:vllm:8000"},
            )
            self.assertEqual(node_topo["summary"]["filtered_instance_count"], 2)
            change_entities = {ev["entity_id"] for ev in svc.list_topology_changes(node_id="N-OLD")}
            self.assertNotIn("N-OLD:unknown:2020", change_entities)
            self.assertNotIn("N-OLD:unknown:8001", change_entities)

            # 3. Legacy unfiltered DB snapshot is still filtered on read by both get_node_topology and build_global_topology,
            #    while a custom-named DCGM exporter (metrics_format="dcgm") is preserved.
            svc.register_node(
                {"node_id": "N-LEGACY", "host_ip": "203.0.113.115", "vendor": "hygon", "arch": "x86_64", "card_count": 8}
            )
            svc.repo.upsert_node_topology(
                "N-LEGACY",
                schema_version="2.0",
                revision_no=1,
                fingerprint="fp_legacy_raw",
                collected_at="2026-12-22T00:00:00+00:00",
                received_at="2026-12-22T00:00:00+00:00",
                snapshot={
                    "schema_version": "2.0",
                    "node_id": "N-LEGACY",
                    "host_ip": "203.0.113.115",
                    "services": [
                        {
                            "instance_id": "N-LEGACY:unknown:8088",
                            "node_id": "N-LEGACY",
                            "engine": "unknown",
                            "role": "unknown",
                            "models": [],
                            "listen_ports": [8088],
                            "endpoints": [],
                        },
                        {
                            "instance_id": "N-LEGACY:custom-dcgm:9400",
                            "node_id": "N-LEGACY",
                            "engine": "unknown",
                            "role": "unknown",
                            "models": [],
                            "listen_ports": [9400],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep_dcgm",
                                    "kind": "metrics",
                                    "url": _ep_url("203.0.113.115", 9400, "/metrics"),
                                    "reachable": True,
                                    "is_metrics_target": True,
                                    "metrics_format": "dcgm",
                                }
                            ],
                        },
                    ],
                },
                summary={"service_count": 2},
            )
            legacy_node_topo = svc.get_node_topology("N-LEGACY")
            self.assertEqual(
                [s["instance_id"] for s in legacy_node_topo["snapshot"]["services"]],
                ["N-LEGACY:custom-dcgm:9400"],
            )
            self.assertEqual(legacy_node_topo["summary"]["service_count"], 1)
            self.assertEqual(legacy_node_topo["summary"]["filtered_instance_count"], 1)
            graph2 = svc.topology.build_global_topology()
            self.assertEqual(graph2["summary"]["filtered_instance_count"], 3)
            self.assertIn("N-LEGACY:custom-dcgm:9400", {i["instance_id"] for i in graph2["instances"]})
            self.assertNotIn("N-LEGACY:unknown:8088", {i["instance_id"] for i in graph2["instances"]})


if __name__ == "__main__":
    unittest.main()
