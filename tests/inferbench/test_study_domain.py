"""Domain and analysis contract tests for multi-arm Study primitives."""

from __future__ import annotations

import pytest

from inferbench.adapters.analysis.comparability_guard import ComparabilityGuard, ComparabilityStatus
from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.analysis.pareto_frontier import ParetoPoint, build_pareto_views, pareto_frontier
from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.engines.sglang_rules import SGLangValidationRule
from inferbench.domain.policies import GuardrailPolicy, evaluate_safety_gates
from inferbench.domain.study import (
    ParetoAxisSpec,
    StudyStatus,
    StudySuiteSpec,
    assert_study_transition,
)
from inferbench.domain.wave_rules import (
    evaluate_when,
    find_parent_cycle,
    parent_edges,
    validate_parent_refs,
    validate_rule_ast,
)


def _summary(**overrides):
    data = {
        "engine": "httpx", "profile": "ab", "load_mode": "remote", "model": "m", "concurrency": 4,
        "total_requests": 100, "ok_count": 100, "error_count": 0, "wall_sec": 10.0,
        "ttft_p50_ms": 80.0, "ttft_p95_ms": 100.0, "tpot_p95_ms": 20.0, "agg_output_tps": 500.0,
        "s2b_tpot_p95_ms": 20.0,
        "s2b_hot_cache_hit_rate": 0.95, "s3_short_ttft_p95_regression_pct": 0.0,
        "hbm_peak_pct": 50.0, "ram_peak_pct": 50.0, "retracted_delta": 0, "ttft_gt_120s_count": 0,
        "empty_content_count": 0, "tag_leak_count": 0, "semantic_scope": "full", "telemetry_level": "per_request",
    }
    data.update(overrides)
    return data


def test_suite_checksum_is_stable_and_excludes_replicates():
    one = StudySuiteSpec(atoms=["a", "b"], replicates=1)
    many = StudySuiteSpec(atoms=["a", "b"], replicates=7)
    assert one.suite_checksum == many.suite_checksum
    assert len(one.suite_checksum) == 64
    assert one.subset_checksum(["a"]) != one.suite_checksum
    assert StudySuiteSpec.from_dict(one.to_dict()).suite_checksum == one.suite_checksum


def test_study_state_machine_allows_s4_return_and_rejects_skip():
    assert_study_transition(StudyStatus.COMPLETED, StudyStatus.RUNNING)
    assert_study_transition(StudyStatus.RUNNING, StudyStatus.ANALYZING)
    with pytest.raises(ValueError):
        assert_study_transition(StudyStatus.RUNNING, StudyStatus.COMPLETED)
    with pytest.raises(ValueError):
        assert_study_transition(StudyStatus.ARCHIVED, StudyStatus.RUNNING)


def test_wave_ast_rejects_injection_and_non_list_in_values():
    with pytest.raises(ValueError):
        validate_rule_ast({"arm": "A", "metric": "x", "op": "in", "value": "abc"})
    with pytest.raises(ValueError):
        validate_rule_ast({"arm": "A", "metric": "x", "op": "eval", "value": 1})
    with pytest.raises(ValueError):
        validate_rule_ast({"all": []})
    leaf = {"arm": "A", "metric": "goodput", "op": "gte", "value": 10}
    assert evaluate_when(leaf, {"A": {"goodput": 11}}, {"A": "PASS_GREEN"}) is True
    assert evaluate_when(leaf, {"A": {"goodput": 11}}, {"A": "DISQUALIFIED"}) is False
    assert evaluate_when(leaf, {"A": {"goodput": None}}, {"A": "PASS_GREEN"}) is False
    assert evaluate_when({"any": [leaf, {"arm": "A", "metric": "x", "op": "eq", "value": 1}]}, {"A": {"goodput": 11}}, {}) is True


def test_parent_ref_cycle_and_track_winner_edges():
    arms = [{"label": "A", "parent_label": "B"}, {"label": "B", "parent_label": "A"}]
    with pytest.raises(ValueError):
        validate_parent_refs(arms)
    edges = parent_edges(
        [{"label": "A", "parent_ref": {"kind": "track_winner", "track": "T2"}}],
        {"T1": {1: {"A"}}, "T2": {1: {"A"}}},
    )
    assert find_parent_cycle(edges) is not None


