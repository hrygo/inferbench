"""End-to-end application workflow tests for gates, S4, abort and publication."""

from __future__ import annotations

import pytest

from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.adapters.storage.warehouse_revision import seal_study_revision
from inferbench.application.study_orchestrator import StudyOrchestrator
from inferbench.application.study_publication import StudyPublicationService
from inferbench.application.study_service import parse_study_spec
from inferbench.domain.study import (
    ArmStatus,
    ArmVerdict,
    PendingGateKind,
    PublicationStatus,
    S4VerificationStatus,
    StudyArmRun,
    StudyStatus,
)
from inferbench.ports.errors import OptimisticLockError


def _seed(tmp_path, status="RUNNING", study_id="STU-W", extra=None):
    repo = StudySqliteRepo(SqliteExperimentRepo(tmp_path / "db.sqlite"))
    spec = {
        "study_id": study_id, "name": study_id, "status": status, "suite_spec": {"atoms": ["a"]},
        "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control", "verdict": "PASS_GREEN"},
            {"label": "B0", "role": "challenger", "verdict": "PASS_GREEN"},
        ]}]}],
    }
    if extra:
        spec.update(extra)
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    return repo, repo.get_study(study_id)


def test_wait_gate_resume_binding_and_stale_version(tmp_path):
    repo, b = _seed(tmp_path)
    orch = StudyOrchestrator(repo, secret="gate-secret")
    arm = next(a for a in b.arms if a.label == "B0")
    out = orch.wait_at_arm_gate(b.study.study_id, arm.arm_id, expected_version=1, fingerprint_hash="fp-1")
    assert out["arm"]["status"] == "SWITCHING" and out["resource_version"] == 3
    cur = repo.get_study(b.study.study_id)
    assert cur.study.status == StudyStatus.WAITING_GATE
    assert cur.study.pending_gate_kind == PendingGateKind.ARM_SWITCH
    assert cur.study.gate_token_hash and cur.study.gate_token_hash != out["gate_token"]
    with pytest.raises(OptimisticLockError):
        orch.resume(b.study.study_id, expected_version=2, token=out["gate_token"])
    with pytest.raises(PermissionError):
        orch.resume(b.study.study_id, expected_version=3, token="forged")
    resumed = orch.resume(b.study.study_id, expected_version=3, token=out["gate_token"])
    assert resumed.status == StudyStatus.RUNNING and resumed.gate_token_hash is None


def test_poll_gate_ready_resets_on_switch_and_auto_resumes_only_requested(tmp_path):
    repo, b = _seed(tmp_path)
    orch = StudyOrchestrator(repo, secret="gate-secret")
    arm = next(a for a in b.arms if a.label == "B0")
    out = orch.wait_at_arm_gate(b.study.study_id, arm.arm_id, expected_version=1, fingerprint_hash="fp-1")
    sid = b.study.study_id
    assert orch.poll_gate_ready(sid, node_id="n1", current_fingerprint_hash="bad")["reason"] == "fingerprint_mismatch"
    p1 = orch.poll_gate_ready(sid, node_id="n1", current_fingerprint_hash="fp-1")
    assert p1["ready"] is False and p1["stable_match_count"] == 1
    p2 = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1")
    assert p2["ready"] is False and p2["stable_match_count"] == 1
    p3 = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1")
    assert p3["ready"] is True and p3["auto_resumed"] is False
    assert repo.get_study(sid).study.status == StudyStatus.WAITING_GATE
    orch.lease_acquirer = lambda *_: False
    refused = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1", auto_resume_if_idle=True)
    assert refused["ready"] is False and refused["reason"] == "lease_conflict"
    assert repo.get_study(sid).study.status == StudyStatus.WAITING_GATE
    orch.lease_acquirer = None
    orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1", auto_resume_if_idle=True)
    refused_no_lease = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1", auto_resume_if_idle=True)
    assert refused_no_lease["ready"] is False and refused_no_lease["reason"] == "lease_acquirer_unavailable"
    assert repo.get_study(sid).study.status == StudyStatus.WAITING_GATE
    orch.lease_acquirer = lambda *_: True
    warm = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1", auto_resume_if_idle=True)
    assert warm["ready"] is False and warm["stable_match_count"] == 1
    resumed = orch.poll_gate_ready(sid, node_id="n2", current_fingerprint_hash="fp-1", auto_resume_if_idle=True)
    assert resumed["ready"] is True and resumed["auto_resumed"] is True
    assert repo.get_study(sid).study.status == StudyStatus.RUNNING
    assert out["gate_token"]


