"""Regression coverage for fail-closed Study acceptance hardening."""

from __future__ import annotations

import math

import pytest

from inferbench.adapters.analysis.comparability_guard import ComparabilityGuard, ComparabilityStatus
from inferbench.adapters.analysis.pareto_frontier import ParetoPoint, pareto_frontier
from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.study import ParetoAxisSpec


def test_default_policy_roundtrip_and_quality_floor_cannot_be_loosened():
    policy = GuardrailPolicy()
    assert policy == GuardrailPolicy.from_dict(policy.to_dict())
    with pytest.raises(ValueError):
        GuardrailPolicy(p0_quality_gates={"dp_accept_spread_max": 0.81})
    with pytest.raises(ValueError):
        GuardrailPolicy(p0_quality_gates={"lcb45_delta_vs_quality_anchor_min": -1.01})
    changed = GuardrailPolicy(p0_quality_gates={"dp_accept_spread_max": 0.5})
    assert changed != policy


def test_missing_semantic_scope_is_unknown_not_match():
    base = {"suite_checksum": "a" * 64, "hardware_class_fingerprint": "h", "node_identity": "n", "semantic_scope": "full"}
    cand = {"suite_checksum": "a" * 64, "hardware_class_fingerprint": "h", "node_identity": "n"}
    result = ComparabilityGuard().compare(base, cand)
    assert result.status == ComparabilityStatus.UNKNOWN_LEGACY
    assert any(w.code == "COMPARABILITY_UNKNOWN_LEGACY" for w in result.warnings)


def test_suite_checksum_must_match_study_anchor_not_just_other_arm():
    base = {"suite_checksum": "0" * 64, "hardware_class_fingerprint": "h", "semantic_scope": "full"}
    cand = {"suite_checksum": "0" * 64, "hardware_class_fingerprint": "h", "semantic_scope": "full"}
    result = ComparabilityGuard().compare(base, cand, baseline_suite_checksum="1" * 64)
    assert result.status == ComparabilityStatus.MISMATCH


def test_nan_pareto_measurement_is_not_a_nondominated_point():
    axes = [ParetoAxisSpec("goodput_tok_s_per_gpu", "maximize"), ParetoAxisSpec("s2b_tpot_p95_ms", "minimize")]
    bad = ParetoPoint("bad", 1, {"goodput_tok_s_per_gpu": math.nan, "s2b_tpot_p95_ms": 10.0})
    good = ParetoPoint("good", 1, {"goodput_tok_s_per_gpu": 100.0, "s2b_tpot_p95_ms": 10.0})
    assert pareto_frontier([bad, good], axes) == [good]
