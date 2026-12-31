"""Regression tests for issue #95: static memory reservation is not live usage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.service_telemetry import (
    MemberTelemetryRecord,
    ServiceTelemetryAggregate,
    check_service_hbm_abort,
)
from inferbench.domain.memory_policy import (
    attribute_memory_pct,
    extract_static_reservation_pct,
    normalize_static_reserved_pct,
)
from inferbench.domain.models import (
    Arch,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.observability import ObservabilitySeverity, evaluate_telemetry_alerts
from inferbench.domain.policies import GuardrailPolicy, evaluate_s1_topology_ab, evaluate_safety_gates
from inferbench.ports.loadgen import LoadGenExecutionResult


def _result(**overrides: Any) -> NormalizedBenchResult:
    values: dict[str, Any] = {
        "engine": LoadGenEngine.HTTPX,
        "profile": "ab",
        "load_mode": LoadMode.REMOTE,
        "model": "test-model",
        "concurrency": 1,
        "total_requests": 4,
        "ok_count": 4,
        "error_count": 0,
        "wall_sec": 1.0,
        "ttft_p95_ms": 100.0,
        "tpot_p95_ms": 10.0,
        "agg_output_tps": 100.0,
        "retracted_delta": 0,
        "ttft_gt_120s_count": 0,
        "extra": {"semantic_scope": "full"},
    }
    values.update(overrides)
    return NormalizedBenchResult(**values)


class StaticReservationPolicyTest(unittest.TestCase):
    def test_engine_flag_parser_normalizes_fraction_and_percent_forms(self) -> None:
        self.assertEqual(extract_static_reservation_pct({"key_flags": {"--mem-fraction-static": "0.94"}}), 94.0)
        self.assertEqual(
            extract_static_reservation_pct({"runtime_config": {"gpu_memory_utilization": 0.8}}), 80.0
        )
        self.assertEqual(
            extract_static_reservation_pct({"mem_fraction_static": "95"}), 95.0
        )
        self.assertIsNone(extract_static_reservation_pct({"key_flags": {"--mem-fraction-static": "0"}}))
        self.assertIsNone(extract_static_reservation_pct(None))
        self.assertEqual(normalize_static_reserved_pct(0.95), 95.0)
        self.assertIsNone(normalize_static_reserved_pct(101))

    def test_attribution_separates_floor_growth_and_headroom(self) -> None:
        stable = attribute_memory_pct(97.1, baseline_pct=97.0)
        self.assertAlmostEqual(stable.floor_pct, 97.0)
        self.assertAlmostEqual(stable.growth_pct, 0.1)
        self.assertAlmostEqual(stable.live_pct or 0.0, 3.3333, places=2)
        self.assertLess(stable.pressure_pct or 0.0, 85.0)
        # Small fluctuation on high static reservation must not trip raw recheck.
        high_jitter = attribute_memory_pct(97.8, baseline_pct=97.0)
        self.assertAlmostEqual(high_jitter.growth_pct, 0.8)
        self.assertLess(high_jitter.pressure_pct or 0.0, 30.0)
        self.assertEqual(
            evaluate_safety_gates(_result(hbm_peak_pct=97.8, hbm_baseline_pct=97.0)).verdict.value,
            "PASS",
        )
        # The jitter tolerance must stay bounded by remaining headroom: near-OOM growth still fails.
        self.assertGreater(attribute_memory_pct(98.2, baseline_pct=97.0).pressure_pct or 0.0, 92.0)
        high_growth = attribute_memory_pct(99.0, baseline_pct=95.0)
        self.assertAlmostEqual(high_growth.growth_pct, 4.0)
        self.assertAlmostEqual(high_growth.pressure_pct or 0.0, 99.0)
        self.assertEqual(
            evaluate_safety_gates(_result(hbm_peak_pct=99.0, hbm_baseline_pct=95.0)).verdict.value,
            "FAIL",
        )
        static_only = attribute_memory_pct(96.0, static_reserved_pct=95.0)
        self.assertAlmostEqual(static_only.live_pct or 0.0, 20.0)
        self.assertAlmostEqual(static_only.pressure_pct or 0.0, 20.0)
        grown = attribute_memory_pct(96.0, baseline_pct=40.0)
        self.assertGreater(grown.pressure_pct or 0.0, 92.0)
        near_full = attribute_memory_pct(97.5, baseline_pct=72.0)
        self.assertGreaterEqual(near_full.pressure_pct or 0.0, 95.0)
        legacy = attribute_memory_pct(93.1)
        self.assertAlmostEqual(legacy.live_pct or 0.0, 93.1)
        self.assertAlmostEqual(legacy.pressure_pct or 0.0, 93.1)

    def test_standard_hbm_and_ram_gates_use_live_pressure_only(self) -> None:
        reserved = _result(
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
            ram_peak_pct=90.0,
            ram_baseline_pct=88.0,
        )
        ev = evaluate_safety_gates(reserved)
        self.assertEqual(ev.verdict.value, "PASS")
        checks = {c.name: c for c in ev.checks}
        self.assertTrue(checks["hbm_peak_pct"].passed)
        self.assertIn("baseline=97.0%", checks["hbm_peak_pct"].detail)
        self.assertTrue(checks["ram_peak_pct"].passed)
        static_reserved = _result(
            hbm_peak_pct=96.0,
            hbm_static_reserved_pct=95.0,
            ram_peak_pct=90.0,
            ram_static_reserved_pct=90.0,
        )
        self.assertEqual(evaluate_safety_gates(static_reserved).verdict.value, "PASS")
        grown = _result(hbm_peak_pct=96.0, hbm_baseline_pct=40.0)
        ev_grown = evaluate_safety_gates(grown)
        self.assertEqual(ev_grown.verdict.value, "FAIL")
        self.assertFalse({c.name: c for c in ev_grown.checks}["hbm_peak_pct"].passed)
        # Without reservation context the legacy absolute semantics still apply.
        self.assertEqual(evaluate_safety_gates(_result(hbm_peak_pct=93.1)).verdict.value, "FAIL")

    def test_guardrail_p0_and_s1_candidate_use_attribution(self) -> None:
        policy = GuardrailPolicy(p0_safety_floor={"hbm_peak_pct_max": 92.0, "ram_peak_pct_max": 85.0})
        reserved = _result(
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
            ram_peak_pct=90.0,
            ram_baseline_pct=88.0,
        )
        reserved_ev = evaluate_safety_gates(reserved, policy)
        self.assertNotEqual(reserved_ev.recommendation, "FAIL_GUARDRAIL")
        self.assertNotEqual(reserved_ev.verdict.value, "FAIL")
        grown = _result(hbm_peak_pct=96.0, hbm_baseline_pct=40.0)
        self.assertEqual(evaluate_safety_gates(grown, policy).recommendation, "FAIL_GUARDRAIL")

        baseline = _result(ttft_p95_ms=1000.0, tpot_p95_ms=10.0, hbm_peak_pct=90.0)
        candidate = _result(
            ttft_p95_ms=800.0,
            tpot_p95_ms=11.0,
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
        )
        s1 = evaluate_s1_topology_ab(baseline, candidate)
        self.assertEqual(s1.verdict.value, "PASS")
        self.assertEqual(s1.recommendation, "ADOPT_CANDIDATE")
        hot_candidate = _result(
            ttft_p95_ms=800.0,
            tpot_p95_ms=11.0,
            hbm_peak_pct=96.0,
            hbm_baseline_pct=40.0,
        )
        self.assertEqual(evaluate_s1_topology_ab(baseline, hot_candidate).verdict.value, "FAIL")

    def test_service_fanout_abort_accepts_baseline_and_static_reservation(self) -> None:
        aggregate = ServiceTelemetryAggregate(
            service_id="svc-a", hbm_peak_pct=97.1, hbm_peak_node_id="node-a"
        )
        self.assertTrue(check_service_hbm_abort(aggregate)[0])
        self.assertFalse(check_service_hbm_abort(aggregate, baseline_pct=97.0)[0])
        aborted, reason = check_service_hbm_abort(aggregate, baseline_pct=72.0)
        self.assertTrue(aborted)
        self.assertIn("HBM_REDLINE:97.1%@node-a", reason)
        sample = TelemetrySample(
            ts_ns=1, node_id="node-a", vendor=Vendor.HYGON, hbm_peak_pct=96.0
        )
        records = ServiceTelemetryAggregate(
            service_id="svc-a",
            records=(MemberTelemetryRecord(node_id="node-a", role="unified", sample=sample, scoped_hbm_peak_pct=96.0),),
            hbm_peak_pct=96.0,
            hbm_peak_node_id="node-a",
        )
        self.assertFalse(check_service_hbm_abort(records, static_reserved_by_node={"node-a": 95.0})[0])
        self.assertTrue(check_service_hbm_abort(records, baseline_by_node={"node-a": 60.0})[0])
        self.assertFalse(check_service_hbm_abort(records, threshold_pct=None, baseline_by_node={"node-a": 60.0})[0])
        self.assertFalse(check_service_hbm_abort(records, threshold_pct=0, baseline_by_node={"node-a": 60.0})[0])

    def test_telemetry_alerts_suppress_static_occupancy_and_require_kv_backlog(self) -> None:
        reserved = TelemetrySample(
            ts_ns=1,
            node_id="node-a",
            vendor=Vendor.HYGON,
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
            host_ram_pct=90.0,
            ram_baseline_pct=88.0,
            engine_kv_cache_usage_pct=84.0,
            engine_queue_depth=0,
        )
        types = {a.event_type for a in evaluate_telemetry_alerts(reserved, run_id="run-a")}
        self.assertNotIn("hbm_critical", types)
        self.assertNotIn("hbm_high", types)
        self.assertNotIn("host_ram_high", types)
        self.assertNotIn("kv_cache_high", types)
        self.assertNotIn("kv_cache_critical", types)
        # High dynamic KV usage still alerts when coupled to queue backpressure.
        queued = TelemetrySample(
            ts_ns=2,
            node_id="node-a",
            vendor=Vendor.HYGON,
            engine_kv_cache_usage_pct=84.0,
            engine_queue_depth=2,
        )
        queued_types = {a.event_type: a.severity for a in evaluate_telemetry_alerts(queued, run_id="run-a")}
        self.assertEqual(queued_types["kv_cache_high"], ObservabilitySeverity.WARN)
        # Real growth above a low pre-stage baseline still triggers critical alert.
        growth = TelemetrySample(
            ts_ns=3,
            node_id="node-a",
            vendor=Vendor.HYGON,
            hbm_peak_pct=96.0,
            hbm_baseline_pct=40.0,
        )
        growth_types = {a.event_type: a.severity for a in evaluate_telemetry_alerts(growth, run_id="run-a")}
        self.assertEqual(growth_types["hbm_critical"], ObservabilitySeverity.CRITICAL)
        # No baseline/previous evidence means raw absolute is informational, not an alert.
        unannotated = TelemetrySample(
            ts_ns=4, node_id="node-a", vendor=Vendor.HYGON, hbm_peak_pct=97.0
        )
        self.assertEqual(evaluate_telemetry_alerts(unannotated, run_id="run-a"), [])

    def test_attribution_fields_round_trip_in_domain_payloads(self) -> None:
        sample = TelemetrySample(
            ts_ns=1,
            node_id="node-a",
            vendor=Vendor.HYGON,
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
            hbm_static_reserved_pct=95.0,
            host_ram_pct=90.0,
            ram_baseline_pct=88.0,
            ram_static_reserved_pct=87.0,
        )
        restored = TelemetrySample.from_dict(sample.to_dict())
        self.assertEqual(restored.hbm_baseline_pct, 97.0)
        self.assertEqual(restored.hbm_static_reserved_pct, 95.0)
        self.assertEqual(restored.ram_baseline_pct, 88.0)
        result = _result(
            hbm_peak_pct=97.1,
            hbm_baseline_pct=97.0,
            hbm_live_pct=3.33,
            hbm_static_reserved_pct=95.0,
            ram_peak_pct=90.0,
            ram_baseline_pct=88.0,
            ram_live_pct=16.67,
            ram_static_reserved_pct=87.0,
        )
        payload = result.to_dict()
        self.assertEqual(payload["hbm_baseline_pct"], 97.0)
        self.assertEqual(payload["hbm_live_pct"], 3.33)
        self.assertEqual(payload["ram_baseline_pct"], 88.0)


class _HighBaselineTransport:
    """Fake node transport whose pre-stage HBM/RAM occupancy is static-reserved high."""

    def __init__(self, *, hbm_pct: float = 97.11, ram_pct: float = 88.0) -> None:
        self.hbm_pct = hbm_pct
        self.ram_pct = ram_pct
        self.calls = 0

    def health(self, node: Any) -> dict[str, Any]:
        return {"status": "ok", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"node_id": node.node_id, "ports": list(ports), "models": ["test-model"]}

    def collect_preflight(self, node: Any) -> bytes:
        return b"fake-preflight"

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Any, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.calls += 1
        return TelemetrySample(
            ts_ns=1_700_000_000_000_000_000 + self.calls * 1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=self.hbm_pct,
            host_ram_pct=self.ram_pct,
            engine_retracted_total=0,
            engine_cache_hit_rate=0.8,
        )

    def start_local_bench(self, node: Any, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"ok": True, "job_id": job_id}

    def stop_local_bench(self, node: Any, *, job_id: str) -> bool:
        return True


class _ShortStableLoadGen:
    """Returns a clean result after allowing a few live-monitor ticks."""

    def __init__(self) -> None:
        self.stopped = False

    def availability(self, engine_type: LoadGenEngine) -> Any:
        class _A:
            available = True
            detail = ""

        return _A()

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> Any:
        import time

        time.sleep(0.3)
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
                wall_sec=0.3,
                ttft_p95_ms=100.0,
                tpot_p95_ms=10.0,
                agg_output_tps=100.0,
                hbm_peak_pct=97.11,
                ram_peak_pct=88.0,
                retracted_delta=0,
                ttft_gt_120s_count=0,
            ),
            traces=(),
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        self.stopped = True
        return True


class StaticReservationOrchestratorTest(unittest.TestCase):
    def test_reserved_high_baseline_survives_live_monitor_and_pass_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "control.db")
            artifacts = LocalArtifactStore(root / "artifacts")
            repo.upsert_node(
                Node(
                    node_id="node-a",
                    hostname="node-a",
                    host_ip="203.0.113.95",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                )
            )
            exp = Experiment(experiment_id="exp-95", name="Static Reservation", status=ExperimentStatus.DRAFT)
            plan = ExperimentPlan(
                plan_id="plan-95",
                experiment_id="exp-95",
                plan_version=1,
                stages=(
                    StageSpec(
                        seq_no=1,
                        stage_name="s1",
                        node_id="node-a",
                        profile="ab",
                        concurrency=1,
                        num_requests=2,
                    ),
                ),
                estimated_duration_sec=1,
                checksum_sha256="hash-95",
                created_at="2026-12-19T00:00:00Z",
            )
            repo.create_experiment(exp, plan)
            events: list[dict[str, Any]] = []
            uc = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_HighBaselineTransport(),
                loadgen_router=_ShortStableLoadGen(),  # type: ignore[arg-type]
                max_retries=0,
                telemetry_interval_sec=0.05,
                event_callback=events.append,
            )
            run = uc.confirm_and_run("exp-95", expected_version=1, idempotency_key="idem-95")
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertFalse([e for e in events if e.get("type") == "safety_gate_tripped"])
            self.assertFalse([e for e in events if e.get("type") == "hbm_high_water"])
            stage = (run.summary or {}).get("stages", [])[0]
            metrics = stage.get("metrics") or {}
            self.assertEqual(stage.get("gate_verdict"), "PASS")
            self.assertEqual(metrics.get("hbm_baseline_pct"), 97.11)
            self.assertEqual(metrics.get("hbm_live_pct"), 0.0)
            self.assertEqual(metrics.get("ram_baseline_pct"), 88.0)
            self.assertEqual((run.summary or {}).get("overall_verdict"), "PASS")

    def test_single_node_high_hbm_warns_only_by_default(self) -> None:
        class _GrowingTransport(_HighBaselineTransport):
            def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
                self.calls += 1
                hbm = 70.0 if self.calls == 1 else 96.8
                return TelemetrySample(
                    ts_ns=1_700_000_000_000_000_000 + self.calls * 1_000_000_000,
                    node_id=node.node_id,
                    vendor=node.vendor,
                    hbm_peak_pct=hbm,
                    host_ram_pct=50.0,
                    engine_retracted_total=0,
                    engine_cache_hit_rate=0.8,
                )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "control.db")
            artifacts = LocalArtifactStore(root / "artifacts")
            repo.upsert_node(
                Node(
                    node_id="node-a",
                    hostname="node-a",
                    host_ip="203.0.113.95",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                )
            )
            exp = Experiment(experiment_id="exp-warn", name="Warn Only", status=ExperimentStatus.DRAFT)
            plan = ExperimentPlan(
                plan_id="plan-warn",
                experiment_id="exp-warn",
                plan_version=1,
                stages=(
                    StageSpec(
                        seq_no=1,
                        stage_name="s1",
                        node_id="node-a",
                        profile="ab",
                        concurrency=1,
                        num_requests=2,
                    ),
                ),
                estimated_duration_sec=1,
                checksum_sha256="hash-warn",
                created_at="2026-12-19T00:00:00Z",
            )
            repo.create_experiment(exp, plan)
            events: list[dict[str, Any]] = []
            uc = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_GrowingTransport(),
                loadgen_router=_ShortStableLoadGen(),  # type: ignore[arg-type]
                max_retries=0,
                telemetry_interval_sec=0.05,
                event_callback=events.append,
            )
            run = uc.confirm_and_run("exp-warn", expected_version=1, idempotency_key="idem-warn")
            self.assertFalse([e for e in events if e.get("type") == "safety_gate_tripped"])
            hbm_warns = [e for e in events if e.get("type") == "hbm_high_water"]
            self.assertEqual(len(hbm_warns), 1)
            self.assertEqual(hbm_warns[0].get("hbm_peak_pct"), 96.8)
            self.assertEqual(hbm_warns[0].get("pressure_pct"), 96.8)
            # Post-run gate still evaluates dynamic pressure (70 -> 97.11 exceeds 92%).
            self.assertEqual(run.status, ExperimentStatus.FAILED)
            stage = (run.summary or {}).get("stages", [])[0]
            self.assertEqual(stage.get("gate_verdict"), "FAIL")

    def test_normalized_bench_result_from_dict_preserves_memory_attribution_fields(self) -> None:
        hydrated = NormalizedBenchResult.from_dict(
            {
                "engine": "httpx",
                "profile": "smoke",
                "load_mode": "local_agent",
                "model": "test-model",
                "concurrency": 2,
                "total_requests": 4,
                "ok_count": 4,
                "error_count": 0,
                "wall_sec": 1.5,
                "hbm_peak_pct": 97.4,
                "hbm_baseline_pct": 97.0,
                "hbm_static_reserved_pct": 95.0,
                "hbm_live_pct": 13.33,
                "ram_peak_pct": 88.2,
                "ram_baseline_pct": 88.0,
                "ram_static_reserved_pct": 85.0,
                "ram_live_pct": 1.67,
            }
        )
        self.assertEqual(hydrated.hbm_baseline_pct, 97.0)
        self.assertEqual(hydrated.hbm_static_reserved_pct, 95.0)
        self.assertEqual(hydrated.hbm_live_pct, 13.33)
        self.assertEqual(hydrated.ram_baseline_pct, 88.0)
        self.assertEqual(hydrated.ram_static_reserved_pct, 85.0)
        self.assertEqual(hydrated.ram_live_pct, 1.67)


if __name__ == "__main__":
    unittest.main()
