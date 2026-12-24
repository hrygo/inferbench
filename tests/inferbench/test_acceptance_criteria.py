"""Offline unit & integration tests for customizable per-experiment acceptance criteria."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.domain import AcceptanceCriteria, resolve_acceptance_criteria
from inferbench.domain.models import (
    ActorKind,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.policies import evaluate_s1_topology_ab, evaluate_safety_gates
from inferbench.interfaces.control_api.schemas import ExperimentComposeRequest
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult


def _make_result(**kwargs: Any) -> NormalizedBenchResult:
    defaults: dict[str, Any] = {
        "engine": LoadGenEngine.HTTPX,
        "profile": "baseline_smoke",
        "load_mode": LoadMode.REMOTE,
        "model": "DeepSeek-V4-Flash",
        "concurrency": 4,
        "total_requests": 8,
        "ok_count": 8,
        "error_count": 0,
        "wall_sec": 2.0,
        "ttft_p50_ms": 150.0,
        "ttft_p95_ms": 300.0,
        "tpot_p95_ms": 30.0,
        "agg_output_tps": 420.0,
        "hbm_peak_pct": 80.0,
        "ram_peak_pct": 50.0,
        "retracted_delta": 0,
        "ttft_gt_120s_count": 0,
    }
    defaults.update(kwargs)
    return NormalizedBenchResult(**defaults)


class _FakeTransport:
    def __init__(self, *, hbm_pct: float = 94.0) -> None:
        self.hbm_pct = hbm_pct

    def health(self, node: Any) -> dict[str, Any]:
        return {"status": "ok", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"node_id": node.node_id, "ports": list(ports), "models": ["DeepSeek-V4-Flash"]}

    def collect_preflight(self, node: Any) -> bytes:
        return b"fake-tar"

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Any, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=1_000_000_000,
            node_id=node.node_id,
            vendor=Vendor.HYGON,
            hbm_peak_pct=self.hbm_pct,
            host_ram_pct=40.0,
            engine_retracted_total=0,
            engine_cache_hit_rate=0.5,
        )

    def start_local_bench(self, node: Any, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "status": "completed", "result": {"ok_count": 4, "total_requests": 4}}

    def stop_local_bench(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"ok": True}


class _FakeRouter:
    def __init__(self, *, tpot_p95_ms: float = 52.0, hbm_peak_pct: float = 94.0) -> None:
        self.tpot_p95_ms = tpot_p95_ms
        self.hbm_peak_pct = hbm_peak_pct

    def availability(self, engine_type: LoadGenEngine) -> Any:
        class _Avail:
            available = engine_type == LoadGenEngine.HTTPX
            detail = ""

        return _Avail()

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        return LoadGenExecutionResult(
            normalized=_make_result(
                engine=spec.engine,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                tpot_p95_ms=self.tpot_p95_ms,
                hbm_peak_pct=self.hbm_peak_pct,
            ),
            traces=(),
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        return True


class AcceptanceCriteriaTest(unittest.TestCase):
    def test_standard_and_resolve_overrides(self) -> None:
        std = AcceptanceCriteria.standard()
        self.assertFalse(std.is_custom)
        self.assertEqual(std.diff_from_standard(), {})
        self.assertEqual(resolve_acceptance_criteria(None), std)
        self.assertEqual(resolve_acceptance_criteria({}), std)

        custom = resolve_acceptance_criteria(
            {
                "hbm_peak_pct_limit": 96,
                "tpot_p95_ms_limit": 60.5,
                "error_count_max": 2,
                "ttft_p95_ms_limit": 1500,
                "min_agg_output_tps": 250,
            }
        )
        self.assertTrue(custom.is_custom)
        self.assertEqual(custom.hbm_peak_pct_limit, 96.0)
        self.assertEqual(custom.tpot_p95_ms_limit, 60.5)
        self.assertEqual(custom.error_count_max, 2)
        self.assertEqual(custom.ttft_p95_ms_limit, 1500.0)
        self.assertEqual(custom.min_agg_output_tps, 250.0)
        self.assertEqual(custom.ram_peak_pct_limit, 85.0)
        diff = custom.diff_from_standard()
        self.assertEqual(set(diff), {
            "hbm_peak_pct_limit",
            "tpot_p95_ms_limit",
            "error_count_max",
            "ttft_p95_ms_limit",
            "min_agg_output_tps",
        })
        self.assertEqual(diff["hbm_peak_pct_limit"], {"standard": 92.0, "effective": 96.0})

    def test_resolve_rejects_invalid_values(self) -> None:
        invalid_cases = [
            {"error_count_max": True},
            {"error_count_max": 1.5},
            {"error_count_max": -1},
            {"hbm_peak_pct_limit": float("nan")},
            {"hbm_peak_pct_limit": 105.0},
            {"hbm_peak_pct_limit": 5.0},
            {"tpot_p95_ms_limit": 0},
            {"min_agg_output_tps": 0},
            {"s1_ttft_improvement_ratio": False},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    resolve_acceptance_criteria(case)
        with self.assertRaises(ValueError):
            resolve_acceptance_criteria("bad")  # type: ignore[arg-type]

    def test_evaluate_safety_gates_relax_and_tighten(self) -> None:
        res = _make_result(
            error_count=1,
            retracted_delta=1,
            ttft_gt_120s_count=1,
            hbm_peak_pct=94.0,
            ram_peak_pct=87.0,
            tpot_p95_ms=52.0,
            ttft_p95_ms=900.0,
            agg_output_tps=300.0,
        )
        std_ev = evaluate_safety_gates(res)
        self.assertEqual(std_ev.verdict, GateVerdict.FAIL)
        self.assertEqual(std_ev.criteria, {})
        self.assertNotIn("criteria", std_ev.to_dict())

        relaxed_ev = evaluate_safety_gates(
            res,
            criteria={
                "error_count_max": 1,
                "retracted_delta_max": 1,
                "ttft_gt_120s_max": 1,
                "hbm_peak_pct_limit": 95.0,
                "ram_peak_pct_limit": 90.0,
                "tpot_p95_ms_limit": 55.0,
            },
        )
        self.assertEqual(relaxed_ev.verdict, GateVerdict.PASS)
        self.assertIn("criteria", relaxed_ev.to_dict())
        self.assertEqual(relaxed_ev.criteria["hbm_peak_pct_limit"], 95.0)

        tight_ttft = evaluate_safety_gates(res, criteria={"ttft_p95_ms_limit": 800.0, "hbm_peak_pct_limit": 95.0})
        self.assertEqual(tight_ttft.verdict, GateVerdict.FAIL)
        check_map = {c.name: c for c in tight_ttft.checks}
        self.assertFalse(check_map["ttft_p95_ms"].passed)

        tight_tps = evaluate_safety_gates(
            _make_result(agg_output_tps=200.0),
            criteria={"min_agg_output_tps": 300.0},
        )
        self.assertEqual(tight_tps.verdict, GateVerdict.FAIL)
        self.assertEqual(tight_tps.checks[-1].name, "agg_output_tps")

    def test_evaluate_s1_topology_ab_custom_criteria(self) -> None:
        base = _make_result(ttft_p95_ms=1000.0, tpot_p95_ms=40.0)
        cand = _make_result(ttft_p95_ms=900.0, tpot_p95_ms=48.0, hbm_peak_pct=85.0)

        self.assertEqual(evaluate_s1_topology_ab(base, cand).verdict, GateVerdict.FAIL)
        custom_ev = evaluate_s1_topology_ab(
            base,
            cand,
            criteria={
                "s1_ttft_improvement_ratio": 0.92,
                "s1_tpot_regression_ratio": 1.25,
                "tpot_p95_ms_limit": 50.0,
            },
        )
        self.assertEqual(custom_ev.verdict, GateVerdict.PASS)
        self.assertEqual(custom_ev.recommendation, "ADOPT_CANDIDATE")
        self.assertIn("criteria", custom_ev.to_dict())

    def test_compose_experiment_spec_persists_custom_criteria_only_when_overridden(self) -> None:
        std_spec = compose_experiment_spec(node_id="node-1", atom_ids=["baseline_smoke"])
        self.assertNotIn("acceptance_criteria", std_spec["stages"][0]["extra_params"])
        self.assertEqual(std_spec["metadata"]["acceptance_criteria_overrides"], {})
        self.assertNotIn("criteria=custom", std_spec["notes"])

        custom_spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["baseline_smoke"],
            acceptance_criteria={"hbm_peak_pct_limit": 96.0, "tpot_p95_ms_limit": 60.0},
        )
        self.assertEqual(
            custom_spec["stages"][0]["extra_params"]["acceptance_criteria"]["hbm_peak_pct_limit"],
            96.0,
        )
        self.assertEqual(
            custom_spec["metadata"]["acceptance_criteria_overrides"]["tpot_p95_ms_limit"],
            {"standard": 45.0, "effective": 60.0},
        )
        self.assertIn("criteria=custom(2)", custom_spec["notes"])

    def test_perf_comparator_explicit_and_fallback_criteria(self) -> None:
        comp = PerfComparator()
        summary = {
            "ok_count": 8,
            "error_count": 0,
            "wall_sec": 2.0,
            "ttft_p95_ms": 300.0,
            "tpot_p95_ms": 52.0,
            "hbm_peak_pct": 94.0,
            "acceptance_criteria": {"hbm_peak_pct_limit": 95.0, "tpot_p95_ms_limit": 55.0},
        }
        ev_fallback = comp.evaluate_run_summary("run-1", summary)
        self.assertEqual(ev_fallback["verdict"], "PASS")
        self.assertEqual(ev_fallback["acceptance_criteria"]["hbm_peak_pct_limit"], 95.0)

        ev_override = comp.evaluate_run_summary("run-1", summary, criteria={"hbm_peak_pct_limit": 90.0})
        self.assertEqual(ev_override["verdict"], "FAIL")

        ab = comp.compare_s1_ab(
            {"ttft_p95_ms": 1000.0, "tpot_p95_ms": 40.0, "ok_count": 8},
            {"ttft_p95_ms": 900.0, "tpot_p95_ms": 48.0, "hbm_peak_pct": 85.0, "ok_count": 8},
            criteria={
                "s1_ttft_improvement_ratio": 0.92,
                "s1_tpot_regression_ratio": 1.25,
                "tpot_p95_ms_limit": 50.0,
            },
        )
        self.assertEqual(ab["verdict"], "PASS")

    def test_control_service_and_orchestrator_end_to_end(self) -> None:
        req = ExperimentComposeRequest(
            node_id="node-1",
            atom_ids=["baseline_smoke"],
            acceptance_criteria={"hbm_peak_pct_limit": 95.0, "tpot_p95_ms_limit": 55.0},
        )
        self.assertEqual(req.acceptance_criteria["hbm_peak_pct_limit"], 95.0)

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=_FakeTransport(hbm_pct=94.0),
                loadgen_router=_FakeRouter(tpot_p95_ms=52.0, hbm_peak_pct=94.0),  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "node-1", "host_ip": "203.0.113.10"})

            catalog = svc.list_atom_catalog()
            self.assertEqual(
                catalog["standard_acceptance_criteria"],
                AcceptanceCriteria.standard().to_dict(),
            )

            composed = svc.compose_experiment(
                {
                    "node_id": "node-1",
                    "atom_ids": ["baseline_smoke"],
                    "engine": "httpx",
                    "acceptance_criteria": {"hbm_peak_pct_limit": 95.0, "tpot_p95_ms_limit": 55.0},
                    "create_draft": True,
                },
                actor=ActorKind.HUMAN,
            )
            exp_id = composed["experiment"]["experiment_id"]
            run = svc.orchestrator.confirm_and_run(
                exp_id,
                expected_version=1,
                idempotency_key="idem-custom-criteria-001",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(run.summary.get("acceptance_criteria_mode"), "custom")
            self.assertEqual(run.summary["acceptance_criteria"]["tpot_p95_ms_limit"], 55.0)
            self.assertEqual(run.summary["stages"][0]["metrics"]["acceptance_criteria_mode"], "custom")

    def test_ignore_acceptance_criteria_continues_subsequent_stages(self) -> None:
        spec_default = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["baseline_smoke", "tool_call_structured_gate"],
        )
        self.assertNotIn("ignore_acceptance_criteria", spec_default["metadata"]["execution_policy"])
        self.assertNotIn("ignore_criteria=true", spec_default["notes"])

        spec_ignored = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["baseline_smoke", "tool_call_structured_gate"],
            execution_policy={"ignore_acceptance_criteria": True},
        )
        self.assertTrue(spec_ignored["metadata"]["execution_policy"]["ignore_acceptance_criteria"])
        self.assertTrue(spec_ignored["stages"][0]["extra_params"]["execution_policy"]["ignore_acceptance_criteria"])
        self.assertIn("ignore_criteria=true", spec_ignored["notes"])

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=_FakeTransport(hbm_pct=94.0),
                loadgen_router=_FakeRouter(tpot_p95_ms=52.0, hbm_peak_pct=94.0),  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "node-1", "host_ip": "203.0.113.10"})

            strict_composed = svc.compose_experiment(
                {
                    "node_id": "node-1",
                    "atom_ids": ["baseline_smoke", "tool_call_structured_gate"],
                    "engine": "httpx",
                    "create_draft": True,
                },
                actor=ActorKind.HUMAN,
            )
            strict_run = svc.orchestrator.confirm_and_run(
                strict_composed["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem-ignore-criteria-off",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(strict_run.status, ExperimentStatus.FAILED)
            self.assertEqual(strict_run.summary["overall_verdict"], "FAIL")
            self.assertEqual(len(strict_run.summary["stages"]), 1)

            ignored_composed = svc.compose_experiment(
                {
                    "node_id": "node-1",
                    "atom_ids": ["baseline_smoke", "tool_call_structured_gate"],
                    "engine": "httpx",
                    "execution_policy": {"ignore_acceptance_criteria": True},
                    "create_draft": True,
                },
                actor=ActorKind.HUMAN,
            )
            ignored_run = svc.orchestrator.confirm_and_run(
                ignored_composed["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem-ignore-criteria-on",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(ignored_run.status, ExperimentStatus.COMPLETED)
            self.assertTrue(ignored_run.summary.get("ignore_acceptance_criteria"))
            self.assertEqual(ignored_run.summary["overall_verdict"], "WARN")
            self.assertFalse(ignored_run.summary["atomic_semantic_passed"])
            self.assertEqual(len(ignored_run.summary["stages"]), 2)
            self.assertEqual(ignored_run.summary["stages"][0]["gate_verdict"], GateVerdict.FAIL.value)


if __name__ == "__main__":
    unittest.main()
