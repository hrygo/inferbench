"""End-to-end tests for non-experiment fleet & in-experiment control-plane observability."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from inferbench.adapters.collectors.ascend import AscendCollector
from inferbench.adapters.collectors.hygon import HygonCollector
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.domain.models import (
    CardTelemetry,
    ExperimentStatus,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.observability import (
    ObservabilitySeverity,
    evaluate_telemetry_alerts,
)
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.runner import CommandResult

_NS_PER_SEC = 1_000_000_000


class _FakeCmdRunner:
    def __init__(self, stdout: str) -> None:
        self._stdout = stdout

    def run(self, argv: tuple[str, ...] | list[str], *, timeout_sec: float = 5.0, cwd: str | None = None, env: Any = None) -> CommandResult:
        _ = (timeout_sec, cwd, env)
        return CommandResult(argv=tuple(argv), returncode=0, stdout=self._stdout, stderr="", timed_out=False)


class _FakeObservabilityTransport:
    def __init__(self) -> None:
        self.history_samples: list[dict[str, Any]] = []
        self.sampler_running = True
        self.local_poll_count = 0
        self.metric_calls = 0

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True, "node_id": node.node_id}

    def capabilities(self, node: Node) -> NodeCapabilities:
        return NodeCapabilities(arch=node.arch, vendor=node.vendor, card_count=node.card_count)

    def collect_preflight(self, node: Node) -> bytes:
        _ = node
        return b"preflight"

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        _ = ports
        return {"node_id": node.node_id, "endpoints": [{"port": 30000, "ok": True, "models": ["DeepSeek-V4-Flash"]}]}

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        _ = ports
        return {
            "node_id": node.node_id,
            "processes": [
                {
                    "port": 30000,
                    "pid": 1234,
                    "process_name": "python3",
                    "engine_hint": "sglang",
                    "cmdline_redacted": ["python3", "-m", "sglang.launch_server", "--tp-size", "4"],
                    "key_flags": {"--tp-size": "4"},
                }
            ],
        }

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        _ = metrics_urls
        self.metric_calls += 1
        return TelemetrySample(
            ts_ns=(5000 + self.metric_calls) * _NS_PER_SEC,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_used_gib=100.0,
            hbm_total_gib=288.0,
            hbm_peak_pct=42.0,
            card_util_avg_pct=65.0,
            card_util_min_pct=60.0,
            card_util_max_pct=70.0,
            card_util_imbalance_pct=10.0,
            card_temp_max_c=61.0,
            card_power_total_w=640.0,
            host_ram_pct=38.0,
            cpu_util_pct=29.5,
            engine_kv_cache_usage_pct=52.0,
            engine_cache_hit_rate=0.73,
            engine_running_requests=4,
            engine_queue_depth=1,
            cards=(
                CardTelemetry(card_index=0, hbm_used_gib=50.0, hbm_total_gib=144.0, hbm_pct=34.7, util_pct=60.0, temp_c=59.0, power_w=310.0, health_ok=True),
                CardTelemetry(card_index=1, hbm_used_gib=50.0, hbm_total_gib=144.0, hbm_pct=34.7, util_pct=70.0, temp_c=61.0, power_w=330.0, health_ok=True),
            ),
        )

    def telemetry_history(self, node: Node, *, since_ts_ns: int = 0, until_ts_ns: int | None = None, limit: int = 500) -> dict[str, Any]:
        _ = (node, until_ts_ns)
        matched = [s for s in self.history_samples if int(s["ts_ns"]) >= since_ts_ns][:limit]
        return {"samples": matched, "count": len(matched), "has_more": False}

    def telemetry_status(self, node: Node) -> dict[str, Any]:
        return {"node_id": node.node_id, "running": self.sampler_running, "interval_sec": 5.0}

    def start_telemetry_sampler(self, node: Node, *, interval_sec: float | None = None, metrics_urls: tuple[str, ...] | None = None) -> dict[str, Any]:
        _ = metrics_urls
        self.sampler_running = True
        return {"node_id": node.node_id, "running": True, "interval_sec": interval_sec or 5.0}

    def stop_telemetry_sampler(self, node: Node) -> dict[str, Any]:
        self.sampler_running = False
        return {"node_id": node.node_id, "running": False, "interval_sec": 5.0}

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Lease:
        _ = ttl_sec
        return Lease(node_id=node.node_id, run_id=run_id, idempotency_key=idempotency_key, holder="cp", acquired_at="", expires_at="")

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        _ = ttl_sec
        return Lease(node_id=node.node_id, run_id=run_id, idempotency_key=run_id, holder="cp", acquired_at="", expires_at="")

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        _ = (node, run_id)
        return True

    def start_local_bench(self, node: Node, *, job_id: str, spec: StageSpec, run_id: str = "") -> dict[str, Any]:
        _ = (node, spec, run_id)
        self.local_poll_count = 0
        return {"ok": True, "job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        _ = (node, job_id)
        self.local_poll_count += 1
        if self.local_poll_count == 1:
            return {
                "status": "running",
                "progress": {
                    "completed": 4,
                    "total": 8,
                    "ok_count": 4,
                    "error_count": 0,
                    "in_flight": 2,
                    "elapsed_sec": 1.2,
                    "eta_sec": 1.2,
                    "current_rps": 3.3,
                    "current_tps": 120.5,
                    "win_rps": 3.5,
                    "win_tps": 135.0,
                    "ttft_p50_ms": 110.0,
                    "ttft_p95_ms": 180.0,
                    "tpot_p95_ms": 18.0,
                    "phase": "running",
                },
            }
        return {
            "status": "completed",
            "result": NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile="smoke",
                load_mode=LoadMode.LOCAL_AGENT,
                model="DeepSeek-V4-Flash",
                concurrency=2,
                total_requests=8,
                ok_count=8,
                error_count=0,
                wall_sec=2.4,
                ttft_p95_ms=175.0,
                tpot_p95_ms=17.5,
                agg_output_tps=130.0,
            ).to_dict(),
            "traces": [],
        }

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        _ = (node, job_id)
        return True


class _FakeProgressRouter:
    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        _ = (work_dir, job_id)
        if progress_cb is not None:
            progress_cb(
                {
                    "completed": 2,
                    "total": 4,
                    "ok_count": 2,
                    "error_count": 0,
                    "in_flight": 2,
                    "elapsed_sec": 0.5,
                    "eta_sec": 0.5,
                    "current_rps": 4.0,
                    "current_tps": 210.0,
                    "win_rps": 4.2,
                    "win_tps": 225.0,
                    "ttft_p95_ms": 150.0,
                    "tpot_p95_ms": 16.0,
                    "phase": "running",
                }
            )
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=spec.engine,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=1.0,
                ttft_p95_ms=140.0,
                tpot_p95_ms=15.0,
                agg_output_tps=220.0,
            )
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        _ = (engine_type, job_id)
        return True


class TestControlPlaneObservability(unittest.TestCase):
    def test_per_card_telemetry_parsing_hygon_and_ascend(self) -> None:
        hy_out = (
            "GPU[0]\t: VRAM Total Memory (B): 154618822656\n"
            "GPU[0]\t: VRAM Total Used Memory (B): 77309411328\n"
            "GPU[1]\t: VRAM Total Memory (B): 154618822656\n"
            "GPU[1]\t: VRAM Total Used Memory (B): 38654705664\n"
            "GPU[0]\t: DCU use (%): 82\n"
            "GPU[1]\t: DCU use (%): 40\n"
            "GPU[0]\t: Temperature (C): 66\n"
            "GPU[1]\t: Temperature (C): 58\n"
            "GPU[0]\t: Power (W): 340\n"
            "GPU[1]\t: Power (W): 260\n"
        )
        hy = HygonCollector(_FakeCmdRunner(hy_out)).collect(node_id="hy-1")
        self.assertEqual(len(hy.cards), 2)
        self.assertAlmostEqual(hy.cards[0].hbm_pct or 0.0, 50.0, places=1)
        self.assertEqual(hy.cards[1].util_pct, 40.0)
        self.assertEqual(hy.cards[0].temp_c, 66.0)
        self.assertEqual(hy.cards[1].power_w, 260.0)

        npu_out = (
            "| 0   910B3  | OK   | 42.5  56  | 32768 / 65536 |\n"
            "| 1   910B3  | Warning | 55.0  71 | 49152 / 65536 |\n"
        )
        asc = AscendCollector(_FakeCmdRunner(npu_out)).collect(node_id="asc-1")
        self.assertEqual(len(asc.cards), 2)
        self.assertAlmostEqual(asc.cards[0].hbm_pct or 0.0, 50.0, places=1)
        self.assertAlmostEqual(asc.cards[1].hbm_pct or 0.0, 75.0, places=1)
        self.assertTrue(asc.cards[0].health_ok)
        self.assertFalse(asc.cards[1].health_ok)

    def test_alert_evaluation_pure_thresholds_and_retracted_delta(self) -> None:
        prev = TelemetrySample(ts_ns=10 * _NS_PER_SEC, node_id="n1", vendor=Vendor.HYGON, engine_retracted_total=2)
        cur = TelemetrySample(
            ts_ns=20 * _NS_PER_SEC,
            node_id="n1",
            vendor=Vendor.HYGON,
            hbm_peak_pct=93.5,
            engine_kv_cache_usage_pct=84.0,
            card_util_imbalance_pct=30.0,
            card_temp_max_c=89.0,
            hw_health_ok=False,
            engine_retracted_total=5,
        )
        alerts = evaluate_telemetry_alerts(cur, prev_sample=prev, run_id="r1")
        types = {a.event_type: a.severity for a in alerts}
        self.assertEqual(types["hbm_critical"], ObservabilitySeverity.CRITICAL)
        self.assertEqual(types["kv_cache_high"], ObservabilitySeverity.WARN)
        self.assertEqual(types["card_imbalance"], ObservabilitySeverity.WARN)
        self.assertEqual(types["card_temp_critical"], ObservabilitySeverity.CRITICAL)
        self.assertEqual(types["hw_health_fault"], ObservabilitySeverity.CRITICAL)
        self.assertEqual(types["engine_retracted_spike"], ObservabilitySeverity.CRITICAL)

    def test_sqlite_telemetry_rollup_auto_routing_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SqliteTelemetryStore(Path(td) / "telemetry.db")
            base_s = 1_700_000_000
            batch = []
            for i in range(120):
                sample = TelemetrySample(
                    ts_ns=(base_s + i * 30) * _NS_PER_SEC,
                    node_id="n1",
                    vendor=Vendor.HYGON,
                    hbm_peak_pct=40.0 + (i % 15),
                    cpu_util_pct=20.0 + (i % 10),
                    engine_retracted_total=i // 40,
                )
                batch.append((sample, {"node_id": "n1", "source_mode": "idle"}))
            inserted = store.insert_node_samples(batch)
            self.assertEqual(inserted, 120)

            now_ns = (base_s + 120 * 30) * _NS_PER_SEC
            stats = store.run_rollup_and_retention(
                now_ns=now_ns,
                raw_idle_ttl_sec=600,
                rollup_1m_ttl_sec=86400,
                rollup_15m_ttl_sec=86400,
            )
            self.assertGreater(stats["rollup_1m_rows"], 0)
            self.assertGreater(stats["rollup_15m_rows"], 0)
            self.assertGreater(stats["pruned_raw_idle"], 0)

            # Auto-route 24h window to 1m rollup (even if queried across > 2h)
            res_1m = store.query_node_telemetry(
                "n1",
                since_ts_ns=(now_ns - 6 * 3600 * _NS_PER_SEC),
                until_ts_ns=now_ns,
                granularity="auto",
                limit=50,
            )
            self.assertEqual(res_1m["granularity"], "1m")
            self.assertGreater(res_1m["count"], 0)
            self.assertIn("cpu_util_pct", res_1m["samples"][0])
            self.assertNotIn("host_cpu_pct", res_1m["samples"][0])

    def test_fleet_observer_sync_heartbeat_and_http_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transport = _FakeObservabilityTransport()
            t0 = int(time.time()) - 25
            transport.history_samples = [
                {
                    "ts_ns": (t0 + i * 5) * _NS_PER_SEC,
                    "node_id": "node-a",
                    "vendor": "hygon",
                    "hbm_peak_pct": 50.0 + i,
                    "card_util_avg_pct": 70.0,
                    "cpu_util_pct": 33.0,
                    "engine_kv_cache_usage_pct": 60.0,
                    "cards": [{"card_index": 0, "hbm_pct": 50.0 + i, "util_pct": 70.0, "temp_c": 62.0, "power_w": 300.0, "health_ok": True}],
                }
                for i in range(4)
            ]
            svc = ControlPlaneService(state_dir=Path(td) / "cp", cluster_token="tok", transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "127.0.0.1", "vendor": "hygon", "arch": "x86_64"})

            # Sync incremental batch + metadata
            res = svc.fleet_observer.sync_once()
            self.assertEqual(res["synced_nodes"], 1)
            self.assertEqual(res["ingested_samples"], 4)

            # Second sync uses cursor and does not duplicate
            res2 = svc.fleet_observer.sync_once()
            self.assertEqual(res2["ingested_samples"], 0)

            client = TestClient(create_control_fastapi_app(svc))
            hdr = {"X-Cluster-Token": "tok"}

            # Heartbeat piggyback ingests latest sample
            hb = client.post(
                "/v1/nodes/node-a/heartbeat",
                headers=hdr,
                json={
                    "latest_telemetry": {
                        "ts_ns": (t0 + 100) * _NS_PER_SEC,
                        "node_id": "node-a",
                        "vendor": "hygon",
                        "hbm_peak_pct": 94.0,
                        "cpu_util_pct": 55.0,
                    },
                    "sampler_status": {"running": True, "interval_sec": 5.0},
                },
            )
            self.assertEqual(hb.status_code, 200)

            ov = client.get("/v1/observability/overview", headers=hdr)
            self.assertEqual(ov.status_code, 200)
            ov_data = ov.json()
            self.assertEqual(ov_data["node_counts"]["online"], 1)
            self.assertGreaterEqual(ov_data["alerts_1h"]["critical"], 1)

            nobs = client.get("/v1/nodes/node-a/observability", headers=hdr)
            self.assertEqual(nobs.status_code, 200)
            self.assertEqual(len(nobs.json()["processes"]), 1)
            self.assertEqual(len(nobs.json()["models"]), 1)

            ntel = client.get(
                f"/v1/nodes/node-a/telemetry?since_ts_ns={t0 * _NS_PER_SEC}&until_ts_ns={(t0 + 200) * _NS_PER_SEC}",
                headers=hdr,
            )
            self.assertEqual(ntel.status_code, 200)
            self.assertEqual(ntel.json()["count"], 5)

            stop_r = client.post("/v1/nodes/node-a/telemetry/sampler/stop", headers=hdr)
            self.assertEqual(stop_r.status_code, 200)
            self.assertFalse(stop_r.json()["running"])

            start_r = client.post("/v1/nodes/node-a/telemetry/sampler/start", headers=hdr, json={"interval_sec": 3.0})
            self.assertEqual(start_r.status_code, 200)
            self.assertTrue(start_r.json()["running"])

            # list_nodes includes telemetry_summary
            nodes = client.get("/v1/nodes", headers=hdr).json()
            self.assertIsNotNone(nodes[0]["telemetry_summary"])
            self.assertEqual(nodes[0]["telemetry_summary"]["hbm_peak_pct"], 94.0)

            # Delete cleans up snapshot
            del_r = client.delete("/v1/nodes/node-a", headers=hdr)
            self.assertEqual(del_r.status_code, 200)
            self.assertIsNone(svc.telemetry_store.get_node_snapshot("node-a"))

    def test_experiment_local_agent_progress_and_restart_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "cp"
            transport = _FakeObservabilityTransport()
            svc = ControlPlaneService(
                state_dir=state_dir,
                cluster_token="tok",
                transport=transport,
                loadgen_router=_FakeProgressRouter(),
            )
            svc.register_node({"node_id": "n-loc", "host_ip": "127.0.0.1", "vendor": "hygon", "arch": "x86_64"})
            planned = svc.plan_experiment(
                {
                    "name": "local-obs-test",
                    "stages": [
                        {
                            "stage_name": "01_smoke",
                            "node_id": "n-loc",
                            "profile": "smoke",
                            "load_mode": "local_agent",
                            "engine": "httpx",
                            "target_urls": ["http://127.0.0.1:30000"],
                            "concurrency": 2,
                            "num_requests": 8,
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            ver = planned["experiment"]["resource_version"]
            run = svc.orchestrator.confirm_and_run(
                exp_id,
                expected_version=ver,
                idempotency_key="idem_local_obs",
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)

            # Restart ControlPlaneService pointing at same state_dir — telemetry persists in telemetry.db!
            svc2 = ControlPlaneService(state_dir=state_dir, cluster_token="tok", transport=transport)
            tel = svc2.get_run_telemetry(run.run_id, include_progress=True, pad_sec=60)
            self.assertGreaterEqual(len(tel["samples"]), 2)
            self.assertGreaterEqual(len(tel["progress_series"]), 1)
            self.assertEqual(tel["progress_series"][0]["win_tps"], 135.0)
            self.assertEqual(len(tel["stage_bands"]), 1)
            self.assertGreaterEqual(len(tel["annotations"]), 2)

            # Verify handback_v2 artifact still written cleanly
            run_dir = Path(run.artifact_dir)
            self.assertTrue((run_dir / "telemetry.jsonl.gz").is_file())


if __name__ == "__main__":
    unittest.main()