def test_sglang_static_rules_cuda_graph_deep_ep_and_speculative_clear():
    rule = SGLangValidationRule()
    base = {
        "dp_size": 4, "enable_dp_attention": True, "max_running_requests": 32,
        "speculative_algorithm": "EAGLE", "speculative_block_size": 3,
        "cuda_graph_max_bs": 64, "chunked_prefill_size": 16384,
    }
    effective = {"dp_size": 4, "enable_dp_attention": True, "chunked_prefill_size": 4096}
    assert not [f for f in rule.validate_static(base, effective) if f.severity == "error"]
    bad = dict(base, cuda_graph_max_bs=16)
    assert "CUDA_GRAPH_SLOT_EXCEEDED" in {f.code for f in rule.validate_static(bad, effective)}
    deep = dict(base, max_running_requests=400, cuda_graph_max_bs=1000)
    assert "DEEP_EP_TOKEN_LIMIT_EXCEEDED" in {f.code for f in rule.validate_static(deep, effective)}
    cleared = rule.validate_static({"speculative_algorithm": None}, {"speculative_block_size": 3, "cuda_graph_max_bs": 64})
    assert not [f for f in cleared if f.severity == "error"]


def test_sglang_dflash_uses_request_batch_cuda_graph_and_draft_token_normalization():
    from inferbench.adapters.engines.sglang_rules import merge_effective_params, normalize_server_info

    rule = SGLangValidationRule()
    norm = normalize_server_info({"speculative_algorithm": "DFLASH", "speculative_num_draft_tokens": 8})
    assert norm["speculative_block_size"] == 7
    dflash_ok = rule.validate_static(
        {"tp_size": 2, "speculative_algorithm": "DFLASH", "speculative_block_size": 7, "max_running_requests": 16},
        {"cuda_graph_max_bs": 16, "speculative_num_draft_tokens": 8},
    )
    assert not [f for f in dflash_ok if f.severity == "error"]
    dflash_exceed = rule.validate_static(
        {"tp_size": 2, "speculative_algorithm": "DFLASH", "speculative_block_size": 7, "max_running_requests": 24},
        {"cuda_graph_max_bs": 16},
    )
    assert "CUDA_GRAPH_SLOT_EXCEEDED" in {f.code for f in dflash_exceed}
    cleared = merge_effective_params({"speculative_algorithm": None}, {"speculative_num_draft_tokens": 8})
    assert "speculative_block_size" not in cleared and "speculative_num_draft_tokens" not in cleared


def test_vllm_static_rules_and_runtime_driver_cache_reset():
    from inferbench.adapters.engines.vllm_rules import (
        VLLMRuntimeDriver,
        VLLMValidationRule,
        merge_vllm_effective_params,
        normalize_vllm_server_info,
    )
    from inferbench.ports.engine_rule_pack import EngineRuntimeDriver, EngineValidationRule

    rule = VLLMValidationRule()
    assert isinstance(rule, EngineValidationRule)
    norm = normalize_vllm_server_info(
        {
            "tp_size": 2,
            "speculative_config": '{"method":"mtp","num_speculative_tokens":3,"index_share_for_mtp_iteration":true}',
            "engram_config": '{"cpu_offload":false}',
            "compilation_config": '{"decode_cudagraph_capture_request_sizes":[1,2,4,8,16,32]}',
        }
    )
    assert norm["tensor_parallel_size"] == 2
    assert norm["num_speculative_tokens"] == 3 and norm["index_share_for_mtp_iteration"] is True
    assert norm["ple_cpu_offload"] is False
    assert norm["decode_cudagraph_capture_request_sizes"] == [1, 2, 4, 8, 16, 32]

    qwen4_ok = rule.validate_static(
        {
            "tensor_parallel_size": 2,
            "enable_expert_parallel": True,
            "num_speculative_tokens": 3,
            "max_num_seqs": 32,
            "max_num_batched_tokens": 8192,
            "gpu_memory_utilization": 0.88,
            "decode_cudagraph_capture_request_sizes": [1, 2, 4, 8, 12, 16, 24, 32],
        },
        {"use_replayssm": True, "ple_cpu_offload": False, "num_key_value_heads": 2},
    )
    assert qwen4_ok == []

    bad = rule.validate_static(
        {
            "tensor_parallel_size": 4,
            "num_speculative_tokens": 3,
            "max_num_seqs": 48,
            "gpu_memory_utilization": 1.2,
            "decode_cudagraph_capture_request_sizes": [1, 2, 4, 8, 16, 32],
        },
        {"use_replayssm": False, "ple_cpu_offload": True, "num_key_value_heads": 2},
    )
    codes = {f.code for f in bad}
    assert {
        "INVALID_NUMERIC_PARAM",
        "CUDA_GRAPH_SLOT_EXCEEDED",
        "VLLM_KV_HEAD_REPLICATION",
        "VLLM_MTP_WITHOUT_REPLAYSSM",
        "VLLM_PLE_CPU_OFFLOAD_WARN",
    } <= codes

    cleared = merge_vllm_effective_params({"num_speculative_tokens": 0}, norm)
    assert cleared["num_speculative_tokens"] == 0 and "index_share_for_mtp_iteration" not in cleared

    scheme = "http"
    worker_ep = f"{scheme}://127.0.0.1:8100"
    router_ep = f"{scheme}://127.0.0.1:30010"
    called_urls: list[str] = []

    def fake_req(method: str, url: str, payload: object = None):
        called_urls.append(f"{method} {url}")
        if url.endswith("/v1/models"):
            return 200, {"object": "list", "data": [{"id": "Qwen4-35B-A3B"}]}
        return 200, {}

    drv = VLLMRuntimeDriver(request_fn=fake_req)
    assert isinstance(drv, EngineRuntimeDriver)
    fp = drv.probe_fingerprint(worker_ep, topology_info={"cli_params": {"tp_size": 2}})
    assert fp["_reachable"] is True and fp["tensor_parallel_size"] == 2 and fp["model_id"] == "Qwen4-35B-A3B"
    flushed = drv.flush_and_verify_cache(worker_ep)
    assert flushed.passed is True and "/reset_mm_cache" in flushed.detail
    assert f"POST {worker_ep}/reset_prefix_cache" in called_urls
    assert f"POST {worker_ep}/reset_mm_cache" in called_urls
    unsupported = VLLMRuntimeDriver(request_fn=lambda *_: (404, {})).flush_and_verify_cache(router_ep)
    assert unsupported.passed is True and unsupported.code == "CACHE_CLEANUP_UNSUPPORTED"
    failed = VLLMRuntimeDriver(request_fn=lambda *_: (500, {})).flush_and_verify_cache(worker_ep)
    assert failed.passed is False and failed.code == "CACHE_NOT_FLUSHED"


