"""SQLite Study repository integration tests (migration 006, locking, leases)."""

from __future__ import annotations

import sqlite3

import pytest

from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.application.study_service import parse_study_spec
from inferbench.domain.models import Lease
from inferbench.domain.study import (
    ArmStatus,
    StudyArmRun,
    StudyStatus,
    StudyWaiver,
    TrackStatus,
    WaiverCode,
    WaveStatus,
)
from inferbench.ports.errors import LeaseConflictError, OptimisticLockError


def _repo(tmp_path):
    return StudySqliteRepo(SqliteExperimentRepo(tmp_path / "study.db"))


def _spec(study_id="STU-T", label="B0"):
    return {
        "study_id": study_id, "name": study_id, "suite_spec": {"atoms": ["a"]},
        "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control"}, {"label": label, "role": "challenger"},
        ]}]}],
    }


def _create(repo, study_id="STU-T", label="B0"):
    study, tracks, waves, arms = parse_study_spec(_spec(study_id, label))
    repo.create_study(study, tracks, waves, arms)
    return study, tracks, waves, arms


def test_migration_and_create_derives_checksum_and_versions(tmp_path):
    repo = _repo(tmp_path)
    study, tracks, waves, arms = _create(repo)
    bundle = repo.get_study(study.study_id)
    assert bundle.study.resource_version == 1
    assert len(bundle.arms) == 2 and bundle.study.suite_checksum == study.suite_spec.suite_checksum
    cols = [r[1] for r in sqlite3.connect(repo._db_path).execute("PRAGMA table_info(control_jobs)").fetchall()]
    assert "study_id" in cols
    old = bundle.study.resource_version
    repo.update_arm(study.study_id, bundle.arms[1].arm_id, expected_study_version=old, updates={"status": ArmStatus.SWITCHING})
    repo.update_arm(study.study_id, bundle.arms[1].arm_id, expected_study_version=old + 1, updates={"status": ArmStatus.PREFLIGHT})
    assert repo.get_study(study.study_id).study.resource_version == old + 2
    with pytest.raises(OptimisticLockError):
        repo.update_study(study.study_id, expected_version=old, updates={"name": "stale"})