def test_retry_skip_and_abort_require_current_version(tmp_path):
    repo, b = _seed(tmp_path)
    orch = StudyOrchestrator(repo, secret="secret", lease_releaser=lambda *_: None)
    sid, arm = b.study.study_id, b.arms[1]
    repo.update_arm(sid, arm.arm_id, expected_study_version=1, updates={"status": ArmStatus.SWITCHING})
    repo.update_arm(sid, arm.arm_id, expected_study_version=2, updates={"status": ArmStatus.PREFLIGHT})
    repo.update_arm(sid, arm.arm_id, expected_study_version=3, updates={"status": ArmStatus.BLOCKED})
    with pytest.raises(OptimisticLockError):
        orch.retry_arm(sid, arm.arm_id, expected_version=1)
    retried = orch.retry_arm(sid, arm.arm_id, expected_version=4)
    assert retried["arm"]["status"] == "SWITCHING" and retried["arm"]["retry_count"] == 1
    other = b.arms[0]
    cur = repo.get_study(sid)
    repo.update_arm(sid, other.arm_id, expected_study_version=cur.study.resource_version, updates={"status": ArmStatus.SWITCHING})
    cur = repo.get_study(sid)
    repo.update_arm(sid, other.arm_id, expected_study_version=cur.study.resource_version, updates={"status": ArmStatus.PREFLIGHT})
    cur = repo.get_study(sid)
    repo.update_arm(sid, other.arm_id, expected_study_version=cur.study.resource_version, updates={"status": ArmStatus.BLOCKED})
    cur = repo.get_study(sid)
    skipped = orch.skip_arm(sid, other.arm_id, expected_version=cur.study.resource_version, reason="bad config")
    assert skipped["arm"]["status"] == "SKIPPED" and skipped["arm"]["verdict"] == "INCOMPARABLE"
    cur = repo.get_study(sid)
    repo.update_arm(sid, arm.arm_id, expected_study_version=cur.study.resource_version, updates={"status": ArmStatus.PREFLIGHT})
    cur = repo.get_study(sid)
    repo.update_arm(sid, arm.arm_id, expected_study_version=cur.study.resource_version, updates={"status": ArmStatus.EXECUTING})
    cur = repo.get_study(sid)
    repo.attach_arm_run(
        StudyArmRun(arm.arm_id, "RUN-ABORT", 1, 1, "primary", "RUNNING", True),
        expected_study_version=cur.study.resource_version,
    )
    cur = repo.get_study(sid)
    with pytest.raises(OptimisticLockError):
        orch.abort_study(sid, expected_version=cur.study.resource_version - 1, reason="stale")
    aborted = orch.abort_study(sid, expected_version=cur.study.resource_version, reason="operator abort")
    assert aborted["status"] == "ABORTED" and aborted["aborted_runs"] == ["RUN-ABORT"]
    after = repo.get_study(sid)
    assert next(a for a in after.arms if a.arm_id == arm.arm_id).status == ArmStatus.ABORTED
    assert after.arm_runs[0].status == "ABORTED" and after.arm_runs[0].is_active is False


def _s4_seed(tmp_path, sid="STU-S4"):
    repo, b = _seed(tmp_path, "RUNNING", sid)
    cur = b.study.resource_version
    for a in b.arms:
        repo.update_arm(sid, a.arm_id, expected_study_version=cur, updates={"verdict": ArmVerdict.PASS_GREEN})
        cur = repo.get_study(sid).study.resource_version
    updated = repo.update_study(
        sid, expected_version=cur,
        updates={"winner_arm_ids": [b.arms[0].arm_id], "s4_verification_status": S4VerificationStatus.PENDING},
    )
    return repo, repo.get_study(sid), updated.resource_version