def test_pareto_frontier_ties_none_ghost_and_hollow():
    axes = [ParetoAxisSpec("goodput", "maximize"), ParetoAxisSpec("tpot", "minimize")]
    pts = [
        ParetoPoint("A", 1, {"goodput": 100, "tpot": 20}, "PASS_GREEN"),
        ParetoPoint("B", 1, {"goodput": 90, "tpot": 25}, "PASS_GREEN"),
        ParetoPoint("C", 1, {"goodput": 80, "tpot": 30}, "PASS_GREEN"),
        ParetoPoint("D", 1, {"goodput": 100, "tpot": 20}, "PASS_GREEN"),
        ParetoPoint("E", 1, {"goodput": None, "tpot": 10}, "PASS_GREEN"),
        ParetoPoint("F", 1, {"goodput": 999, "tpot": 1}, "DISQUALIFIED"),
        ParetoPoint("G", 1, {"goodput": 999, "tpot": 1}, "INCOMPARABLE"),
    ]
    front = {p.arm_id for p in pareto_frontier(pts, axes)}
    assert front == {"A", "D"}
    views = build_pareto_views([p.to_dict() | {"verdict": p.verdict} for p in pts], axes)
    by_id = {p["arm_id"]: p for p in views[0]["points"]}
    assert by_id["F"]["ghost"] and by_id["F"]["style"] == "ghost_dashed"
    assert by_id["G"]["hollow"] and by_id["G"]["style"] == "hollow_dashed"
    assert not by_id["G"]["frontier"] and not by_id["E"]["eligible"]


def test_guardrail_policy_p0_p1_split_and_legacy_compatibility():
    norm = PerfComparator._dict_to_normalized(_summary())
    legacy = evaluate_safety_gates(norm)
    assert legacy.verdict.value == "PASS"
    policy = GuardrailPolicy(p0_quality_gates={"empty_content_count_max": 0, "tag_leak_count_max": 0})
    ev = evaluate_safety_gates(norm, policy=policy)
    assert ev.p0_safety is not None and ev.p0_safety.verdict.value == "PASS"
    assert ev.p1_slo is not None and ev.p1_slo.verdict.value == "PASS"
    yellow = evaluate_safety_gates(PerfComparator._dict_to_normalized(_summary(s2b_tpot_p95_ms=47.0)), policy=policy)
    assert yellow.p1_slo.verdict.value == "WARN" and yellow.p0_safety.verdict.value == "PASS"
    bad = evaluate_safety_gates(PerfComparator._dict_to_normalized(_summary(empty_content_count=1)), policy=policy)
    assert bad.p0_safety.verdict.value == "FAIL"
    with pytest.raises(ValueError):
        GuardrailPolicy(hbm_peak_pct_max=99.0)


