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
                        "annotations": {"cni.projectcalico.org/podIP": "10.244.1.10/32"},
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
            self.assertNotIn("SGLANG_API_KEY", c.ext.get("env", {}))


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


if __name__ == "__main__":
    unittest.main()
