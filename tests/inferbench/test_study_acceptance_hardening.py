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


def test_real_study_runner_plans_confirms_attaches_run_and_reconciles_arm(tmp_path):
    import time

    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import PreflightCheck

    repo = StudySqliteRepo(tmp_path / "execution.sqlite3")
    spec = {"study_id": "STU-RUN", "name": "run", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-a"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    checks = []
    def plan(payload, *, actor, owner_name):
        checks.append((payload, actor.value, owner_name))
        return {"experiment": {"experiment_id": "EXP-REAL"}}
    def confirm(experiment_id, **kwargs):
        checks.append((experiment_id, kwargs))
        return {"job_id": "JOB-REAL", "run_id": "RUN-REAL", "status": "running"}
    jobs = iter([{"job_id": "JOB-REAL", "run_id": "RUN-REAL", "status": "running"}, {"job_id": "JOB-REAL", "run_id": "RUN-REAL", "status": "completed", "run": {"run_id": "RUN-REAL", "status": "COMPLETED", "summary": {"overall_verdict": "PASS", "stage_count": 1}}}])
    runner = ExperimentStudyRunner(repo, plan=plan, confirm=confirm, get_job=lambda job_id: next(jobs), poll_interval_sec=0.01,
                                   arm_metadata=lambda arm: {"hardware_class_fingerprint": "hw1", "node_identity": "node-one"})
    class Preflight:
        def run_preflight(self, arm, **kwargs):
            return [PreflightCheck("ok", True, "", "ok")]
    orch = StudyOrchestrator(repo, preflight=Preflight(), runner=runner)
    try:
        dispatched = orch.preflight_arm("STU-RUN", "B0")
        assert dispatched["passed"] is True, (dispatched, repo.get_study("STU-RUN").find_arm("B0").preflight_report)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            bundle = repo.get_study("STU-RUN")
            if bundle.find_arm("B0").status.value == "COMPLETED":
                break
            time.sleep(0.01)
        bundle = repo.get_study("STU-RUN")
        arm = bundle.find_arm("B0")
        assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_GREEN"
        assert arm.experiment_id == "EXP-REAL" and arm.verdict_detail["summary"]["overall_verdict"] == "PASS"
        assert arm.verdict_detail["summary"]["suite_checksum"] == bundle.study.suite_spec.suite_checksum
        assert arm.verdict_detail["summary"]["hardware_class_fingerprint"] == "hw1"
        assert arm.verdict_detail["summary"]["node_identity"] == "node-one"
        assert len(bundle.arm_runs) == 1 and bundle.arm_runs[0].run_id == "RUN-REAL" and bundle.arm_runs[0].status == "COMPLETED"
        assert bundle.study.status.value == "RUNNING" and runner.last_errors == []
        assert checks[0][0]["stages"] and checks[0][1:] == ("dsh_agent", "study")
        assert checks[1][0] == "EXP-REAL" and checks[1][1]["idempotency_key"] == f"study:STU-RUN:{arm.arm_id}:r1:a1"
    finally:
        runner.close()


def test_control_plane_default_runner_executes_real_experiment_and_completes_study_arm(tmp_path):
    import time

    from inferbench.adapters.loadgen.router import LoadGenRouter
    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.domain.models import LoadGenEngine
    from inferbench.domain.study import PreflightCheck
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from tests.inferbench.test_application_usecases import _FakeTransport
    from tests.inferbench.test_control_api_and_autonomous_run import _FastLoadGen

    class CompleteTelemetryTransport(_FakeTransport):
        def collect_metrics(self, node, **kwargs):
            from dataclasses import replace
            sample = super().collect_metrics(node, **kwargs)
            return replace(sample, host_ram_pct=40.0)

    class CompleteLoadGen(_FastLoadGen):
        def run(self, spec, **kwargs):
            from dataclasses import replace
            result = super().run(spec, **kwargs)
            normalized = replace(result.normalized, extra={
                "s2b_tpot_p95_ms": 22.0, "s2b_hot_cache_hit_rate": 0.95, "s3_short_ttft_p95_regression_pct": 5.0,
            })
            return replace(result, normalized=normalized)

    svc = ControlPlaneService(state_dir=tmp_path / "cp-run", transport=CompleteTelemetryTransport(), loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: CompleteLoadGen()}))
    try:
        assert isinstance(svc.study_runner, ExperimentStudyRunner)
        svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon", "arch": "x86_64"})
        svc.create_service({"service_id": "svc-real", "display_name": "svc-real", "source": "composite", "target_kind": "direct", "entry_urls": ["http://203.0.113.234:8000"], "members": [{"node_id": "node-4", "role": "decode", "physical_device_indices": [0]}]})
        class Preflight:
            def run_preflight(self, arm, **kwargs):
                return [PreflightCheck("ok", True, "", "ok")]
        svc.study_orchestrator.preflight = Preflight()
        svc.study_service.create({"study_id": "STU-AUTO", "name": "auto", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-real"}]}]}]})
        dispatched = svc.study_orchestrator.preflight_arm("STU-AUTO", "B0")
        assert dispatched["passed"] is True
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-AUTO")
            arm = bundle.find_arm("B0")
            if arm.status.value == "COMPLETED":
                break
            time.sleep(0.02)
        assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_GREEN"
        assert arm.experiment_id and arm.verdict_detail["summary"]["overall_verdict"] == "PASS"
        assert arm.verdict_detail["summary"]["suite_checksum"] == bundle.study.suite_spec.suite_checksum
        assert arm.verdict_detail["summary"]["node_identity"]
        assert arm.verdict_detail["summary"]["ram_peak_pct"] == 40.0
        assert len(bundle.arm_runs) == 1 and bundle.arm_runs[0].status == "COMPLETED"
        assert svc.repo.get_experiment(arm.experiment_id) is not None
        card = svc.study_service.scorecard("STU-AUTO")
        row = next(item for item in card["rows"] if item["arm_id"] == arm.arm_id)
        assert row["verdict"] == arm.verdict.value == "PASS_GREEN"
        assert row["metrics"]["_p1_level"] == "GREEN"
    finally:
        svc.shutdown()


def test_control_plane_s4_appends_verification_plan_to_winner_experiment_end_to_end(tmp_path):
    import time
    from dataclasses import replace

    from inferbench.adapters.loadgen.router import LoadGenRouter
    from inferbench.domain.models import LoadGenEngine
    from inferbench.domain.study import PreflightCheck, StudyStatus
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from tests.inferbench.test_application_usecases import _FakeTransport
    from tests.inferbench.test_control_api_and_autonomous_run import _FastLoadGen

    class CompleteTelemetryTransport(_FakeTransport):
        def collect_metrics(self, node, **kwargs):
            return replace(super().collect_metrics(node, **kwargs), host_ram_pct=40.0)

    class CompleteLoadGen(_FastLoadGen):
        def run(self, spec, **kwargs):
            result = super().run(spec, **kwargs)
            normalized = replace(result.normalized, extra={
                "s2b_tpot_p95_ms": 22.0, "s2b_hot_cache_hit_rate": 0.95, "s3_short_ttft_p95_regression_pct": 5.0,
            })
            return replace(result, normalized=normalized)

    svc = ControlPlaneService(state_dir=tmp_path / "cp-s4-success", transport=CompleteTelemetryTransport(), loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: CompleteLoadGen()}))
    try:
        svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon", "arch": "x86_64"})
        svc.create_service({"service_id": "svc-s4", "display_name": "svc-s4", "source": "composite", "target_kind": "direct", "entry_urls": ["http://203.0.113.234:8000"], "members": [{"node_id": "node-4", "role": "decode", "physical_device_indices": [0]}]})

        class PassingPreflight:
            def run_preflight(self, arm, **kwargs):
                return [PreflightCheck("ok", True, "", "ok")]

        svc.study_orchestrator.preflight = PassingPreflight()
        svc.study_service.create({"study_id": "STU-S4-E2E", "name": "s4", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-s4"}]}]}]})
        assert svc.study_orchestrator.preflight_arm("STU-S4-E2E", "B0")["passed"] is True
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-S4-E2E")
            arm = bundle.find_arm("B0")
            if arm.status.value == "COMPLETED":
                break
            time.sleep(0.02)
        assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_GREEN"
        experiment_id = arm.experiment_id
        cur = bundle.study.resource_version
        svc.study_repo.transition_study("STU-S4-E2E", expected_version=cur, new_status=StudyStatus.ANALYZING)
        svc.study_repo.transition_study("STU-S4-E2E", expected_version=cur + 1, new_status=StudyStatus.COMPLETED, updates={"winner_arm_ids": [arm.arm_id]})
        bundle = svc.study_repo.get_study("STU-S4-E2E")
        out = svc.study_orchestrator.trigger_s4("STU-S4-E2E", arm.arm_id, expected_version=bundle.study.resource_version)
        assert out["run_kind"] == "s4_verification" and out["run_id"] != "S4RUN" and not out["run_id"].startswith("S4RUN-")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-S4-E2E")
            if bundle.study.s4_verification_status.value == "PASSED":
                break
            time.sleep(0.02)
        assert bundle.study.status.value == "COMPLETED" and bundle.study.s4_verification_status.value == "PASSED"
        s4_run = next(run for run in bundle.arm_runs if run.run_id == out["run_id"])
        assert s4_run.run_kind == "s4_verification" and s4_run.status == "COMPLETED" and not s4_run.is_active
        assert svc.repo.get_experiment(experiment_id).status.value == "COMPLETED"
        plan = svc.repo.get_latest_plan(experiment_id)
        assert plan is not None and plan.plan_version == 2 and len(plan.stages) == 2
        assert plan.stages[0].extra_params["duration_sec"] == 1800 and plan.stages[1].prompt_tokens == 180000
        evidence = bundle.find_arm(arm.arm_id).verdict_detail["s4_verification"]
        assert evidence["passed"] is True and evidence["run_id"] == s4_run.run_id and evidence["summary"]["overall_verdict"] == "PASS"
    finally:
        svc.shutdown()


def test_real_study_runner_retries_failed_arm_as_new_run_on_same_experiment(tmp_path):
    import time

    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import PreflightCheck

    repo = StudySqliteRepo(tmp_path / "retry-execution.sqlite3")
    spec = {"study_id": "STU-RETRY-REAL", "name": "retry", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-a"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    confirm_calls = []

    def confirm(experiment_id, **kwargs):
        confirm_calls.append(kwargs)
        index = len(confirm_calls)
        return {"job_id": f"JOB-{index}", "run_id": f"RUN-{index}", "status": "running"}

    jobs = {
        "JOB-1": {"job_id": "JOB-1", "run_id": "RUN-1", "status": "failed", "error": "transient"},
        "JOB-2": {"job_id": "JOB-2", "run_id": "RUN-2", "status": "completed", "run": {"run_id": "RUN-2", "status": "COMPLETED", "summary": {"overall_verdict": "PASS", "stage_count": 1}}},
    }
    runner = ExperimentStudyRunner(
        repo, plan=lambda *a, **k: {"experiment": {"experiment_id": "EXP-RETRY"}},
        confirm=confirm, get_job=lambda job_id: jobs[job_id], poll_interval_sec=0.01,
    )

    class PassingPreflight:
        def run_preflight(self, arm, **kwargs):
            return [PreflightCheck("ok", True, "", "ok")]

    orch = StudyOrchestrator(repo, preflight=PassingPreflight(), runner=runner)
    try:
        assert orch.preflight_arm("STU-RETRY-REAL", "B0")["passed"] is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            bundle = repo.get_study("STU-RETRY-REAL")
            arm = bundle.find_arm("B0")
            if arm.status.value == "FAILED":
                break
            time.sleep(0.01)
        assert arm.status.value == "FAILED" and arm.experiment_id == "EXP-RETRY"
        assert next(r for r in bundle.arm_runs if r.run_kind == "primary").status == "FAILED"

        orch.retry_arm("STU-RETRY-REAL", "B0", expected_version=bundle.study.resource_version)
        assert orch.preflight_arm("STU-RETRY-REAL", "B0")["passed"] is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            bundle = repo.get_study("STU-RETRY-REAL")
            arm = bundle.find_arm("B0")
            if arm.status.value == "COMPLETED":
                break
            time.sleep(0.01)
        assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_GREEN"
        assert arm.experiment_id == "EXP-RETRY" and arm.retry_count == 1
        runs = {run.run_kind: run for run in bundle.arm_runs}
        assert set(runs) == {"primary", "retry"}
        assert runs["primary"].status == "FAILED" and runs["retry"].status == "COMPLETED"
        assert all(not run.is_active for run in bundle.arm_runs)
        assert len(confirm_calls) == 2
        assert confirm_calls[0]["idempotency_key"].endswith(":r1:a1") and not confirm_calls[0].get("allow_terminal_existing")
        assert confirm_calls[1]["idempotency_key"].endswith(":r1:a2") and confirm_calls[1]["allow_terminal_existing"] is True
    finally:
        runner.close()


def test_control_plane_retries_failed_real_experiment_and_reopens_same_experiment(tmp_path):
    import time
    from dataclasses import replace

    from inferbench.adapters.loadgen.router import LoadGenRouter
    from inferbench.domain.models import LoadGenEngine
    from inferbench.domain.study import PreflightCheck
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from tests.inferbench.test_application_usecases import _FakeTransport
    from tests.inferbench.test_control_api_and_autonomous_run import _FastLoadGen

    class CompleteTelemetryTransport(_FakeTransport):
        def collect_metrics(self, node, **kwargs):
            return replace(super().collect_metrics(node, **kwargs), host_ram_pct=40.0)

    class FlakyLoadGen(_FastLoadGen):
        calls = 0

        def run(self, spec, **kwargs):
            type(self).calls += 1
            if type(self).calls == 1:
                raise RuntimeError("transient stage failure")
            result = super().run(spec, **kwargs)
            normalized = replace(result.normalized, extra={
                "s2b_tpot_p95_ms": 22.0, "s2b_hot_cache_hit_rate": 0.95, "s3_short_ttft_p95_regression_pct": 5.0,
            })
            return replace(result, normalized=normalized)

    svc = ControlPlaneService(
        state_dir=tmp_path / "cp-retry", transport=CompleteTelemetryTransport(),
        loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: FlakyLoadGen()}),
    )
    try:
        svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon", "arch": "x86_64"})
        svc.create_service({"service_id": "svc-retry", "display_name": "svc-retry", "source": "composite", "target_kind": "direct", "entry_urls": ["http://203.0.113.234:8000"], "members": [{"node_id": "node-4", "role": "decode", "physical_device_indices": [0]}]})

        class PassingPreflight:
            def run_preflight(self, arm, **kwargs):
                return [PreflightCheck("ok", True, "", "ok")]

        svc.study_orchestrator.preflight = PassingPreflight()
        svc.study_service.create({"study_id": "STU-RETRY-E2E", "name": "retry", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-retry"}]}]}]})
        assert svc.study_orchestrator.preflight_arm("STU-RETRY-E2E", "B0")["passed"] is True
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-RETRY-E2E")
            arm = bundle.find_arm("B0")
            if arm.status.value == "FAILED":
                break
            time.sleep(0.02)
        assert arm.status.value == "FAILED"
        experiment_id = arm.experiment_id
        assert experiment_id and svc.repo.get_experiment(experiment_id).status.value == "FAILED"

        svc.study_orchestrator.retry_arm("STU-RETRY-E2E", "B0", expected_version=bundle.study.resource_version)
        assert svc.study_orchestrator.preflight_arm("STU-RETRY-E2E", "B0")["passed"] is True
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-RETRY-E2E")
            arm = bundle.find_arm("B0")
            if arm.status.value == "COMPLETED":
                break
            time.sleep(0.02)
        assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_GREEN"
        assert arm.experiment_id == experiment_id
        assert svc.repo.get_experiment(experiment_id).status.value == "COMPLETED"
        runs = {run.run_kind: run for run in bundle.arm_runs}
        assert runs["primary"].status == "FAILED" and runs["retry"].status == "COMPLETED"
        assert arm.verdict_detail["run_id"] == runs["retry"].run_id
        assert arm.verdict_detail["summary"]["ram_peak_pct"] == 40.0
    finally:
        svc.shutdown()


def test_study_sqlite_repo_read_snapshot_prevents_torn_bundle(tmp_path):
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.domain.study import Study, StudyArm, StudySuiteSpec, StudyTrack, StudyWave

    repo = StudySqliteRepo(tmp_path / "snap.db")
    study = Study(
        study_id="STU-SNAP-1",
        name="snapshot-test",
        suite_spec=StudySuiteSpec(atoms=["baseline_smoke"]),
    )
    track = StudyTrack(track_id="TRK-SNAP-1", study_id=study.study_id, seq_no=1, name="T")
    wave = StudyWave(wave_id="WAV-SNAP-1", track_id=track.track_id, wave_no=1, name="W1")
    arm = StudyArm(
        arm_id="ARM-SNAP-1",
        study_id=study.study_id,
        wave_id=wave.wave_id,
        seq_no=1,
        label="B0",
    )
    repo.create_study(study, [track], [wave], [arm])
    v0 = repo.get_study(study.study_id).study.resource_version
    with repo._connect(write=False) as conn:
        seen_version = conn.execute(
            "SELECT resource_version FROM studies WHERE study_id=?", (study.study_id,)
        ).fetchone()[0]
        assert seen_version == v0
        repo.update_arm(
            study.study_id,
            arm.arm_id,
            expected_study_version=v0,
            updates={"status": "SWITCHING"},
        )
        seen_arm_status = conn.execute(
            "SELECT status FROM study_arms WHERE study_id=? AND arm_id=?",
            (study.study_id, arm.arm_id),
        ).fetchone()[0]
        assert seen_arm_status == "PENDING"
    latest = repo.get_study(study.study_id)
    assert latest.study.resource_version == v0 + 1
    assert latest.find_arm("B0").status.value == "SWITCHING"


def test_real_s4_runner_appends_verification_plan_and_falls_back_on_failed_soak(tmp_path):
    import time

    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from tests.inferbench.test_study_workflow import _s4_seed

    repo, bundle, _version = _s4_seed(tmp_path, "STU-S4-REAL")
    sid = bundle.study.study_id
    winner, runner_up = bundle.arms[0], bundle.arms[1]
    repo.update_arm(sid, winner.arm_id, expected_study_version=bundle.study.resource_version, updates={"service_id": "svc-s4", "experiment_id": "EXP-S4", "status": "COMPLETED"})
    repo.update_arm(sid, runner_up.arm_id, expected_study_version=repo.get_study(sid).study.resource_version, updates={"service_id": "svc-s4", "experiment_id": "EXP-S4-FALLBACK", "status": "COMPLETED"})
    plan_calls, confirm_calls = [], []

    def plan(payload, *, actor, owner_name, experiment_id=None):
        plan_calls.append((payload, experiment_id))
        return {"experiment": {"experiment_id": experiment_id}}

    def confirm(experiment_id, **kwargs):
        confirm_calls.append((experiment_id, kwargs))
        index = len(confirm_calls)
        return {"job_id": f"JOB-S4-{index}", "run_id": f"RUN-S4-{index}", "status": "running"}

    jobs = {
        "JOB-S4-1": {"job_id": "JOB-S4-1", "run_id": "RUN-S4-1", "status": "completed", "run": {"run_id": "RUN-S4-1", "status": "COMPLETED", "summary": {"overall_verdict": "FAIL", "stage_count": 2}}},
        "JOB-S4-2": {"job_id": "JOB-S4-2", "run_id": "RUN-S4-2", "status": "completed", "run": {"run_id": "RUN-S4-2", "status": "COMPLETED", "summary": {"overall_verdict": "PASS", "stage_count": 2}}},
    }
    runner = ExperimentStudyRunner(repo, plan=plan, confirm=confirm, get_job=lambda job_id: jobs[job_id], poll_interval_sec=0.01)
    orch = StudyOrchestrator(repo, secret="s4-secret", runner=runner)
    try:
        version = repo.get_study(sid).study.resource_version
        out = orch.trigger_s4(sid, winner.arm_id, expected_version=version)
        assert out["run_id"] == "RUN-S4-1" and out["run_kind"] == "s4_verification"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            after = repo.get_study(sid)
            if after.study.s4_verification_status.value == "FAILED":
                break
            time.sleep(0.01)
        assert after.study.status.value == "WAITING_GATE"
        assert after.study.s4_verification_status.value == "FAILED"
        assert after.study.pending_gate_kind.value == "s4_fallback"
        assert after.study.pending_target_id == runner_up.arm_id
        s4_run = next(r for r in after.arm_runs if r.run_id == "RUN-S4-1")
        assert s4_run.run_kind == "s4_verification" and s4_run.status == "FAILED" and not s4_run.is_active
        evidence = after.find_arm(winner.arm_id).verdict_detail["s4_verification"]
        assert evidence["passed"] is False and evidence["experiment_id"] == "EXP-S4" and evidence["summary"]["overall_verdict"] == "FAIL"
        payload, target_experiment = plan_calls[0]
        assert target_experiment == "EXP-S4"
        soak, coding = payload["stages"]
        assert soak["profile"] == "soak_endurance" and soak["concurrency"] == 8 and soak["extra_params"]["duration_sec"] == 1800
        assert coding["profile"] == "coding_long_horizon" and coding["prompt_tokens"] == 180000 and coding["concurrency"] == 1
        experiment_id, kwargs = confirm_calls[0]
        assert experiment_id == "EXP-S4" and kwargs["idempotency_key"].endswith(":s4:1") and kwargs["allow_terminal_existing"] is True

        retried = orch.trigger_s4(sid, runner_up.arm_id, expected_version=repo.get_study(sid).study.resource_version)
        assert retried["run_id"] == "RUN-S4-2"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            after = repo.get_study(sid)
            if after.study.s4_verification_status.value == "PASSED":
                break
            time.sleep(0.01)
        assert after.study.status.value == "COMPLETED" and after.study.winner_arm_ids == [runner_up.arm_id]
        assert after.find_arm(runner_up.arm_id).verdict_detail["s4_verification"]["passed"] is True
        assert confirm_calls[1][1]["idempotency_key"].endswith(f"{runner_up.arm_id}:s4:1")
    finally:
        runner.close()


def test_real_s4_runner_recovers_completed_verification_after_restart(tmp_path):
    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from tests.inferbench.test_study_workflow import _s4_seed
    repo, bundle, _ = _s4_seed(tmp_path, "STU-S4-REC")
    sid = bundle.study.study_id
    winner = bundle.arms[0]
    repo.update_arm(sid, winner.arm_id, expected_study_version=bundle.study.resource_version, updates={"service_id": "svc-r", "experiment_id": "EXP-R", "status": "COMPLETED"})
    job = {"job_id": "JOB-R", "run_id": "RUN-R", "experiment_id": "EXP-R", "idempotency_key": f"study:{sid}:{winner.arm_id}:s4:1", "status": "running"}
    runner = ExperimentStudyRunner(repo, plan=lambda *a, **k: {"experiment": {"experiment_id": "EXP-R"}}, confirm=lambda *a, **k: {"job_id": "JOB-R", "run_id": "RUN-R"}, get_job=lambda _id: job, poll_interval_sec=0.05)
    orch = StudyOrchestrator(repo, secret="s4-rec", runner=runner)
    try:
        out = orch.trigger_s4(sid, winner.arm_id, expected_version=repo.get_study(sid).study.resource_version)
        assert out["run_id"] == "RUN-R"
    finally:
        runner.close()
    job.update(status="completed", run={"run_id": "RUN-R", "status": "COMPLETED", "summary": {"overall_verdict": "PASS", "stage_count": 2}})
    recovered = ExperimentStudyRunner(repo, plan=lambda *a, **k: {}, confirm=lambda *a, **k: {}, get_job=lambda _id: job, list_jobs=lambda: [job])
    assert recovered.recover() == 1
    after = repo.get_study(sid)
    assert after.study.status.value == "COMPLETED" and after.study.s4_verification_status.value == "PASSED"
    assert after.find_arm(winner.arm_id).verdict_detail["s4_verification"]["run_id"] == "RUN-R"


def test_real_study_runner_recovers_persisted_completed_job_after_restart(tmp_path):
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_execution import ExperimentStudyRunner
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyArmRun, StudyStatus

    repo = StudySqliteRepo(tmp_path / "recover.sqlite3")
    spec = {"study_id": "STU-REC", "name": "rec", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-a"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    repo.transition_study("STU-REC", expected_version=1, new_status=StudyStatus.PREFLIGHT)
    arm_id = arms[0].arm_id
    for before in ("SWITCHING", "PREFLIGHT", "EXECUTING"):
        arm = repo.update_arm("STU-REC", arm_id, expected_study_version=repo.get_study("STU-REC").study.resource_version, updates={"status": before})
    arm = repo.update_arm("STU-REC", arm_id, expected_study_version=repo.get_study("STU-REC").study.resource_version, updates={"experiment_id": "EXP-REC"})
    repo.attach_arm_run(StudyArmRun(arm_id=arm_id, run_id="RUN-REC", status="RUNNING", is_active=True), expected_study_version=repo.get_study("STU-REC").study.resource_version)
    job = {"job_id": "JOB-REC", "experiment_id": "EXP-REC", "run_id": "RUN-REC", "idempotency_key": f"study:STU-REC:{arm_id}:primary", "status": "completed", "run": {"run_id": "RUN-REC", "status": "COMPLETED", "summary": {"overall_verdict": "WARN"}}}
    runner = ExperimentStudyRunner(repo, plan=lambda *a, **k: {}, confirm=lambda *a, **k: {}, get_job=lambda job_id: job, list_jobs=lambda: [job])
    assert runner.recover() == 1
    recovered = repo.get_study("STU-REC")
    arm = recovered.find_arm(arm_id)
    assert arm.status.value == "COMPLETED" and arm.verdict.value == "PASS_YELLOW"
    assert arm.verdict_detail["summary"]["overall_verdict"] == "WARN"
    assert recovered.arm_runs[0].status == "COMPLETED"


def test_rollback_retry_reuses_stable_caller_bound_idempotency_key():
    from dataclasses import replace

    from inferbench.application.study_publication import StudyPublicationService
    from inferbench.domain.study import PublicationStatus, Study, StudyArm, StudyBundle, StudyStatus

    study = Study("STU-RB", "rb", status=StudyStatus.PROMOTED, resource_version=1, sealed_summary_sha256="d" * 64, publication_status=PublicationStatus.PUBLISHED, rollback_baseline_arm_id="ARM-A")
    state = {"study": study}
    class Repo:
        def get_study(self, study_id):
            return StudyBundle(state["study"], arms=[StudyArm("ARM-A", study_id, "WAV-A", label="A0", role="control")])
        def transition_study(self, study_id, *, expected_version, new_status, updates=None):
            assert state["study"].resource_version == expected_version
            state["study"] = replace(state["study"], resource_version=expected_version + 1, status=new_status, **(updates or {}))
            return state["study"]
    keys = []
    def publisher(study_obj, key):
        keys.append(key)
        return {"ok": False, "error": "temporary"} if len(keys) == 1 else {"ok": True}
    svc = StudyPublicationService(Repo(), None, sealer=lambda *a: None, publisher=lambda *a: {"ok": True}, rollback_publisher=publisher)
    with pytest.raises(RuntimeError, match="rollback publication failed"):
        svc.rollback("STU-RB", expected_version=1, reason="bad", idempotency_key="caller-key")
    rolled = svc.rollback("STU-RB", expected_version=1, reason="bad", idempotency_key="caller-key")
    assert len(keys) == 2 and keys[0] == keys[1] and "caller-key" not in keys[0]
    assert rolled["study"]["status"] == "ROLLED_BACK"


def test_gate_watcher_recovers_polls_with_backoff_notifies_and_auto_resumes(tmp_path):
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_gate_watcher import StudyGateWatcher, runtime_fingerprint_hash
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyStatus

    repo = StudySqliteRepo(tmp_path / "watcher.sqlite3")
    spec = {"study_id": "STU-WATCH", "name": "watch", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "challenger"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    arm_id = next(a.arm_id for a in arms if a.label == "B0")
    repo.create_study(study, tracks, waves, arms)
    repo.transition_study("STU-WATCH", expected_version=1, new_status=StudyStatus.PREFLIGHT)
    repo.transition_study("STU-WATCH", expected_version=2, new_status=StudyStatus.RUNNING)
    observed = {"tp_size": 4, "_reachable": True}
    expected = runtime_fingerprint_hash(observed)
    leases = []
    orch = StudyOrchestrator(repo, lease_acquirer=lambda sid, aid: leases.append((sid, aid)) or True)
    orch.wait_at_arm_gate("STU-WATCH", "B0", expected_version=3, fingerprint_hash=expected)
    now = [0.0]
    events = []
    probe_values = [None, observed, observed, observed]
    watcher = StudyGateWatcher(
        repo, orch, resolve_target=lambda bundle, arm: ("node-1", "http://203.0.113.1:30000"),
        probe_fingerprint=lambda endpoint, arm: probe_values.pop(0), interval_sec=10, timeout_sec=100,
        event_callback=lambda event, data: events.append((event, data)), clock=lambda: now[0],
    )
    first = watcher.run_once()
    assert first[0]["status"] == "probe_failed" and any(e == "study.gate.poll_failed" for e, _ in events)
    now[0] = 10
    assert watcher.run_once()[0]["reason"] == "awaiting_stable_match"
    now[0] = 20
    ready = watcher.run_once()
    assert ready[0]["ready"] is True and ready[0]["auto_resumed"] is False
    assert any(e == "study.gate.ready_to_resume" for e, _ in events)
    watcher.set_auto_resume("STU-WATCH", True)
    now[0] = 30
    resumed = watcher.run_once()
    assert resumed[0]["auto_resumed"] is True and leases == [("STU-WATCH", arm_id)]
    assert repo.get_study("STU-WATCH").study.status == StudyStatus.RUNNING
    assert len(leases) == 1 and any(e == "study.gate.auto_resumed" for e, _ in events)


def test_gate_watcher_pauses_on_lease_conflict_and_times_out_unrecoverable_gate(tmp_path):
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_gate_watcher import StudyGateWatcher, runtime_fingerprint_hash
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import StudyStatus

    repo = StudySqliteRepo(tmp_path / "watcher-lease.sqlite3")
    spec = {"study_id": "STU-WAIT", "name": "wait", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "challenger"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    repo.transition_study("STU-WAIT", expected_version=1, new_status=StudyStatus.PREFLIGHT)
    repo.transition_study("STU-WAIT", expected_version=2, new_status=StudyStatus.RUNNING)
    observed = {"tp_size": 4, "_reachable": True}
    expected = runtime_fingerprint_hash(observed)
    busy = [True]
    orch = StudyOrchestrator(repo, is_node_busy=lambda node_id: busy[0], lease_acquirer=lambda sid, aid: True)
    orch.wait_at_arm_gate("STU-WAIT", "B0", expected_version=3, fingerprint_hash=expected)
    now = [0.0]
    events = []
    watcher = StudyGateWatcher(repo, orch, resolve_target=lambda b, a: ("node-1", "http://203.0.113.1:30000"),
        probe_fingerprint=lambda endpoint, arm: observed, interval_sec=10, timeout_sec=1000,
        event_callback=lambda event, data: events.append((event, data)), clock=lambda: now[0])
    watcher.set_auto_resume("STU-WAIT", True)
    conflict = watcher.run_once()
    assert conflict[0]["status"] == "lease_conflict" and any(e == "study.gate.lease_conflict" for e, _ in events)
    busy[0] = False
    now[0] = 10
    assert watcher.run_once() == []
    watcher.resume_polling("STU-WAIT")
    now[0] = 20
    assert watcher.run_once()[0]["reason"] == "awaiting_stable_match"
    now[0] = 30
    assert watcher.run_once()[0]["auto_resumed"] is True
    assert repo.get_study("STU-WAIT").study.status == StudyStatus.RUNNING
    # A fresh arm gate with unreadable environment times out and clears its token.
    orch.wait_at_arm_gate("STU-WAIT", "B0", expected_version=repo.get_study("STU-WAIT").study.resource_version, fingerprint_hash=expected)
    timed = StudyGateWatcher(repo, orch, resolve_target=lambda b, a: ("node-1", "http://203.0.113.1:30000"),
        probe_fingerprint=lambda endpoint, arm: None, interval_sec=10, timeout_sec=20, clock=lambda: now[0])
    clock_box = [100.0]
    timed._clock = lambda: clock_box[0]
    assert timed.run_once()[0]["status"] == "probe_failed"
    clock_box[0] = 120.0
    assert timed.run_once()[0]["status"] == "timed_out"
    expired = repo.get_study("STU-WAIT").study
    assert expired.status == StudyStatus.FAILED and expired.gate_token_hash is None


def test_sealed_revision_payload_is_durable_immutable_and_published_by_service(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from inferbench.adapters.storage.study_revision_store import SqliteStudyRevisionStore
    from inferbench.adapters.storage.warehouse_revision import seal_study_revision
    from inferbench.application.study_publication import StudyPublicationService
    from inferbench.domain.study import PublicationStatus, Study, StudyBundle, StudyStatus

    db = tmp_path / "revisions.sqlite3"
    store = SqliteStudyRevisionStore(db)
    class Repo:
        def __init__(self):
            self.study = Study("STU-REV", "revision", status=StudyStatus.COMPLETED, resource_version=1)
        def get_study(self, study_id):
            return StudyBundle(self.study)
        def update_study(self, study_id, *, expected_version, updates):
            assert self.study.resource_version == expected_version
            self.study = replace(self.study, resource_version=self.study.resource_version + 1, **updates)
            return self.study
    repo = Repo()
    svc = StudyPublicationService(repo, SimpleNamespace(evaluate_study=lambda bundle: {"score": 1}), sealer=seal_study_revision, publisher=lambda *a: {"ok": True}, revision_store=store)
    sealed = svc.promote("STU-REV", expected_version=1, phase="seal")
    revision = sealed["revision"]
    assert revision["payload"]["schema"] == "inferbench.study.sealed.v1"
    reopened = SqliteStudyRevisionStore(db)
    assert reopened.get(revision["revision_id"]) == revision
    assert reopened.list_for_study("STU-REV") == [revision]
    with pytest.raises(ValueError, match="immutable"):
        reopened.save({**revision, "payload": {"tampered": True}})
    assert repo.study.publication_status == PublicationStatus.SEALED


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
    watched = ControlPlaneService(
        state_dir=tmp_path / "cp-watch", auto_start_study_gate_watcher=True, study_gate_interval_sec=0.05,
        study_gate_resolver=lambda bundle, arm: None, study_gate_probe=lambda endpoint, arm: None,
    )
    try:
        assert watched.study_gate_watcher.is_alive()
    finally:
        watched.shutdown()
    assert watched.study_gate_watcher.is_alive() is False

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


def test_preflight_arm_rechecks_after_runner_reconciliation_bumps_version(tmp_path, monkeypatch):
    from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
    from inferbench.application.study_orchestrator import StudyOrchestrator
    from inferbench.application.study_service import parse_study_spec
    from inferbench.domain.study import PreflightCheck, StudyStatus

    repo = StudySqliteRepo(tmp_path / "preflight-race.sqlite3")
    spec = {"study_id": "STU-RACE", "name": "race", "suite_spec": {"atoms": ["baseline_smoke"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [{"label": "B0", "role": "control", "service_id": "svc-a"}]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)

    class PassingPreflight:
        def run_preflight(self, arm, **kwargs):
            return [PreflightCheck("ok", True, "", "ok")]

    orch = StudyOrchestrator(repo, preflight=PassingPreflight(), runner=lambda arm: {"ok": True})
    original_transition = repo.transition_study
    race = {"fired": False}

    def racing_transition(study_id, **kwargs):
        if kwargs.get("new_status") == StudyStatus.RUNNING and not race["fired"]:
            race["fired"] = True
            arm = repo.get_study(study_id).find_arm("B0")
            # Simulate the runner's reconciler bumping the study version between
            # preflight_arm's read and its PREFLIGHT -> RUNNING transition.
            repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=kwargs["expected_version"],
                updates={"preflight_report": {"race": True}},
            )
        return original_transition(study_id, **kwargs)

    monkeypatch.setattr(repo, "transition_study", racing_transition)
    result = orch.preflight_arm("STU-RACE", "B0")
    assert result["passed"] is True
    assert race["fired"] is True
    assert repo.get_study("STU-RACE").study.status == StudyStatus.RUNNING