def test_goodput_single_token_exemption_and_tpot_fail_closed():
    perf = PerfComparator()
    one = perf.compute_goodput_metrics(
        [{"ttft_ms": 10, "tpot_ms": None, "completion_tokens": 1}], wall_sec=1, total_allocated_gpus=1
    )
    assert one["slo_compliant_count"] == 1 and one["goodput_tok_s_per_gpu"] == 1.0
    two = perf.compute_goodput_metrics(
        [{"ttft_ms": 10, "tpot_ms": None, "completion_tokens": 2}], wall_sec=1, total_allocated_gpus=1
    )
    assert two["slo_compliant_count"] == 0 and two["goodput_tok_s_per_gpu"] == 0.0


def test_dict_to_normalized_keeps_missing_quality_counters_none():
    perf = PerfComparator()
    missing = perf._dict_to_normalized(_summary(empty_content_count=None, tag_leak_count=None))
    assert missing.empty_content_count is None and missing.tag_leak_count is None
    staged = perf._dict_to_normalized({
        "stages": [{"metrics": {"ok_count": 1, "empty_content_count": 2, "tag_leak_count": 1}},
                   {"metrics": {"ok_count": 1, "empty_content_count": 3, "tag_leak_count": 0}}],
    })
    assert staged.empty_content_count == 5 and staged.tag_leak_count == 1


def test_comparability_guard_waivers_and_unknown_legacy():
    guard = ComparabilityGuard()
    base = {"suite_checksum": "a" * 64, "hardware_class_fingerprint": "h1", "node_identity": "n1", "semantic_scope": "full"}
    cand = {"suite_checksum": "b" * 64, "hardware_class_fingerprint": "h2", "node_identity": "n2", "semantic_scope": "full"}
    mismatch = guard.compare(base, cand, require_same_node=True)
    assert mismatch.status == ComparabilityStatus.MISMATCH
    waived = guard.compare(
        base, cand, require_same_node=True,
        waivers=["COMPARABILITY_SUITE_MISMATCH", "COMPARABILITY_ENV_MISMATCH"],
    )
    assert waived.status == ComparabilityStatus.MATCH
    unknown = guard.compare({"plan_checksum_sha256": "p1"}, {"plan_checksum_sha256": "p1"})
    assert unknown.status == ComparabilityStatus.UNKNOWN_LEGACY and unknown.legacy_inferred


