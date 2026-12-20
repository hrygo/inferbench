"""Unit tests for P2 TelemetryRingBuffer, BackgroundTelemetrySampler, and NodeAgentService wiring."""

from __future__ import annotations

import time
import unittest
from typing import Mapping, Sequence

from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain.models import TelemetrySample, Vendor
from inferbench.interfaces.agent_api import BackgroundTelemetrySampler, NodeAgentService, TelemetryRingBuffer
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


class TestTelemetryRingBuffer(unittest.TestCase):
    def test_fifo_capacity_and_overwrite_accounting(self) -> None:
        buf = TelemetryRingBuffer(capacity=3)
        for i in range(5):
            buf.append({"ts_ns": 1000 + i, "node_id": "node-0", "card_util_avg_pct": float(i * 10)})
        res = buf.query(since_ts_ns=0, limit=10)
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["size"], 3)
        self.assertEqual(res["capacity"], 3)
        self.assertEqual(res["total_collected"], 5)
        self.assertEqual(res["dropped_overwritten"], 2)
        self.assertEqual(res["oldest_ts_ns"], 1002)
        self.assertEqual(res["newest_ts_ns"], 1004)
        self.assertEqual([s["ts_ns"] for s in res["samples"]], [1002, 1003, 1004])

    def test_window_pull_cursor_and_latest_limit(self) -> None:
        buf = TelemetryRingBuffer(capacity=20)
        for i in range(10):
            buf.append({"ts_ns": 100 + i * 10, "val": i})

        # Unbounded read with limit returns the most recent items in ascending order
        latest = buf.query(since_ts_ns=0, limit=3)
        self.assertEqual([s["ts_ns"] for s in latest["samples"]], [170, 180, 190])
        self.assertTrue(latest["has_more"])

        # Cursor read returns from since_ts_ns forward without skipping
        page1 = buf.query(since_ts_ns=120, limit=3)
        self.assertEqual([s["ts_ns"] for s in page1["samples"]], [120, 130, 140])
        self.assertTrue(page1["has_more"])

        # Range-bounded read with until_ts_ns
        bounded = buf.query(since_ts_ns=120, until_ts_ns=150, limit=10)
        self.assertEqual([s["ts_ns"] for s in bounded["samples"]], [120, 130, 140, 150])
        self.assertFalse(bounded["has_more"])

    def test_background_sampler_periodic_and_error_resilient(self) -> None:
        buf = TelemetryRingBuffer(capacity=16)
        calls = {"n": 0}
        seen_urls: list[tuple[str, ...]] = []
        fake_endpoint = ("metrics-endpoint-0",)

        def _collect(urls: tuple[str, ...]) -> dict[str, object]:
            calls["n"] += 1
            seen_urls.append(urls)
            if calls["n"] == 2:
                raise RuntimeError("transient scrape failure")
            return {"ts_ns": 1000 + calls["n"], "node_id": "node-0"}

        sampler = BackgroundTelemetrySampler(
            buffer=buf,
            collect_fn=_collect,
            interval_sec=0.2,
            metrics_urls=fake_endpoint,
        )
        st0 = sampler.start()
        self.assertTrue(st0["running"])
        deadline = time.monotonic() + 2.0
        while buf.stats()["total_collected"] < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        st_end = sampler.stop(timeout_sec=2.0)

        self.assertFalse(st_end["running"])
        self.assertGreaterEqual(buf.stats()["total_collected"], 2)
        self.assertGreaterEqual(st_end["error_count"], 1)
        self.assertIn("transient scrape failure", st_end["last_error"])
        self.assertEqual(seen_urls[0], fake_endpoint)

    def test_node_agent_service_records_and_exposes_telemetry_history(self) -> None:
        runner = _StubRunner()
        collector = HygonCollector(runner)
        seq = {"i": 0}

        def _fake_collect(*, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            seq["i"] += 1
            return TelemetrySample(
                ts_ns=5000 + seq["i"] * 100,
                node_id=node_id,
                vendor=Vendor.HYGON,
                card_util_avg_pct=50.0 + seq["i"],
            )

        collector.collect = _fake_collect  # type: ignore[method-assign]
        svc = NodeAgentService(
            node_id="node-4",
            cluster_token="tok_secret_123",
            collector=collector,
            loadgen_router=build_default_loadgen_router(runner),
            telemetry_buffer_capacity=10,
        )
        svc.collect_metrics()
        svc.collect_metrics()

        hist = svc.get_telemetry_history(since_ts_ns=0, limit=10)
        self.assertEqual(hist["node_id"], "node-4")
        self.assertEqual(hist["count"], 2)
        self.assertEqual([s["ts_ns"] for s in hist["samples"]], [5100, 5200])

        health = svc.health()
        self.assertIn("telemetry_sampler", health)
        self.assertEqual(health["telemetry_sampler"]["buffer"]["size"], 2)

        st_on = svc.start_telemetry_sampler(interval_sec=0.2)
        self.assertTrue(st_on["running"])
        time.sleep(0.35)
        st_off = svc.stop_telemetry_sampler()
        self.assertFalse(st_off["running"])
        self.assertFalse(st_off["stopping"])
        self.assertGreaterEqual(svc.get_telemetry_sampler_status()["buffer"]["total_collected"], 3)

    def test_malformed_ts_ns_falls_back_to_current_time(self) -> None:
        buf = TelemetryRingBuffer(capacity=5)
        recorded = buf.append({"ts_ns": "not-an-int", "node_id": "node-0"})
        self.assertIsInstance(recorded, int)
        self.assertGreater(recorded, 0)
        res = buf.query(since_ts_ns=0, limit=5)
        self.assertEqual(res["samples"][0]["ts_ns"], recorded)

    def test_stop_before_start_is_idempotent(self) -> None:
        buf = TelemetryRingBuffer(capacity=5)
        sampler = BackgroundTelemetrySampler(buffer=buf, collect_fn=lambda _urls: {})
        for _ in range(2):
            status = sampler.stop()
            self.assertFalse(status["running"])
            self.assertFalse(status["stopping"])


if __name__ == "__main__":
    unittest.main()
