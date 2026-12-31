"""Issue #21 tests: 19 atoms x 4 engines semantic capability matrix, tightened auto routing, and generic gate guard."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    ENGINE_CAPABILITY_MATRIX,
    build_atom_engine_matrix,
    compose_experiment_spec,
    evaluate_atom_engine_capability,
    get_atom,
    resolve_atom_engine_decision,
)
from inferbench.application.engine_capabilities import compatible_engines_for_atom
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
from inferbench.domain.policies import evaluate_safety_gates
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult

ALL_ENGINES = tuple(e.value for e in LoadGenEngine)

SEMANTIC_HTTPX_ONLY_ATOMS = frozenset(
    {
        "env_probe_and_liveness",
        "prefix_cold_warm_pair",
        "prefix_ratio_matrix",
        "coding_multiturn_session",
        "coding_branching_tree",
        "spec_decode_code_edit",
        "prefill_decode_interference",
        "tool_call_structured_gate",
        "intel_5d_eval",
        "heavy_tail_trace_replay",
        "reasoning_cot_asymmetric",
        "kv_cache_eviction_thrash",
        "rag_shared_knowledge_qa",
        "poisson_burst_arrival",
        "structured_json_constrained",
        "soak_endurance_stability",
        "conversation_trace_replay",
        "numeric_logprob_parity",
        "embedding_rerank_throughput",
        "disaggregated_pd_transfer",
        "slo_knee_point_finder",
        "multi_lora_adapter_switch",
        "router_session_affinity_kv",
    }
)


class _StubTransport:
    def health(self, node: Any) -> dict[str, Any]:
        return {"status": "ok", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"node_id": node.node_id, "ports": list(ports), "models": ["DeepSeek-V4-Flash"]}

    def collect_preflight(self, node: Any) -> bytes:
        return b""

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
            hbm_peak_pct=45.0,
            host_ram_pct=30.0,
            engine_retracted_total=0,
        )

    def start_local_bench(self, node: Any, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "status": "completed", "result": {"ok_count": 4, "total_requests": 4}}

    def stop_local_bench(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"ok": True}


class _StubRouter:
    def __init__(self, available: set[LoadGenEngine]) -> None:
        self._available = available

    def availability(self, engine_type: LoadGenEngine) -> Any:
        class _A:
            def __init__(self, ok: bool) -> None:
                self.available = ok
                self.version = "1.0.0" if ok else ""
                self.source = "bundled" if ok else ""
                self.detail = "" if ok else "missing"

        return _A(engine_type in self._available)

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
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
                ttft_p50_ms=80.0,
                ttft_p95_ms=120.0,
                tpot_p95_ms=20.0,
                agg_output_tps=500.0,
            ),
            traces=(),
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        return True


class TestEngineCapabilityMatrix(unittest.TestCase):
    def test_matrix_covers_all_27_atoms_by_4_engines(self) -> None:
        self.assertEqual(len(ATOM_CATALOG), 27)
        self.assertEqual(set(ENGINE_CAPABILITY_MATRIX.keys()), set(ALL_ENGINES))
        matrix = build_atom_engine_matrix(ATOM_CATALOG)
        self.assertEqual(len(matrix), 27)
        total_pairs = 0
        for atom_id, by_engine in matrix.items():
            self.assertEqual(set(by_engine.keys()), set(ALL_ENGINES))
            for engine, cap in by_engine.items():
                total_pairs += 1
                self.assertIn(cap["semantic_scope"], ("full", "generic"))
                self.assertIn(cap["telemetry_level"], ("per_request", "aggregate"))
                self.assertTrue(cap["reason"])
                if engine == "httpx":
                    self.assertEqual(cap["semantic_scope"], "full", f"httpx must fully support {atom_id}")
                    self.assertTrue(cap["can_auto_route"])
                    self.assertEqual(cap["telemetry_level"], "per_request")
                else:
                    self.assertEqual(cap["telemetry_level"], "aggregate")
        self.assertEqual(total_pairs, 108)
        for atom_id, atom in ATOM_CATALOG.items():
            self.assertEqual(
                atom.preferred_engines,
                compatible_engines_for_atom(atom),
                f"{atom_id}.preferred_engines must match full-semantic compatible engines",
            )

    def test_auto_routing_never_misroutes_semantic_specialized_atoms(self) -> None:
        all_available = set(ALL_ENGINES)
        for atom_id in SEMANTIC_HTTPX_ONLY_ATOMS:
            atom = get_atom(atom_id)
            decision = resolve_atom_engine_decision(
                atom,
                requested_engine="auto",
                available_engines=all_available,
            )
            self.assertEqual(decision.engine, "httpx", f"{atom_id} must auto-route to httpx")
            self.assertEqual(decision.semantic_scope, "full")
            self.assertEqual(decision.telemetry_level, "per_request")
            for ext in ("evalscope", "sglang_bench", "vllm_bench"):
                cap = evaluate_atom_engine_capability(atom, ext)
                self.assertEqual(cap.semantic_scope, "generic", f"{atom_id} on {ext} must be generic")
                self.assertFalse(cap.can_auto_route)

    def test_auto_routing_allows_verified_full_external_engines(self) -> None:
        d_smoke = resolve_atom_engine_decision(
            get_atom("baseline_smoke"),
            requested_engine="auto",
            available_engines={"evalscope", "httpx"},
        )
        self.assertEqual(d_smoke.engine, "evalscope")
        self.assertEqual(d_smoke.semantic_scope, "full")

        d_ctx = resolve_atom_engine_decision(
            get_atom("context_length_ladder"),
            requested_engine="auto",
            available_engines={"sglang_bench", "vllm_bench", "evalscope", "httpx"},
        )
        self.assertEqual(d_ctx.engine, "sglang_bench")
        self.assertEqual(d_ctx.semantic_scope, "full")

        d_gp = resolve_atom_engine_decision(
            get_atom("goodput_concurrency_sweep"),
            requested_engine="auto",
            available_engines={"evalscope", "vllm_bench", "httpx"},
        )
        # evalscope does not pass goodput on profile="ab", so auto skips evalscope and picks vllm_bench
        self.assertEqual(d_gp.engine, "vllm_bench")
        self.assertEqual(d_gp.semantic_scope, "full")

    def test_compose_and_plan_emit_engine_reason_and_enforce_strict_compatibility(self) -> None:
        spec_auto = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["prefix_ratio_matrix", "heavy_tail_trace_replay"],
            engine="auto",
            available_engines=ALL_ENGINES,
        )
        self.assertEqual(spec_auto["metadata"]["semantic_scope"], "full")
        self.assertEqual(spec_auto["metadata"]["resolved_engines"]["prefix_ratio_matrix"], "httpx")
        self.assertEqual(spec_auto["metadata"]["resolved_engines"]["heavy_tail_trace_replay"], "httpx")
        for st in spec_auto["stages"]:
            self.assertEqual(st["extra_params"]["semantic_scope"], "full")
            self.assertTrue(st["extra_params"]["engine_selection_reason"])

        # Explicit incompatible external engine is rejected at compose time (both generic-degraded and unsupported profiles)
        with self.assertRaisesRegex(ValueError, "incompatible with explicit engine 'sglang_bench'"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["prefix_ratio_matrix"],
                engine="sglang_bench",
                available_engines=ALL_ENGINES,
            )
        with self.assertRaisesRegex(ValueError, "incompatible with explicit engine 'evalscope'"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["tool_call_structured_gate"],
                engine="evalscope",
                available_engines=ALL_ENGINES,
            )

        # Per-atom overrides.engine allows switching among full-semantic compatible engines and rejects incompatible ones
        spec_override = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder", "tool_call_structured_gate"],
            engine="auto",
            available_engines=ALL_ENGINES,
            overrides={"context_length_ladder": {"engine": "evalscope"}},
        )
        self.assertEqual(spec_override["metadata"]["resolved_engines"]["context_length_ladder"], "evalscope")
        self.assertEqual(spec_override["metadata"]["resolved_engines"]["tool_call_structured_gate"], "httpx")

        with self.assertRaisesRegex(ValueError, "incompatible with explicit engine 'sglang_bench'"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["prefix_ratio_matrix"],
                engine="auto",
                available_engines=ALL_ENGINES,
                overrides={"prefix_ratio_matrix": {"engine": "sglang_bench"}},
            )

    def test_compose_auto_skips_tokenizer_required_engines_without_config(self) -> None:
        auto = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines=ALL_ENGINES,
        )
        self.assertEqual(auto["metadata"]["resolved_engines"]["context_length_ladder"], "evalscope")
        self.assertTrue(all(st["engine"] == "evalscope" for st in auto["stages"]))
        reason = auto["metadata"]["engine_decisions"]["context_length_ladder"]["reason"]
        self.assertIn("tokenizer", reason)

        with self.assertRaisesRegex(ValueError, "tokenizer"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["context_length_ladder"],
                engine="sglang_bench",
                available_engines=ALL_ENGINES,
            )

        configured = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines=ALL_ENGINES,
            overrides={"context_length_ladder": {"extra_params": {"tokenizer_path": "/opt/tokenizer"}}},
        )
        self.assertEqual(configured["metadata"]["resolved_engines"]["context_length_ladder"], "sglang_bench")

    def test_planning_rejects_external_engine_without_tokenizer_prerequisite(self) -> None:
        from inferbench.application.planning import PlanExperimentUseCase

        planner = object.__new__(PlanExperimentUseCase)
        planner._known_profiles = None
        planner._control_engine_checker = None
        spec = StageSpec(
            seq_no=1,
            stage_name="ctx_4k",
            node_id="node-1",
            profile="long_context",
            engine=LoadGenEngine.SGLANG_BENCH,
            concurrency=1,
            num_requests=1,
        )
        with self.assertRaisesRegex(ValueError, "unmet prerequisite"):
            planner._validate_engine(spec, local_node=None)
        spec.extra_params["allow_tokenizer_download"] = True
        planner._validate_engine(spec, local_node=None)

    def test_generic_gate_guard_and_plan_strict_rejection(self) -> None:
        # Existing safety gate guard still prevents historical/external generic results from passing atomic gates
        generic_result = NormalizedBenchResult(
            engine=LoadGenEngine.SGLANG_BENCH,
            profile="prefix_ratio_matrix",
            load_mode=LoadMode.REMOTE,
            model="m",
            concurrency=4,
            total_requests=8,
            ok_count=8,
            error_count=0,
            wall_sec=2.0,
            tpot_p95_ms=20.0,
            extra={"semantic_scope": "generic"},
        )
        gate = evaluate_safety_gates(generic_result)
        self.assertNotEqual(gate.verdict, GateVerdict.PASS)
        self.assertEqual(gate.verdict, GateVerdict.WARN)
        self.assertEqual(gate.recommendation, "GENERIC_ONLY")

        with tempfile.TemporaryDirectory() as td:
            router = _StubRouter(set(LoadGenEngine))
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=_StubTransport(),
                loadgen_router=router,  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "node-g", "host_ip": "203.0.113.10"})

            # compose_experiment rejects incompatible external engine before creating a draft
            with self.assertRaisesRegex(ValueError, "incompatible with explicit engine 'sglang_bench'"):
                svc.compose_experiment(
                    {
                        "node_id": "node-g",
                        "atom_ids": ["prefix_ratio_matrix"],
                        "engine": "sglang_bench",
                        "create_draft": True,
                    }
                )

            # Direct plan_experiment also rejects unsupported profile / generic-only external engine stages
            with self.assertRaisesRegex(ValueError, "is incompatible with engine 'evalscope'"):
                svc.plan_experiment(
                    {
                        "name": "bad-plan-unsupported-profile",
                        "stages": [
                            {
                                "stage_name": "01_tool_call",
                                "node_id": "node-g",
                                "profile": "tool_call_gate",
                                "engine": "evalscope",
                                "model": "m",
                            }
                        ],
                    }
                )
            with self.assertRaisesRegex(ValueError, "is incompatible with engine 'sglang_bench'"):
                svc.plan_experiment(
                    {
                        "name": "bad-plan-generic-atom",
                        "stages": [
                            {
                                "stage_name": "01_prefix_matrix",
                                "node_id": "node-g",
                                "profile": "prefix_ratio_matrix",
                                "engine": "sglang_bench",
                                "model": "m",
                                "extra_params": {"allow_tokenizer_download": True},
                            }
                        ],
                    }
                )

            # Compatible per-atom override succeeds and completes cleanly
            composed = svc.compose_experiment(
                {
                    "node_id": "node-g",
                    "atom_ids": ["context_length_ladder", "tool_call_structured_gate"],
                    "engine": "auto",
                    "overrides": {"context_length_ladder": {"engine": "evalscope"}},
                    "create_draft": True,
                }
            )
            stages = composed["plan"]["stages"]
            self.assertEqual([s["engine"] for s in stages[:4]], ["evalscope"] * 4)
            self.assertEqual(stages[4]["engine"], "httpx")
            run = svc.orchestrator.confirm_and_run(
                composed["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem-override-001",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(run.summary["semantic_scope"], "full")


if __name__ == "__main__":
    unittest.main()