def test_comparator_marks_unknown_legacy_not_auto_promotable():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyBundle

    spec = {"study_id": "S", "name": "s", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "t", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    card = MultiArmComparator().evaluate_study(StudyBundle(study, tracks, waves, arms), run_summaries={
        "A0": _summary(plan_checksum_sha256="p1"), "B0": _summary(plan_checksum_sha256="p1"),
    })
    row = next(r for r in card.rows if r["label"] == "B0")
    assert row["comparability"] == "UNKNOWN_LEGACY"
    assert row["auto_promotable"] is False


def test_validator_warns_when_ofat_arm_changes_multiple_variables():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.application.study_validator import StudyValidator
    from inferbench.domain.study import ArmRole, StudyBundle

    spec = {"study_id": "OFAT", "name": "ofat", "topology_mode": "ofat_orthogonal", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control", "cli_params": {"max_running_requests": 32}},
        {"label": "B0", "role": "challenger", "parent_label": "A0", "cli_params": {"max_running_requests": 16, "chunked_prefill_size": 8192}},
        {"label": "B1", "parent_label": "A0", "cli_params": {"max_running_requests": 16}},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    assert arms[1].role == ArmRole.CHALLENGER and arms[1].parent_arm_id == arms[0].arm_id
    result = StudyValidator().validate(StudyBundle(study, tracks, waves, arms))
    warned = {w.arm_label for w in result.warnings if w.code == "OFAT_CONFOUNDING_WARN"}
    assert warned == {"B0"} and result.valid


def test_comparator_uses_request_block_bootstrap_below_five_replicates():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyBundle

    spec = {"study_id": "CI", "name": "ci", "suite_spec": {"atoms": ["a"], "replicates": 2}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    card = MultiArmComparator().evaluate_study(
        StudyBundle(study, tracks, waves, arms),
        run_summaries={
            "A0": [_summary(agg_output_tps=500.0, wall_sec=10.0, total_allocated_gpus=1), _summary(agg_output_tps=500.0, wall_sec=10.0, total_allocated_gpus=1)],
            "B0": [_summary(agg_output_tps=600.0, wall_sec=10.0, total_allocated_gpus=1, tpot_p95_ms=40.0), _summary(agg_output_tps=600.0, wall_sec=10.0, total_allocated_gpus=1, tpot_p95_ms=40.0)],
        },
        traces={
            "A0": [{"template_id": "t", "tpot_ms": 20.0} for _ in range(16)],
            "B0": [{"template_id": "t", "tpot_ms": 40.0} for _ in range(16)],
        },
    )
    row = next(r for r in card.rows if r["label"] == "B0")
    comp = row["comparison"]["metrics"]["tpot_p95_ms"]
    assert comp["ci_basis"] == "request_block_bootstrap" and comp["ci_overlap"] is False
    assert row["ci_status"] == "available" and row["stat_status"] == "SEPARATED"


def test_comparator_pairs_replicate_samples_for_run_level_bootstrap_ci():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyBundle

    spec = {"study_id": "CI-PAIRED", "name": "ci", "suite_spec": {"atoms": ["a"], "replicates": 5}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    baseline = [10.0, 20.0, 30.0, 40.0, 50.0]
    candidate = [value + 10.0 for value in baseline]
    card = MultiArmComparator().evaluate_study(
        StudyBundle(study, tracks, waves, arms),
        run_summaries={
            "A0": [_summary(tpot_p95_ms=value, s2b_tpot_p95_ms=20.0) for value in baseline],
            "B0": [_summary(tpot_p95_ms=value, s2b_tpot_p95_ms=20.0) for value in candidate],
        },
    )
    row = next(r for r in card.rows if r["label"] == "B0")
    comp = row["comparison"]["metrics"]["tpot_p95_ms"]
    assert comp["ci_basis"] == "paired_replicate_bootstrap"
    assert comp["replicate_delta_ci"] == (10.0, 10.0)
    assert comp["ci_overlap"] is False and comp["stat_status"] == "SEPARATED"


def test_guardrail_policy_roundtrip_preserves_tightened_canonical_values():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import Study

    policy = GuardrailPolicy(
        p0_safety_floor={"hbm_peak_pct_max": 80.0, "ram_peak_pct_max": 70.0},
        p0_quality_gates={"empty_content_count_max": 0, "tag_leak_count_max": 0},
        p1_slo_targets={"goodput_tok_s_per_gpu": {"green_min": 700.0, "yellow_min": 600.0}},
        noise_floor_pct=1.5,
    )
    spec = {"study_id": "GRD", "name": "g", "suite_spec": {"atoms": ["a"]},
            "guardrail_policy": policy.to_dict(), "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control"}]}]}]}
    study, *_ = parse_study_spec(spec)
    assert study.guardrail_policy == policy
    restored = Study.from_dict(study.to_dict())
    assert restored.guardrail_policy == policy
    assert restored.guardrail_policy.p1_slo_targets["goodput_tok_s_per_gpu"]["green_min"] == 700.0
    assert restored.guardrail_policy.hbm_peak_pct_max == 80.0 and restored.guardrail_policy.noise_floor_pct == 1.5
    with pytest.raises(ValueError):
        StudySuiteSpec.from_dict({**study.suite_spec.to_dict(), "suite_checksum": "0" * 64})


def test_arm_track_wave_transition_guards_and_rolled_back_terminal():
    from inferbench.domain.study import (
        ARM_TRANSITIONS,
        TRACK_TRANSITIONS,
        WAVE_TRANSITIONS,
        ArmStatus,
        TrackStatus,
        WaveStatus,
        assert_arm_transition,
        assert_track_transition,
        assert_wave_transition,
        can_arm_transition,
        can_study_transition,
        can_track_transition,
        can_wave_transition,
    )

    for old, allowed in ARM_TRANSITIONS.items():
        for new in ArmStatus:
            assert can_arm_transition(old, new) is (new in allowed)
    for old, allowed in TRACK_TRANSITIONS.items():
        for new in TrackStatus:
            assert can_track_transition(old, new) is (new in allowed)
    for old, allowed in WAVE_TRANSITIONS.items():
        for new in WaveStatus:
            assert can_wave_transition(old, new) is (new in allowed)
    assert can_arm_transition(ArmStatus.PENDING, ArmStatus.SWITCHING)
    assert can_arm_transition(ArmStatus.PENDING, ArmStatus.PREFLIGHT)
    with pytest.raises(ValueError):
        assert_arm_transition(ArmStatus.PENDING, ArmStatus.EXECUTING)
    with pytest.raises(ValueError):
        assert_track_transition(TrackStatus.COMPLETED, TrackStatus.RUNNING)
    with pytest.raises(ValueError):
        assert_wave_transition(WaveStatus.COMPLETED, WaveStatus.RUNNING)
    assert can_study_transition(StudyStatus.ROLLED_BACK, StudyStatus.ARCHIVED)
    assert not can_study_transition(StudyStatus.ROLLED_BACK, StudyStatus.RUNNING)
    assert not can_study_transition(StudyStatus.ROLLED_BACK, StudyStatus.PREFLIGHT)


