"""WS-2A unit tests: Node Agent auth/protocol guards, lease watchdog orphan reaping & local bench."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.interfaces.agent_api import AgentAuthError, AgentLeaseWatchdog, NodeAgentService
from inferbench.ports.runner import CommandResult


class _StubRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")


class TestAgentLeaseAndApi(unittest.TestCase):
    def test_openapi_contract_includes_whitelisted_routes(self) -> None:
        from fastapi.testclient import TestClient

        from inferbench.interfaces.agent_api.app import create_agent_fastapi_app

        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-4",
            cluster_token="tok_secret_123",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        response = TestClient(create_agent_fastapi_app(svc)).get("/openapi.json")

        self.assertEqual(response.status_code, 200)
        paths = set(response.json()["paths"])
        self.assertTrue(
            {
                "/v1/health",
                "/v1/capabilities",
                "/v1/collect/metrics",
                "/v1/telemetry/history",
                "/v1/telemetry/status",
                "/v1/telemetry/sampler/start",
                "/v1/telemetry/sampler/stop",
                "/v1/models/probe",
                "/v1/processes/probe",
                "/v1/lease/acquire",
                "/v1/bench/start",
            }
            <= paths
        )

    def test_probe_processes_returns_redacted_fingerprints(self) -> None:
        from inferbench.adapters.collectors import ProcessFingerprint

        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-4",
            cluster_token="tok_secret_123",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        fake_fp = ProcessFingerprint(
            port=30000,
            pid=12345,
            process_name="python3",
            engine_hint="sglang",
            cmdline_redacted=("python3", "-m", "sglang.launch_server", "--tp-size", "8"),
            key_flags={"--tp-size": "8"},
        )
        res = svc.probe_processes(ports=(30000,), collector_fn=lambda ports: [fake_fp])
        self.assertEqual(res["node_id"], "node-4")
        self.assertEqual(len(res["processes"]), 1)
        self.assertEqual(res["processes"][0]["engine_hint"], "sglang")
        self.assertEqual(res["processes"][0]["key_flags"]["--tp-size"], "8")

    def test_auth_and_protocol_version_check(self) -> None:
        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-4",
            cluster_token="tok_secret_123",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        svc.verify_headers(token="tok_secret_123", protocol_version="1.0")
        with self.assertRaises(AgentAuthError):
            svc.verify_headers(token="wrong", protocol_version="1.0")
        with self.assertRaises(AgentAuthError):
            svc.verify_headers(token="tok_secret_123", protocol_version="2.0")

    def test_watchdog_reaps_orphan_jobs_on_expiry(self) -> None:
        wd = AgentLeaseWatchdog("node-4")
        wd.acquire(run_id="run_a", idempotency_key="ik1", holder="ctrl", ttl_sec=5)
        stopped: list[str] = []
        wd.register_job(job_id="job_1", run_id="run_a", stop_fn=lambda: (stopped.append("job_1") or True))
        # Simulate TTL expiry
        wd._lease_deadline_mono = time.monotonic() - 1.0
        killed = wd.reap_if_expired()
        self.assertEqual(killed, ["job_1"])
        self.assertEqual(stopped, ["job_1"])
        self.assertIsNone(wd.current_lease())

    def test_health_and_lease_lifecycle(self) -> None:
        runner = _StubRunner()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_abc",
                collector=HygonCollector(runner),
                loadgen_router=build_default_loadgen_router(runner),
                work_root=Path(td),
            )
            h = svc.health()
            self.assertTrue(h["ok"])
            self.assertEqual(h["node_id"], "node-4")
            lease = svc.acquire_lease(run_id="run_x", idempotency_key="ikx", holder="ctrl", ttl_sec=60)
            self.assertEqual(lease["run_id"], "run_x")
            with self.assertRaises(RuntimeError):
                svc.acquire_lease(run_id="run_y", idempotency_key="iky", holder="ctrl", ttl_sec=60)
            rel = svc.release_lease(run_id="run_x")
            self.assertTrue(rel["released"])


if __name__ == "__main__":
    unittest.main()
