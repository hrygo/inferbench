"""Wave 0 unit tests: domain models, state machine transitions, gates, calculators & redaction."""

from __future__ import annotations

import unittest

from inferbench import EXPORT_SCHEMA_VERSION, PROTOCOL_VERSION
from inferbench.domain import (
    Arch,
    ErrorEnvelope,
    ErrorLayer,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NormalizedBenchResult,
    StageStatus,
    Vendor,
    assert_experiment_transition,
    assert_no_raw_prompt_body,
    assert_stage_transition,
    bytes_to_gib,
    can_transition_experiment,
    can_transition_stage,
    canonical_json_sha256,
    compute_hbm_utilization_pct,
    compute_prefix_cache_speedup,
    estimate_kv_gib_per_request,
    evaluate_s1_topology_ab,
    evaluate_safety_gates,
    generate_id,
    is_clock_skew_excessive,
    is_protocol_compatible,
    mib_to_gib,
    percentile,
    redact_text,
    scan_text_for_secrets,
)


def _sample_result(**overrides: object) -> NormalizedBenchResult:
    base = dict(
        engine=LoadGenEngine.HTTPX,
        profile="ab",
        load_mode=LoadMode.REMOTE,
        model="DeepSeek-V4-Flash",
        concurrency=10,
        total_requests=30,
        ok_count=30,
        error_count=0,
        wall_sec=120.0,
        ttft_p50_ms=8000.0,
        ttft_p95_ms=12000.0,
        tpot_p95_ms=32.0,
        agg_output_tps=250.0,
        hbm_peak_pct=84.5,
        ram_peak_pct=60.0,
        retracted_delta=0,
        ttft_gt_120s_count=0,
    )
    base.update(overrides)
    return NormalizedBenchResult(**base)


