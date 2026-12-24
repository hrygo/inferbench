"""Host-agent discovery of containerized inference engines (no host port / K8s API)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from inferbench.adapters.collectors.container_net import (
    read_proc_cmdline,
    read_proc_descendant_pids,
    read_proc_listen_ports,
    read_proc_local_ip,
)
from inferbench.adapters.collectors.inference_discovery import collect_node_topology
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain.models import Arch, NodeCapabilities, TelemetrySample, Vendor
from inferbench.interfaces.agent_api.app import NodeAgentService
from inferbench.ports.runner import CommandResult


class _FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], str]) -> None:
        self._responses = responses

    def run(self, argv: Any, *, timeout_sec: float = 5.0, **_: Any) -> CommandResult:
        key = tuple(str(x) for x in argv)
        if key in self._responses:
            return CommandResult(argv=key, returncode=0, stdout=self._responses[key], stderr="")
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


def _write_proc_net(root: Path, pid: int, *, port: int, local_ip: str, extra_ports: tuple[int, ...] = ()) -> None:
    net_dir = root / "proc" / str(pid) / "net"
    net_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
    ]
    for idx, item in enumerate((port, *extra_ports)):
        lines.append(
            f"   {idx}: 00000000:{item:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 12345 1 0"
        )
    (net_dir / "tcp").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    (net_dir / "fib_trie").write_text(
        "Local:\n"
        "  +-- 0.0.0.0/0 3 0 5\n"
        f"     |-- {local_ip}\n"
        "        /32 host LOCAL\n"
        "     |-- 127.0.0.1\n"
        "        /32 host LOCAL\n",
        encoding="utf-8",
    )


class TestProcContainerHelpers(unittest.TestCase):
    def test_reads_listen_ports_pod_ip_and_cmdline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_proc_net(root, 4242, port=8000, local_ip="10.244.7.21")
            (root / "proc" / "4242" / "cmdline").write_bytes(
                b"python3\x00-m\x00vllm.entrypoints.openai.api_server\x00--port\x008000\x00"
            )
            self.assertEqual(read_proc_listen_ports(root, 4242), (8000,))
            self.assertEqual(read_proc_local_ip(root, 4242), "10.244.7.21")
            self.assertEqual(
                read_proc_cmdline(root, 4242),
                ("python3", "-m", "vllm.entrypoints.openai.api_server", "--port", "8000"),
            )
            self.assertEqual(read_proc_listen_ports(root, 9999), ())
            self.assertEqual(read_proc_local_ip(root, 9999), "")
            self.assertEqual(read_proc_descendant_pids(root, 9999), ())

    def test_reads_descendant_pids_breadth_first_with_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for pid, children in ((9000, "9001 9002"), (9001, "9003"), (9002, ""), (9003, "")):
                task = root / "proc" / str(pid) / "task" / str(pid)
                task.mkdir(parents=True, exist_ok=True)
                (task / "children").write_text(children + "\n", encoding="utf-8")
            self.assertEqual(read_proc_descendant_pids(root, 9000), (9001, 9002, 9003))
            self.assertEqual(read_proc_descendant_pids(root, 9000, limit=2), (9001, 9002))
            self.assertEqual(read_proc_descendant_pids(root, 0), ())


class TestContainerInferenceDiscovery(unittest.TestCase):
    def test_host_agent_discovers_crictl_engines_and_probes_container_netns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_proc_net(root, 1001, port=8000, local_ip="10.244.1.10")
            _write_proc_net(root, 1002, port=8000, local_ip="10.244.1.11")

            vllm_id = "a" * 64
            sglang_id = "b" * 64
            crictl_ps = json.dumps(
                {
                    "containers": [
                        {
                            "id": vllm_id,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "vllm-pod"},
                            "image": {"image": "vllm/vllm-openai:v0.8.5"},
                            "labels": {
                                "io.kubernetes.pod.namespace": "llm-prod",
                                "io.kubernetes.pod.name": "vllm-qwen4-0",
                                "io.kubernetes.pod.uid": "uid-vllm",
                                "app": "vllm",
                            },
                        },
                        {
                            "id": sglang_id,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "sglang-pod"},
                            "image": {"image": "lmsysorg/sglang:v0.4.6"},
                            "labels": {
                                "io.kubernetes.pod.namespace": "llm-prod",
                                "io.kubernetes.pod.name": "sglang-ds-v4-0",
                                "io.kubernetes.pod.uid": "uid-sglang",
                                "app": "sglang",
                            },
                        },
                    ]
                }
            )
            vllm_insp = json.dumps(
                {
                    "info": {
                        "pid": 1001,
                        "runtimeSpec": {
                            "process": {
                                "args": [
                                    "python3",
                                    "-m",
                                    "vllm.entrypoints.openai.api_server",
                                    "--model",
                                    "Qwen4-35B-A3B",
                                    "--tensor-parallel-size",
                                    "4",
                                    "--port",
                                    "8000",
                                ],
                                "env": ["VLLM_API_KEY=must-not-leak"],
                            },
                            "linux": {
                                "devices": [
                                    {"path": "/dev/davinci0"},
                                    {"path": "/dev/davinci1"},
                                    {"path": "/dev/davinci2"},
                                    {"path": "/dev/davinci3"},
                                ],
                                "namespaces": [{"type": "network", "path": "/var/run/netns/cni-vllm"}],
                            },
                        },
                    },
                    "status": {"startedAt": "2026-12-22T01:00:00Z"},
                }
            )
            sglang_insp = json.dumps(
                {
                    "info": {
                        "pid": 1002,
                        "runtimeSpec": {
                            "process": {
                                "args": [
                                    "python3",
                                    "-m",
                                    "sglang.launch_server",
                                    "--model-path",
                                    "/models/DeepSeek-V4-Flash",
                                    "--tp",
                                    "4",
                                    "--host",
                                    "0.0.0.0",
                                ],
                            },
                            "linux": {
                                "namespaces": [{"type": "network", "path": "/var/run/netns/cni-sglang"}],
                            },
                        },
                    },
                    "status": {"startedAt": "2026-12-22T01:00:00Z"},
                }
            )
            runner = _FakeRunner(
                {
                    ("crictl", "ps", "-o", "json"): crictl_ps,
                    ("crictl", "inspect", vllm_id): vllm_insp,
                    ("crictl", "inspect", sglang_id): sglang_insp,
                }
            )

            host_probes: list[str] = []

            def host_http_get(url: str, _timeout: float) -> tuple[int, str]:
                host_probes.append(url)
                raise ConnectionRefusedError(url)

            netns_calls: list[tuple[int, str]] = []

            def fake_netns_http_get(pid: int, url: str, _timeout: float) -> tuple[int, str]:
                netns_calls.append((pid, url))
                if url.endswith("/v1/models"):
                    model = "Qwen4-35B-A3B" if pid == 1001 else "DeepSeek-V4-Flash"
                    return 200, json.dumps({"data": [{"id": model}]})
                if url.endswith("/health"):
                    return 200, "{}"
                if pid == 1002 and url.endswith("/get_server_info"):
                    return 200, json.dumps({"version": "0.4.6", "tp_size": 4})
                if pid == 1002 and url.endswith("/metrics"):
                    return 200, "# HELP sglang:num_running_reqs running\nsglang:num_running_reqs 3\n"
                return 404, ""

            snap = collect_node_topology(
                node_id="CP-01",
                host_ip="10.0.0.50",
                vendor="hygon",
                arch="x86_64",
                card_count=8,
                runner=runner,
                process_entries=[],
                http_get=host_http_get,
                netns_http_get=fake_netns_http_get,
                fs_root=root,
            )

        self.assertEqual(len(snap.containers), 2)
        self.assertEqual(len(snap.services), 2)
        by_engine = {svc.engine: svc for svc in snap.services}
        self.assertEqual(set(by_engine), {"vllm", "sglang"})

        vllm = by_engine["vllm"]
        self.assertEqual(vllm.models, ("Qwen4-35B-A3B",))
        self.assertEqual(vllm.parallelism.tp_size, 4)
        self.assertEqual(vllm.pid, 1001)
        self.assertEqual(vllm.k8s_pod_name, "vllm-qwen4-0")
        self.assertEqual(vllm.allocated_devices, ("/dev/davinci0", "/dev/davinci1", "/dev/davinci2", "/dev/davinci3"))
        self.assertTrue(any(ep.is_loadgen_target and ep.url == "http://10.244.1.10:8000" for ep in vllm.endpoints))
        self.assertTrue(any(ep.is_metrics_target for ep in vllm.endpoints) is False)
        self.assertNotIn("must-not-leak", json.dumps(vllm.to_dict()))

        sglang = by_engine["sglang"]
        # No --port flag: the listening port comes from the container netns /proc table.
        self.assertEqual(sglang.listen_ports, (8000,))
        self.assertEqual(sglang.models, ("DeepSeek-V4-Flash",))
        self.assertEqual(sglang.parallelism.tp_size, 4)
        self.assertEqual(sglang.engine_version, "0.4.6")
        metrics = [ep for ep in sglang.endpoints if ep.is_metrics_target]
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0].url, "http://10.244.1.11:8000/metrics")
        self.assertEqual(metrics[0].metrics_format, "sglang")
        self.assertTrue(any(ep.is_loadgen_target and ep.url == "http://10.244.1.11:8000" for ep in sglang.endpoints))

        ctr_by_pod = {ctr.k8s_pod_name: ctr for ctr in snap.containers}
        self.assertEqual(ctr_by_pod["vllm-qwen4-0"].k8s_pod_ip, "10.244.1.10")
        self.assertEqual(ctr_by_pod["sglang-ds-v4-0"].k8s_pod_ip, "10.244.1.11")
        self.assertIn("cmdline", ctr_by_pod["vllm-qwen4-0"].ext)

        self.assertTrue(any(url.startswith("http://10.244.1.10:8000") for url in host_probes))
        self.assertIn((1001, "http://127.0.0.1:8000/v1/models"), netns_calls)
        self.assertIn((1002, "http://127.0.0.1:8000/v1/models"), netns_calls)
        self.assertIn((1002, "http://127.0.0.1:8000/metrics"), netns_calls)
        self.assertFalse(any(pid == 0 for pid, _url in netns_calls))

    def test_shell_wrapped_command_and_sglang_default_port_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_proc_net(root, 2001, port=30000, extra_ports=(23456,), local_ip="10.244.9.9")
            cid = "c" * 64
            ps = json.dumps(
                {
                    "containers": [
                        {
                            "id": cid,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "sglang-shell"},
                            "image": {"image": "lmsysorg/sglang:v0.4.6"},
                            "labels": {"io.kubernetes.pod.namespace": "llm", "io.kubernetes.pod.name": "ds-0"},
                        }
                    ]
                }
            )
            insp = json.dumps(
                {
                    "info": {
                        "pid": 2001,
                        "runtimeSpec": {
                            "process": {
                                "args": [
                                    "/bin/sh",
                                    "-c",
                                    "python3 -m sglang.launch_server --model-path /models/DeepSeek-V4-Flash --tp 4",
                                ],
                            },
                            "linux": {"namespaces": [{"type": "network", "path": "/var/run/netns/cni-x"}]},
                        },
                    },
                    "status": {},
                }
            )
            runner = _FakeRunner(
                {("crictl", "ps", "-o", "json"): ps, ("crictl", "inspect", cid): insp}
            )
            probed: list[tuple[int, str]] = []

            def fake_netns(pid: int, url: str, _timeout: float) -> tuple[int, str]:
                probed.append((pid, url))
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "DeepSeek-V4-Flash"}]})
                return 404, ""

            snap = collect_node_topology(
                node_id="CP-02",
                host_ip="10.0.0.51",
                runner=runner,
                process_entries=[],
                http_get=lambda url, _t: (_ for _ in ()).throw(ConnectionRefusedError(url)),
                netns_http_get=fake_netns,
                fs_root=root,
            )
        self.assertEqual(len(snap.services), 1)
        svc = snap.services[0]
        self.assertEqual(svc.engine, "sglang")
        self.assertEqual(svc.parallelism.tp_size, 4)
        self.assertEqual(svc.models, ("DeepSeek-V4-Flash",))
        self.assertEqual(svc.listen_ports, (23456, 30000))
        api_eps = [ep for ep in svc.endpoints if ep.is_loadgen_target]
        self.assertEqual([ep.url for ep in api_eps], ["http://10.244.9.9:30000"])
        self.assertIn((2001, "http://127.0.0.1:30000/v1/models"), probed)
        self.assertFalse(any(":23456" in url for _pid, url in probed))


class TestSglangRouterContainerDiscovery(unittest.TestCase):
    def test_sgl_router_named_container_is_recognized_and_probed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_proc_net(root, 3001, port=8000, extra_ports=(29000,), local_ip="10.244.20.5")
            cid = "d" * 64
            ps = json.dumps(
                {
                    "containers": [
                        {
                            "id": cid,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "sgl-router"},
                            "image": {"image": "<registry>/sgl-router:<verified-tag>"},
                            "labels": {
                                "io.kubernetes.pod.namespace": "llm",
                                "io.kubernetes.pod.name": "ds-router-0",
                                "io.kubernetes.pod.uid": "uid-router",
                            },
                        }
                    ]
                }
            )
            insp = json.dumps(
                {
                    "info": {
                        "pid": 3001,
                        "runtimeSpec": {
                            "process": {
                                "args": [
                                    "--host",
                                    "0.0.0.0",
                                    "--port",
                                    "8000",
                                    "--worker-urls",
                                    "http://127.0.0.1:8001",
                                    "--policy",
                                    "cache_aware",
                                    "--dp-aware",
                                    "--prometheus-port",
                                    "29000",
                                ]
                            },
                            "linux": {"namespaces": [{"type": "network", "path": "/var/run/netns/cni-router"}]},
                        },
                    },
                    "status": {},
                }
            )
            runner = _FakeRunner(
                {("crictl", "ps", "-o", "json"): ps, ("crictl", "inspect", cid): insp}
            )

            def fake_netns(pid: int, url: str, _timeout: float) -> tuple[int, str]:
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "DeepSeek-V4-Flash"}]})
                if url.endswith("/workers"):
                    return 200, json.dumps({"workers": [{"url": "http://127.0.0.1:8001"}]})
                if ":29000/metrics" in url:
                    return 200, "# HELP router_requests_total requests\nrouter_requests_total 1\n"
                if url.endswith("/health") or url.endswith("/readiness"):
                    return 200, "ok"
                return 404, ""

            snap = collect_node_topology(
                node_id="CP-03",
                host_ip="10.0.0.53",
                runner=runner,
                process_entries=[],
                http_get=lambda url, _t: (_ for _ in ()).throw(ConnectionRefusedError(url)),
                netns_http_get=fake_netns,
                fs_root=root,
            )

        self.assertEqual(len(snap.services), 1)
        router = snap.services[0]
        self.assertEqual(router.engine, "sglang_router")
        self.assertEqual(router.role, "router")
        self.assertEqual(router.listen_ports, (8000, 29000))
        self.assertEqual(router.models, ("DeepSeek-V4-Flash",))
        self.assertIn("http://127.0.0.1:8001", router.upstream_targets)
        self.assertTrue(
            any(ep.is_loadgen_target and ep.url == "http://10.244.20.5:8000" for ep in router.endpoints)
        )
        self.assertTrue(
            any(ep.kind == "router_admin" and ep.url.endswith("/workers") for ep in router.endpoints)
        )
        self.assertTrue(
            any(ep.is_metrics_target and ep.metrics_format == "router" for ep in router.endpoints)
        )

        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="CP-03",
                cluster_token="tok_probe_router",
                collector=_StubCollector(),  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(_FakeRunner({})),
                work_root=Path(td),
                topology_collector_fn=lambda node_id, caps: snap.to_dict(),
            )
            svc.probe_topology(force_refresh=True)

            def fake_fetch(url: str, _timeout: float) -> dict[str, Any]:
                if url == "http://10.244.20.5:8000/v1/models":
                    return {"data": [{"id": "DeepSeek-V4-Flash"}]}
                raise ConnectionRefusedError(url)

            models_res = svc.probe_models(fetch_json=fake_fetch)

        router_eps = [ep for ep in models_res["endpoints"] if ep.get("base_url") == "http://10.244.20.5:8000"]
        self.assertEqual(len(router_eps), 1)
        self.assertTrue(router_eps[0]["ok"])
        self.assertEqual(router_eps[0]["engine"], "sglang_router")
        self.assertEqual(models_res["models"], ["DeepSeek-V4-Flash"])

    def test_colocated_worker_and_router_in_one_container_are_split(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_proc_net(root, 5001, port=8000, extra_ports=(8001, 29000), local_ip="10.244.30.7")
            task = root / "proc" / "5001" / "task" / "5001"
            task.mkdir(parents=True, exist_ok=True)
            (task / "children").write_text("5002 5003\n", encoding="utf-8")
            for child_pid, argv in (
                (
                    5002,
                    b"python3\x00-m\x00sglang.launch_server\x00--model-path\x00/models/DeepSeek-V4-Flash\x00"
                    b"--tp\x008\x00--port\x008001\x00",
                ),
                (
                    5003,
                    b"python3\x00-m\x00sglang_router.launch_router\x00--host\x000.0.0.0\x00--port\x008000\x00"
                    b"--worker-urls\x00http://127.0.0.1:8001\x00--prometheus-port\x0029000\x00",
                ),
            ):
                (root / "proc" / str(child_pid)).mkdir(parents=True, exist_ok=True)
                (root / "proc" / str(child_pid) / "cmdline").write_bytes(argv)
            cid = "e" * 64
            ps = json.dumps(
                {
                    "containers": [
                        {
                            "id": cid,
                            "state": "CONTAINER_RUNNING",
                            "metadata": {"name": "sglang-pd"},
                            "image": {"image": "lmsysorg/sglang:v0.5.18"},
                            "labels": {
                                "io.kubernetes.pod.namespace": "llm",
                                "io.kubernetes.pod.name": "ds-pd-0",
                                "io.kubernetes.pod.uid": "uid-pd",
                            },
                        }
                    ]
                }
            )
            insp = json.dumps(
                {
                    "info": {
                        "pid": 5001,
                        "runtimeSpec": {
                            "process": {
                                "args": [
                                    "/bin/sh",
                                    "-c",
                                    "python3 -m sglang.launch_server --model-path /models/DeepSeek-V4-Flash "
                                    "--tp 8 --port 8001 & python3 -m sglang_router.launch_router "
                                    "--host 0.0.0.0 --port 8000 --worker-urls http://127.0.0.1:8001 "
                                    "--prometheus-port 29000",
                                ]
                            },
                            "linux": {"namespaces": [{"type": "network", "path": "/var/run/netns/cni-pd"}]},
                        },
                    },
                    "status": {},
                }
            )
            runner = _FakeRunner(
                {("crictl", "ps", "-o", "json"): ps, ("crictl", "inspect", cid): insp}
            )

            def fake_netns(pid: int, url: str, _timeout: float) -> tuple[int, str]:
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "DeepSeek-V4-Flash"}]})
                if url.endswith("/workers"):
                    return 200, json.dumps({"workers": [{"url": "http://127.0.0.1:8001"}]})
                if ":29000/metrics" in url:
                    return 200, "# HELP router_requests_total requests\nrouter_requests_total 1\n"
                if url.endswith("/health"):
                    return 200, "{}"
                return 404, ""

            snap = collect_node_topology(
                node_id="CP-04",
                host_ip="10.0.0.54",
                runner=runner,
                process_entries=[],
                http_get=lambda url, _t: (_ for _ in ()).throw(ConnectionRefusedError(url)),
                netns_http_get=fake_netns,
                fs_root=root,
            )

        self.assertEqual(len(snap.services), 2)
        by_engine = {svc.engine: svc for svc in snap.services}
        self.assertEqual(set(by_engine), {"sglang", "sglang_router"})

        worker = by_engine["sglang"]
        self.assertEqual(worker.pid, 5002)
        self.assertEqual(worker.role, "unified")
        self.assertEqual(worker.parallelism.tp_size, 8)
        self.assertEqual(worker.models, ("DeepSeek-V4-Flash",))
        self.assertTrue(
            any(ep.is_loadgen_target and ep.url == "http://10.244.30.7:8001" for ep in worker.endpoints)
        )

        router = by_engine["sglang_router"]
        self.assertEqual(router.pid, 5003)
        self.assertEqual(router.role, "router")
        self.assertEqual(router.models, ("DeepSeek-V4-Flash",))
        self.assertTrue(
            any(ep.is_loadgen_target and ep.url == "http://10.244.30.7:8000" for ep in router.endpoints)
        )
        self.assertTrue(any(ep.kind == "router_admin" for ep in router.endpoints))


class _StubCollector:
    def __init__(self) -> None:
        self.collect_calls: list[tuple[str, ...]] = []

    def capabilities(self) -> NodeCapabilities:
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=8,
            listening_ports=(9400,),
        )

    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.collect_calls.append(tuple(metrics_urls))
        return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)


class TestAgentMetricsUrlDiscovery(unittest.TestCase):
    def test_sampler_metrics_urls_include_topology_engine_endpoints(self) -> None:
        snapshot = {
            "node_id": "N-1",
            "fingerprint": "fp1",
            "services": [
                {
                    "instance_id": "N-1:vllm:8000",
                    "engine": "vllm",
                    "pid": 1001,
                    "process_name": "vllm-pod",
                    "listen_ports": [8000],
                    "key_flags": {"--port": "8000"},
                    "ext": {"serving_port": 8000},
                    "endpoints": [
                        {
                            "endpoint_id": "ep-api",
                            "kind": "openai_api",
                            "url": "http://10.244.1.10:8000",
                            "is_loadgen_target": True,
                        },
                        {
                            "endpoint_id": "ep-metrics",
                            "kind": "metrics",
                            "url": "http://10.244.1.10:8000/metrics",
                            "is_metrics_target": True,
                        },
                    ],
                }
            ],
            "containers": [],
        }
        runner = _FakeRunner({})
        collector = _StubCollector()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_metrics",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(runner),
                work_root=Path(td),
                topology_collector_fn=lambda node_id, caps: snapshot,
            )
            svc.probe_topology(force_refresh=True)
            urls = svc._discover_local_metrics_urls()
            svc.collect_metrics()

            probed: list[str] = []

            def fake_fetch(url: str, _timeout: float) -> dict[str, Any]:
                probed.append(url)
                if url == "http://10.244.1.10:8000/v1/models":
                    return {"data": [{"id": "Qwen4-35B-A3B"}]}
                raise ConnectionRefusedError(url)

            models_res = svc.probe_models(fetch_json=fake_fetch)
            proc_res = svc.probe_processes(collector_fn=lambda ports: [])

        self.assertIn("http://127.0.0.1:9400/metrics", urls)
        self.assertIn("http://10.244.1.10:8000/metrics", urls)
        self.assertNotIn("http://10.244.1.10:8000", urls)
        self.assertEqual(collector.collect_calls[-1], urls)

        self.assertIn("http://10.244.1.10:8000/v1/models", probed)
        by_base = {ep.get("base_url"): ep for ep in models_res["endpoints"]}
        self.assertTrue(by_base["http://10.244.1.10:8000"]["ok"])
        self.assertEqual(by_base["http://10.244.1.10:8000"]["models"], ["Qwen4-35B-A3B"])
        self.assertEqual(models_res["models"], ["Qwen4-35B-A3B"])
        self.assertEqual(proc_res["processes"][0]["pid"], 1001)
        self.assertEqual(proc_res["processes"][0]["port"], 8000)
        self.assertEqual(proc_res["processes"][0]["engine_hint"], "vllm")


class _RecordingNetnsCollector(_StubCollector):
    def __init__(self) -> None:
        super().__init__()
        self.netns_calls: list[dict[str, int]] = []

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        netns_pid_by_url: dict[str, int] | None = None,
    ) -> TelemetrySample:
        self.netns_calls.append(dict(netns_pid_by_url or {}))
        return super().collect(node_id=node_id, metrics_urls=metrics_urls)


def _container_snapshot() -> dict[str, Any]:
    return {
        "node_id": "N-1",
        "fingerprint": "fp-netns",
        "services": [
            {
                "instance_id": "N-1:llm/vllm-qwen4-0:vllm:8000",
                "engine": "vllm",
                "pid": 1001,
                "process_name": "vllm-pod",
                "listen_ports": [8000],
                "key_flags": {"--port": "8000"},
                "ext": {"serving_port": 8000},
                "endpoints": [
                    {
                        "endpoint_id": "ep-api",
                        "kind": "openai_api",
                        "url": "http://10.244.1.10:8000",
                        "is_loadgen_target": True,
                    },
                    {
                        "endpoint_id": "ep-metrics",
                        "kind": "metrics",
                        "url": "http://10.244.1.10:8000/metrics",
                        "is_metrics_target": True,
                    },
                ],
            }
        ],
        "containers": [],
    }


class TestNetnsEngineMetricsScrape(unittest.TestCase):
    def test_container_metrics_scraped_inside_netns(self) -> None:
        from inferbench.adapters.collectors import engine_prom

        url = "http://10.244.1.10:8000/metrics"
        calls: list[tuple[int, str, float]] = []

        def fake_netns(pid: int, target: str, timeout: float, *, max_bytes: int = 0) -> tuple[int, str]:
            self.assertGreater(max_bytes, 0)
            calls.append((pid, target, timeout))
            return 200, "sglang:num_running_reqs 3\nsglang:token_usage 0.25\n"

        with mock.patch.object(engine_prom, "netns_http_get", fake_netns):
            em = engine_prom.aggregate_engine_metrics((url,), netns_pid_by_url={url: 1002})
        self.assertEqual(calls, [(1002, url, 3.0)])
        self.assertEqual(em.running_requests, 3)
        self.assertEqual(em.kv_cache_usage_pct, 25.0)

    def test_netns_failure_falls_back_to_host_http(self) -> None:
        from inferbench.adapters.collectors import engine_prom

        body = b"vllm:num_requests_running 4\n"

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/metrics"
        try:
            with mock.patch.object(engine_prom, "netns_http_get", side_effect=OSError("setns denied")):
                em = engine_prom.aggregate_engine_metrics((url,), netns_pid_by_url={url: 9}, timeout_sec=3.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)
        self.assertEqual(em.running_requests, 4)


class TestAgentNetnsMetricsScrape(unittest.TestCase):
    def test_agent_passes_topology_netns_pid_to_collector_and_probe_models(self) -> None:
        runner = _FakeRunner({})
        collector = _RecordingNetnsCollector()
        snapshot = _container_snapshot()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_netns",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(runner),
                work_root=Path(td),
                topology_collector_fn=lambda node_id, caps: snapshot,
            )
            svc.probe_topology(force_refresh=True)
            svc.collect_metrics()

            netns_calls: list[tuple[int, str, float]] = []

            def fake_netns(pid: int, url: str, timeout: float) -> tuple[int, str]:
                netns_calls.append((pid, url, timeout))
                if url.endswith("/v1/models"):
                    return 200, json.dumps({"data": [{"id": "Qwen4-35B-A3B"}]})
                return 404, ""

            with mock.patch("inferbench.interfaces.agent_api.app.netns_http_get", fake_netns):
                models_res = svc.probe_models(
                    fetch_json=lambda url, _t: (_ for _ in ()).throw(ConnectionRefusedError(url))
                )

        metrics_url = "http://10.244.1.10:8000/metrics"
        self.assertEqual(collector.netns_calls[-1], {metrics_url: 1001})
        self.assertIn((1001, "http://127.0.0.1:8000/v1/models", 2.0), netns_calls)
        self.assertEqual(models_res["models"], ["Qwen4-35B-A3B"])
        by_base = {ep.get("base_url"): ep for ep in models_res["endpoints"]}
        self.assertTrue(by_base["http://10.244.1.10:8000"]["ok"])


    def test_explicit_topology_pod_metrics_url_allowed_on_cold_start_while_remote_rejected(self) -> None:
        runner = _FakeRunner({})
        collector = _RecordingNetnsCollector()
        snapshot = _container_snapshot()
        topo_calls = 0

        def fake_topo(*, node_id: str, caps: dict[str, Any]) -> dict[str, Any]:
            nonlocal topo_calls
            topo_calls += 1
            return snapshot

        pod_ip = "10.244.1.10"
        host_ip = "203.0.113.10"
        allowed_host = "198.51.100.20"
        blocked_host = "198.51.100.99"

        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_netns",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(runner),
                work_root=Path(td),
                host_ip=host_ip,
                allowed_target_hosts=(allowed_host,),
                topology_collector_fn=fake_topo,
            )
            # Cold start: probe_topology has not been called yet, but an explicit
            # topology Pod metrics URL from the control plane should trigger a
            # lazy topology refresh, pass validation, and pass netns_pid_by_url.
            pod_metrics = f"http://{pod_ip}:8000/metrics"
            svc.collect_metrics(metrics_urls=(pod_metrics,))
            self.assertEqual(topo_calls, 1)
            self.assertEqual(collector.collect_calls[-1], (pod_metrics,))
            self.assertEqual(collector.netns_calls[-1], {pod_metrics: 1001})

            # Advertised host_ip and admin-configured allowed_target_hosts are also permitted.
            svc.collect_metrics(
                metrics_urls=(
                    f"http://{host_ip}:8000/metrics",
                    f"http://{allowed_host}:8000/metrics",
                )
            )

            # Sampler start accepts topology Pod metrics URLs as well.
            sampler_status = svc.start_telemetry_sampler(interval_sec=5.0, metrics_urls=(pod_metrics,))
            self.assertTrue(sampler_status.get("running"))
            svc.stop_telemetry_sampler()

            # Arbitrary unconfigured remote hosts and invalid ports remain rejected.
            with self.assertRaises(ValueError):
                svc.collect_metrics(metrics_urls=(f"http://{blocked_host}:8000/metrics",))
            with self.assertRaises(ValueError):
                svc.collect_metrics(metrics_urls=(f"http://{pod_ip}:99999/metrics",))

    def test_validate_metrics_urls_refreshes_stale_topology_cache(self) -> None:
        runner = _FakeRunner({})
        collector = _RecordingNetnsCollector()
        old_snap = _container_snapshot()
        new_pod_ip = "10.244.1.25"
        new_snap = json.loads(json.dumps(old_snap))
        for container in new_snap.get("containers") or ():
            if container.get("k8s_pod_ip") == "10.244.1.10":
                container["k8s_pod_ip"] = new_pod_ip
        new_snap["services"][0]["endpoints"] = [
            {
                **ep,
                "host": new_pod_ip if ep.get("host") == "10.244.1.10" else ep.get("host"),
                "url": str(ep.get("url") or "").replace("10.244.1.10", new_pod_ip),
            }
            for ep in new_snap["services"][0]["endpoints"]
        ]
        snapshots = [old_snap, new_snap]
        topo_calls = 0

        def fake_topo(*, node_id: str, caps: dict[str, Any]) -> dict[str, Any]:
            nonlocal topo_calls
            idx = min(topo_calls, len(snapshots) - 1)
            topo_calls += 1
            return snapshots[idx]

        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="N-1",
                cluster_token="tok_netns",
                collector=collector,  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(runner),
                work_root=Path(td),
                host_ip="203.0.113.10",
                topology_cache_ttl_sec=60.0,
                topology_collector_fn=fake_topo,
            )
            # Warm the cache with the old Pod IP first.
            svc.probe_topology()
            self.assertEqual(topo_calls, 1)

            # After a Pod restart assigns a new IP within the cache TTL, validation
            # must force-refresh the topology instead of returning HTTP 400.
            new_metrics = f"http://{new_pod_ip}:8000/metrics"
            svc.collect_metrics(metrics_urls=(new_metrics,))
            self.assertEqual(topo_calls, 2)
            self.assertEqual(collector.collect_calls[-1], (new_metrics,))
            self.assertEqual(collector.netns_calls[-1], {new_metrics: 1001})

            # Repeated permanently blocked URLs inside the cooldown window must not
            # trigger another forced topology scan, and must still be rejected.
            blocked_url = f"http://{blocked_ip}:8000/metrics" if (blocked_ip := "198.51.100.99") else ""
            with self.assertRaises(ValueError):
                svc.collect_metrics(metrics_urls=(blocked_url,))
            self.assertEqual(topo_calls, 2)


if __name__ == "__main__":
    unittest.main()
