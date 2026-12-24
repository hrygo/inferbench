"""Contract tests for Study CLI, `inferbench api` parity and REST route semantics."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _api_subchoices(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and "api" in action.choices:
            api_parser = action.choices["api"]
            for sub in api_parser._actions:
                if isinstance(sub, argparse._SubParsersAction):
                    return sub.choices
    raise AssertionError("api subparser missing")


def test_every_study_contract_tool_has_api_subcommand():
    from inferbench.interfaces.cli.main import build_parser

    root = Path(__file__).resolve().parents[2]
    contract = json.loads((root / "inferbench/interfaces/dsh_skills/tool_contract.json").read_text(encoding="utf-8"))
    choices = _api_subchoices(build_parser())
    study_tools = [t for t in contract["tools"] if t["cli_subcommand"].startswith("study") or t["cli_subcommand"] == "studies"]
    assert len(study_tools) == 21
    for tool in study_tools:
        assert tool["path"].startswith("/v1/studies")
        assert tool["cli_subcommand"] in choices, tool["name"]


def test_study_api_dispatch_builds_bodies_headers_and_queries():
    from inferbench.interfaces.cli.cmd_api_study import dispatch_study_api
    from inferbench.interfaces.cli.main import build_parser

    parser = build_parser()
    fake = MagicMock()
    args = parser.parse_args(["api", "study-create", "--spec-json", '{"name":"s"}', "--validate"])
    dispatch_study_api(fake, args)
    fake.create_study.assert_called_once_with({"name": "s"}, validate=True)
    args = parser.parse_args(["api", "study-confirm", "--study-id", "S", "--if-match", "7", "--idempotency-key", "ik", "--auto-resume-if-idle"])
    dispatch_study_api(fake, args)
    fake.confirm_study.assert_called_once_with("S", expected_version=7, idempotency_key="ik", payload={"auto_resume_if_idle": True})
    args = parser.parse_args(["api", "study-resume", "--study-id", "S", "--if-match", "8", "--idempotency-key", "ik2", "--token", "t o k", "--target-arm-ref", "B0"])
    dispatch_study_api(fake, args)
    fake.resume_study.assert_called_once_with("S", expected_version=8, idempotency_key="ik2", token="t o k", payload={"target_arm_ref": "B0"})
    args = parser.parse_args(["api", "study-preflight", "--study-id", "S", "--arm", "B0", "--dry-run", "--node-id", "n1", "--atom", "a"])
    dispatch_study_api(fake, args)
    fake.preflight_study_arm.assert_called_once_with("S", "B0", dry_run=True, node_ids=["n1"], endpoint="", atoms=["a"])
    args = parser.parse_args(["api", "study-promote", "--study-id", "S", "--if-match", "9", "--winner", "B0", "--rollback-baseline", "A0", "--phase", "all"])
    dispatch_study_api(fake, args)
    fake.promote_study.assert_called_once_with("S", {"phase": "all", "winner_arm_refs": ["B0"], "rollback_baseline_arm_ref": "A0"}, expected_version=9, idempotency_key="")
    args = parser.parse_args(["api", "study-scorecard", "--study-id", "S", "--baseline", "A0", "--pareto-axes", "goodput:maximize"])
    dispatch_study_api(fake, args)
    fake.get_study_scorecard.assert_called_once_with("S", baseline_arm_ref="A0", stage_filter=None, pareto_axes="goodput:maximize")


def test_control_plane_http_client_study_mixin_paths_and_headers():
    from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient

    class _Client(ControlPlaneHttpClient):
        def __init__(self):
            self.calls = []

        def request_json(self, method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            return {"ok": True}

    client = _Client()
    client.create_study({"study_id": "S"}, validate=True)
    assert client.calls[-1] == ("POST", "/v1/studies", {"body": {"study_id": "S", "validate": True}})
    client.patch_study("S 1", {"name": "n"}, expected_version=3)
    method, path, kw = client.calls[-1]
    assert (method, path) == ("PATCH", "/v1/studies/S%201") and kw["extra_headers"] == {"If-Match": "3"}
    client.confirm_study("S", expected_version=4, idempotency_key="k", payload={"auto_resume_if_idle": True})
    assert client.calls[-1][2]["extra_headers"] == {"If-Match": "4", "Idempotency-Key": "k"}
    client.get_study_scorecard("S", baseline_arm_ref="A0", pareto_axes="goodput:maximize")
    assert client.calls[-1][1] == "/v1/studies/S/scorecard?baseline_arm_ref=A0&pareto_axes=goodput%3Amaximize"
    client.list_studies(status="RUNNING")
    assert client.calls[-1][1] == "/v1/studies?status=RUNNING"
    client.resume_study("S", expected_version=5, token="a b")
    assert client.calls[-1][1] == "/v1/studies/S/resume"
    assert client.calls[-1][2]["body"] == {"token": "a b"}


def test_cmd_api_routes_study_action_to_client():
    from inferbench.interfaces.cli.cmd_api import cmd_api
    from inferbench.interfaces.cli.main import build_parser

    args = build_parser().parse_args(["api", "study-scorecard", "--study-id", "S", "--baseline", "A0"])
    out = io.StringIO()
    with patch("inferbench.interfaces.cli.control_client.ControlPlaneHttpClient") as cls, contextlib.redirect_stdout(out):
        cls.return_value.get_study_scorecard.return_value = {"rows": [], "final_verdict": "PENDING"}
        rc = cmd_api(args)
    assert rc == 0 and json.loads(out.getvalue())["final_verdict"] == "PENDING"
    cls.return_value.get_study_scorecard.assert_called_once_with("S", baseline_arm_ref="A0", stage_filter=None, pareto_axes=None)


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
