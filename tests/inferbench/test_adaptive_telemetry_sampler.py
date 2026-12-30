"""Unit and integration tests for Issue #211 dual-aware adaptive telemetry sampling & instant wake."""

from __future__ import annotations

import math
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

from fastapi.testclient import TestClient

from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain.models import (
    Arch,
    LoadGenEngine,
    LoadMode,
    Node,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.agent_api import (
    BackgroundTelemetrySampler,
    NodeAgentService,
    TelemetryRingBuffer,
    create_agent_fastapi_app,
)
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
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
        _ = (timeout_sec, cwd, env, max_output_bytes)
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")


class _HoldingLoadGen:
    def __init__(self, release_ev: threading.Event) -> None:
        self._release_ev = release_ev

    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        _ = profile
        return True

    def stop(self, job_id: str) -> bool:
        _ = job_id
        self._release_ev.set()
        return True

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        _ = (work_dir, job_id, progress_cb)
        self._release_ev.wait(timeout=3.0)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.LOCAL_AGENT,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=1,
                ok_count=1,
                error_count=0,
                wall_sec=0.02,
            ),
            traces=(),
        )


def _wait_until(predicate: Any, *, timeout_sec: float = 2.0, poll_sec: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll_sec)
    return bool(predicate())


class TestAdaptiveTelemetrySampler(unittest.TestCase):
    def test_defaults_aligned_across_sampler_service_and_cli(self) -> None:
        buf = TelemetryRingBuffer(capacity=16)
        direct_sampler = BackgroundTelemetrySampler(buffer=buf, collect_fn=lambda _u: {})
        st_direct = direct_sampler.status()
        self.assertEqual(st_direct["interval_sec"], 5.0)
        self.assertEqual(st_direct["effective_interval_sec"], 5.0)
        self.assertEqual(st_direct["mode"], "fixed")

        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-default",
            cluster_token="tok_123",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        st_svc = svc.get_telemetry_sampler_status()
        self.assertEqual(st_svc["interval_sec"], 5.0)
        self.assertEqual(st_svc["idle_interval_sec"], 15.0)
        self.assertEqual(st_svc["effective_interval_sec"], 5.0)
        self.assertEqual(st_svc["mode"], "active")

        with mock.patch.dict(
            os.environ,
            {
                "INFERBENCH_TELEMETRY_INTERVAL_SEC": "5.0",
                "INFERBENCH_TELEMETRY_IDLE_INTERVAL_SEC": "15.0",
            },
            clear=False,
        ):
            parser = build_parser()
            args = parser.parse_args(["serve-agent", "--node-id", "n1", "--cluster-token", "tok"])
            self.assertEqual(args.telemetry_interval, 5.0)
            self.assertEqual(args.telemetry_idle_interval, 15.0)

        with mock.patch.dict(
            os.environ,
            {"INFERBENCH_TELEMETRY_IDLE_INTERVAL_SEC": "12.0"},
            clear=False,
        ):
            parser_env = build_parser()
            args_env = parser_env.parse_args(["serve-agent", "--node-id", "n1", "--cluster-token", "tok"])
            self.assertEqual(args_env.telemetry_idle_interval, 12.0)

    def test_idle_interval_clamped_to_15s_and_disabled_when_zero_or_equal(self) -> None:
        buf = TelemetryRingBuffer(capacity=16)

        clamped = BackgroundTelemetrySampler(
            buffer=buf,
            collect_fn=lambda _u: {},
            interval_sec=5.0,
            idle_interval_sec=45.0,
            activity_probe_fn=lambda _s: False,
        )
        st_clamped = clamped.status()
        self.assertEqual(st_clamped["idle_interval_sec"], 15.0)
        self.assertEqual(st_clamped["mode"], "active")
        self.assertEqual(st_clamped["effective_interval_sec"], 5.0)

        disabled_zero = BackgroundTelemetrySampler(
            buffer=buf,
            collect_fn=lambda _u: {},
            interval_sec=5.0,
            idle_interval_sec=0.0,
            activity_probe_fn=lambda _s: False,
        )
        self.assertEqual(disabled_zero.status()["mode"], "fixed")
        self.assertEqual(disabled_zero.status()["effective_interval_sec"], 5.0)

        disabled_equal = BackgroundTelemetrySampler(
            buffer=buf,
            collect_fn=lambda _u: {},
            interval_sec=5.0,
            idle_interval_sec=5.0,
            activity_probe_fn=lambda _s: False,
        )
        self.assertEqual(disabled_equal.status()["mode"], "fixed")

        # When active interval exceeds 15s, max(active, min(idle, 15)) == active -> fixed mode.
        above_cap = BackgroundTelemetrySampler(
            buffer=buf,
            collect_fn=lambda _u: {},
            interval_sec=20.0,
            idle_interval_sec=30.0,
            activity_probe_fn=lambda _s: False,
        )
        self.assertEqual(above_cap.status()["mode"], "fixed")
        self.assertEqual(above_cap.status()["effective_interval_sec"], 20.0)

        with self.assertRaises(ValueError):
            BackgroundTelemetrySampler(
                buffer=buf,
                collect_fn=lambda _u: {},
                interval_sec=5.0,
                idle_interval_sec=float("nan"),
            )

    def test_sampler_switches_between_active_and_idle_with_hysteresis(self) -> None:
        runner = _StubRunner()
        collector = HygonCollector(runner)
        traffic_state = {"running_req": 4, "queue_depth": 0, "per_inst_req": 0}
        tick_done = threading.Event()
        next_tick_gate = threading.Event()
        observed_count = {"n": 0}

        def _fake_collect(*, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            _ = metrics_urls
            observed_count["n"] += 1
            per_inst = (
                ({"metrics_url": "metrics-endpoint-0", "running_requests": traffic_state["per_inst_req"]},)
                if traffic_state["per_inst_req"] > 0
                else ()
            )
            return TelemetrySample(
                ts_ns=1_000_000 + observed_count["n"] * 1000,
                node_id=node_id,
                vendor=Vendor.HYGON,
                engine_running_requests=traffic_state["running_req"],
                engine_queue_depth=traffic_state["queue_depth"],
                per_instance=per_inst,
            )

        collector.collect = _fake_collect  # type: ignore[method-assign]
        svc = NodeAgentService(
            node_id="node-hyst",
            cluster_token="tok_hyst",
            collector=collector,
            loadgen_router=build_default_loadgen_router(runner),
            telemetry_sample_interval_sec=0.05,
            telemetry_idle_interval_sec=0.35,
            telemetry_idle_enter_streak=3,
        )

        orig_collect = svc._telemetry_sampler._collect_fn

        def _gated_collect(urls: tuple[str, ...]) -> dict[str, Any]:
            next_tick_gate.wait(timeout=2.0)
            next_tick_gate.clear()
            res = orig_collect(urls)
            tick_done.set()
            return res

        svc._telemetry_sampler._collect_fn = _gated_collect  # type: ignore[assignment]

        def _step_one_tick() -> dict[str, Any]:
            tick_done.clear()
            next_tick_gate.set()
            self.assertTrue(tick_done.wait(timeout=1.5))
            _wait_until(
                lambda: svc._telemetry_sampler._last_sample_ts_ns
                == 1_000_000 + observed_count["n"] * 1000,
                timeout_sec=0.5,
            )
            time.sleep(0.01)
            return svc.get_telemetry_sampler_status()

        try:
            svc.start_telemetry_sampler()

            # Tick 1: online traffic engine_running_requests=4 (no lease) -> stays active!
            st1 = _step_one_tick()
            self.assertEqual(st1["mode"], "active")
            self.assertEqual(st1["effective_interval_sec"], 0.05)
            self.assertEqual(st1["idle_streak"], 0)

            # Drop traffic to zero -> ticks 2 and 3 stay active (hysteresis streak 1 and 2).
            traffic_state["running_req"] = 0
            st2 = _step_one_tick()
            self.assertEqual(st2["mode"], "active")
            self.assertEqual(st2["idle_streak"], 1)
            self.assertEqual(st2["effective_interval_sec"], 0.05)

            st3 = _step_one_tick()
            self.assertEqual(st3["mode"], "active")
            self.assertEqual(st3["idle_streak"], 2)
            self.assertEqual(st3["effective_interval_sec"], 0.05)

            # Tick 4 (3rd consecutive idle sample) -> transitions smoothly to idle (0.35s).
            st4 = _step_one_tick()
            self.assertEqual(st4["mode"], "idle")
            self.assertEqual(st4["idle_streak"], 3)
            self.assertEqual(st4["effective_interval_sec"], 0.35)

            # Per-instance traffic returns -> next tick immediately shifts back to active with zero lag.
            traffic_state["per_inst_req"] = 2
            svc._telemetry_sampler.wake()
            st5 = _step_one_tick()
            self.assertEqual(st5["mode"], "active")
            self.assertEqual(st5["idle_streak"], 0)
            self.assertEqual(st5["effective_interval_sec"], 0.05)
        finally:
            next_tick_gate.set()
            svc.stop_telemetry_sampler()

    def test_activity_probe_guards_bool_and_nan_metrics(self) -> None:
        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-guard",
            cluster_token="tok_guard",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        self.assertFalse(svc._is_node_telemetry_active(None))
        self.assertFalse(
            svc._is_node_telemetry_active(
                {
                    "engine_running_requests": True,
                    "engine_queue_depth": math.nan,
                    "per_instance": [{"running_requests": False, "queue_depth": float("nan")}],
                }
            )
        )
        self.assertTrue(svc._is_node_telemetry_active({"engine_queue_depth": 1}))

    def test_acquire_lease_and_local_bench_wake_idle_sampler_under_100ms(self) -> None:
        runner = _StubRunner()
        collector = HygonCollector(runner)
        calls = {"n": 0}

        def _fake_collect(*, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            _ = metrics_urls
            calls["n"] += 1
            return TelemetrySample(
                ts_ns=2_000_000 + calls["n"] * 1000,
                node_id=node_id,
                vendor=Vendor.HYGON,
                engine_running_requests=0,
                engine_queue_depth=0,
            )

        collector.collect = _fake_collect  # type: ignore[method-assign]
        release_bench = threading.Event()
        with tempfile.TemporaryDirectory() as td:
            svc = NodeAgentService(
                node_id="node-wake",
                cluster_token="tok_wake",
                collector=collector,
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _HoldingLoadGen(release_bench)}),
                work_root=Path(td),
                telemetry_sample_interval_sec=0.05,
                telemetry_idle_interval_sec=15.0,
                telemetry_idle_enter_streak=1,
            )
            try:
                svc.start_telemetry_sampler()
                entered_idle = _wait_until(
                    lambda: svc.get_telemetry_sampler_status()["mode"] == "idle",
                    timeout_sec=1.0,
                )
                self.assertTrue(entered_idle)
                count_before_lease = svc.get_telemetry_sampler_status()["buffer"]["total_collected"]
                self.assertEqual(svc.get_telemetry_sampler_status()["effective_interval_sec"], 15.0)

                t0 = time.monotonic()
                svc.acquire_lease(
                    run_id="run_fast_c1",
                    idempotency_key="ik_fast_c1",
                    holder="control_plane",
                    ttl_sec=60,
                )
                woke = _wait_until(
                    lambda: svc.get_telemetry_sampler_status()["buffer"]["total_collected"]
                    > count_before_lease,
                    timeout_sec=0.5,
                    poll_sec=0.002,
                )
                wake_latency_sec = time.monotonic() - t0
                self.assertTrue(woke)
                self.assertLess(wake_latency_sec, 0.10, f"Wake took {wake_latency_sec:.4f}s (>= 100ms)")
                self.assertEqual(svc.get_telemetry_sampler_status()["mode"], "active")
                self.assertEqual(svc.get_telemetry_sampler_status()["effective_interval_sec"], 0.05)

                svc._telemetry_sampler._interval_sec = 5.0
                self.assertFalse(svc._telemetry_sampler.wake())

                svc._telemetry_sampler._interval_sec = 0.05
                svc.release_lease(run_id="run_fast_c1")
                re_idle = _wait_until(
                    lambda: svc.get_telemetry_sampler_status()["mode"] == "idle",
                    timeout_sec=1.0,
                )
                self.assertTrue(re_idle)
                svc._watchdog.acquire(
                    run_id="run_local_wake",
                    idempotency_key="ik_lw",
                    holder="control_plane",
                    ttl_sec=60,
                )
                count_before_bench = svc.get_telemetry_sampler_status()["buffer"]["total_collected"]
                t1 = time.monotonic()
                svc.start_local_bench(
                    job_id="job_wake_1",
                    run_id="run_local_wake",
                    spec_dict={"profile": "ab", "concurrency": 1, "num_requests": 1},
                )
                woke_bench = _wait_until(
                    lambda: svc.get_telemetry_sampler_status()["buffer"]["total_collected"]
                    > count_before_bench,
                    timeout_sec=0.5,
                    poll_sec=0.002,
                )
                self.assertTrue(woke_bench)
                self.assertLess(time.monotonic() - t1, 0.10)
                self.assertEqual(svc.get_telemetry_sampler_status()["mode"], "active")
            finally:
                release_bench.set()
                svc.shutdown()

    def test_explicit_sampler_start_and_http_routes_backward_compatibility(self) -> None:
        runner = _StubRunner()
        svc = NodeAgentService(
            node_id="node-http",
            cluster_token="tok_http",
            collector=HygonCollector(runner),
            loadgen_router=build_default_loadgen_router(runner),
        )
        app = create_agent_fastapi_app(svc)
        headers = {"X-Cluster-Token": "tok_http", "X-Protocol-Version": "1.0"}
        with TestClient(app) as client:
            r_adapt = client.post("/v1/telemetry/sampler/start", json={}, headers=headers)
            self.assertEqual(r_adapt.status_code, 200)
            body_adapt = r_adapt.json()
            self.assertTrue(body_adapt["running"])
            self.assertEqual(body_adapt["mode"], "active")
            self.assertEqual(body_adapt["interval_sec"], 5.0)
            self.assertEqual(body_adapt["idle_interval_sec"], 15.0)
            self.assertEqual(body_adapt["effective_interval_sec"], 5.0)

            r_fixed = client.post(
                "/v1/telemetry/sampler/start",
                json={"interval_sec": 1.0},
                headers=headers,
            )
            self.assertEqual(r_fixed.status_code, 200)
            body_fixed = r_fixed.json()
            self.assertEqual(body_fixed["mode"], "fixed")
            self.assertEqual(body_fixed["interval_sec"], 1.0)
            self.assertEqual(body_fixed["effective_interval_sec"], 1.0)

            r_reconf = client.post(
                "/v1/telemetry/sampler/start",
                json={"interval_sec": 2.0, "idle_interval_sec": 30.0},
                headers=headers,
            )
            self.assertEqual(r_reconf.status_code, 200)
            body_reconf = r_reconf.json()
            self.assertEqual(body_reconf["mode"], "active")
            self.assertEqual(body_reconf["interval_sec"], 2.0)
            self.assertEqual(body_reconf["idle_interval_sec"], 15.0)
            self.assertEqual(body_reconf["effective_interval_sec"], 2.0)

            r_status = client.get("/v1/telemetry/status", headers=headers)
            self.assertEqual(r_status.status_code, 200)
            self.assertEqual(r_status.json()["mode"], "active")

            r_stop = client.post("/v1/telemetry/sampler/stop", headers=headers)
            self.assertEqual(r_stop.status_code, 200)
            self.assertFalse(r_stop.json()["running"])

    def test_control_plane_proxies_optional_idle_interval_sec(self) -> None:
        captured: dict[str, Any] = {}

        class _CaptureTransport:
            def start_telemetry_sampler(
                self,
                node: Node,
                *,
                interval_sec: float | None = None,
                idle_interval_sec: float | None = None,
                metrics_urls: tuple[str, ...] | None = None,
            ) -> dict[str, Any]:
                captured["node_id"] = node.node_id
                captured["interval_sec"] = interval_sec
                captured["idle_interval_sec"] = idle_interval_sec
                captured["metrics_urls"] = metrics_urls
                return {
                    "node_id": node.node_id,
                    "running": True,
                    "mode": "active",
                    "interval_sec": interval_sec or 5.0,
                    "idle_interval_sec": min(idle_interval_sec or 15.0, 15.0),
                    "effective_interval_sec": interval_sec or 5.0,
                }

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="ctrl_tok",
                transport=_CaptureTransport(),  # type: ignore[arg-type]
                auto_start_fleet_observer=False,
            )
            try:
                svc.register_node(
                    {
                        "node_id": "node-cp",
                        "host_ip": "127.0.0.1",
                        "vendor": "hygon",
                        "arch": Arch.X86_64.value,
                    }
                )
                client = TestClient(create_control_fastapi_app(svc))
                resp = client.post(
                    "/v1/nodes/node-cp/telemetry/sampler/start",
                    headers={"X-Cluster-Token": "ctrl_tok"},
                    json={"interval_sec": 3.0, "idle_interval_sec": 12.0},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(captured["interval_sec"], 3.0)
                self.assertEqual(captured["idle_interval_sec"], 12.0)
                self.assertEqual(resp.json()["mode"], "active")
            finally:
                svc.shutdown()


if __name__ == "__main__":
    unittest.main()
