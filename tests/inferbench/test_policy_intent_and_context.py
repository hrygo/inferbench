"""Regression tests for issue #95 follow-up: intent-aware retraction and contextual alerts."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.atom_catalog import _normalize_execution_policy
from inferbench.application.orchestrator import (
    AutonomousRunUseCase,
    _card_load_is_active,
    _card_role_symmetric_for_stage,
    _with_memory_context,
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
from inferbench.domain.policies import (
    AcceptanceCriteria,
    GuardrailPolicy,
    evaluate_s1_topology_ab,
    evaluate_safety_gates,
    models_probe_available,
    resolve_acceptance_criteria,
)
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
        "hbm_peak_pct": 50.0,
        "ram_peak_pct": 40.0,
        "retracted_delta": 0,
        "ttft_gt_120s_count": 0,
        "extra": {"semantic_scope": "full"},
    }
    values.update(overrides)
    return NormalizedBenchResult(**values)


class RetractionIntentPolicyTest(unittest.TestCase):
    def test_eviction_profile_is_observation_only_while_normal_profile_stays_strict(self) -> None:
        self.assertIsNone(AcceptanceCriteria.standard().expected_retractions)
        eviction = _result(profile="kv_cache_eviction_thrash", retracted_delta=7)
        verdict = evaluate_safety_gates(eviction)
        self.assertEqual(verdict.verdict.value, "PASS")
        check = {c.name: c for c in verdict.checks}["retracted_delta"]
        self.assertTrue(check.passed)
        self.assertEqual(check.threshold, "observed (intentional eviction)")
        self.assertEqual(check.actual, 7)

        normal = evaluate_safety_gates(_result(profile="ab", retracted_delta=1))
        self.assertEqual(normal.verdict.value, "FAIL")
        normal_check = {c.name: c for c in normal.checks}["retracted_delta"]
        self.assertFalse(normal_check.passed)
        self.assertEqual(normal_check.threshold, "== 0")

    def test_explicit_criteria_can_restore_strict_eviction_or_set_bounded_tolerance(self) -> None:
        strict = resolve_acceptance_criteria({"expected_retractions": False, "retracted_delta_max": 2})
        self.assertIs(strict.expected_retractions, False)
        self.assertEqual(strict.retracted_delta_max, 2)
        eviction2 = _result(profile="kv_cache_eviction_thrash", retracted_delta=2)
        eviction3 = _result(profile="kv_cache_eviction_thrash", retracted_delta=3)
        self.assertEqual(evaluate_safety_gates(eviction2, criteria=strict).verdict.value, "PASS")
        failed = evaluate_safety_gates(eviction3, criteria=strict)
        self.assertEqual(failed.verdict.value, "FAIL")
        self.assertFalse({c.name: c for c in failed.checks}["retracted_delta"].passed)
        with self.assertRaises(ValueError):
            resolve_acceptance_criteria({"expected_retractions": "sometimes"})

        bounded = evaluate_safety_gates(_result(retracted_delta=4), criteria={"retracted_delta_max": 4})
        self.assertEqual(bounded.verdict.value, "PASS")
        self.assertEqual({c.name: c for c in bounded.checks}["retracted_delta"].threshold, "<= 4")
        self.assertEqual(
            evaluate_safety_gates(_result(retracted_delta=5), criteria={"retracted_delta_max": 4}).verdict.value,
            "FAIL",
        )

    def test_explicit_numeric_retracted_tolerance_bounds_eviction_without_disabling_auto(self) -> None:
        bounded = resolve_acceptance_criteria({"retracted_delta_max": 2})
        self.assertIs(bounded.expected_retractions, False)
        eviction2 = _result(profile="kv_cache_eviction_thrash", retracted_delta=2)
        eviction3 = _result(profile="kv_cache_eviction_thrash", retracted_delta=3)
        self.assertEqual(evaluate_safety_gates(eviction2, criteria=bounded).verdict.value, "PASS")
        self.assertEqual(evaluate_safety_gates(eviction3, criteria=bounded).verdict.value, "FAIL")
        staged_standard = resolve_acceptance_criteria({"expected_retractions": None, "retracted_delta_max": 0})
        self.assertIsNone(staged_standard.expected_retractions)
        self.assertEqual(evaluate_safety_gates(eviction3, criteria=staged_standard).verdict.value, "PASS")

    def test_guardrail_policy_tri_state_and_round_trip(self) -> None:
        eviction = _result(profile="kv_cache_eviction_thrash", retracted_delta=4)
        default = GuardrailPolicy()
        self.assertNotEqual(evaluate_safety_gates(eviction, default).recommendation, "FAIL_GUARDRAIL")
        strict = GuardrailPolicy(expected_retractions=False)
        self.assertEqual(evaluate_safety_gates(eviction, strict).recommendation, "FAIL_GUARDRAIL")
        relaxed_normal = GuardrailPolicy(expected_retractions=True)
        self.assertNotEqual(
            evaluate_safety_gates(_result(retracted_delta=4), relaxed_normal).recommendation,
            "FAIL_GUARDRAIL",
        )
        for value in (None, True, False):
            policy = GuardrailPolicy(expected_retractions=value)
            restored = GuardrailPolicy.from_dict(policy.to_dict())
            self.assertEqual(restored.expected_retractions, value)
            self.assertEqual(restored, policy)
        self.assertIsNone(GuardrailPolicy.from_dict({}).expected_retractions)

    def test_s1_candidate_uses_the_same_intent_policy(self) -> None:
        baseline = _result(ttft_p95_ms=100.0, tpot_p95_ms=10.0)
        candidate = _result(
            profile="kv_cache_eviction_thrash",
            ttft_p95_ms=80.0,
            tpot_p95_ms=11.0,
            hbm_peak_pct=50.0,
            retracted_delta=5,
        )
        self.assertEqual(evaluate_s1_topology_ab(baseline, candidate).verdict.value, "PASS")
        strict = evaluate_s1_topology_ab(
            baseline, candidate, criteria={"expected_retractions": False}
        )
        self.assertEqual(strict.verdict.value, "FAIL")
        self.assertFalse({c.name: c for c in strict.checks}["retracted_delta"].passed)
        normal = _result(ttft_p95_ms=80.0, tpot_p95_ms=11.0, hbm_peak_pct=50.0, retracted_delta=1)
        self.assertEqual(evaluate_s1_topology_ab(baseline, normal).verdict.value, "FAIL")

    def test_execution_policy_exposes_bounded_live_retraction_limit(self) -> None:
        normalized = _normalize_execution_policy({"retracted_delta_abort_max": 3}, strict=True)
        self.assertEqual(normalized["retracted_delta_abort_max"], 3)
        self.assertEqual(_normalize_execution_policy({"retracted_delta_abort_max": -2})["retracted_delta_abort_max"], 0)
        self.assertNotIn("retracted_delta_abort_max", _normalize_execution_policy({}))
        alias_norm = _normalize_execution_policy({"retracted_abort_delta": 4}, strict=True)
        self.assertEqual(alias_norm["retracted_delta_abort_max"], 4)
        self.assertNotIn("retracted_abort_delta", alias_norm)
        self.assertNotIn("hbm_abort_pct", _normalize_execution_policy({"hbm_abort_pct": 0}, strict=True))
        self.assertNotIn("hbm_abort_pct", _normalize_execution_policy({"hbm_abort_pct": None}, strict=True))
        self.assertEqual(_normalize_execution_policy({"hbm_abort_pct": 99.9}, strict=True)["hbm_abort_pct"], 99.9)


class CardImbalanceContextTest(unittest.TestCase):
    def _sample(self, *, avg: float, running: int, imbalance: float = 30.0) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=1,
            node_id="node-a",
            vendor=Vendor.HYGON,
            card_util_avg_pct=avg,
            card_util_min_pct=avg - imbalance / 2,
            card_util_max_pct=avg + imbalance / 2,
            card_util_imbalance_pct=imbalance,
            engine_running_requests=running,
            engine_queue_depth=0,
        )

    def test_alert_requires_both_symmetric_role_and_active_load_context(self) -> None:
        sample = self._sample(avg=55.0, running=4)
        self.assertEqual(evaluate_telemetry_alerts(sample, run_id="run-a"), [])
        events = evaluate_telemetry_alerts(
            sample, run_id="run-a", card_role_symmetric=True, card_load_active=True
        )
        self.assertEqual({e.event_type: e.severity for e in events}, {"card_imbalance": ObservabilitySeverity.WARN})
        detail = events[0].detail
        self.assertEqual(detail["role_symmetric"], True)
        self.assertEqual(detail["load_active"], True)
        self.assertEqual(
            evaluate_telemetry_alerts(
                sample, run_id="run-a", card_role_symmetric=False, card_load_active=True
            ),
            [],
        )
        self.assertEqual(
            evaluate_telemetry_alerts(
                sample, run_id="run-a", card_role_symmetric=True, card_load_active=False
            ),
            [],
        )

    def test_enrichment_records_idle_as_inactive_and_active_roles_alert(self) -> None:
        active = _with_memory_context(self._sample(avg=55.0, running=2), card_role_symmetric=True)
        self.assertIs(active.card_role_symmetric, True)
        self.assertIs(active.card_load_active, True)
        active_types = {e.event_type for e in evaluate_telemetry_alerts(active, run_id="run-a")}
        self.assertIn("card_imbalance", active_types)

        idle_sample = self._sample(avg=5.0, running=0)
        self.assertFalse(_card_load_is_active(idle_sample))
        idle = _with_memory_context(idle_sample, card_role_symmetric=True)
        self.assertIs(idle.card_load_active, False)
        self.assertEqual(evaluate_telemetry_alerts(idle, run_id="run-a"), [])
        restored = TelemetrySample.from_dict(active.to_dict())
        self.assertIs(restored.card_role_symmetric, True)
        self.assertIs(restored.card_load_active, True)

    def test_stage_role_symmetry_rejects_pd_heterogeneous_and_partial_scope(self) -> None:
        def node(node_id: str, *, vendor: Vendor = Vendor.HYGON, cards: int = 8) -> Node:
            return Node(
                node_id=node_id,
                hostname=node_id,
                host_ip="203.0.113.95",
                arch=Arch.X86_64,
                vendor=vendor,
                card_count=cards,
            )

        homogeneous = [node("node-a", cards=2), node("node-b", cards=2)]
        self.assertTrue(
            _card_role_symmetric_for_stage(
                homogeneous, {"node-a": "decode", "node-b": "decode"}, {"node-a": (0, 1), "node-b": (0, 1)}
            )
        )
        self.assertFalse(_card_role_symmetric_for_stage(homogeneous, None, {"node-a": (0,)}))
        self.assertFalse(_card_role_symmetric_for_stage(homogeneous, None, None, service_architecture="pd_dp_disaggregated"))
        self.assertFalse(_card_role_symmetric_for_stage(homogeneous, None, None, service_roles=["prefill", "decode"]))
        self.assertFalse(
            _card_role_symmetric_for_stage(
                homogeneous, {"node-a": "prefill", "node-b": "decode"}, None
            )
        )
        self.assertFalse(_card_role_symmetric_for_stage([node("node-a"), node("node-b", vendor=Vendor.ASCEND)], None, None))
        self.assertFalse(_card_role_symmetric_for_stage([node("node-a", cards=8), node("node-b", cards=4)], None, None))
        partial = _card_role_symmetric_for_stage([node("node-a")], {"node-a": "unified"}, {"node-a": (0, 1)})
        self.assertFalse(partial)
        self.assertFalse(
            _card_role_symmetric_for_stage(
                homogeneous, {"node-a": "prefill", "node-b": "decode"}, {"node-a": (0, 1), "node-b": (0, 1)}
            )
        )


class EnvProbeLightweightGateTest(unittest.TestCase):
    def _probe_result(self, **extra_overrides: Any) -> NormalizedBenchResult:
        extra: dict[str, Any] = {
            "probe_type": "env_probe",
            "semantic_scope": "full",
            "agent_health": {"status": "ok"},
            "models_probe": {"endpoints": [{"ok": True, "models": ["test-model"]}]},
            "collector_status": "ok",
        }
        extra.update(extra_overrides)
        return NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="env_probe",
            load_mode=LoadMode.REMOTE,
            model="test-model",
            concurrency=1,
            total_requests=1,
            ok_count=1,
            error_count=0,
            wall_sec=0.037,
            ttft_p95_ms=9999.0,
            tpot_p95_ms=9999.0,
            agg_output_tps=0.0001,
            hbm_peak_pct=99.9,
            ram_peak_pct=99.9,
            retracted_delta=8,
            ttft_gt_120s_count=2,
            extra=extra,
        )

    def test_ambient_perf_hardware_and_retraction_never_fail_env_probe(self) -> None:
        result = self._probe_result()
        verdict = evaluate_safety_gates(result)
        self.assertEqual(verdict.verdict.value, "PASS")
        self.assertEqual(verdict.recommendation, "ENV_PROBE_PASS")
        names = {c.name for c in verdict.checks}
        self.assertEqual(names, {"env_probe_connectivity", "env_probe_agent_health", "env_probe_model_availability", "env_probe_collector_health"})
        self.assertTrue(names.isdisjoint({"hbm_peak_pct", "ram_peak_pct", "retracted_delta", "tpot_p95_ms", "ttft_gt_120s_count"}))
        policy = GuardrailPolicy(p0_safety_floor={"hbm_peak_pct_max": 70.0})
        self.assertEqual(evaluate_safety_gates(result, policy).verdict.value, "PASS")

    def test_liveness_failures_are_isolated_to_connectivity_models_and_collector_health(self) -> None:
        cases: list[tuple[str, dict[str, Any], str]] = [
            ("model unavailable", {"models_probe": {"endpoints": [{"ok": False, "models": []}]}}, "env_probe_model_availability"),
            ("empty models", {"models_probe": {}}, "env_probe_model_availability"),
            ("model probe error", {"models_probe_error": "timeout"}, "env_probe_model_availability"),
            ("degraded collector", {"collector_status": "degraded"}, "env_probe_collector_health"),
            ("unhealthy agent", {"agent_health": {"ok": False}}, "env_probe_agent_health"),
            ("agent health error", {"agent_health_error": "unreachable"}, "env_probe_agent_health"),
        ]
        for label, extra, failing_check in cases:
            with self.subTest(label=label):
                verdict = evaluate_safety_gates(self._probe_result(**extra))
                self.assertEqual(verdict.verdict.value, "FAIL")
                self.assertFalse({c.name: c for c in verdict.checks}[failing_check].passed)
        connectivity = self._probe_result()
        failed_connectivity = evaluate_safety_gates(
            NormalizedBenchResult(**{**connectivity.__dict__, "error_count": 1, "ok_count": 0})
        )
        self.assertEqual(failed_connectivity.verdict.value, "FAIL")
        self.assertFalse({c.name: c for c in failed_connectivity.checks}["env_probe_connectivity"].passed)

    def test_models_probe_payload_parser_requires_at_least_one_available_model(self) -> None:
        self.assertTrue(models_probe_available({"models": ["test-model"]}))
        self.assertTrue(models_probe_available({"endpoints": [{"ok": True, "models": ["test-model"]}]}))
        self.assertFalse(models_probe_available(None))
        self.assertFalse(models_probe_available({"models": []}))
        self.assertFalse(models_probe_available({"ok": False, "models": ["test-model"]}))
        self.assertFalse(models_probe_available({"endpoints": []}))
        self.assertFalse(models_probe_available({"endpoints": [{"ok": False, "models": ["test-model"]}]}))


class _StageTransport:
    def __init__(
        self,
        *,
        health_res: dict[str, Any] | None = None,
        models_res: dict[str, Any] | None = None,
        models_error: str = "",
        collector_status: str = "ok",
        hbm_pct: float = 55.0,
        ram_pct: float = 40.0,
        retracted_during: int = 0,
    ) -> None:
        self.health_res = health_res or {"status": "ok", "ok": True}
        self.models_res = models_res if models_res is not None else {"models": ["test-model"]}
        self.models_error = models_error
        self.collector_status = collector_status
        self.hbm_pct = hbm_pct
        self.ram_pct = ram_pct
        self.retracted_during = retracted_during
        self.calls = 0
        self.monitor_reached = threading.Event()

    def health(self, node: Any) -> dict[str, Any]:
        return dict(self.health_res)

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        if self.models_error:
            raise RuntimeError(self.models_error)
        return dict(self.models_res)

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Any, *, run_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.calls += 1
        if self.calls >= 3:
            self.monitor_reached.set()
        retracted = 0 if self.calls == 1 else self.retracted_during
        return TelemetrySample(
            ts_ns=1_700_000_000_000_000_000 + self.calls * 1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=self.hbm_pct,
            host_ram_pct=self.ram_pct,
            engine_retracted_total=retracted,
            engine_cache_hit_rate=0.8,
            engine_queue_depth=0,
            engine_running_requests=0,
            collector_status=self.collector_status,
            collector_error="" if self.collector_status == "ok" else "collector degraded",
        )


class _WaitLoadGen:
    def __init__(self, transport: _StageTransport, retracted_delta: int) -> None:
        self.transport = transport
        self.retracted_delta = retracted_delta
        self.stop_event = threading.Event()
        self.stopped_job_ids: list[str] = []

    def stop(self, engine_type: Any, job_id: str) -> bool:
        self.stopped_job_ids.append(job_id)
        self.stop_event.set()
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        deadline = time.monotonic() + 3.0
        while not self.stop_event.is_set() and not self.transport.monitor_reached.is_set():
            if time.monotonic() >= deadline:
                break
            self.stop_event.wait(timeout=0.01)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.REMOTE,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=0.2,
                ttft_p95_ms=100.0,
                tpot_p95_ms=10.0,
                agg_output_tps=100.0,
                hbm_peak_pct=55.0,
                ram_peak_pct=40.0,
                retracted_delta=self.retracted_delta,
                ttft_gt_120s_count=0,
                extra={"semantic_scope": "full"},
            ),
            traces=(),
        )


def _run_stage_case(
    *,
    profile: str = "ab",
    transport: _StageTransport,
    loadgen_delta: int = 0,
    extra_params: dict[str, Any] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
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
        exp = Experiment(experiment_id="exp-95", name="Issue 95 Follow-up", status=ExperimentStatus.DRAFT)
        plan = ExperimentPlan(
            plan_id="plan-95",
            experiment_id="exp-95",
            plan_version=1,
            stages=(
                StageSpec(
                    seq_no=1,
                    stage_name="s1",
                    node_id="node-a",
                    profile=profile,
                    concurrency=1,
                    num_requests=2,
                    extra_params=dict(extra_params or {}),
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
            transport=transport,
            loadgen_router=_WaitLoadGen(transport, loadgen_delta),  # type: ignore[arg-type]
            max_retries=0,
            telemetry_interval_sec=0.05,
            event_callback=events.append,
        )
        run = uc.confirm_and_run("exp-95", expected_version=1, idempotency_key="idem-95")
        return run, events


class OrchestratorIntentAndProbeTest(unittest.TestCase):
    def _tripped(self, events: list[dict[str, Any]]) -> list[str]:
        return [str(e.get("reason") or "") for e in events if e.get("type") == "safety_gate_tripped"]

    def test_intentional_eviction_completes_despite_retraction_delta(self) -> None:
        transport = _StageTransport(retracted_during=3)
        run, events = _run_stage_case(
            profile="kv_cache_eviction_thrash", transport=transport, loadgen_delta=3
        )
        self.assertEqual(run.status, ExperimentStatus.COMPLETED)
        self.assertTrue(transport.monitor_reached.is_set())
        self.assertEqual(self._tripped(events), [])
        stage = (run.summary or {}).get("stages", [])[0]
        self.assertEqual(stage.get("gate_verdict"), "PASS")
        self.assertEqual(stage.get("metrics", {}).get("retracted_delta"), 3)

    def test_normal_profile_warns_only_by_default_and_aborts_when_explicit(self) -> None:
        warn_transport = _StageTransport(retracted_during=1)
        warn_run, warn_events = _run_stage_case(profile="ab", transport=warn_transport, loadgen_delta=1)
        self.assertEqual(warn_run.status, ExperimentStatus.FAILED)
        self.assertTrue(warn_transport.monitor_reached.is_set())
        self.assertEqual(self._tripped(warn_events), [])
        retracted_warns = [e for e in warn_events if e.get("type") == "retracted_warn"]
        self.assertEqual(len(retracted_warns), 1)
        self.assertEqual(retracted_warns[0].get("retracted_delta"), 1)
        stage = (warn_run.summary or {}).get("stages", [])[0]
        self.assertEqual(stage.get("gate_verdict"), "FAIL")

        abort_transport = _StageTransport(retracted_during=1)
        abort_run, abort_events = _run_stage_case(
            profile="ab",
            transport=abort_transport,
            loadgen_delta=1,
            extra_params={"execution_policy": {"retracted_delta_abort_max": 0}},
        )
        self.assertEqual(abort_run.status, ExperimentStatus.FAILED)
        self.assertTrue(any(reason.startswith("RETRACTED_DELTA:") for reason in self._tripped(abort_events)))

    def test_explicit_acceptance_tolerance_bounds_live_abort_and_gate(self) -> None:
        allowed_transport = _StageTransport(retracted_during=2)
        allowed_run, allowed_events = _run_stage_case(
            profile="ab",
            transport=allowed_transport,
            loadgen_delta=2,
            extra_params={"acceptance_criteria": {"retracted_delta_max": 2}},
        )
        self.assertEqual(allowed_run.status, ExperimentStatus.COMPLETED)
        self.assertTrue(allowed_transport.monitor_reached.is_set())
        self.assertEqual(self._tripped(allowed_events), [])
        allowed_stage = (allowed_run.summary or {}).get("stages", [])[0]
        self.assertEqual(allowed_stage.get("gate_verdict"), "PASS")

        over_warn_transport = _StageTransport(retracted_during=3)
        over_warn_run, over_warn_events = _run_stage_case(
            profile="ab",
            transport=over_warn_transport,
            loadgen_delta=3,
            extra_params={"acceptance_criteria": {"retracted_delta_max": 2}},
        )
        self.assertEqual(over_warn_run.status, ExperimentStatus.FAILED)
        self.assertEqual(self._tripped(over_warn_events), [])
        self.assertEqual(len([e for e in over_warn_events if e.get("type") == "retracted_warn"]), 1)
        over_warn_stage = (over_warn_run.summary or {}).get("stages", [])[0]
        self.assertEqual(over_warn_stage.get("gate_verdict"), "FAIL")

        over_abort_transport = _StageTransport(retracted_during=3)
        over_abort_run, over_abort_events = _run_stage_case(
            profile="ab",
            transport=over_abort_transport,
            loadgen_delta=3,
            extra_params={
                "acceptance_criteria": {"retracted_delta_max": 2},
                "execution_policy": {"retracted_delta_abort_max": 2},
            },
        )
        self.assertEqual(over_abort_run.status, ExperimentStatus.FAILED)
        self.assertTrue(any(reason.startswith("RETRACTED_DELTA:") for reason in self._tripped(over_abort_events)))

    def test_explicit_execution_policy_can_reenable_live_abort_on_eviction(self) -> None:
        transport = _StageTransport(retracted_during=3)
        run, events = _run_stage_case(
            profile="kv_cache_eviction_thrash",
            transport=transport,
            loadgen_delta=3,
            extra_params={"execution_policy": {"retracted_delta_abort_max": 1}},
        )
        self.assertEqual(run.status, ExperimentStatus.FAILED)
        self.assertTrue(any(reason.startswith("RETRACTED_DELTA:") for reason in self._tripped(events)))

    def test_env_probe_stage_passes_with_live_models_and_collector_health(self) -> None:
        transport = _StageTransport(
            models_res={"endpoints": [{"ok": True, "models": ["test-model"]}]},
            collector_status="ok",
        )
        run, _events = _run_stage_case(profile="env_probe", transport=transport)
        self.assertEqual(run.status, ExperimentStatus.COMPLETED)
        stage = (run.summary or {}).get("stages", [])[0]
        self.assertEqual(stage.get("gate_verdict"), "PASS")
        checks = {c["name"]: c for c in stage.get("metrics", {}).get("gate_checks", [])}
        self.assertTrue(checks["env_probe_model_availability"]["passed"])
        self.assertTrue(checks["env_probe_collector_health"]["passed"])

    def test_env_probe_stage_fails_on_model_or_collector_unavailability(self) -> None:
        cases = [
            ("models", _StageTransport(models_res={"models": []}), "env_probe_model_availability"),
            ("models_error", _StageTransport(models_error="probe timeout"), "env_probe_model_availability"),
            ("collector", _StageTransport(collector_status="degraded"), "env_probe_collector_health"),
            ("agent", _StageTransport(health_res={"ok": False}), "env_probe_agent_health"),
        ]
        for label, transport, failing_check in cases:
            with self.subTest(label=label):
                run, _events = _run_stage_case(profile="env_probe", transport=transport)
                self.assertEqual(run.status, ExperimentStatus.FAILED)
                stage = (run.summary or {}).get("stages", [])[0]
                checks = {c["name"]: c for c in stage.get("metrics", {}).get("gate_checks", [])}
                self.assertFalse(checks[failing_check]["passed"])


if __name__ == "__main__":
    unittest.main()
