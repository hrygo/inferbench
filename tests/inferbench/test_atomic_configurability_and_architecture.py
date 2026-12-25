"""Offline unit tests for Issue #2 (DRY/SOLID) and Issue #3 (Orchestration Configurability)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.resilience import SoakCheckpointStore
from inferbench.adapters.loadgen.soak_runtime import SoakSessionState
from inferbench.adapters.loadgen.validators import (
    RESPONSE_VALIDATOR_REGISTRY,
    register_response_validator,
    run_registered_validator,
)
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.insight_extractors import (
    INSIGHT_EXTRACTOR_REGISTRY,
    extract_atomic_insights,
    register_insight_extractor,
)
from inferbench.domain.models import StageSpec


class TestIssue2DrySolid(unittest.TestCase):
    def test_pluggable_response_validator_registry(self) -> None:
        res = run_registered_validator(
            "tool_call_gate",
            {"r1": '```json\n{"tool": "read_file", "arguments": {"path": "a.py"}}\n```', "r2": "bad"},
        )
        self.assertIsNotNone(res)
        assert res is not None
        field_name, metrics = res
        self.assertEqual(field_name, "tool_call_validation")
        self.assertEqual(metrics["valid_schema_count"], 1)
        self.assertEqual(metrics["tool_call_valid_rate"], 0.5)

        try:
            register_response_validator(
                "custom_test_validator",
                output_field="custom_validation",
                validator=lambda cap: {"checked": len(cap)},
            )
            custom = run_registered_validator("any", {"a": "1"}, validator_id="custom_test_validator")
            self.assertEqual(custom, ("custom_validation", {"checked": 1}))
        finally:
            RESPONSE_VALIDATOR_REGISTRY.pop("custom_test_validator", None)

    def test_soak_session_state_resume_and_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SoakCheckpointStore(Path(td) / "cp.json")
            spec = StageSpec(
                seq_no=1,
                stage_name="01_soak",
                node_id="N-1",
                profile="soak_endurance",
                model="test-m",
                concurrency=2,
                num_requests=10,
                prompt_tokens=1024,
                max_tokens=64,
                extra_params={"resume_mode": "fresh", "duration_sec": 120},
            )
            st1 = SoakSessionState(spec=spec, duration_sec=120.0, checkpoint_store=store)
            # Out-of-order completion: 1, 2 then 0 -> watermark advances to 3
            st1.mark_seq_done(1)
            st1.mark_seq_done(2)
            self.assertEqual(st1.next_seq, 0)
            st1.mark_seq_done(0)
            self.assertEqual(st1.next_seq, 3)

            class _FakeAcc:
                count = 3
                ok_count = 3
                error_count = 0
                total_out_tokens = 120
                t0 = 0.0

            self.assertTrue(st1.save_sync(acc=_FakeAcc(), force=True, last_req_id="req_2"))
            resume_spec = StageSpec(
                seq_no=1,
                stage_name="01_soak",
                node_id="N-1",
                profile="soak_endurance",
                model="test-m",
                concurrency=2,
                num_requests=10,
                prompt_tokens=1024,
                max_tokens=64,
                extra_params={"resume_mode": "resume", "duration_sec": 120},
            )
            st2 = SoakSessionState(spec=resume_spec, duration_sec=120.0, checkpoint_store=store)
            self.assertTrue(st2.resumed_from_checkpoint)
            self.assertEqual(st2.start_seq, 3)
            meta = st2.build_meta()
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta["evidence_scope"], "post_resume_segment")

    def test_pluggable_insight_extractors(self) -> None:
        stages = [
            {
                "stage_name": "01_prefix_cold",
                "metrics": {
                    "ttft_p95_ms": 400.0,
                    "ttft_cold_p95_ms": 400.0,
                    "single_stream_tps": 60.0,
                    "extra": {"cold_warm_evidence": {"cold_count": 2, "warm_count": 0, "unknown_count": 0}},
                },
            },
            {
                "stage_name": "02_prefix_warm",
                "metrics": {
                    "ttft_p95_ms": 100.0,
                    "ttft_warm_p95_ms": 100.0,
                    "single_stream_tps": 80.0,
                    "extra": {
                        "cold_warm_evidence": {"cold_count": 0, "warm_count": 2, "unknown_count": 0},
                        "goodput": {"goodput_rps": 3.5},
                    },
                },
            },
        ]
        insights = extract_atomic_insights(stages)
        self.assertEqual(insights["cold_vs_warm_speedup"], 4.0)
        self.assertEqual(insights["single_stream_tps_max"], 80.0)
        self.assertEqual(insights["best_goodput_rps"], 3.5)

        try:
            register_insight_extractor("custom_ext", lambda rows: {"stage_total": len(rows)})
            self.assertEqual(extract_atomic_insights(stages)["stage_total"], 2)
        finally:
            INSIGHT_EXTRACTOR_REGISTRY.pop("custom_ext", None)


class TestIssue3OrchestrationConfigurability(unittest.TestCase):
    def test_two_level_stage_overrides_isolate_sibling_stages(self) -> None:
        composed = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("context_length_ladder",),
            overrides={
                "context_length_ladder": {"max_tokens": 128},
                "context_length_ladder.ctx_64k": {"concurrency": 1, "num_requests": 4},
            },
        )
        by_name = {s["stage_name"].split("_", 1)[1]: s for s in composed["stages"]}
        self.assertEqual(by_name["ctx_64k"]["concurrency"], 1)
        self.assertEqual(by_name["ctx_64k"]["num_requests"], 4)
        self.assertEqual(by_name["ctx_64k"]["max_tokens"], 128)
        # Sibling stage inherits atom-level max_tokens but NOT ctx_64k concurrency=1
        self.assertEqual(by_name["ctx_4k"]["max_tokens"], 128)
        self.assertGreater(by_name["ctx_4k"]["concurrency"], 1)

    def test_dynamic_ladder_and_sweep_grid_expansion(self) -> None:
        ctx_spec = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("context_length_ladder",),
            overrides={"context_length_ladder": {"context_lengths": [8192, 32768, 131072]}},
        )
        self.assertEqual([s["prompt_tokens"] for s in ctx_spec["stages"]], [8192, 32768, 131072])
        self.assertEqual(ctx_spec["stages"][-1]["concurrency"], 1)

        gp_spec = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("goodput_concurrency_sweep",),
            overrides={"goodput_concurrency_sweep": {"concurrency_steps": [2, 8, 16]}},
        )
        self.assertEqual([s["concurrency"] for s in gp_spec["stages"]], [2, 8, 16])

        pr_spec = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("prefix_ratio_matrix",),
            overrides={"prefix_ratio_matrix": {"prefix_ratios": [0.0, 0.25, 0.75]}},
        )
        self.assertEqual(
            [s["extra_params"]["shared_prefix_ratio"] for s in pr_spec["stages"]],
            [0.0, 0.25, 0.75],
        )

    def test_strict_policy_and_new_policy_knobs(self) -> None:
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="HG-230",
                atom_ids=("baseline_smoke",),
                execution_policy={"typo_knob": 123},
                strict_policy=True,
            )

        non_strict = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("baseline_smoke", "prefix_cold_warm_pair"),
            execution_policy={
                "typo_knob": 123,
                "stage_cooldown_sec": 5.0,
                "request_timeout_sec": 180.0,
                "ignore_eos": True,
                "warmup_use_cache_salt": True,
                "flush_cache_between_stages": True,
            },
            concurrency_scale=1.0,
            sample_scale=0.5,
        )
        self.assertTrue(any("typo_knob" in w for w in non_strict["warnings"]))
        seeds = [s["extra_params"]["seed"] for s in non_strict["stages"]]
        self.assertEqual(len(set(seeds)), len(seeds))
        self.assertEqual(non_strict["stages"][0]["extra_params"]["request_timeout_sec"], 180.0)
        self.assertTrue(non_strict["stages"][0]["extra_params"]["ignore_eos"])
        self.assertTrue(non_strict["stages"][0]["extra_params"]["warmup_use_cache_salt"])


class TestIssue117AtomSsotAndPresets(unittest.TestCase):
    def test_atom_registry_is_zero_drift_ssot(self) -> None:
        from inferbench.adapters.loadgen.validators import RESPONSE_CAPTURE_PROFILES
        from inferbench.application.atom_catalog import (
            ATOM_CATALOG,
            ENGINE_CAPABILITY_MATRIX,
            evaluate_atom_engine_capability,
        )
        from inferbench.application.engine_capabilities import ATOM_REQUIRED_TRAFFIC_PATTERNS
        from inferbench.domain.atom_registry import ATOM_DECLARATIONS, derive_capture_profiles
        from inferbench.domain.routing_classification import (
            ATOM_ROUTING_SENSITIVITY,
            PROFILE_TO_ATOM_ID,
        )

        self.assertEqual(set(ATOM_CATALOG), set(ATOM_DECLARATIONS))
        self.assertEqual(set(ATOM_ROUTING_SENSITIVITY), set(ATOM_DECLARATIONS))
        self.assertEqual(set(ATOM_REQUIRED_TRAFFIC_PATTERNS), set(ATOM_DECLARATIONS))
        self.assertEqual(set(PROFILE_TO_ATOM_ID.values()), set(ATOM_DECLARATIONS))
        self.assertEqual(RESPONSE_CAPTURE_PROFILES, derive_capture_profiles())

        for atom_id, atom in ATOM_CATALOG.items():
            decl = ATOM_DECLARATIONS[atom_id]
            self.assertEqual(atom.routing_sensitivity, decl.routing_sensitivity)
            self.assertEqual(atom.required_traffic_patterns, decl.required_traffic_patterns)
            self.assertEqual(atom.response_validator, decl.response_validator)
            self.assertEqual(atom.insight_extractor, decl.insight_extractor)
            self.assertEqual(atom.capture_responses, decl.capture_responses)
            for eng in atom.preferred_engines:
                self.assertIn(eng, ENGINE_CAPABILITY_MATRIX)
                cap = evaluate_atom_engine_capability(atom, eng)
                self.assertTrue(
                    cap.can_auto_route,
                    f"{atom_id}.preferred_engines includes non-auto-routable engine {eng!r}: {cap.reason}",
                )

    def test_presets_converge_to_compose_experiment_spec(self) -> None:
        from inferbench.application.presets import PRESET_NAMES, build_preset_spec

        for preset in PRESET_NAMES:
            spec = build_preset_spec(preset=preset, node_id="node-ssot")
            self.assertEqual(spec["metadata"]["preset"], preset)
            self.assertIn("execution_policy", spec["metadata"])
            self.assertIn("acceptance_criteria", spec["metadata"])
            self.assertIn("routing", spec)
            for st in spec["stages"]:
                self.assertIn("execution_policy", st["extra_params"])
                self.assertIn("routing_sensitivity", st["extra_params"])


class TestIssue118TypedPolicyAndWiring(unittest.TestCase):
    def test_execution_policy_strict_validation_and_new_keys(self) -> None:
        from inferbench.domain.execution_policy import ExecutionPolicy

        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"typo_key": 1})
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"failure_policy": "invalid"})
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"chat_template_kwargs": "not-a-dict"})

        pol = ExecutionPolicy.from_mapping(
            {
                "stage_cooldown_sec": 12.5,
                "chat_template_kwargs": {"enable_thinking": False},
                "allow_fallback_httpx": True,
                "retracted_abort_delta": 5,
                "hbm_abort_pct": 0,
            }
        )
        d = pol.to_dict()
        self.assertEqual(d["stage_cooldown_sec"], 12.5)
        self.assertEqual(d["chat_template_kwargs"], {"enable_thinking": False})
        self.assertTrue(d["allow_fallback_httpx"])
        self.assertEqual(d["retracted_delta_abort_max"], 5)
        self.assertNotIn("hbm_abort_pct", d)

    def test_request_body_consumes_temperature_seed_and_disable_thinking(self) -> None:
        from inferbench.adapters.loadgen.transport_common import request_body_with_flags

        body, _ = request_body_with_flags(
            {"model": "m", "stream": True, "temperature": 0.0, "messages": []},
            {"temperature": 0.7, "seed": 99, "disable_thinking": True},
        )
        self.assertEqual(body["temperature"], 0.7)
        self.assertEqual(body["seed"], 99)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})

    def test_override_validation_and_min_requests_floor(self) -> None:
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="HG-230",
                atom_ids=("context_length_ladder",),
                overrides={"nonexistent_atom": {"concurrency": 2}},
                strict_policy=True,
            )
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="HG-230",
                atom_ids=("context_length_ladder",),
                overrides={"context_length_ladder.ctx_999k": {"concurrency": 1}},
                strict_policy=True,
            )
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="HG-230",
                atom_ids=("context_length_ladder",),
                overrides={"context_length_ladder": {"bad_field": 123}},
                strict_policy=True,
            )

        quick_spec = compose_experiment_spec(
            node_id="HG-230",
            atom_ids=("prefix_cold_warm_pair", "context_length_ladder"),
            intensity="quick",
        )
        by_suffix = {s["stage_name"].split("_", 1)[1]: s for s in quick_spec["stages"]}
        self.assertGreaterEqual(by_suffix["prefix_cold"]["num_requests"], 8)
        self.assertEqual(by_suffix["prefix_cold"]["concurrency"], 4)
        self.assertEqual(by_suffix["prefix_warm"]["concurrency"], 4)
        self.assertGreaterEqual(by_suffix["ctx_64k"]["num_requests"], 2)
        self.assertEqual(by_suffix["ctx_64k"]["concurrency"], 1)

    def test_experiment_plan_execution_policy_round_trip(self) -> None:
        from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
        from inferbench.domain.models import Experiment, ExperimentPlan, ExperimentStatus, StageSpec

        with tempfile.TemporaryDirectory() as td:
            repo = SqliteExperimentRepo(Path(td) / "plan.db")
            exp = Experiment(experiment_id="exp-pol", name="Plan Policy", status=ExperimentStatus.DRAFT)
            plan = ExperimentPlan(
                plan_id="plan-pol",
                experiment_id="exp-pol",
                plan_version=1,
                stages=(StageSpec(seq_no=1, stage_name="s1", node_id="n1", profile="ab"),),
                estimated_duration_sec=10,
                checksum_sha256="abc",
                created_at="2026-12-25T00:00:00Z",
                execution_policy={"failure_policy": "continue_on_failure", "stage_cooldown_sec": 7.5},
            )
            repo.create_experiment(exp, plan)
            loaded = repo.get_latest_plan("exp-pol")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.execution_policy["failure_policy"], "continue_on_failure")
            self.assertEqual(loaded.execution_policy["stage_cooldown_sec"], 7.5)

    def test_cli_compose_forwards_new_config_flags(self) -> None:
        import contextlib
        import io
        import json

        from inferbench.interfaces.cli.main import main as cli_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "compose",
                    "--node-id",
                    "HG-230",
                    "--atom",
                    "context_length_ladder",
                    "--concurrency-scale",
                    "1.0",
                    "--sample-scale",
                    "0.5",
                    "--overrides-json",
                    json.dumps({"context_length_ladder.ctx_64k": {"concurrency": 1, "num_requests": 3}}),
                    "--execution-policy-json",
                    json.dumps({"stage_cooldown_sec": 5.0, "chat_template_kwargs": {"enable_thinking": False}}),
                    "--strict-policy",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["metadata"]["execution_policy"]["stage_cooldown_sec"], 5.0)
        self.assertEqual(payload["stages"][-1]["num_requests"], 3)


if __name__ == "__main__":
    unittest.main()