def test_attach_arm_run_active_unique_and_attempt_no_increment(tmp_path):
    repo = _repo(tmp_path)
    _, _, _, arms = _create(repo)
    arm = arms[1]
    for i in range(2):
        ver = repo.get_study("STU-T").study.resource_version
        repo.attach_arm_run(StudyArmRun(arm.arm_id, f"r{i}", 1, 1, "primary", "RUNNING", True), expected_study_version=ver)
    runs = repo.get_study("STU-T").arm_runs
    assert len(runs) == 2 and [r.attempt_no for r in runs] == [1, 2]
    assert [r.is_active for r in runs] == [False, True]
    with sqlite3.connect(repo._db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO study_arm_runs (arm_id,run_id,attempt_no,replicate_idx,run_kind,status,is_active,created_at) VALUES (?,?,?,?,?,?,?,?)", (arm.arm_id, "dup", 3, 1, "primary", "RUNNING", 1, "t"))


def test_cross_study_waiver_and_ownership_checks(tmp_path):
    repo = _repo(tmp_path)
    _, _, _, a1 = _create(repo, "STU-A")
    _, _, _, a2 = _create(repo, "STU-B")
    ver = repo.get_study("STU-B").study.resource_version
    waiver = StudyWaiver("W1", "STU-B", a1[1].arm_id, WaiverCode.COMPARABILITY_SUITE_MISMATCH, "r", "human")
    with pytest.raises(ValueError):
        repo.record_waiver(waiver, expected_study_version=ver)
    assert repo.list_waivers("STU-B") == []
    good = StudyWaiver("W2", "STU-B", a2[1].arm_id, WaiverCode.COMPARABILITY_ENV_MISMATCH, "r", "human")
    repo.record_waiver(good, expected_study_version=ver)
    assert repo.get_study("STU-B").study.resource_version == ver + 1
    with pytest.raises(ValueError):
        repo.update_arm("STU-A", a2[1].arm_id, expected_study_version=1, updates={"status": ArmStatus.BLOCKED})


def test_archive_and_delete_protect_run_backed_studies(tmp_path):
    repo = _repo(tmp_path)
    _, _, _, arms = _create(repo)
    _create(repo, "STU-ARCH")
    archived = repo.archive_study("STU-ARCH", expected_study_version=1)
    assert archived.status == StudyStatus.ARCHIVED
    with pytest.raises(ValueError):
        repo.delete_study("STU-ARCH", expected_study_version=archived.resource_version)
    ver = repo.get_study("STU-T").study.resource_version
    repo.archive_study("STU-T", expected_study_version=ver)
    assert repo.get_study("STU-T").study.status == StudyStatus.ARCHIVED
    repo.attach_arm_run(StudyArmRun(arms[1].arm_id, "r1", 1, 1, "primary", "COMPLETED", True), expected_study_version=repo.get_study("STU-T").study.resource_version)
    with pytest.raises(ValueError):
        repo.delete_study("STU-T", expected_study_version=repo.get_study("STU-T").study.resource_version)


def test_lease_release_and_purge_clean_both_tables(tmp_path):
    repo = _repo(tmp_path)
    ex = repo._experiment_repo
    lease = Lease("node-1", "run-1", "ik1", "ctrl", "2099-12-23T00:00:00Z", "2099-12-23T01:00:00Z")
    ex.acquire_lease(lease)
    with sqlite3.connect(repo._db_path) as conn:
        conn.execute("INSERT INTO lease_scopes (scope_id,node_id,service_id,run_id,experiment_id,idempotency_key,holder,owner_name,acquired_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)", ("s1", "node-1", "", "run-1", "e1", "ik1", "ctrl", "ctrl", lease.acquired_at, lease.expires_at))
    assert ex.release_lease("node-1", run_id="run-1") is True
    with sqlite3.connect(repo._db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM lease_scopes").fetchone()[0] == 0
    old = Lease("node-2", "run-2", "ik2", "ctrl", "2099-12-23T00:00:00Z", "2099-12-23T00:30:00Z")
    ex.acquire_lease(old)
    with sqlite3.connect(repo._db_path) as conn:
        conn.execute("INSERT INTO lease_scopes (scope_id,node_id,service_id,run_id,experiment_id,idempotency_key,holder,owner_name,acquired_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)", ("s2", "node-2", "", "run-2", "e1", "ik2", "ctrl", "ctrl", old.acquired_at, old.expires_at))
    assert ex.purge_expired_leases("2099-12-23T01:00:00Z") == 1
    with sqlite3.connect(repo._db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM lease_scopes").fetchone()[0] == 0


def test_acquire_leases_atomic_all_or_nothing(tmp_path):
    repo = _repo(tmp_path)
    ex = repo._experiment_repo
    held = Lease("node-2", "held", "ikh", "other", "2099-12-23T00:00:00Z", "2099-12-23T02:00:00Z")
    ex.acquire_lease(held)
    leases = [
        Lease("node-2", "run-b", "ikb", "ctrl", "2099-12-23T00:10:00Z", "2099-12-23T01:00:00Z"),
        Lease("node-1", "run-a", "ika", "ctrl", "2099-12-23T00:10:00Z", "2099-12-23T01:00:00Z"),
    ]
    with pytest.raises(LeaseConflictError):
        ex.acquire_leases_atomic(leases)
    with sqlite3.connect(repo._db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM leases WHERE node_id='node-1'").fetchone()[0] == 0
        assert conn.execute("SELECT run_id FROM leases WHERE node_id='node-2'").fetchone()[0] == "held"
    ok = [Lease("node-1", "run-a", "ika", "ctrl", "2099-12-23T00:10:00Z", "2099-12-23T01:00:00Z")]
    assert ex.acquire_leases_atomic(ok)[0].run_id == "run-a"


def test_repo_transition_guards_are_atomic_for_arm_track_and_wave(tmp_path):
    repo = _repo(tmp_path)
    study, tracks, waves, arms = _create(repo)
    sid, wid, tid, aid = study.study_id, waves[0].wave_id, tracks[0].track_id, arms[1].arm_id
    with pytest.raises(ValueError):
        repo.update_arm(sid, aid, expected_study_version=1, updates={"status": ArmStatus.PREFLIGHT})
    assert repo.get_study(sid).study.resource_version == 1
    done = repo.update_track(sid, tid, expected_study_version=1, updates={"status": TrackStatus.COMPLETED})
    assert done.status == TrackStatus.COMPLETED
    with pytest.raises(ValueError):
        repo.update_track(sid, tid, expected_study_version=2, updates={"status": TrackStatus.RUNNING})
    assert repo.get_study(sid).study.resource_version == 2
    with pytest.raises(ValueError):
        repo.update_wave(sid, wid, expected_study_version=2, updates={"status": WaveStatus.COMPLETED})
    proposed = repo.update_wave(sid, wid, expected_study_version=2, updates={"status": WaveStatus.PROPOSED})
    assert proposed.status == WaveStatus.PROPOSED
    with pytest.raises(ValueError):
        repo.update_wave(sid, wid, expected_study_version=3, updates={"status": WaveStatus.DRAFT})
    with pytest.raises(ValueError):
        repo.update_arm(sid, aid, expected_study_version=3, updates={"status": ArmStatus.EXECUTING})
    switched = repo.update_arm(sid, aid, expected_study_version=3, updates={"status": ArmStatus.SWITCHING})
    assert switched.status == ArmStatus.SWITCHING
    with pytest.raises(ValueError):
        repo.update_arm(sid, aid, expected_study_version=4, updates={"status": ArmStatus.EXECUTING})
    preflight = repo.update_arm(sid, aid, expected_study_version=4, updates={"status": ArmStatus.PREFLIGHT})
    assert preflight.status == ArmStatus.PREFLIGHT
    assert repo.get_study(sid).study.resource_version == 5
