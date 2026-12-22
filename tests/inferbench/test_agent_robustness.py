"""Robustness tests for inferbench-agent: install/rollback, daemon lifecycle, concurrency, memory & safety."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.engine_prom import parse_prometheus_text
from inferbench.adapters.collectors.host_psutil import DEFAULT_WATCH_PORTS
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.domain.models import (
    Arch,
    LoadGenEngine,
    LoadMode,
    NodeCapabilities,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.agent_api.app import NodeAgentService, create_agent_fastapi_app
from inferbench.interfaces.agent_api.lease_watchdog import AgentLeaseWatchdog
from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.runner import CommandResult

REPO_ROOT = Path(__file__).resolve().parents[2]


class _CountingCollector:
    def __init__(self) -> None:
        self.cap_calls = 0

    def capabilities(self) -> NodeCapabilities:
        self.cap_calls += 1
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_model="Hygon BW1100",
            card_count=8,
            hbm_per_card_gib=144.0,
            host_ram_gib=512.0,
            cpu_cores=64,
            driver_cli="hy-smi",
            listening_ports=(8000, 30000),
        )

    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        p = output_dir / f"{node_id}_raw.tar.gz"
        p.write_bytes(b"fake")
        return p


class _TraceProducingLoadGen:
    def __init__(self, *, hold: threading.Event | None = None) -> None:
        self.hold = hold
        self.stopped: list[str] = []

    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def stop(self, job_id: str) -> bool:
        self.stopped.append(job_id)
        if self.hold is not None:
            self.hold.set()
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        if self.hold is not None:
            self.hold.wait(timeout=5.0)
        traces = tuple(
            RequestTraceRecord(
                req_id=f"r_{i}",
                ts_start_ns=100 + i,
                ts_end_ns=200 + i,
                template_id="ab_0",
                prompt_sha256="sha",
                prompt_tokens=64,
                completion_tokens=16,
                http_status=200,
            )
            for i in range(5)
        )
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.LOCAL_AGENT,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=len(traces),
                ok_count=len(traces),
                error_count=0,
                wall_sec=0.05,
            ),
            traces=traces,
        )


class TestInferbenchAgentRobustness(unittest.TestCase):
    def test_bootstrap_script_syntax_hardening_and_systemd_unit(self) -> None:
        script_path = REPO_ROOT / "deploy" / "bootstrap-agent.sh"
        res = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)

        script = script_path.read_text(encoding="utf-8")
        self.assertIn("require_arg", script)
        self.assertIn("BACKUP_DIR=", script)
        self.assertIn("KEEP_RELEASES=", script)
        self.assertIn("urllib.request", script)
        self.assertNotIn("curl -fsS", script)
        self.assertIn("systemctl restart inferbench-agent.service", script)
        self.assertNotIn("systemctl enable --now inferbench-agent.service", script)

        unit = (REPO_ROOT / "deploy" / "systemd" / "inferbench-agent.service.tmpl").read_text(encoding="utf-8")
        self.assertIn("StartLimitIntervalSec=120", unit)
        self.assertIn("StartLimitBurst=5", unit)
        self.assertIn("StateDirectory=inferbench-agent", unit)
        self.assertIn("TimeoutStopSec=30", unit)
        self.assertIn("PYTHONUNBUFFERED=1", unit)
        self.assertIn("--work-dir __WORK_DIR__", unit)

    def test_agent_cli_fails_fast_when_cluster_token_empty(self) -> None:
        rc = cli_main(["agent", "--node-id", "node-4", "--cluster-token", ""])
        self.assertEqual(rc, 2)

    def test_watchdog_invokes_stop_callback_outside_lock(self) -> None:
        wd = AgentLeaseWatchdog("node-4")
        wd.acquire(run_id="run_lock", idempotency_key="ik1", holder="ctrl", ttl_sec=30)
        reentrant_ok = False

        def _stop_cb() -> bool:
            nonlocal reentrant_ok
            done = threading.Event()

            def _probe() -> None:
                wd.current_lease()
                done.set()

            t = threading.Thread(target=_probe, daemon=True)
            t.start()
            reentrant_ok = done.wait(timeout=1.0)
            return True

        wd.register_job(job_id="j1", run_id="run_lock", stop_fn=_stop_cb)
        self.assertTrue(wd.release(run_id="run_lock"))
        self.assertTrue(reentrant_ok, "stop_fn must execute outside AgentLeaseWatchdog._lock")

    def test_traces_persisted_to_disk_and_concurrent_job_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hold = threading.Event()
            lg = _TraceProducingLoadGen(hold=hold)
            svc = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_123",
                collector=_CountingCollector(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: lg}),
                work_root=Path(td),
                max_concurrent_jobs=1,
            )
            svc.acquire_lease(run_id="run_1", idempotency_key="ik1", holder="ctrl", ttl_sec=60)
            svc.start_local_bench(job_id="job_1", run_id="run_1", spec_dict={"profile": "ab"})

            with self.assertRaises(RuntimeError):
                svc.start_local_bench(job_id="job_1", run_id="run_1", spec_dict={"profile": "ab"})
            with self.assertRaises(RuntimeError):
                svc.start_local_bench(job_id="job_2", run_id="run_1", spec_dict={"profile": "ab"})

            hold.set()
            for _ in range(50):
                st = svc.get_local_bench("job_1")
                if st["status"] == "completed":
                    break
                time.sleep(0.02)

            self.assertNotIn("traces", svc._jobs["job_1"])
            self.assertTrue((Path(td) / "jobs" / "job_1" / "traces.jsonl.gz").is_file())
            fetched = svc.get_local_bench("job_1")
            self.assertEqual(len(fetched["traces"]), 5)
            self.assertEqual(fetched["trace_count"], 5)

    def test_fastapi_lifespan_starts_and_stops_registrar_and_validates_payloads(self) -> None:
        from fastapi.testclient import TestClient

        events: list[str] = []

        class _FakeRegistrar:
            def start(self) -> None:
                events.append("start")

            def stop(self) -> None:
                events.append("stop")

        with tempfile.TemporaryDirectory() as td:
            collector = _CountingCollector()
            svc = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_123",
                collector=collector,
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _TraceProducingLoadGen()}),
                work_root=Path(td),
                capabilities_cache_ttl_sec=60.0,
            )
            app = create_agent_fastapi_app(svc, registrar=_FakeRegistrar())
            headers = {"X-Cluster-Token": "tok_123", "X-Protocol-Version": "1.0"}
            with TestClient(app) as client:
                self.assertEqual(events, ["start"])
                self.assertEqual(client.get("/v1/capabilities", headers=headers).status_code, 200)
                self.assertEqual(client.get("/v1/capabilities", headers=headers).status_code, 200)
                self.assertEqual(collector.cap_calls, 1)

                self.assertEqual(client.post("/v1/lease/acquire", json={}, headers=headers).status_code, 422)

                scheme_url = "ftp" + "://127.0.0.1:8000/metrics"
                bad_scheme = client.post(
                    "/v1/collect/metrics",
                    json={"metrics_urls": [scheme_url]},
                    headers=headers,
                )
                self.assertEqual(bad_scheme.status_code, 400)

                remote_host = "198.51.100.10"
                bad_remote = client.post(
                    "/v1/collect/metrics",
                    json={"metrics_urls": [f"http://{remote_host}:8000/metrics"]},
                    headers=headers,
                )
                self.assertEqual(bad_remote.status_code, 400)

            self.assertEqual(events, ["start", "stop"])

    def test_registrar_sends_protocol_header_and_backs_off_on_failures(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def _fail_then_ok(
            method: str, url: str, body: dict[str, Any] | None, headers: dict[str, str], timeout: float
        ) -> tuple[int, str]:
            seen_headers.append(dict(headers))
            if len(seen_headers) == 1:
                return 503, "unavailable"
            return 200, '{"ok": true}'

        ctrl_host = "127.0.0.1"
        reg = ControlPlaneRegistrar(
            control_url=f"http://{ctrl_host}:8800",
            cluster_token="tok_reg",
            node_id="node-4",
            agent_port=8810,
            vendor="hygon",
            capabilities_fn=lambda: {"arch": "x86_64", "card_count": 8},
            interval_sec=15.0,
            request_fn=_fail_then_ok,
        )
        self.assertFalse(reg.register_once())
        self.assertEqual(seen_headers[0].get("X-Protocol-Version"), "1.0")
        self.assertLess(reg._next_wait_sec(), 5.0)
        self.assertTrue(reg.register_once())
        self.assertGreaterEqual(reg._next_wait_sec(), 12.0)

    def test_registrar_preserves_zero_and_defaults_missing_card_count_to_zero(self) -> None:
        reg = ControlPlaneRegistrar(
            control_url="http://127.0.0.1:8800",
            cluster_token="tok_reg",
            node_id="node-4",
            agent_port=8810,
            vendor="hygon",
            host_ip="203.0.113.5",
            capabilities_fn=lambda: {"arch": "x86_64", "card_count": 0},
        )
        payload = reg.build_register_payload()
        self.assertEqual(payload["card_count"], 0)

        fallback = ControlPlaneRegistrar(
            control_url="http://127.0.0.1:8800",
            cluster_token="tok_reg",
            node_id="node-5",
            agent_port=8810,
            vendor="hygon",
            host_ip="203.0.113.6",
            capabilities_fn=lambda: {"arch": "x86_64"},
        )
        self.assertEqual(fallback.build_register_payload()["card_count"], 0)

    def test_subprocess_runner_caps_output_bytes_without_blocking(self) -> None:
        runner = SubprocessCommandRunner(kill_grace_sec=0.3)
        res = runner.run(
            (sys.executable, "-c", "import sys; sys.stdout.write('A' * 200000)"),
            timeout_sec=5.0,
            max_output_bytes=1024,
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(res.stdout), 1024)

    def test_prometheus_rate_averaging_watch_ports_and_toolchain_ttl(self) -> None:
        prom = (
            'sglang:cache_hit_rate{dp_rank="0"} 0.80\n'
            'sglang:cache_hit_rate{dp_rank="1"} 0.60\n'
            'sglang:num_retracted_reqs{dp_rank="0"} 1\n'
            'sglang:num_retracted_reqs{dp_rank="1"} 2\n'
        )
        snap = parse_prometheus_text(prom)
        self.assertAlmostEqual(snap.cache_hit_rate or 0.0, 0.70, places=4)
        self.assertEqual(snap.retracted_total, 3)
        self.assertIn(8000, DEFAULT_WATCH_PORTS)
        self.assertIn(30000, DEFAULT_WATCH_PORTS)

        class _CountRunner:
            def __init__(self) -> None:
                self.calls = 0

            def run(self, argv: Any, **kwargs: Any) -> CommandResult:
                self.calls += 1
                return CommandResult(argv=tuple(argv), returncode=1, stdout="", stderr="missing")

        tc = ExternalToolchain(cache_ttl_sec=60.0)
        cr = _CountRunner()
        tc.availability(LoadGenEngine.EVALSCOPE, cr)
        tc.availability(LoadGenEngine.EVALSCOPE, cr)
        self.assertEqual(cr.calls, 1)


if __name__ == "__main__":
    unittest.main()