def test_s4_trigger_pass_completes_and_verifies_run(tmp_path):
    repo, b, ver = _s4_seed(tmp_path)
    orch = StudyOrchestrator(repo, secret="secret")
    sid, arm = b.study.study_id, b.arms[0]
    with pytest.raises(OptimisticLockError):
        orch.trigger_s4(sid, arm.arm_id, expected_version=ver - 1)
    trig = orch.trigger_s4(sid, arm.arm_id, expected_version=ver)
    assert trig["run_kind"] == "s4_verification" and trig["s4_verification_status"] == "PENDING"
    run_id = trig["run_id"]
    passed = orch.record_s4_result(sid, passed=True)
    assert passed.status == StudyStatus.COMPLETED
    assert passed.s4_verification_status == S4VerificationStatus.PASSED
    run = next(r for r in repo.get_study(sid).arm_runs if r.run_id == run_id)
    assert run.status == "COMPLETED" and run.is_active is False


def test_s4_failure_returns_waiting_gate_with_runner_up_target(tmp_path):
    repo, b, ver = _s4_seed(tmp_path, "STU-S4F")
    orch = StudyOrchestrator(repo, secret="secret")
    sid, winner, runner_up = b.study.study_id, b.arms[0], b.arms[1]
    orch.trigger_s4(sid, winner.arm_id, expected_version=ver)
    failed = orch.record_s4_result(sid, passed=False)
    assert failed.status == StudyStatus.WAITING_GATE
    assert failed.pending_gate_kind == PendingGateKind.S4_FALLBACK
    assert failed.pending_target_id == runner_up.arm_id
    assert failed.s4_verification_status == S4VerificationStatus.FAILED
    assert all(r.status != "RUNNING" for r in repo.get_study(sid).arm_runs)


def _publication(tmp_path, sid="STU-P"):
    repo, b = _seed(tmp_path, "COMPLETED", sid)
    baseline = b.arms[0]
    cur = b.study.resource_version
    repo.update_study(sid, expected_version=cur, updates={"rollback_baseline_arm_id": baseline.arm_id})
    events, calls = [], {"publish": True, "rollback": True, "switches": [], "keys": []}

    def sealer(bundle, card, supersedes):
        return seal_study_revision(bundle, card, supersedes, sealed_at="2026-12-23T00:00:00+00:00")

    def publisher(study, sha, key):
        calls["keys"].append(key)
        return {"ok": calls["publish"], "status": "ok" if calls["publish"] else "rejected", "error": "" if calls["publish"] else "upstream rejected"}

    def rollback_publisher(study, key):
        return {"ok": calls["rollback"], "error": "" if calls["rollback"] else "rollback rejected"}

    def switcher(study, baseline_arm):
        calls["switches"].append(baseline_arm.arm_id)
        return True

    svc = StudyPublicationService(
        repo, MultiArmComparator(), sealer=sealer, publisher=publisher,
        rollback_publisher=rollback_publisher, baseline_switcher=switcher,
        event_callback=lambda event, data: events.append(event),
    )
    return repo, b, svc, events, calls


def test_promote_seal_publish_idempotency_and_stale_version(tmp_path):
    repo, b, svc, events, calls = _publication(tmp_path)
    sid = b.study.study_id
    with pytest.raises(OptimisticLockError):
        svc.promote(sid, expected_version=1, phase="seal", idempotency_key="k0")
    out = svc.promote(sid, expected_version=2, phase="all", idempotency_key="k1")
    assert out["ok"] is True and out["publication_status"] == "PUBLISHED"
    study = repo.get_study(sid).study
    assert study.status == StudyStatus.PROMOTED and study.publication_status == PublicationStatus.PUBLISHED
    assert len(study.sealed_summary_sha256) == 64 and calls["keys"] == ["k1"]
    assert "study.sealed" in events and "study.promoted" in events
    replay = svc.promote(sid, expected_version=study.resource_version, phase="all", idempotency_key="k1")
    assert replay["idempotent"] is True and replay["publication_status"] == "PUBLISHED"
    assert calls["keys"] == ["k1"]
    with pytest.raises(ValueError):
        svc.promote(sid, expected_version=study.resource_version, phase="all", idempotency_key="other")