class TestDomainAndStateMachine(unittest.TestCase):
    def test_protocol_constants_and_compatibility(self) -> None:
        self.assertEqual(PROTOCOL_VERSION, "1.0")
        self.assertEqual(EXPORT_SCHEMA_VERSION, "inferbench.export.v1")
        self.assertTrue(is_protocol_compatible("1.0", "1.0"))
        self.assertTrue(is_protocol_compatible("1.3", "1.0"))
        self.assertFalse(is_protocol_compatible("2.0", "1.0"))
        self.assertFalse(is_protocol_compatible("invalid", "1.0"))

    def test_experiment_state_machine(self) -> None:
        self.assertTrue(can_transition_experiment(ExperimentStatus.DRAFT, ExperimentStatus.CONFIRMED))
        self.assertTrue(can_transition_experiment(ExperimentStatus.CONFIRMED, ExperimentStatus.RUNNING))
        self.assertTrue(can_transition_experiment(ExperimentStatus.RUNNING, ExperimentStatus.COMPLETED))
        self.assertFalse(can_transition_experiment(ExperimentStatus.DRAFT, ExperimentStatus.RUNNING))
        self.assertTrue(can_transition_experiment(ExperimentStatus.COMPLETED, ExperimentStatus.RUNNING))
        self.assertTrue(can_transition_experiment(ExperimentStatus.FAILED, ExperimentStatus.RUNNING))
        self.assertFalse(can_transition_experiment(ExperimentStatus.ABORTED, ExperimentStatus.RUNNING))

        with self.assertRaises(ValueError):
            assert_experiment_transition(ExperimentStatus.DRAFT, ExperimentStatus.RUNNING)

    def test_stage_state_machine_allows_retry_from_failed(self) -> None:
        self.assertTrue(can_transition_stage(StageStatus.PENDING, StageStatus.RUNNING))
        self.assertTrue(can_transition_stage(StageStatus.RUNNING, StageStatus.FAILED))
        self.assertTrue(can_transition_stage(StageStatus.FAILED, StageStatus.RUNNING))
        self.assertFalse(can_transition_stage(StageStatus.COMPLETED, StageStatus.RUNNING))

        with self.assertRaises(ValueError):
            assert_stage_transition(StageStatus.COMPLETED, StageStatus.FAILED)

    def test_safety_gates_pass_and_fail(self) -> None:
        ok_eval = evaluate_safety_gates(_sample_result())
        self.assertEqual(ok_eval.verdict, GateVerdict.PASS)

        fail_retract = evaluate_safety_gates(_sample_result(retracted_delta=2))
        self.assertEqual(fail_retract.verdict, GateVerdict.FAIL)

        ok_high_hbm = evaluate_safety_gates(_sample_result(hbm_peak_pct=96.5))
        self.assertEqual(ok_high_hbm.verdict, GateVerdict.PASS)

        fail_hbm = evaluate_safety_gates(_sample_result(hbm_peak_pct=98.5))
        self.assertEqual(fail_hbm.verdict, GateVerdict.FAIL)

        fail_tpot = evaluate_safety_gates(_sample_result(tpot_p95_ms=46.0))
        self.assertEqual(fail_tpot.verdict, GateVerdict.FAIL)

    def test_s1_topology_ab_six_gates(self) -> None:
        baseline = _sample_result(ttft_p95_ms=20000.0, tpot_p95_ms=35.0)
        winner = _sample_result(ttft_p95_ms=16000.0, tpot_p95_ms=38.0, hbm_peak_pct=88.0)
        ev_win = evaluate_s1_topology_ab(baseline, winner)
        self.assertEqual(ev_win.verdict, GateVerdict.PASS)
        self.assertEqual(ev_win.recommendation, "ADOPT_CANDIDATE")
        self.assertEqual(len(ev_win.checks), 6)

        # Fails TTFT 0.85x improvement requirement (18000 > 17000)
        loser = _sample_result(ttft_p95_ms=18000.0, tpot_p95_ms=35.0, hbm_peak_pct=85.0)
        ev_lose = evaluate_s1_topology_ab(baseline, loser)
        self.assertEqual(ev_lose.verdict, GateVerdict.FAIL)
        self.assertEqual(ev_lose.recommendation, "KEEP_BASELINE")

    def test_calculators_binary_gib_and_percentiles(self) -> None:
        self.assertAlmostEqual(bytes_to_gib(1024**3), 1.0)
        self.assertAlmostEqual(mib_to_gib(1024.0), 1.0)
        self.assertAlmostEqual(percentile([10.0, 20.0, 30.0, 40.0], 50.0) or 0.0, 25.0)
        self.assertIsNone(percentile([], 95.0))

        # 3514 B/token * 262144 tokens / 1024^3 ~= 0.8579 GiB
        kv_gib = estimate_kv_gib_per_request(bytes_per_token_per_rank=3514.0, context_tokens=262144)
        self.assertAlmostEqual(kv_gib, 0.8579, places=3)

        self.assertEqual(compute_prefix_cache_speedup(nocache_ttft_p95_ms=20000.0, cached_ttft_p95_ms=4000.0), 5.0)
        self.assertEqual(compute_hbm_utilization_pct(129.6, 144.0), 90.0)

    def test_clock_skew_and_redaction_and_raw_body_guard(self) -> None:
        self.assertFalse(is_clock_skew_excessive(45.0))
        self.assertTrue(is_clock_skew_excessive(-150.0))

        leaked = "Authorization: Bearer abcdef1234567890 X-Cluster-Token: secret_cluster_999"
        hits = scan_text_for_secrets(leaked)
        self.assertIn("bearer_token", hits)
        self.assertIn("cluster_token", hits)
        cleaned = redact_text(leaked)
        self.assertEqual(scan_text_for_secrets(cleaned), [])

        assert_no_raw_prompt_body({"req_id": "r1", "template_id": "t1", "prompt_sha256": "abc", "prompt_tokens": 250000})
        with self.assertRaises(ValueError):
            assert_no_raw_prompt_body({"req_id": "r1", "raw_prompt": "x" * 1000})

    def test_node_and_error_serialization_and_deterministic_hash(self) -> None:
        caps = NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_model="BW1100", card_count=8)
        node = Node(node_id="node-4", hostname="node-4", host_ip="203.0.113.234", capabilities=caps)
        d = node.to_dict()
        self.assertEqual(d["vendor"], "hygon")
        self.assertEqual(d["capabilities"]["card_count"], 8)

        err = ErrorEnvelope(layer=ErrorLayer.NODE_AGENT, code="LEASE_CONFLICT", message="Node busy", retryable=True)
        self.assertEqual(err.to_dict()["layer"], "node_agent")

        h1 = canonical_json_sha256({"b": 2, "a": 1})
        h2 = canonical_json_sha256({"a": 1, "b": 2})
        self.assertEqual(h1, h2)
        self.assertTrue(generate_id("run").startswith("run_"))


if __name__ == "__main__":
    unittest.main()
