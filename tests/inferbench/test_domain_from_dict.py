"""Contract tests for shared domain-model from_dict hydration helpers."""

from __future__ import annotations

import json
import unittest
from dataclasses import fields

from inferbench.domain.models import Arch, Lease, NodeCapabilities, TelemetrySample, Vendor


class TestDomainModelFromDict(unittest.TestCase):
    def test_telemetry_sample_round_trip_covers_all_fields(self) -> None:
        sample = TelemetrySample(
            ts_ns=123456789,
            node_id="node-0",
            vendor=Vendor.HYGON,
            hbm_used_gib=100.5,
            hbm_total_gib=512.0,
            hbm_peak_pct=42.3,
            card_util_avg_pct=71.2,
            card_util_min_pct=60.0,
            card_util_max_pct=85.5,
            card_util_imbalance_pct=25.5,
            card_temp_max_c=68.0,
            card_power_total_w=1850.5,
            card_clock_avg_mhz=1420.0,
            hw_health_ok=True,
            host_ram_used_gib=256.0,
            host_ram_total_gib=1024.0,
            host_ram_pct=25.0,
            cpu_util_pct=33.3,
            net_err_total=2,
            net_drop_total=5,
            engine_retracted_total=3,
            engine_cache_hit_rate=0.87,
            engine_queue_depth=4,
            engine_running_requests=12,
            engine_kv_cache_usage_pct=55.5,
            engine_prompt_tokens_total=100000,
            engine_cached_tokens_total=87000,
            engine_hicache_host_used_tokens=4096,
            engine_hicache_load_back_tokens_total=2048,
            engine_queue_time_avg_ms=11.1,
            engine_prefill_time_avg_ms=22.2,
            engine_decode_time_avg_ms=33.3,
            collector_status="degraded",
            collector_error="partial",
        )
        payload = json.loads(json.dumps(sample.to_dict()))
        self.assertEqual({f.name for f in fields(TelemetrySample)}, set(payload))
        self.assertEqual(TelemetrySample.from_dict(payload), sample)
        self.assertEqual(TelemetrySample.from_dict({**payload, "unknown_future": True}), sample)

    def test_telemetry_sample_from_dict_applies_wire_defaults(self) -> None:
        sample = TelemetrySample.from_dict(
            {
                "ts_ns": "42",
                "node_id": "node-4",
                "vendor": "hygon",
                "hbm_peak_pct": 91.5,
                "unknown_future": "ignored",
            }
        )
        self.assertEqual(sample.ts_ns, 42)
        self.assertIs(sample.vendor, Vendor.HYGON)
        self.assertEqual(sample.hbm_peak_pct, 91.5)
        self.assertIsNone(sample.card_temp_max_c)
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")

    def test_telemetry_sample_from_dict_supports_caller_defaults(self) -> None:
        sample = TelemetrySample.from_dict(
            {"hbm_peak_pct": 88.0},
            defaults={"node_id": "node-4", "vendor": "ascend"},
        )
        self.assertEqual(sample.ts_ns, 0)
        self.assertEqual(sample.node_id, "node-4")
        self.assertIs(sample.vendor, Vendor.ASCEND)
        self.assertEqual(sample.hbm_peak_pct, 88.0)

    def test_node_capabilities_round_trip_covers_all_fields(self) -> None:
        caps = NodeCapabilities(
            arch=Arch.AARCH64,
            vendor=Vendor.ASCEND,
            card_model="Ascend 910B",
            card_count=8,
            hbm_per_card_gib=64.0,
            host_ram_gib=1024.0,
            cpu_cores=192,
            driver_cli="npu-smi",
            external_runners=("evalscope", "vllm_bench"),
            external_runner_versions={"evalscope": "1.2.3"},
            listening_ports=(8000, 8001),
        )
        payload = json.loads(json.dumps(caps.to_dict()))
        restored = NodeCapabilities.from_dict(payload)
        self.assertEqual(restored, caps)
        self.assertIs(restored.arch, Arch.AARCH64)
        self.assertEqual(restored.external_runners, ("evalscope", "vllm_bench"))
        self.assertEqual(restored.listening_ports, (8000, 8001))
        self.assertEqual(NodeCapabilities.from_dict({**payload, "unknown_future": 1}), caps)

    def test_node_capabilities_from_dict_applies_defaults_and_coercions(self) -> None:
        caps = NodeCapabilities.from_dict(
            {"arch": "aarch64", "card_count": "4", "listening_ports": ["8000", 8001]},
            defaults={
                "arch": "x86_64",
                "vendor": "ascend",
                "driver_cli": "npu-smi",
                "external_runners": ["evalscope"],
            },
        )
        self.assertIs(caps.arch, Arch.AARCH64)
        self.assertIs(caps.vendor, Vendor.ASCEND)
        self.assertEqual(caps.card_count, 4)
        self.assertEqual(caps.driver_cli, "npu-smi")
        self.assertEqual(caps.external_runners, ("evalscope",))
        self.assertEqual(caps.listening_ports, (8000, 8001))
        defaults = NodeCapabilities.from_dict({})
        self.assertIs(defaults.arch, Arch.X86_64)
        self.assertIs(defaults.vendor, Vendor.HYGON)

    def test_lease_from_dict_round_trip_and_missing_timestamp_defaults(self) -> None:
        lease = Lease("node-4", "run-1", "idem-1", "control_plane", "2026-12-21T00:00:00Z", "2026-12-21T01:00:00Z")
        self.assertEqual(Lease.from_dict(lease.to_dict()), lease)
        self.assertEqual(Lease.from_dict({**lease.to_dict(), "unknown_future": True}), lease)
        partial = Lease.from_dict(
            {"node_id": "node-4", "run_id": "run-2", "idempotency_key": "run-2", "holder": "control_plane"}
        )
        self.assertEqual(partial, Lease("node-4", "run-2", "run-2", "control_plane", "", ""))


if __name__ == "__main__":
    unittest.main()