def test_publish_failure_is_retryable_and_s4_required_blocks_publish(tmp_path):
    repo, b, svc, _, calls = _publication(tmp_path, "STU-PF")
    sid = b.study.study_id
    calls["publish"] = False
    failed = svc.promote(sid, expected_version=2, phase="all", idempotency_key="try-1")
    assert failed["ok"] is False and failed["publication_status"] == "FAILED"
    cur = repo.get_study(sid).study
    assert cur.status == StudyStatus.COMPLETED and cur.publication_status == PublicationStatus.FAILED
    calls["publish"] = True
    retried = svc.promote(sid, expected_version=cur.resource_version, phase="publish", idempotency_key="try-2")
    assert retried["ok"] is True and repo.get_study(sid).study.status == StudyStatus.PROMOTED
    repo2, b2, svc2, _, calls2 = _publication(tmp_path / "s4", "STU-PS4")
    sid2 = b2.study.study_id
    repo2.update_study(sid2, expected_version=2, updates={"s4_verification_status": S4VerificationStatus.PENDING})
    with pytest.raises(PermissionError):
        svc2.promote(sid2, expected_version=3, phase="all", idempotency_key="blocked")
    assert calls2["keys"] == []


def test_rollback_stale_failed_publish_and_success(tmp_path):
    repo, b, svc, events, calls = _publication(tmp_path, "STU-RB")
    sid = b.study.study_id
    out = svc.promote(sid, expected_version=2, phase="all", idempotency_key="rk")
    ver = out["resource_version"]
    with pytest.raises(OptimisticLockError):
        svc.rollback(sid, expected_version=ver - 1, reason="stale")
    calls["rollback"] = False
    with pytest.raises(RuntimeError):
        svc.rollback(sid, expected_version=ver, reason="bad upstream")
    assert repo.get_study(sid).study.status == StudyStatus.PROMOTED
    calls["rollback"] = True
    rolled = svc.rollback(sid, expected_version=ver, reason="latency regression", actor="ops")
    assert rolled["study"]["status"] == "ROLLED_BACK"
    assert rolled["baseline_arm_id"] == b.arms[0].arm_id and calls["switches"] == [b.arms[0].arm_id]
    journal = repo.get_rollback_journal(sid)
    assert journal["phase"] == "completed" and journal["baseline_arm_id"] == b.arms[0].arm_id
    assert "study.rolled_back" in events and len(rolled["snapshot_sha256"]) == 64


def test_rollback_crash_after_external_publish_resumes_same_key_and_idempotent_completion(tmp_path):
    from tests.inferbench.test_study_workflow import _publication
    repo, b, svc, _events, calls = _publication(tmp_path, "STU-RB-CRASH")
    sid = b.study.study_id
    promoted = svc.promote(sid, expected_version=2, phase="all", idempotency_key="publish")
    version = promoted["resource_version"]
    keys = []
    def rollback_publish(study, key):
        keys.append(key)
        return {"ok": True}
    svc.rollback_publisher = rollback_publish
    original_advance = repo.advance_rollback_journal
    def crash_before_record(study_id, **kwargs):
        if kwargs["to_phase"] == "published":
            raise RuntimeError("simulated crash after external publish")
        return original_advance(study_id, **kwargs)
    repo.advance_rollback_journal = crash_before_record
    try:
        with pytest.raises(RuntimeError, match="simulated crash"):
            svc.rollback(sid, expected_version=version, reason="regression")
        bundle = repo.get_study(sid)
        assert bundle.study.status.value == "PROMOTED"
        assert repo.get_rollback_journal(sid)["phase"] == "baseline_switched"
        assert len(calls["switches"]) == 1 and len(keys) == 1
    finally:
        repo.advance_rollback_journal = original_advance
    rolled = svc.rollback(sid, expected_version=version, reason="regression")
    assert rolled["study"]["status"] == "ROLLED_BACK"
    assert len(calls["switches"]) == 1 and len(keys) == 2 and keys[0] == keys[1]
    assert repo.get_rollback_journal(sid)["phase"] == "completed"
    replay = svc.rollback(sid, expected_version=version, reason="regression")
    assert replay["idempotent"] is True and replay["study"]["status"] == "ROLLED_BACK"
    assert len(keys) == 2 and len(calls["switches"]) == 1


