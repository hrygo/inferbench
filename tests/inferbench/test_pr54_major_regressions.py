"""Focused regressions for PR 54 Major findings fixed alongside the blocker set."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inferbench.adapters.ledger.study_adoption import (
    build_study_adoption_document,
    clear_study_publication_receipts,
    publish_study_adoption,
    publish_study_rollback,
)
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.application.study_orchestrator import StudyOrchestrator
from inferbench.application.study_service import parse_study_spec
from inferbench.domain.models import Lease
from inferbench.domain.study import StudyArmRun
from inferbench.interfaces.cli.cmd_study import _parse_run_label
from inferbench.interfaces.cli.study_yaml import load_yaml
from inferbench.ports.errors import LeaseConflictError, OptimisticLockError


def _repo(tmp_path: Path) -> StudySqliteRepo:
    return StudySqliteRepo(SqliteExperimentRepo(tmp_path / "major.db"))


def _create(repo: StudySqliteRepo, study_id: str = "STU-T"):
    spec = {"study_id": study_id, "name": study_id, "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}]}]}
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    return study, tracks, waves, arms


def test_study_repo_blocks_state_bypass_and_fences_mutations(tmp_path):
    repo = _repo(tmp_path)
    _, _, _, arms = _create(repo, "STU-A")
    _, _, _, other = _create(repo, "STU-B")
    with pytest.raises(ValueError):
        repo.update_study("STU-A", expected_version=1, updates={"status": "RUNNING"})
    with pytest.raises(ValueError):
        repo.update_arm("STU-A", arms[1].arm_id, expected_study_version=1, updates={"parent_arm_id": other[1].arm_id})
    before = repo.get_study("STU-A").study.resource_version
    assert repo.finish_s4_runs("STU-A", "COMPLETED", expected_study_version=before) == 0
    assert repo.get_study("STU-A").study.resource_version == before
    repo.attach_arm_run(StudyArmRun(arms[1].arm_id, "run-a", 1, 1, "primary", "RUNNING", True), expected_study_version=before)
    current = repo.get_study("STU-A").study.resource_version
    with pytest.raises(OptimisticLockError):
        repo.cancel_active_arm_runs("STU-A", expected_study_version=current - 1)
    assert repo.cancel_active_arm_runs("STU-A", expected_study_version=current)
    after = repo.get_study("STU-A").study.resource_version
    assert after == current + 1
    with pytest.raises(OptimisticLockError):
        repo.cancel_active_arm_runs("STU-A", expected_study_version=current)
    _, *_ = _create(repo, "STU-DEL")
    repo.delete_study("STU-DEL", expected_study_version=1)
    with pytest.raises(KeyError):
        repo.get_study("STU-DEL")


def test_lease_uses_server_now_and_timezone_aware_ordering(tmp_path):
    repo = _repo(tmp_path)
    ex = repo._experiment_repo
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(minutes=5)).isoformat()
    held = Lease("node-1", "held", "ik-held", "other", (now - timedelta(minutes=1)).isoformat(), expires)
    ex.acquire_lease(held)
    competing = Lease("node-1", "mine", "ik-mine", "ctrl", (now + timedelta(hours=1)).isoformat(), (now + timedelta(hours=2)).isoformat())
    with pytest.raises(LeaseConflictError):
        ex.acquire_lease(competing)
    assert ex.get_lease("node-1").run_id == "held"
    assert ex.purge_expired_leases((now - timedelta(seconds=1)).isoformat()) == 0


def test_gate_secret_survives_orchestrator_instance_restart(tmp_path):
    repo = _repo(tmp_path)
    first = StudyOrchestrator(repo)
    token = first.mint_gate_token("STU-T", "ARM-1", "fingerprint", now=1000, ttl_sec=60)
    assert StudyOrchestrator(repo).verify_gate_token(token.token, study_id="STU-T", arm_id="ARM-1", stored_hash=token.token_hash, expected_fingerprint_hash="fingerprint", now=1001)


def _sealed_study(name="Study"):
    return {"study_id": "STU-PUB", "name": name, "publication_status": "SEALED", "s4_verification_status": "PASSED", "sealed_summary_sha256": "a" * 64}


def test_adoption_receipts_are_durable_and_rollback_fails_closed(tmp_path):
    db = tmp_path / "receipts.sqlite3"
    clear_study_publication_receipts(db)
    keys = []
    def transport(document, key):
        keys.append(key)
        return 200, {"ok": True, "authorization": "Bearer secret-value", "echo": "sk-" + "a" * 24}
    digest = "a" * 64
    first = publish_study_adoption(_sealed_study(), digest, "same-key", transport=transport, receipt_db_path=db)
    replay = publish_study_adoption(_sealed_study(), digest, "same-key", transport=transport, receipt_db_path=db)
    assert first.ok and replay.ok and replay.short_circuited and len(keys) == 1
    assert replay.response is not None and "authorization" not in replay.response and "sk-" not in replay.response["echo"]
    with pytest.raises(ValueError):
        publish_study_adoption(_sealed_study("Different"), "b" * 64, "same-key", transport=transport, receipt_db_path=db)
    failed = publish_study_rollback(_sealed_study(), "rollback-key", receipt_db_path=db)
    assert not failed.ok and failed.status == "FAILED" and failed.http_status == 0 and not failed.short_circuited
    with pytest.raises(ValueError):
        build_study_adoption_document({"study_id": "STU-PUB", "name": "/Users/private/secret"}, digest, "path-key")


def test_study_yaml_and_cli_label_keep_quoted_hashes_and_dash_keys():
    parsed = load_yaml('name: "alpha # beta" # trailing\n-key: "-value"\nitems:\n  - "one # two"\n')
    assert parsed == {"name": "alpha # beta", "-key": "-value", "items": ["one # two"]}
    assert _parse_run_label("run:with:colon", "fallback") == ("run", "with:colon")


def test_non_admin_cannot_mutate_other_owners_study(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    pytest.importorskip("httpx")
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="admin-token")
    issued = svc.create_user(name="operator")
    admin_headers = {"Authorization": "Bearer admin-token"}
    headers = {"Authorization": f"Bearer {issued['token']}"}
    client = TestClient(create_control_fastapi_app(svc))
    assert client.get("/v1/studies", headers=headers).status_code == 200
    created_by_admin = client.post("/v1/studies", headers=admin_headers, json={"name": "admin-study"})
    assert created_by_admin.status_code == 201
    admin_body = created_by_admin.json()
    admin_study_id = admin_body["study"]["study_id"]
    if_match = str(admin_body.get("resource_version", 1))
    blocked = client.patch(
        f"/v1/studies/{admin_study_id}",
        headers={**headers, "If-Match": if_match},
        json={"name": "hijack"},
    )
    assert blocked.status_code == 403
    own = client.post("/v1/studies", headers=headers, json={"name": "own-study"})
    assert own.status_code == 201
