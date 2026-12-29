"""Regression tests for review blockers on engine contracts, parity metrics, and SLO knee search."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.parity_metrics import LOGPROBS_PREFIX, compute_parity_metrics
from inferbench.adapters.loadgen.slo_knee_controller import run_slo_knee_search
from inferbench.adapters.loadgen.validators import EVAL_ARCHIVE_PROFILES
from inferbench.application.atom_catalog import compose_experiment_spec, get_atom, resolve_atom_engine_decision
from inferbench.application.presets import PRESET_NAMES, build_preset_spec
from inferbench.domain.atom_registry import ATOM_DECLARATIONS, derive_eval_archive_profiles
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, RequestTraceRecord, StageSpec
from inferbench.ports.loadgen import LoadGenExecutionResult

ALL_ENGINES = tuple(engine.value for engine in LoadGenEngine)


def _parity_trace(req_id: str, *, prompt: str = "same-prompt") -> RequestTraceRecord:
    return RequestTraceRecord(
        req_id=req_id,
        ts_start_ns=0,
        ts_end_ns=1,
        template_id="parity_temp0_logprob",
        prompt_sha256=prompt,
        prompt_tokens=8,
        completion_tokens=1,
        finish_reason="stop",
        http_status=200,
    )


def _captured_parity(req_id: str, steps: list[dict[str, Any]], *, text: str = "same") -> dict[str, str]:
    return {
        req_id: text,
        f"{LOGPROBS_PREFIX}{req_id}": json.dumps(steps),
    }


def _top_step(top: list[dict[str, Any]]) -> dict[str, Any]:
    return {"token": top[0]["token"], "logprob": top[0]["logprob"], "top_logprobs": top}


class ReviewParityMetricsTest(unittest.TestCase):
    def test_disjoint_runner_up_uses_union_floor_and_reports_overlap(self) -> None:
        top_a = [{"token": "A", "logprob": math.log(0.9)}, {"token": "B", "logprob": math.log(0.1)}]
        top_b = [{"token": "A", "logprob": math.log(0.9)}, {"token": "C", "logprob": math.log(0.1)}]
        captured = {
            **_captured_parity("r0", [_top_step(top_a)]),
            **_captured_parity("r1", [_top_step(top_b)]),
        }
        metrics = compute_parity_metrics([_parity_trace("r0"), _parity_trace("r1")], captured)
        self.assertEqual(metrics["top5_logprob_comparisons"], 1)
        # Re-normalizing each side separately with a 1e-9 floor inflated this case to ~1.84.
        self.assertGreater(metrics["top5_logprob_kl_p95"], 0.0)
        self.assertLess(metrics["top5_logprob_kl_p95"], 0.6)
        self.assertEqual(metrics["top5_overlap_rate"], round(1 / 3, 4))
        self.assertEqual(metrics["logprobs_coverage"], 1.0)
        self.assertEqual(metrics["deterministic_match_rate"], 1.0)

    def test_observed_logprobs_without_pairs_are_not_zero_drift(self) -> None:
        top = [{"token": "A", "logprob": math.log(0.9)}, {"token": "B", "logprob": math.log(0.1)}]
        captured = _captured_parity("solo", [_top_step(top)])
        metrics = compute_parity_metrics([_parity_trace("solo")], captured)
        self.assertIsNone(metrics["deterministic_match_rate"])
        self.assertEqual(metrics["deterministic_success_rate"], 1.0)
        self.assertIsNone(metrics["top5_logprob_kl_p95"])
        self.assertIsNone(metrics["top5_overlap_rate"])
        self.assertEqual(metrics["top5_logprob_comparisons"], 0)
        self.assertEqual(metrics["logprobs_observed_requests"], 1)
        self.assertEqual(metrics["logprobs_coverage"], 1.0)

        empty = compute_parity_metrics([], {})
        self.assertIsNone(empty["deterministic_match_rate"])
        self.assertIsNone(empty["deterministic_success_rate"])
        self.assertIsNone(empty["top5_logprob_kl_p95"])
        self.assertIsNone(empty["logprobs_coverage"])

    def test_step_count_mismatch_is_reported_not_silently_truncated(self) -> None:
        top_a = [{"token": "A", "logprob": math.log(0.9)}, {"token": "B", "logprob": math.log(0.1)}]
        top_b = [{"token": "A", "logprob": math.log(0.9)}, {"token": "C", "logprob": math.log(0.1)}]
        captured = {
            **_captured_parity("r0", [_top_step(top_a), _top_step(top_a)]),
            **_captured_parity("r1", [_top_step(top_b)]),
        }
        metrics = compute_parity_metrics([_parity_trace("r0"), _parity_trace("r1")], captured)
        self.assertEqual(metrics["top5_logprob_comparisons"], 1)
        self.assertEqual(metrics["top5_overlap_rate"], round(1 / 3, 4))
        self.assertEqual(metrics["logprob_step_mismatch_pairs"], 1)
        self.assertEqual(metrics["logprob_unpaired_steps"], 1)


class _FakeSloEngine:
    def __init__(self, passed_at: Callable[[float], bool], wall_at: Callable[[float], float] | None = None) -> None:
        self._passed_at = passed_at
        self._wall_at = wall_at or (lambda _rate: 1.0)
        self.calls: list[float] = []

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        _ = (work_dir, job_id, progress_cb)
        rate = float(spec.extra_params["request_rate"])
        self.calls.append(rate)
        passed = bool(self._passed_at(rate))
        wall = float(self._wall_at(rate))
        idx = len(self.calls)
        trace = RequestTraceRecord(
            req_id=f"slo_r{idx}",
            ts_start_ns=idx * 1_000_000_000,
            ts_end_ns=idx * 1_000_000_000 + int(wall * 1_000_000_000),
            template_id="slo_knee",
            prompt_sha256=f"slo_p{idx}",
            prompt_tokens=8,
            completion_tokens=1,
            ttft_ms=10.0 if passed else 5000.0,
            tpot_ms=1.0,
            e2e_ms=wall * 1000.0,
            finish_reason="stop",
            http_status=200,
        )
        normalized = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=1,
            ok_count=1,
            error_count=0,
            wall_sec=wall,
            ttft_p95_ms=10.0 if passed else 5000.0,
            tpot_p95_ms=1.0,
            extra={},
        )
        return LoadGenExecutionResult(
            normalized=normalized,
            traces=(trace,),
            extra_metadata={"probe_rate_rps": rate},
        )


def _run_slo(
    engine: _FakeSloEngine,
    *,
    low: float = 2.0,
    high: float = 12.0,
    max_iterations: int = 5,
) -> LoadGenExecutionResult:
    spec = StageSpec(
        seq_no=1,
        stage_name="slo_knee",
        node_id="node-1",
        profile="slo_knee_point_finder",
        model="base-model",
        concurrency=1,
        num_requests=4,
        prompt_tokens=16,
        max_tokens=4,
        target_urls=("http://127.0.0.1:1",),
        extra_params={
            "slo_ttft_ms": 1000.0,
            "slo_tpot_ms": 1000.0,
            "slo_attainment_min": 0.9,
            "rate_bounds": [low, high],
            "max_iterations": max_iterations,
            "probe_requests_per_step": 1,
        },
    )
    with tempfile.TemporaryDirectory() as td:
        return run_slo_knee_search(engine, spec, work_dir=Path(td), job_id="slo")


class ReviewSloKneeTest(unittest.TestCase):
    def test_lower_bound_failure_is_not_converged(self) -> None:
        res = _run_slo(_FakeSloEngine(lambda _rate: False))
        search = res.normalized.extra["slo_knee_search"]
        self.assertEqual(search["status"], "lower_bound_failed")
        self.assertFalse(search["converged"])
        self.assertEqual(search["knee_request_rate_rps"], 0.0)
        self.assertEqual(search["iterations"], 1)
        self.assertEqual(search["max_goodput_rps"], 0.0)
        goodput = res.normalized.extra["goodput"]
        self.assertEqual(goodput["total_requests"], 0)
        self.assertEqual(goodput["slo_compliant_count"], 0)
        self.assertEqual(res.normalized.total_requests, len(res.traces))

    def test_upper_saturation_is_not_converged(self) -> None:
        res = _run_slo(_FakeSloEngine(lambda _rate: True))
        search = res.normalized.extra["slo_knee_search"]
        self.assertEqual(search["status"], "upper_bound_saturated")
        self.assertFalse(search["converged"])
        self.assertEqual(search["knee_request_rate_rps"], 12.0)
        self.assertIsNone(search["lowest_failing_rps"])
        self.assertEqual(search["iterations"], 2)
        self.assertEqual(res.normalized.total_requests, 2)
        self.assertEqual(res.normalized.total_requests, len(res.traces))

    def test_budget_exhaustion_with_open_bracket_reports_width(self) -> None:
        res = _run_slo(_FakeSloEngine(lambda rate: rate <= 6.0), max_iterations=3)
        search = res.normalized.extra["slo_knee_search"]
        self.assertEqual(search["status"], "budget_exhausted")
        self.assertFalse(search["converged"])
        self.assertEqual(search["iterations"], 3)
        self.assertEqual(search["knee_request_rate_rps"], 2.0)
        self.assertEqual(search["lowest_failing_rps"], 7.0)
        self.assertEqual(search["bracket_width_rps"], 5.0)
        self.assertEqual(search["tolerance_rps"], 0.1)
        self.assertEqual(res.normalized.total_requests, 3)
        self.assertEqual(res.normalized.total_requests, len(res.traces))

    def test_tolerance_reached_is_the_only_converged_status(self) -> None:
        res = _run_slo(_FakeSloEngine(lambda rate: rate <= 6.0), low=5.0, high=7.0, max_iterations=5)
        search = res.normalized.extra["slo_knee_search"]
        self.assertEqual(search["status"], "bracketed")
        self.assertTrue(search["converged"])
        self.assertEqual(search["iterations"], 5)
        self.assertEqual(search["knee_request_rate_rps"], 6.0)
        self.assertEqual(search["lowest_failing_rps"], 6.25)
        self.assertEqual(search["bracket_width_rps"], 0.25)
        self.assertEqual(search["tolerance_rps"], 0.25)
        self.assertEqual(res.normalized.total_requests, 5)
        self.assertEqual(res.normalized.total_requests, len(res.traces))

    def test_goodput_summary_and_returned_stats_match_chosen_step(self) -> None:
        engine = _FakeSloEngine(
            lambda rate: rate <= 4.0,
            wall_at=lambda rate: 1.0 if rate <= 2.0 else 2.0,
        )
        res = _run_slo(engine, low=2.0, high=6.0, max_iterations=10)
        search = res.normalized.extra["slo_knee_search"]
        goodput = res.normalized.extra["goodput"]
        self.assertEqual(search["status"], "bracketed")
        self.assertEqual(search["knee_request_rate_rps"], 4.0)
        self.assertEqual(search["best_step_request_rate_rps"], 2.0)
        self.assertEqual(search["max_goodput_rps"], 1.0)
        chosen_row = next(row for row in search["scan_trajectory"] if row["request_rate_rps"] == 2.0)
        self.assertEqual(goodput["step_request_rate_rps"], 2.0)
        self.assertEqual(goodput["total_requests"], chosen_row["total_requests"])
        self.assertEqual(goodput["slo_compliant_count"], chosen_row["slo_compliant_count"])
        self.assertEqual(goodput["slo_attainment_rate"], chosen_row["attainment_rate"])
        self.assertEqual(goodput["goodput_rps"], chosen_row["goodput_rps"])
        self.assertEqual(goodput["goodput_rps"], search["max_goodput_rps"])
        self.assertEqual(res.normalized.total_requests, len(engine.calls))
        self.assertEqual(res.normalized.total_requests, len(res.traces))
        self.assertEqual(res.normalized.ok_count, len(res.traces))


class ReviewEngineContractTest(unittest.TestCase):
    def test_env_probe_rejects_explicit_external_engines_on_both_entry_paths(self) -> None:
        atom = get_atom("env_probe_and_liveness")
        for engine in ("evalscope", "sglang_bench", "vllm_bench"):
            with self.subTest(engine=engine, path="resolver"):
                with self.assertRaisesRegex(ValueError, "only supports engine='httpx'"):
                    resolve_atom_engine_decision(atom, requested_engine=engine, available_engines=ALL_ENGINES)
            with self.subTest(engine=engine, path="global"):
                with self.assertRaisesRegex(ValueError, "only supports engine='httpx'"):
                    compose_experiment_spec(
                        node_id="node-1",
                        atom_ids=["env_probe_and_liveness"],
                        engine=engine,
                        available_engines=ALL_ENGINES,
                    )
            with self.subTest(engine=engine, path="override"):
                with self.assertRaisesRegex(ValueError, "only supports engine='httpx'"):
                    compose_experiment_spec(
                        node_id="node-1",
                        atom_ids=["env_probe_and_liveness"],
                        engine="auto",
                        available_engines=ALL_ENGINES,
                        overrides={"env_probe_and_liveness": {"engine": engine}},
                    )
        auto = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["env_probe_and_liveness"],
            engine="auto",
            available_engines=ALL_ENGINES,
        )
        self.assertEqual(auto["metadata"]["resolved_engines"]["env_probe_and_liveness"], "httpx")
        explicit_httpx = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["env_probe_and_liveness"],
            engine="httpx",
            available_engines=ALL_ENGINES,
        )
        self.assertEqual(explicit_httpx["metadata"]["resolved_engines"]["env_probe_and_liveness"], "httpx")

    def test_per_atom_override_enforces_tokenizer_prerequisite_on_compose_and_resolver(self) -> None:
        with self.assertRaisesRegex(ValueError, "tokenizer"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=["context_length_ladder"],
                engine="auto",
                available_engines=ALL_ENGINES,
                overrides={"context_length_ladder": {"engine": "vllm_bench"}},
            )
        with self.assertRaisesRegex(ValueError, "missing tokenizer"):
            resolve_atom_engine_decision(
                get_atom("context_length_ladder"),
                requested_engine="vllm_bench",
                available_engines=ALL_ENGINES,
                engine_prerequisite_errors={"vllm_bench": "missing tokenizer configuration"},
            )
        configured = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines=ALL_ENGINES,
            overrides={
                "context_length_ladder": {
                    "engine": "vllm_bench",
                    "extra_params": {"tokenizer_path": "/opt/tokenizer"},
                }
            },
        )
        self.assertEqual(configured["metadata"]["resolved_engines"]["context_length_ladder"], "vllm_bench")
        self.assertEqual(configured["stages"][0]["engine"], "vllm_bench")

    def test_engine_decisions_keep_requested_engine_and_explain_choice(self) -> None:
        auto = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["prefix_ratio_matrix"],
            engine="auto",
            available_engines=ALL_ENGINES,
        )
        auto_dec = auto["metadata"]["engine_decisions"]["prefix_ratio_matrix"]
        for key in ("requested_engine", "engine", "semantic_scope", "reason"):
            self.assertIn(key, auto_dec)
        self.assertEqual(auto_dec["requested_engine"], "auto")
        self.assertEqual(auto_dec["engine"], "httpx")
        self.assertEqual(auto_dec["semantic_scope"], "full")
        self.assertTrue(auto_dec["reason"])

        override = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines=ALL_ENGINES,
            overrides={"context_length_ladder": {"engine": "evalscope"}},
        )
        override_dec = override["metadata"]["engine_decisions"]["context_length_ladder"]
        self.assertEqual(override_dec["requested_engine"], "evalscope")
        self.assertEqual(override_dec["engine"], "evalscope")
        self.assertEqual(override_dec["semantic_scope"], "full")

    def test_registry_metadata_has_no_unregistered_or_mismatched_declarations(self) -> None:
        from inferbench.adapters.loadgen.validators import ARCHIVE_WRITER_REGISTRY, RESPONSE_VALIDATOR_REGISTRY
        from inferbench.application.atom_catalog import ATOM_CATALOG
        from inferbench.application.insight_extractors import INSIGHT_EXTRACTOR_REGISTRY

        self.assertEqual(EVAL_ARCHIVE_PROFILES, derive_eval_archive_profiles())
        self.assertTrue(EVAL_ARCHIVE_PROFILES <= set(ARCHIVE_WRITER_REGISTRY))
        for atom_id, decl in ATOM_DECLARATIONS.items():
            atom = ATOM_CATALOG[atom_id]
            if decl.response_validator:
                self.assertIn(decl.response_validator, RESPONSE_VALIDATOR_REGISTRY, atom_id)
            if decl.insight_extractor:
                self.assertIn(decl.insight_extractor, INSIGHT_EXTRACTOR_REGISTRY, atom_id)
            for tmpl in atom.stage_templates:
                self.assertEqual(tmpl.profile, decl.primary_profile, atom_id)
            if decl.eval_archive:
                self.assertTrue(decl.capture_responses, atom_id)
                self.assertIn(decl.primary_profile, ARCHIVE_WRITER_REGISTRY, atom_id)

    def test_unknown_archive_profile_does_not_fall_back_to_tp_probe_writer(self) -> None:
        from inferbench.adapters.loadgen.validators import write_eval_archive

        spec = StageSpec(
            seq_no=1,
            stage_name="unknown_archive",
            node_id="node-1",
            profile="unknown_archive_profile",
            model="base-model",
            concurrency=1,
            num_requests=1,
        )
        with tempfile.TemporaryDirectory() as td:
            written = write_eval_archive(
                spec=spec,
                planned=[],
                traces=[],
                captured={},
                work_dir=Path(td),
                job_id="unknown-archive",
            )
            self.assertIsNone(written)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_preset_stage_shapes_are_explicitly_locked(self) -> None:
        expected: dict[str, list[tuple[str, str, int, int, int, int, dict[str, Any]]]] = {
            "ab": [("node-ssot_ab_c8", "ab", 8, 32, 256, 4096, {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0})],
            "s1_acceptance": [
                ("node-ssot_s1_c4", "ab", 4, 24, 256, 4096, {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0}),
                ("node-ssot_s1_c16", "ab", 16, 64, 256, 4096, {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0}),
                ("node-ssot_s1_c32", "ab", 32, 96, 256, 4096, {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0}),
            ],
            "intel": [("node-ssot_intel_5d", "intel", 4, 30, 512, 2048, {})],
            "tp_quality_probe": [
                (
                    "node-ssot_tp_quality_probe",
                    "tool_call_gate",
                    4,
                    12,
                    512,
                    2048,
                    {"sub_profile": "tp_quality_probe"},
                )
            ],
            "long_context": [
                (
                    "node-ssot_long_ctx_32k",
                    "long_context",
                    4,
                    16,
                    256,
                    32768,
                    {"target_prompt_tokens": 32768},
                )
            ],
        }
        self.assertEqual(set(PRESET_NAMES), set(expected))
        for preset in PRESET_NAMES:
            spec = build_preset_spec(preset=preset, node_id="node-ssot")
            self.assertEqual(spec["metadata"]["preset"], preset)
            self.assertEqual(len(spec["stages"]), len(expected[preset]))
            for stage, (name, profile, concurrency, num_requests, max_tokens, prompt_tokens, extra) in zip(
                spec["stages"], expected[preset], strict=True
            ):
                self.assertEqual(stage["stage_name"], name)
                self.assertEqual(stage["profile"], profile)
                self.assertEqual(stage["engine"], "httpx")
                self.assertEqual(stage["concurrency"], concurrency)
                self.assertEqual(stage["num_requests"], num_requests)
                self.assertEqual(stage["max_tokens"], max_tokens)
                self.assertEqual(stage["prompt_tokens"], prompt_tokens)
                for key, value in extra.items():
                    self.assertEqual(stage["extra_params"].get(key), value)
                self.assertIn("execution_policy", stage["extra_params"])
                self.assertIn("routing_sensitivity", stage["extra_params"])
            if preset == "tp_quality_probe":
                from inferbench.application.atom_catalog import ATOM_CATALOG
                from inferbench.domain.routing_classification import PROFILE_TO_ATOM_ID

                atom_id = PROFILE_TO_ATOM_ID[spec["stages"][0]["profile"]]
                self.assertEqual(atom_id, "tool_call_structured_gate")
                self.assertEqual(ATOM_CATALOG[atom_id].response_validator, "tool_call")
                self.assertTrue(ATOM_CATALOG[atom_id].capture_responses)


if __name__ == "__main__":
    unittest.main()
