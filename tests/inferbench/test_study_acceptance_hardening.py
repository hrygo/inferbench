"""Regression coverage for fail-closed Study acceptance hardening."""

from __future__ import annotations

import math

import pytest

from inferbench.adapters.analysis.comparability_guard import ComparabilityGuard, ComparabilityStatus
from inferbench.adapters.analysis.pareto_frontier import ParetoPoint, pareto_frontier
from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.study import ParetoAxisSpec


def test_suite_spec_nested_collections_are_deeply_immutable_and_serializable():
    from inferbench.domain.study import StudySuiteSpec

    spec = StudySuiteSpec(atoms=["a"], max_tokens_by_atom={"a": 8}, rounds_by_atom={"a": 2})
    with pytest.raises(AttributeError):
        spec.atoms.append("b")
    with pytest.raises(TypeError):
        spec.max_tokens_by_atom["a"] = 1
    assert StudySuiteSpec.from_dict(spec.to_dict()) == spec
    assert spec.to_dict()["atoms"] == ["a"]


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


def test_sglang_rejects_invalid_numeric_missing_dp_chunk_and_nonzero_flush_evidence():
    from inferbench.adapters.engines.sglang_rules import SGLangRuntimeDriver, SGLangValidationRule

    rule = SGLangValidationRule()
    bad = rule.validate_static({"max_running_requests": "abc"}, {"dp_size": 1})
    assert "INVALID_NUMERIC_PARAM" in {f.code for f in bad}
    missing_chunk = rule.validate_static({"dp_size": 4, "enable_dp_attention": True, "max_running_requests": 8}, {})
    assert "DP_CHUNK_SCALE_MISMATCH" in {f.code for f in missing_chunk}
    residual = SGLangRuntimeDriver(request_fn=lambda *_: (200, {"cached_tokens": 0, "evictable_tokens": 42})).flush_and_verify_cache("http://203.0.113.1:30000")
    assert residual.passed is False and residual.code == "CACHE_NOT_FLUSHED"


def test_preflight_rejects_nan_or_empty_cooldown_and_never_claims_execution_without_runner(tmp_path):
    from inferbench.adapters.collectors.arm_preflight import ArmPreflight
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import PreflightCheck

    probe = ArmPreflight(residual_by_node={"n1": math.nan})
    assert probe.check_cooldown(["n1"]).passed is False
    assert probe.check_cooldown([]).passed is False
    repo = StudySqliteRepo(tmp_path / "study.sqlite3")
    spec = {"study_id": "STU-EXEC", "name": "exec", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "challenger"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)

    class PassingPreflight:
        def run_preflight(self, arm, **kwargs):
            return [PreflightCheck("checks", True, "", "ok")]

    no_runner = StudyOrchestrator(repo, preflight=PassingPreflight())
    result = no_runner.preflight_arm("STU-EXEC", "B0")
    assert result["passed"] is False
    blocked = repo.get_study("STU-EXEC").find_arm("B0")
    assert blocked.status.value == "BLOCKED" and "no Study arm runner" in blocked.preflight_report["execution_dispatch_error"]
    calls = []
    with_runner = StudyOrchestrator(repo, preflight=PassingPreflight(), runner=lambda arm: calls.append(arm.arm_id))
    dispatched = with_runner.preflight_arm("STU-EXEC", "B0")
    assert dispatched["passed"] is True and calls == [blocked.arm_id]
    assert repo.get_study("STU-EXEC").find_arm("B0").status.value == "EXECUTING"


def test_control_plane_injects_study_runner_and_async_job_failure_is_durable(tmp_path):
    import threading
    import time

    from inferbench.domain.study import PreflightCheck
    from inferbench.interfaces.control_api.routes_studies import _run_job
    from inferbench.interfaces.control_api.service import ControlPlaneService

    calls = []
    svc = ControlPlaneService(state_dir=tmp_path / "cp", study_runner=lambda arm: calls.append(arm.arm_id))
    class PassingPreflight:
        def run_preflight(self, arm, **kwargs):
            return [PreflightCheck("checks", True, "", "ok")]
    svc.study_orchestrator.preflight = PassingPreflight()
    spec = {"study_id": "STU-INJECT", "name": "inject", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "challenger"}]}]}]}
    svc.study_service.create(spec)
    result = svc.study_orchestrator.preflight_arm("STU-INJECT", "B0")
    assert result["passed"] is True and len(calls) == 1
    assert svc.study_repo.get_study("STU-INJECT").find_arm("B0").status.value == "EXECUTING"

    class JobRepo:
        def __init__(self):
            self.jobs = {}
        def list_jobs(self):
            return list(self.jobs.values())
        def upsert_job(self, job_id, record, updated_at=None):
            self.jobs[job_id] = dict(record)
    class JobService:
        def __init__(self):
            self.repo = JobRepo()
            self._lock = threading.RLock()
            self._jobs = {}
    jobs = JobService()
    queued = _run_job(jobs, "STU-INJECT", "confirm", "key", lambda: 1 / 0)
    assert queued["status"] == "queued" and queued["job_id"]
    limit = time.monotonic() + 2.0
    while time.monotonic() < limit and jobs.repo.jobs[queued["job_id"]]["status"] != "failed":
        time.sleep(0.01)
    failed = jobs.repo.jobs[queued["job_id"]]
    assert failed["status"] == "failed" and "ZeroDivisionError" in failed["error"]
    bound = JobService()
    first = _run_job(bound, "STU-INJECT", "confirm", "key-bound", lambda: {"ok": True}, request_fingerprint="body-a")
    assert first["status"] == "queued"
    with pytest.raises(ValueError, match="different request body or If-Match"):
        _run_job(bound, "STU-INJECT", "confirm", "key-bound", lambda: {"ok": True}, request_fingerprint="body-b")


def test_failed_adoption_receipt_is_retryable_same_key_but_success_replays(tmp_path):
    from inferbench.adapters.ledger.study_adoption import publish_study_adoption

    db = tmp_path / "receipts.sqlite3"
    study = {"study_id": "STU-RETRY", "name": "retry", "publication_status": "SEALED", "s4_verification_status": "PASSED", "sealed_summary_sha256": "c" * 64}
    calls = []
    def transport(document, key):
        calls.append(key)
        return (503, {"detail": "busy"}) if len(calls) == 1 else (200, {"ok": True})
    failed = publish_study_adoption(study, "c" * 64, "retry-key", transport=transport, receipt_db_path=db)
    retried = publish_study_adoption(study, "c" * 64, "retry-key", transport=transport, receipt_db_path=db)
    replay = publish_study_adoption(study, "c" * 64, "retry-key", transport=transport, receipt_db_path=db)
    assert failed.ok is False and retried.ok is True and retried.short_circuited is False
    assert replay.ok is True and replay.short_circuited is True and len(calls) == 2


def test_yaml_roundtrip_preserves_quoted_comment_and_numeric_looking_strings():
    from inferbench.interfaces.cli.study_yaml import dump_yaml, load_yaml

    value = {"name": "alpha # beta", "label": "001", "note": "a --- b", "count": 3}
    assert load_yaml(dump_yaml(value)) == value