def test_rollback_cas_conflict_after_external_success_can_reconcile_without_repeating_actions(tmp_path):
    from inferbench.ports.errors import OptimisticLockError
    from tests.inferbench.test_study_workflow import _publication
    repo, b, svc, _events, calls = _publication(tmp_path, "STU-RB-CONFLICT")
    sid = b.study.study_id
    promoted = svc.promote(sid, expected_version=2, phase="all", idempotency_key="publish")
    version = promoted["resource_version"]
    original_complete = repo.complete_study_rollback
    def conflicting_complete(study_id, **kwargs):
        repo.update_study(sid, expected_version=kwargs["expected_version"], updates={"verdict_rationale": "concurrent review note"})
        return original_complete(study_id, **kwargs)
    repo.complete_study_rollback = conflicting_complete
    try:
        with pytest.raises(OptimisticLockError):
            svc.rollback(sid, expected_version=version, reason="latency regression")
        assert repo.get_study(sid).study.status.value == "PROMOTED"
        journal = repo.get_rollback_journal(sid)
        assert journal["phase"] == "published" and "OptimisticLockError" in journal["last_error"]
        assert len(calls["switches"]) == 1
    finally:
        repo.complete_study_rollback = original_complete
    rolled = svc.rollback(sid, expected_version=version + 1, reason="latency regression")
    assert rolled["study"]["status"] == "ROLLED_BACK" and rolled["resource_version"] == version + 2
    assert len(calls["switches"]) == 1 and repo.get_rollback_journal(sid)["phase"] == "completed"


def test_wait_gate_sse_redacts_token_and_resume_binds_fingerprint_without_blank_token_bypass(tmp_path):
    import json

    repo, b = _seed(tmp_path)
    events = []
    orch = StudyOrchestrator(
        repo, secret="gate-secret", event_callback=lambda event, data: events.append((event, dict(data))),
    )
    sid = b.study.study_id
    arm = next(a for a in b.arms if a.label == "B0")
    out = orch.wait_at_arm_gate(sid, arm.arm_id, expected_version=1, fingerprint_hash="fp-1")
    token = out["gate_token"]
    waiting = [data for event, data in events if event == "study.waiting_gate"]
    assert waiting and waiting[-1]["gate_issued"] is True
    assert all("gate_token" not in data for _, data in events)
    assert token not in json.dumps(events)
    assert waiting[-1]["expected_fingerprint_hash"] == "fp-1"
    assert "--token <gate_token>" in waiting[-1]["suggested_command"]
    cur = repo.get_study(sid).study
    assert cur.default_switch_mode.value == "manual_gate"
    for bad in (None, ""):
        with pytest.raises(PermissionError):
            orch.resume(sid, expected_version=cur.resource_version, token=bad, target_arm_ref=arm.arm_id)
    assert repo.get_study(sid).study.status == StudyStatus.WAITING_GATE
    original_hash = cur.gate_token_hash
    forged = orch.mint_gate_token(sid, arm.arm_id, "fp-wrong")
    changed = repo.update_study(sid, expected_version=cur.resource_version, updates={"gate_token_hash": forged.token_hash})
    with pytest.raises(PermissionError):
        orch.resume(sid, expected_version=changed.resource_version, token=forged.token, target_arm_ref=arm.arm_id)
    restored = repo.update_study(sid, expected_version=changed.resource_version, updates={"gate_token_hash": original_hash})
    resumed = orch.resume(sid, expected_version=restored.resource_version, token=token, target_arm_ref=arm.arm_id)
    assert resumed.status == StudyStatus.RUNNING and resumed.gate_token_hash is None


def test_managed_switch_gate_rejects_blank_token_even_when_study_default_is_manual(tmp_path):
    repo, b = _seed(tmp_path)
    orch = StudyOrchestrator(repo, secret="gate-secret")
    sid = b.study.study_id
    arm = next(a for a in b.arms if a.label == "B0")
    out = orch.wait_at_arm_gate(
        sid, arm.arm_id, expected_version=1, fingerprint_hash="fp-m", switch_mode_override="managed_k8s",
    )
    assert out["arm"]["switch_mode"] == "managed_k8s"
    with pytest.raises(PermissionError):
        orch.resume(sid, expected_version=out["resource_version"], target_arm_ref=arm.arm_id)
    assert repo.get_study(sid).study.status == StudyStatus.WAITING_GATE
