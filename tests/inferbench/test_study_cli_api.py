"""Contract tests for Study CLI and REST route semantics."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path

import pytest


def test_every_study_contract_tool_is_http_only():
    from inferbench.interfaces.cli.main import build_parser

    root = Path(__file__).resolve().parents[2]
    contract = json.loads((root / "inferbench/interfaces/dsh_skills/tool_contract.json").read_text(encoding="utf-8"))
    top_choices = next(
        a.choices for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    assert "api" not in top_choices
    study_tools = [t for t in contract["tools"] if t["path"].startswith("/v1/studies")]
    assert len(study_tools) == 22
    assert any(t["path"] == "/v1/scoring-presets" for t in contract["tools"])
    for tool in study_tools:
        assert "cli_subcommand" not in tool, tool["name"]


def test_local_study_cli_create_list_show_and_scorecard(tmp_path, capsys):
    from inferbench.interfaces.cli.main import build_parser

    spec = {
        "study_id": "STU-CLI", "name": "cli", "suite_spec": {"atoms": ["a"]},
        "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
        ]}]}],
    }
    spec_file = tmp_path / "study.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    state = tmp_path / "state"
    parser = build_parser()
    args = parser.parse_args(["study", "create", "-f", str(spec_file), "--validate", "--state-dir", str(state)])
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = args.func(args)
    created = json.loads(out.getvalue())
    assert rc == 0 and created["resource_version"] == 1 and created["study"]["status"] == "DRAFT"
    args = parser.parse_args(["study", "list", "--state-dir", str(state)])
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = args.func(args)
    assert rc == 0 and json.loads(out.getvalue())["count"] == 1
    args = parser.parse_args(["study", "show", "--study", "STU-CLI", "--state-dir", str(state)])
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = args.func(args)
    assert rc == 0 and json.loads(out.getvalue())["study"]["study_id"] == "STU-CLI"
    html_file = tmp_path / "scorecard.html"
    args = parser.parse_args(["study", "scorecard", "--study", "STU-CLI", "--format", "html", "--out", str(html_file), "--state-dir", str(state)])
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = args.func(args)
    assert rc == 0 and html_file.is_file() and "<svg" in html_file.read_text(encoding="utf-8")


def _rest_client(tmp_path):
    from fastapi.testclient import TestClient

    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok")
    return svc, TestClient(create_control_fastapi_app(svc))


def _spec_data(study_id="STU-REST", spawn_rules=None):
    wave = {"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}
    if spawn_rules is not None:
        wave["spawn_rules"] = spawn_rules
    return {"study_id": study_id, "name": "rest", "suite_spec": {"atoms": ["a"]},
            "tracks": [{"name": "T", "waves": [wave]}]}


def test_rest_create_validate_errors_and_stale_confirm(tmp_path):
    svc, client = _rest_client(tmp_path)
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    r = client.post("/v1/studies", headers=h, json=_spec_data())
    assert r.status_code == 201 and r.json()["resource_version"] == 1
    r = client.post("/v1/studies/STU-REST/validate", headers=h)
    assert r.status_code == 200 and r.json()["valid"] is True
    r = client.get("/v1/studies/STU-REST", headers=h)
    assert r.status_code == 200 and len(r.json()["arms"]) == 2 and r.json()["resource_version"] == 1
    r = client.post("/v1/studies/STU-REST/confirm", headers={**h, "If-Match": "99"}, json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "LEASE_CONFLICT"
    r = client.post("/v1/studies/STU-REST/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck"}, json={})
    assert r.status_code == 202 and r.json()["job_id"].startswith("STJ-")
    r = client.post("/v1/studies/STU-REST/confirm", headers={**h, "If-Match": "99"}, json={})
    assert r.status_code == 409
    bad = _spec_data("STU-BAD", spawn_rules=[{"when": {"all": []}, "propose_arms": []}])
    r = client.post("/v1/studies", headers=h, json={**bad, "validate": True})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "UNSAFE_SPAWN_RULE"
    assert r.json()["detail"]["layer"] == "validation"
    r = client.post("/v1/studies/STU-NOPE/validate", headers=h)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "NOT_FOUND"


def test_rest_resume_token_scorecard_axes_and_trace(tmp_path):
    svc, client = _rest_client(tmp_path)
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    assert client.post("/v1/studies", headers=h, json=_spec_data()).status_code == 201
    submitted = client.post("/v1/studies/STU-REST/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck"}, json={})
    assert submitted.status_code == 202 and submitted.json()["status"] == "queued"
    confirmed = client.get(f"/v1/jobs/{submitted.json()['job_id']}/wait", headers=h)
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "completed"
    arm = next(a for a in svc.study_repo.get_study("STU-REST").arms if a.label == "B0")
    wait = svc.study_orchestrator.wait_at_arm_gate("STU-REST", arm.arm_id, expected_version=3, fingerprint_hash="fp")
    ver = wait["resource_version"]
    r = client.post("/v1/studies/STU-REST/resume?token=forged", headers={**h, "If-Match": str(ver), "Idempotency-Key": "bad"}, json={})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "FORBIDDEN"
    r = client.post("/v1/studies/STU-REST/resume", headers={**h, "If-Match": str(ver), "Idempotency-Key": "ok"}, json={"token": wait["gate_token"]})
    assert r.status_code == 202 and r.json()["job_id"]
    completed = client.get(f"/v1/jobs/{r.json()['job_id']}/wait", headers=h)
    assert completed.status_code == 200 and completed.json()["result"]["status"] == "RUNNING"
    r = client.get("/v1/studies/STU-REST/scorecard", headers=h, params={"pareto_axes": "goodput_tok_s_per_gpu:maximize,s2b_tpot_p95_ms:minimize"})
    assert r.status_code == 200 and len(r.json()["pareto_views"][0]["axes"]) == 2
    r = client.get("/v1/studies/STU-REST/arms/B0/trace", headers=h)
    assert r.status_code == 200 and r.json()["arm"]["label"] == "B0" and r.json()["forbidden_bodies_omitted"] is True
    current = str(svc.study_repo.get_study("STU-REST").study.resource_version)
    r = client.post("/v1/studies/STU-REST/waivers", headers={**h, "If-Match": current}, json={"waiver_code": "BAD"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "VALIDATION"


def _full_summary(**overrides):
    data = {
        "engine": "httpx", "profile": "ab", "load_mode": "remote", "model": "m", "concurrency": 4,
        "total_requests": 100, "ok_count": 100, "error_count": 0, "wall_sec": 10.0,
        "ttft_p50_ms": 80.0, "ttft_p95_ms": 100.0, "tpot_p95_ms": 20.0, "agg_output_tps": 500.0,
        "s2b_tpot_p95_ms": 20.0,
        "s2b_hot_cache_hit_rate": 0.95, "s3_short_ttft_p95_regression_pct": 0.0,
        "hbm_peak_pct": 50.0, "ram_peak_pct": 50.0, "retracted_delta": 0, "ttft_gt_120s_count": 0,
        "empty_content_count": 0, "tag_leak_count": 0, "semantic_scope": "full", "telemetry_level": "per_request",
        "suite_checksum": "a" * 64, "hardware_class_fingerprint": "h1", "node_identity": "n1",
    }
    data.update(overrides)
    return data


def test_inline_backfill_create_marks_arms_completed_and_preserves_comparability(tmp_path):
    svc, _client = _rest_client(tmp_path)
    spec = {"study_id": "STU-BF", "name": "bf", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control", "backfill_run_id": "r1"},
        {"label": "B0", "role": "challenger", "backfill_run_id": "r2"},
    ]}]}]}
    old = {"engine": "httpx", "profile": "ab", "agg_output_tps": 500.0}
    out = svc.study_service.create({**spec, "run_summaries": {"A0": _full_summary(), "B0": _full_summary(agg_output_tps=600.0)}})
    assert out["resource_version"] == 5 and len(out["arm_runs"]) == 2
    assert {a["status"] for a in out["arms"]} == {"COMPLETED"}
    assert next(a for a in out["arms"] if a["label"] == "B0")["verdict_detail"]["comparability"] == "MATCH"
    unknown = svc.study_service.create({
        **{**spec, "study_id": "STU-BF2", "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control", "backfill_run_id": "r1-bf2"},
            {"label": "B0", "role": "challenger", "backfill_run_id": "r2-bf2"},
        ]}]}], "run_summaries": {"A0": old, "B0": {**old, "agg_output_tps": 600.0}}},
        "name": "bf2",
    })
    b0 = next(a for a in unknown["arms"] if a["label"] == "B0")
    assert b0["status"] == "COMPLETED" and b0["verdict"] == "INCOMPARABLE"
    assert b0["verdict_detail"]["comparability"] == "UNKNOWN_LEGACY"


def test_aggregate_returns_bundle_shape_completed_arms_and_preserves_unknown_legacy(tmp_path):
    svc, _client = _rest_client(tmp_path)
    out = svc.study_service.aggregate({"name": "x", "arms": [
        {"run_id": "r1", "label": "A0", "role": "control"},
        {"run_id": "r2", "label": "B0", "role": "challenger"},
    ], "run_summaries": {"A0": _full_summary(), "B0": _full_summary(agg_output_tps=600.0)}})
    assert out["study"]["status"] == "COMPLETED" and out["study"]["study_id"].startswith("STU-")
    assert out["resource_version"] == out["study"]["resource_version"] == 8
    assert {a["status"] for a in out["arms"]} == {"COMPLETED"}
    assert [r["comparability"] for r in out["scorecard"]["rows"]] == ["MATCH", "MISMATCH"]
    unknown = svc.study_service.aggregate({"name": "u", "arms": [
        {"run_id": "r3", "label": "A0", "role": "control"},
        {"run_id": "r4", "label": "B0", "role": "challenger"},
    ], "run_summaries": {"A0": {"agg_output_tps": 500.0}, "B0": {"agg_output_tps": 600.0}}})
    b0 = next(a for a in unknown["arms"] if a["label"] == "B0")
    assert b0["status"] == "COMPLETED" and b0["verdict"] == "INCOMPARABLE"
    assert b0["verdict_detail"]["comparability"] == "UNKNOWN_LEGACY"
    row = next(r for r in unknown["scorecard"]["rows"] if r["label"] == "B0")
    assert row["comparability"] == "UNKNOWN_LEGACY" and row["auto_promotable"] is False


def test_aggregate_scorecard_replay_keeps_replicates_and_saved_verdicts(tmp_path):
    from inferbench.domain.study import StudySuiteSpec

    svc, client = _rest_client(tmp_path)
    checksum = StudySuiteSpec(atoms=("a",), replicates=5).suite_checksum

    def replicates(goodput: float, tpot: float) -> list[dict[str, object]]:
        return [
            _full_summary(
                suite_checksum=checksum,
                total_allocated_gpus=1,
                agg_output_tps=goodput + delta,
                tpot_p95_ms=round(tpot + idx * 0.1, 3),
                s2b_tpot_p95_ms=round(tpot + idx * 0.1, 3),
            )
            for idx, delta in enumerate((-4.0, -2.0, 0.0, 2.0, 4.0))
        ]

    a0_reps, b0_reps = replicates(500.0, 20.0), replicates(620.0, 14.0)
    aggregated = svc.study_service.aggregate({
        "name": "replay",
        "suite_spec": {"atoms": ["a"], "replicates": 5},
        "arms": [
            {"run_id": "r-a0", "label": "A0", "role": "control"},
            {"run_id": "r-b0", "label": "B0", "role": "challenger"},
        ],
        "run_summaries": {"r-a0": a0_reps, "r-b0": b0_reps},
    })
    saved_card = aggregated["scorecard"]
    assert saved_card["final_verdict"] == "SINGLE_WINNER"
    assert saved_card["ci_status"] == "available"
    assert [(row["replicas"], row["verdict"]) for row in saved_card["rows"]] == [
        (5, "PASS_GREEN"),
        (5, "PASS_GREEN"),
    ]
    assert next(row for row in saved_card["rows"] if row["label"] == "B0")["stat_status"] == "SEPARATED"
    assert {arm["verdict"] for arm in aggregated["arms"]} == {"PASS_GREEN"}
    assert all(len(arm["verdict_detail"]["summaries"]) == 5 for arm in aggregated["arms"])

    response = client.get(
        f"/v1/studies/{aggregated['study']['study_id']}/scorecard",
        headers={"X-Cluster-Token": "tok"},
    )
    assert response.status_code == 200
    replay = response.json()
    assert replay["final_verdict"] == saved_card["final_verdict"]
    assert replay["ci_status"] == saved_card["ci_status"]
    for saved_row, replay_row in zip(saved_card["rows"], replay["rows"], strict=True):
        assert replay_row["replicas"] == saved_row["replicas"] == 5
        assert replay_row["verdict"] == saved_row["verdict"] == "PASS_GREEN"
        assert replay_row["stat_status"] == saved_row["stat_status"]
        assert replay_row["ci_status"] == saved_row["ci_status"] == "available"
        assert replay_row["metrics"] == saved_row["metrics"]

    selected = svc.study_service.select_winner(
        aggregated["study"]["study_id"],
        "exploration",
        winner_arm_refs=["B0"],
        expected_version=aggregated["resource_version"],
        reason="statistically separated winner",
    )
    assert selected["study"]["final_verdict_type"] == "SINGLE_WINNER"

    labeled = svc.study_service.aggregate({
        "name": "replay-by-label",
        "suite_spec": {"atoms": ["a"], "replicates": 5},
        "arms": [
            {"run_id": "r-a1", "label": "A0", "role": "control", "summary": a0_reps[0]},
            {"run_id": "r-b1", "label": "B0", "role": "challenger", "summary": b0_reps[0]},
        ],
        "run_summaries": {"A0": a0_reps, "B0": b0_reps},
    })
    assert {arm["verdict"] for arm in labeled["arms"]} == {"PASS_GREEN"}
    assert all(len(arm["verdict_detail"]["summaries"]) == 5 for arm in labeled["arms"])
    assert [row["replicas"] for row in labeled["scorecard"]["rows"]] == [5, 5]

    empty_override = svc.study_service.aggregate({
        "name": "empty-override-fallback",
        "suite_spec": {"atoms": ["a"], "replicates": 1},
        "arms": [
            {"run_id": "r-a2", "label": "A0", "role": "control", "summary": a0_reps[0]},
            {"run_id": "r-b2", "label": "B0", "role": "challenger", "summary": b0_reps[0]},
        ],
        "run_summaries": {"A0": [], "B0": None},
    })
    assert all(len(arm["verdict_detail"]["summaries"]) == 1 for arm in empty_override["arms"])
    assert [row["replicas"] for row in empty_override["scorecard"]["rows"]] == [1, 1]

    backfilled = svc.study_service.create({
        "study_id": "STU-BF-REPLAY",
        "name": "backfill-replay",
        "suite_spec": {"atoms": ["a"], "replicates": 5},
        "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control", "backfill_run_id": "bf-r-a0"},
            {"label": "B0", "role": "challenger", "backfill_run_id": "bf-r-b0"},
        ]}]}],
        "run_summaries": {"bf-r-a0": a0_reps, "bf-r-b0": b0_reps},
    })
    assert all(len(arm["verdict_detail"]["summaries"]) == 5 for arm in backfilled["arms"])
    bf_resp = client.get("/v1/studies/STU-BF-REPLAY/scorecard", headers={"X-Cluster-Token": "tok"})
    assert bf_resp.status_code == 200
    bf_card = bf_resp.json()
    assert bf_card["final_verdict"] == "SINGLE_WINNER"
    assert [(row["replicas"], row["verdict"]) for row in bf_card["rows"]] == [
        (5, "PASS_GREEN"),
        (5, "PASS_GREEN"),
    ]



def test_select_winner_and_finals_return_study_payloads_and_enforce_expected_version(tmp_path):
    from inferbench.domain.study import ArmStatus, ArmVerdict
    from inferbench.ports.errors import OptimisticLockError

    svc, _client = _rest_client(tmp_path)
    spec = {"study_id": "STU-WIN", "name": "win", "suite_spec": {"atoms": ["a"]}, "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
        {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
    ]}]}]}
    created = svc.study_service.create(spec)
    b0 = next(a for a in created["arms"] if a["label"] == "B0")
    svc.study_repo.update_arm("STU-WIN", b0["arm_id"], expected_study_version=1, updates={
        "status": ArmStatus.COMPLETED,
        "verdict": ArmVerdict.PASS_GREEN,
        "verdict_detail": {"metrics": {"goodput_tok_s_per_gpu": 600.0}, "scorecard": {"auto_promotable": True, "comparability": "MATCH"}},
    })
    selected = svc.study_service.select_winner("STU-WIN", "T", winner_arm_refs=["B0"], expected_version=2)
    assert selected["resource_version"] == 4 and selected["study"]["status"] == "DRAFT"
    assert selected["track"]["winner_arm_id"] == b0["arm_id"]
    finals = svc.study_service.assemble_finals("STU-WIN", expected_version=4)
    assert finals["resource_version"] == 6 and finals["study"]["study_id"] == "STU-WIN"
    assert finals["arms"][0]["parent_arm_id"] == b0["arm_id"]
    with pytest.raises(OptimisticLockError):
        svc.study_service.assemble_finals("STU-WIN", expected_version=4)
    repeat = svc.study_service.assemble_finals("STU-WIN", expected_version=6)
    assert repeat["resource_version"] == 6 and len(repeat["arms"]) == 1


def test_control_wave_events_use_event_type_and_redact_gate_tokens(tmp_path):
    svc, _client = _rest_client(tmp_path)
    captured = []
    svc._event_hub.publish = lambda payload: captured.append(payload)
    svc.wave_promoter._emit("study.wave_proposed", {"study_id": "S", "resource_version": 1})
    assert captured[-1]["event_type"] == "study.wave_proposed" and "type" not in captured[-1]
    svc._publish_event({
        "event_type": "study.waiting_gate",
        "gate_token": "v1.secret.sig",
        "suggested_command": "inferbench study resume --token v1.secret.sig",
        "nested": {"gate_token": "v1.other.sig", "safe": "ok"},
    })
    safe = captured[-1]
    assert "gate_token" not in safe and "gate_token" not in safe["nested"]
    assert "v1.secret.sig" not in json.dumps(safe) and "v1.other.sig" not in json.dumps(safe)
    assert "--token <gate_token>" in safe["suggested_command"] and safe["nested"]["safe"] == "ok"


def test_rest_promote_failure_is_structured_non_2xx_and_success_requires_ok(tmp_path):
    from inferbench.application.study_service import parse_study_spec

    svc, client = _rest_client(tmp_path)
    spec = {**_spec_data("STU-PUB"), "status": "COMPLETED"}
    study, tracks, waves, arms = parse_study_spec(spec)
    svc.study_repo.create_study(study, tracks, waves, arms)
    calls = {"ok": False}

    def publisher(study, sha, key):
        return {"ok": calls["ok"], "error": "" if calls["ok"] else "portal unavailable", "http_status": 500}

    svc.study_publication.publisher = publisher
    h = {"X-Cluster-Token": "tok", "X-Actor": "human", "If-Match": "1", "Idempotency-Key": "pub-fail"}
    failed = client.post("/v1/studies/STU-PUB/promote", headers=h, json={"phase": "all"})
    assert failed.status_code == 502
    detail = failed.json()["detail"]
    assert detail["code"] == "STUDY_PUBLICATION_FAILED" and detail["layer"] == "execution"
    cur = svc.study_repo.get_study("STU-PUB").study
    assert cur.publication_status.value == "FAILED" and cur.status.value == "COMPLETED"
    calls["ok"] = True
    retry = client.post(
        "/v1/studies/STU-PUB/promote",
        headers={**h, "If-Match": str(cur.resource_version), "Idempotency-Key": "pub-retry"},
        json={"phase": "publish"},
    )
    assert retry.status_code == 200 and retry.json()["ok"] is True
    replay = client.post(
        "/v1/studies/STU-PUB/promote",
        headers={**h, "If-Match": str(retry.json()["resource_version"]), "Idempotency-Key": "pub-retry"},
        json={"phase": "all"},
    )
    assert replay.status_code == 200 and replay.json()["ok"] is True and replay.json()["idempotent"] is True


def test_study_and_service_sync_multiuser_permissions(tmp_path):
    from fastapi.testclient import TestClient

    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    svc = ControlPlaneService(
        state_dir=tmp_path,
        cluster_token="admin-tok",
        user_tokens={"alice-tok": "alice", "bob-tok": "bob"},
    )
    client = TestClient(create_control_fastapi_app(svc))
    h_admin = {"X-Cluster-Token": "admin-tok", "X-Actor": "human"}
    h_alice = {"X-Cluster-Token": "alice-tok", "X-Actor": "human"}
    h_bob = {"X-Cluster-Token": "bob-tok", "X-Actor": "human"}

    # Regular users can trigger topology->service sync, while manual service CRUD/rediscover stay admin-only.
    r_sync = client.post("/v1/services/sync", headers=h_alice)
    assert r_sync.status_code == 200
    assert client.post("/v1/services", headers=h_alice, json={"service_id": "svc_denied"}).status_code == 403
    assert client.patch("/v1/services/svc_denied", headers=h_alice, json={"name": "x"}).status_code == 403
    assert client.delete("/v1/services/svc_denied", headers=h_alice).status_code == 403
    assert client.post("/v1/services/svc_denied/rediscover", headers=h_alice).status_code == 403

    # Regular user can aggregate historical runs into a Study and receive the official scorecard.
    r_agg = client.post(
        "/v1/studies/aggregate",
        headers=h_alice,
        json={
            "study_id": "STU-ALICE-AGG",
            "name": "alice-agg",
            "owner_name": "bob",
            "status": "PROMOTED",
            "arms": [
                {"run_id": "r1", "label": "A0", "role": "control"},
                {"run_id": "r2", "label": "B0", "role": "challenger"},
            ],
            "run_summaries": {"A0": _full_summary(), "B0": _full_summary(agg_output_tps=620.0)},
        },
    )
    assert r_agg.status_code == 201
    agg_body = r_agg.json()
    assert agg_body["study"]["owner_name"] == "alice"
    assert agg_body["scorecard"]["rows"]

    # Owner (alice) can create and mutate her own Study, including promote and rollback.
    # Spoofed owner_name in request body (top-level or nested under spec) is ignored in favor of caller identity.
    r_create = client.post(
        "/v1/studies?validate=true",
        headers=h_alice,
        json={**_spec_data("STU-ALICE"), "owner_name": "bob"},
    )
    assert r_create.status_code == 201
    assert r_create.json()["study"]["owner_name"] == "alice"
    r_spoof_status = client.post(
        "/v1/studies",
        headers=h_alice,
        json={**_spec_data("STU-SPOOF-STATUS"), "status": "COMPLETED"},
    )
    assert r_spoof_status.status_code == 400
    r_spoof_patch_owner = client.patch(
        "/v1/studies/STU-ALICE",
        headers={**h_alice, "If-Match": "1"},
        json={"owner_name": "bob"},
    )
    assert r_spoof_patch_owner.status_code == 403
    assert r_spoof_patch_owner.json()["detail"]["code"] == "FORBIDDEN"
    r_patch = client.patch(
        "/v1/studies/STU-ALICE",
        headers={**h_alice, "If-Match": "1"},
        json={"description": "updated by owner"},
    )
    assert r_patch.status_code == 200 and r_patch.json()["resource_version"] == 2

    # Another regular user (bob) has read-only access to alice's Study and gets 403 on all mutations.
    assert client.get("/v1/studies/STU-ALICE", headers=h_bob).status_code == 200
    assert client.post("/v1/studies/STU-ALICE/validate", headers=h_bob).status_code == 200
    assert client.get("/v1/studies/STU-ALICE/scorecard", headers=h_bob).status_code == 200
    assert client.get("/v1/studies/STU-ALICE/arms/A0/trace", headers=h_bob).status_code == 200

    bob_headers = {**h_bob, "If-Match": "2", "Idempotency-Key": "bob-denied"}
    forbidden_calls = [
        ("PATCH", "/v1/studies/STU-ALICE", {"description": "hijack"}),
        ("POST", "/v1/studies/STU-ALICE/arms/A0/preflight", {"dry_run": True}),
        ("POST", "/v1/studies/STU-ALICE/confirm", {}),
        ("POST", "/v1/studies/STU-ALICE/resume", {"token": "t"}),
        ("POST", "/v1/studies/STU-ALICE/arms/A0/retry", None),
        ("POST", "/v1/studies/STU-ALICE/arms/A0/skip", {"reason": "x"}),
        ("POST", "/v1/studies/STU-ALICE/abort", {"reason": "x"}),
        ("POST", "/v1/studies/STU-ALICE/waivers", {"waiver_code": "COMPARABILITY_SUITE_MISMATCH", "reason": "x"}),
        ("POST", "/v1/studies/STU-ALICE/tracks/T/select-winner", {"winner_arm_refs": ["B0"]}),
        ("POST", "/v1/studies/STU-ALICE/finals", None),
        ("POST", "/v1/studies/STU-ALICE/s4", {"arm_ref": "B0"}),
        ("POST", "/v1/studies/STU-ALICE/promote", {"phase": "seal"}),
        ("POST", "/v1/studies/STU-ALICE/rollback", {"reason": "x"}),
    ]
    for method, path, payload in forbidden_calls:
        resp = client.request(method, path, headers=bob_headers, json=payload)
        assert resp.status_code == 403, f"Expected 403 for bob on {method} {path}, got {resp.status_code}: {resp.text}"
        assert resp.json()["detail"]["code"] == "FORBIDDEN"

    # Owner (alice) can promote and rollback her completed aggregated Study.
    svc.study_publication.publisher = lambda *args, **kwargs: {"ok": True, "status": "published"}
    svc.study_publication.rollback_publisher = lambda *args, **kwargs: {"ok": True, "status": "rolled_back"}
    agg_ver = str(agg_body["resource_version"])
    r_promote = client.post(
        "/v1/studies/STU-ALICE-AGG/promote",
        headers={**h_alice, "If-Match": agg_ver, "Idempotency-Key": "alice-pub"},
        json={"phase": "all", "rollback_baseline_arm_ref": "A0"},
    )
    assert r_promote.status_code == 200 and r_promote.json()["ok"] is True
    r_rollback = client.post(
        "/v1/studies/STU-ALICE-AGG/rollback",
        headers={**h_alice, "If-Match": str(r_promote.json()["resource_version"]), "Idempotency-Key": "alice-rb"},
        json={"reason": "revert"},
    )
    assert r_rollback.status_code == 200

    # Admin can still mutate any user's Study.
    r_admin_abort = client.post(
        "/v1/studies/STU-ALICE/abort",
        headers={**h_admin, "If-Match": "2"},
        json={"reason": "admin cleanup"},
    )
    assert r_admin_abort.status_code == 200


def test_experiments_include_latest_run_and_validation_error_is_formatted(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from inferbench.domain.models import (
        Experiment,
        ExperimentPlan,
        ExperimentStatus,
        LoadGenEngine,
        LoadMode,
        Run,
        StageSpec,
    )
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok")
    client = TestClient(create_control_fastapi_app(svc))
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}

    exp = Experiment(experiment_id="exp-agg-1", name="agg-src", status=ExperimentStatus.COMPLETED)
    plan = ExperimentPlan(
        plan_id="plan-agg-1",
        experiment_id="exp-agg-1",
        plan_version=1,
        stages=(StageSpec(seq_no=1, stage_name="smoke", node_id="node-1", profile="baseline_smoke", model="DeepSeek-V4-Flash"),),
        estimated_duration_sec=10,
        checksum_sha256="abc",
        created_at="2026-12-28T00:00:00+00:00",
    )
    svc.repo.create_experiment(exp, plan)
    svc.repo.create_run(
        Run(
            run_id="run-agg-1",
            experiment_id="exp-agg-1",
            plan_id="plan-agg-1",
            idempotency_key="ik-agg-1",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            status=ExperimentStatus.COMPLETED,
            started_at="2026-12-28T00:01:00+00:00",
        )
    )
    svc.repo.finish_run(
        "run-agg-1",
        status=ExperimentStatus.COMPLETED,
        summary={"model": "DeepSeek-V4-Flash", "overall_verdict": "PASS"},
        ended_at="2026-12-28T00:02:00+00:00",
    )
    exps = client.get("/v1/experiments", headers=h)
    assert exps.status_code == 200
    row = next(x for x in exps.json() if x["experiment_id"] == "exp-agg-1")
    assert row["latest_run_id"] == "run-agg-1"
    assert row["model"] == "DeepSeek-V4-Flash"
    assert row["overall_verdict"] == "PASS"

    # Singular kind=export works (U-04) and catalog atoms endpoint is 200 OK
    assert client.get("/v1/mirrors?kind=export&limit=10", headers=h).status_code == 200
    assert client.get("/v1/catalog/atoms", headers=h).status_code == 200

    # Validation error produces formatted Chinese message without raw Python dict repr (D-10)
    bad = client.post(
        "/v1/studies",
        headers=h,
        json={
            "name": "bad-same-svc",
            "topology_mode": "two_arm_ab",
            "validate": True,
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-dup"},
                {"label": "B0", "role": "challenger", "service_id": "svc-dup"},
            ]}]}],
        },
    )
    assert bad.status_code == 400
    detail = bad.json()["detail"]
    assert "[{'severity':" not in detail["message"]
    assert "方案校验未通过：" in detail["message"]
    assert "IDENTICAL_SAME_SERVICE_ARMS" in detail["message"]
    assert "请检查对照方案配置" in detail["hint"]