@pytest.mark.parametrize("tokens", [None, 0, -1, True, "10", 2.5])
def test_goodput_missing_or_invalid_completion_tokens_fail_closed(tokens):
    out = PerfComparator().compute_goodput_metrics(
        [{"ttft_ms": 10, "tpot_ms": 10, "completion_tokens": tokens}], wall_sec=1, total_allocated_gpus=1,
    )
    assert out["slo_compliant_count"] == 0 and out["goodput_tok_s_per_gpu"] == 0.0


def test_quality_anchor_actual_checksum_must_equal_expected_subset():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyBundle

    spec = {"study_id": "QA", "name": "qa", "suite_spec": {"atoms": ["a", "b"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "Q", "role": "quality_anchor", "lightweight_atoms": ["a"]},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    full, subset = study.suite_spec.suite_checksum, study.suite_spec.subset_checksum(["a"])
    env = {"hardware_class_fingerprint": "hw1", "node_identity": "n1", "semantic_scope": "full"}
    base = _summary(suite_checksum=full, **env)
    good = _summary(suite_checksum=subset, **env)
    direct = ComparabilityGuard().compare(
        base, good, subset_checksum=subset, baseline_suite_checksum=full, subset_atoms=["a"], require_same_node=True,
    )
    assert direct.status == ComparabilityStatus.MATCH
    bundle = StudyBundle(study, tracks, waves, arms)
    matched = MultiArmComparator().evaluate_study(bundle, run_summaries={"A0": base, "Q": good})
    row = next(r for r in matched.rows if r["label"] == "Q")
    assert row["comparability"] == "MATCH"
    assert not any(w["code"] == "COMPARABILITY_SUITE_MISMATCH" for w in row["warnings"])
    bad = _summary(suite_checksum=full, **env)
    mismatch = ComparabilityGuard().compare(
        base, bad, subset_checksum=subset, baseline_suite_checksum=full, subset_atoms=["a"], require_same_node=True,
    )
    assert mismatch.status == ComparabilityStatus.MISMATCH
    wrong_base = ComparabilityGuard().compare(
        {**base, "suite_checksum": "f" * 64}, good, subset_checksum=subset, baseline_suite_checksum=full, subset_atoms=["a"], require_same_node=True,
    )
    assert wrong_base.status == ComparabilityStatus.MISMATCH
    rejected = MultiArmComparator().evaluate_study(bundle, run_summaries={"A0": base, "Q": bad})
    rejected_row = next(r for r in rejected.rows if r["label"] == "Q")
    assert rejected_row["comparability"] == "MISMATCH" and rejected_row["verdict"] == "INCOMPARABLE"


def test_p1_red_is_disqualified_and_only_pass_green_is_auto_promotable():
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyBundle

    spec = {"study_id": "P1", "name": "p1", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    bundle = StudyBundle(study, tracks, waves, arms)
    full = study.suite_spec.suite_checksum
    env = {"hardware_class_fingerprint": "hw1", "node_identity": "n1", "semantic_scope": "full"}
    base = _summary(suite_checksum=full, s2b_tpot_p95_ms=20.0, **env)
    for value, expected, auto in ((60.0, "DISQUALIFIED", False), (47.0, "PASS_YELLOW", False), (20.0, "PASS_GREEN", True)):
        cand = _summary(suite_checksum=full, s2b_tpot_p95_ms=value, **env)
        card = MultiArmComparator().evaluate_study(bundle, run_summaries={"A0": base, "B0": cand})
        row = next(r for r in card.rows if r["label"] == "B0")
        assert row["verdict"] == expected and row["auto_promotable"] is auto
