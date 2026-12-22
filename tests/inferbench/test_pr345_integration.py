"""Joint regressions across topology (#3), observability (#4), and installer (#5)."""

from __future__ import annotations

import json
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from inferbench.adapters.collectors.inference_discovery import (
    _probe_instance_endpoints,
    analyze_inference_process,
)
from inferbench.adapters.packaging import OfflineKitBuilder
from inferbench.domain.topology import ContainerWorkload
from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar
from inferbench.interfaces.cli.main import _cmd_serve_agent
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

_REPO_ROOT = Path(__file__).resolve().parents[2]


class TestTopologyObservabilityJointContract(unittest.TestCase):
    def test_heartbeat_state_and_http_surfaces_share_control_service(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok_joint")
            svc.register_node(
                {
                    "node_id": "N-JOINT",
                    "host_ip": "10.44.0.2",
                    "vendor": "hygon",
                    "arch": "x86_64",
                    "card_count": 8,
                }
            )
            ts_ns = time.time_ns()
            first = svc.heartbeat_node(
                "N-JOINT",
                {
                    "latest_telemetry": {
                        "ts_ns": ts_ns,
                        "node_id": "N-JOINT",
                        "vendor": "hygon",
                        "hbm_peak_pct": 87.5,
                        "cpu_util_pct": 42.0,
                        "collector_status": "ok",
                    },
                    "sampler_status": {"running": True, "interval_sec": 5.0},
                },
            )
            self.assertTrue(first["topology_sync_needed"])
            snap = svc.telemetry_store.get_node_snapshot("N-JOINT")
            self.assertIsNotNone(snap)
            self.assertEqual(snap["sample"]["hbm_peak_pct"], 87.5)
            self.assertTrue(snap["sampler_status"]["running"])

            ingested = svc.ingest_node_topology(
                "N-JOINT",
                {
                    "node_id": "N-JOINT",
                    "host_ip": "10.44.0.2",
                    "services": [
                        {
                            "instance_id": "N-JOINT:sglang:30000",
                            "node_id": "N-JOINT",
                            "engine": "sglang",
                            "role": "prefill",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "endpoints": [
                                {
                                    "endpoint_id": "N-JOINT:sglang:30000:openai_api",
                                    "kind": "openai_api",
                                    "url": "http://10.44.0.2:30000",
                                    "host": "10.44.0.2",
                                    "port": 30000,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                },
            )
            self.assertTrue(ingested["changed"])
            fingerprint = ingested["fingerprint"]

            second = svc.heartbeat_node(
                "N-JOINT",
                {
                    "topology_fingerprint": fingerprint,
                    "latest_telemetry": {
                        "ts_ns": ts_ns + 1_000_000,
                        "node_id": "N-JOINT",
                        "vendor": "hygon",
                        "hbm_peak_pct": 88.5,
                        "cpu_util_pct": 43.0,
                        "collector_status": "ok",
                    },
                },
            )
            self.assertFalse(second["topology_sync_needed"])

            # A heartbeat without a topology fingerprint is not proof of sync,
            # even when an older snapshot already exists.
            self.assertTrue(
                svc.topology.needs_sync("N-JOINT", None)
            )
            self.assertFalse(svc.topology.needs_sync("N-JOINT", fingerprint))

            overview = svc.get_observability_overview()
            self.assertEqual(overview["node_counts"]["online"], 1)
            self.assertEqual(overview["nodes"][0]["hbm_peak_pct"], 88.5)

            headers = {"X-Cluster-Token": "tok_joint"}
            with TestClient(create_control_fastapi_app(svc)) as client:
                obs_resp = client.get("/v1/observability/overview", headers=headers)
                topo_resp = client.get("/v1/topology/global", headers=headers)
            self.assertEqual(obs_resp.status_code, 200)
            self.assertEqual(topo_resp.status_code, 200)
            self.assertEqual(obs_resp.json()["node_counts"]["total"], 1)
            self.assertEqual(topo_resp.json()["summary"]["cluster_count"], 1)

    def test_registrar_unions_telemetry_heartbeat_and_topology_push(self) -> None:
        calls: list[dict[str, object]] = []
        fingerprint = ["fp_one"]

        def fake_request(
            method: str,
            url: str,
            body: dict[str, object] | None,
            _headers: dict[str, str],
            _timeout: float,
        ) -> tuple[int, str]:
            calls.append({"method": method, "url": url, "body": dict(body or {})})
            if url.endswith("/v1/nodes/register"):
                return 200, json.dumps({"ok": True})
            if url.endswith("/topology"):
                return 200, json.dumps({"changed": True, "revision_no": 1})
            if url.endswith("/heartbeat"):
                return 200, json.dumps({"ok": True, "topology_sync_needed": True})
            return 200, "{}"

        registrar = ControlPlaneRegistrar(
            control_url="http://10.44.0.1:8800",
            cluster_token="tok_joint",
            node_id="N-JOINT",
            agent_port=8810,
            vendor="hygon",
            host_ip="10.44.0.2",
            capabilities_fn=lambda: {"arch": "x86_64", "vendor": "hygon", "card_count": 8},
            telemetry_snapshot_fn=lambda: {"ts_ns": 42, "hbm_peak_pct": 77.0},
            sampler_status_fn=lambda: {"running": True, "interval_sec": 5.0},
            topology_fn=lambda: {
                "node_id": "N-JOINT",
                "host_ip": "10.44.0.2",
                "fingerprint": fingerprint[0],
                "services": [],
            },
            request_fn=fake_request,
        )

        self.assertTrue(registrar.register_once())
        topology_calls = [c for c in calls if str(c["url"]).endswith("/topology")]
        register_call = next(c for c in calls if str(c["url"]).endswith("/v1/nodes/register"))
        self.assertEqual(register_call["body"]["host_ip"], "10.44.0.2")
        self.assertEqual(len(topology_calls), 1)
        self.assertEqual(topology_calls[0]["body"]["fingerprint"], "fp_one")

        fingerprint[0] = "fp_two"
        self.assertTrue(registrar.heartbeat_once())
        heartbeat_call = next(c for c in calls if str(c["url"]).endswith("/heartbeat"))
        self.assertEqual(heartbeat_call["body"]["latest_telemetry"]["hbm_peak_pct"], 77.0)
        self.assertTrue(heartbeat_call["body"]["sampler_status"]["running"])
        self.assertEqual(heartbeat_call["body"]["topology_fingerprint"], "fp_one")
        topology_calls = [c for c in calls if str(c["url"]).endswith("/topology")]
        self.assertEqual(len(topology_calls), 2)
        self.assertEqual(topology_calls[-1]["body"]["fingerprint"], "fp_two")

    def test_cli_uses_same_route_host_for_agent_and_registration(self) -> None:
        args = SimpleNamespace(
            node_id="N-CLI",
            cluster_token="tok_cli",
            vendor="hygon",
            control_url="http://10.50.0.1:8800",
            host_ip="",
            host="0.0.0.0",
            port=8810,
            work_dir="/tmp/inferbench-agent-test",
            allow_remote_metrics_urls=False,
            telemetry_interval=5.0,
            no_auto_sampler=False,
            heartbeat_interval=15.0,
        )
        with (
            mock.patch("inferbench.adapters.collectors.hygon.HygonCollector", return_value=mock.sentinel.collector),
            mock.patch("inferbench.adapters.loadgen.build_default_loadgen_router", return_value=mock.sentinel.router),
            mock.patch("inferbench.adapters.runner.subprocess_runner.SubprocessCommandRunner", return_value=mock.sentinel.runner),
            mock.patch("inferbench.interfaces.agent_api.app.NodeAgentService") as service_cls,
            mock.patch("inferbench.interfaces.agent_api.app.create_agent_fastapi_app", return_value=mock.sentinel.app),
            mock.patch("inferbench.interfaces.agent_api.registrar.ControlPlaneRegistrar") as registrar_cls,
            mock.patch("inferbench.interfaces.agent_api.registrar.detect_host_ip", return_value="10.50.0.9") as detect,
            mock.patch("uvicorn.run"),
        ):
            self.assertEqual(_cmd_serve_agent(args), 0)

        detect.assert_called_once_with("http://10.50.0.1:8800", "")
        self.assertEqual(service_cls.call_args.kwargs["host_ip"], "10.50.0.9")
        self.assertEqual(registrar_cls.call_args.kwargs["host_ip"], "10.50.0.9")
        self.assertEqual(registrar_cls.call_args.kwargs["control_url"], "http://10.50.0.1:8800")

    def test_non_host_network_pod_host_port_probe_fallback(self) -> None:
        container = ContainerWorkload(
            container_id="c" * 64,
            k8s_pod_name="vllm-0",
            k8s_pod_ip="10.244.9.5",
            host_network=False,
            ports=({"container_port": 8000, "host_port": 18000},),
        )
        instance = analyze_inference_process(
            node_id="K8S-01",
            host_ip="10.0.0.30",
            port=8000,
            pid=888,
            process_name="vllm",
            raw_cmdline=["vllm", "serve", "Qwen3", "--port", "8000"],
            container=container,
        )
        seen: list[str] = []

        def fake_get(url: str, _timeout: float) -> tuple[int, str]:
            seen.append(url)
            if url == "http://127.0.0.1:18000/v1/models":
                return 200, json.dumps({"data": [{"id": "Qwen3"}]})
            raise ConnectionRefusedError(url)

        probed = _probe_instance_endpoints(instance, "10.0.0.30", fake_get, container=container)
        self.assertIn("http://10.244.9.5:8000/v1/models", seen)
        self.assertIn("http://127.0.0.1:18000/v1/models", seen)
        api = next(ep for ep in probed.endpoints if ep.kind == "openai_api")
        self.assertEqual(api.url, "http://10.0.0.30:18000")

    def test_offline_kit_unions_topology_observability_analysis_and_installer_assets(self) -> None:
        builder = OfflineKitBuilder(_REPO_ROOT)
        with tempfile.TemporaryDirectory() as td:
            kit = builder.build(
                arches=("aarch64",),
                output_dir=Path(td),
                external_tools=(),
                self_contained_required=False,
            )[0]
            with tarfile.open(kit.archive_path, "r:gz") as tar:
                names = set(tar.getnames())

        required = {
            "inferbench/domain/topology.py",
            "inferbench/domain/observability.py",
            "inferbench/application/topology_service.py",
            "inferbench/application/fleet_observer.py",
            "inferbench/adapters/collectors/env_topology.py",
            "inferbench/adapters/collectors/inference_discovery.py",
            "inferbench/adapters/storage/telemetry_sqlite.py",
            "inferbench/adapters/storage/migrations/001_init.sql",
            "inferbench/adapters/storage/migrations/003_control_telemetry.sql",
            "inferbench/adapters/packaging/self_extract.py",
            "inferbench/interfaces/control_api/routes_topology.py",
            "inferbench/interfaces/control_api/routes_observability.py",
            "inferbench/interfaces/web_ui/app-topology.js",
            "inferbench/interfaces/web_ui/app-node-observe.js",
            "deploy/install-inferbench.sh",
            "deploy/inferbench-service.sh",
            "deploy/k8s/verify-installer-k8s.sh",
        }
        self.assertTrue(required <= names, sorted(required - names))
        self.assertIn("inferbench/adapters/storage/migrations/002_benchmark_warehouse.sql", names)


if __name__ == "__main__":
    unittest.main()
