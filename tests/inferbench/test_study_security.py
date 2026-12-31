"""Study security invariants: gate token signatures, revision redaction and offline kit."""

from __future__ import annotations

import json

from inferbench.adapters.analysis.report_renderer import ReportRenderer
from inferbench.adapters.packaging.offline_kit_builder import CONTROL_PLANE_REQUIRED_PATHS
from inferbench.adapters.storage.warehouse_revision import seal_study_revision
from inferbench.application.study_orchestrator import StudyOrchestrator
from inferbench.domain.policies import FORBIDDEN_TRACE_BODY_KEYS, redact_text
from inferbench.domain.study import ArmVerdict, StudySuiteSpec


def test_gate_token_signature_binding_ttl_and_hash():
    orch = StudyOrchestrator(None, secret="unit-secret", gate_token_ttl_sec=60)
    token = orch.mint_gate_token("STU-1", "ARM-1", "fp-abc", now=1000)
    assert orch.verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-1", stored_hash=token.token_hash, expected_fingerprint_hash="fp-abc", now=1000)
    assert not orch.verify_gate_token(token.token, study_id="STU-2", arm_id="ARM-1", now=1000)
    assert not orch.verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-2", now=1000)
    assert not orch.verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-1", expected_fingerprint_hash="other", now=1000)
    assert not orch.verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-1", stored_hash="0" * 64, now=1000)
    assert not orch.verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-1", now=1060)
    assert not orch.verify_gate_token(token.token + "x", study_id="STU-1", arm_id="ARM-1", now=1000)
    assert not StudyOrchestrator(None, secret="other-secret").verify_gate_token(token.token, study_id="STU-1", arm_id="ARM-1", now=1000)


def test_sealed_revision_is_deterministic_and_strips_forbidden_bodies_and_secrets():
    study = {
        "study_id": "STU-S", "name": "n", "status": "COMPLETED", "resource_version": 3,
        "gate_token_hash": "tok-hash-secret", "prompt": "PROMPT-BODY", "response": "RESPONSE-BODY",
        "raw_prompt": "RAW-BODY", "prompt_text": "PROMPT-TEXT", "input_text": "IN", "response_text": "OUT",
        "common_invariants": {"prompt": "secret", "headers": "Authorization: Bearer abc", "safe": "ok"},
        "suite_spec": StudySuiteSpec(atoms=["a"]).to_dict(),
    }
    bundle = {
        "study": study, "tracks": [], "waves": [], "waivers": [],
        "arms": [{"arm_id": "A", "cli_params": {"api_key": "SECRET-KEY", "token": "SECRET-TOKEN", "good": 1}}],
        "arm_runs": [{"run_id": "r", "response": "BODY", "trace": "Bearer sk-12345678901234567890"}],
    }
    card = {"study_id": "STU-S", "rows": [{"arm_id": "A", "verdict": ArmVerdict.PASS_GREEN.value, "warnings": ["header x-api-key: SECRET"]}]}
    a = seal_study_revision(bundle, card, sealed_at="2026-12-23T00:00:00+00:00")
    b = seal_study_revision(bundle, card, sealed_at="2026-12-23T00:00:00+00:00")
    assert a.sealed_summary_sha256 == b.sealed_summary_sha256 and len(a.sealed_summary_sha256) == 64
    assert a.revision_id == b.revision_id and a.created_at == b.created_at
    text = json.dumps(a.payload, ensure_ascii=False)
    def keys(value):
        if isinstance(value, dict):
            return set(value) | {k for v in value.values() for k in keys(v)}
        if isinstance(value, list):
            return {k for v in value for k in keys(v)}
        return set()
    payload_keys = keys(a.payload)
    assert not set(FORBIDDEN_TRACE_BODY_KEYS) & payload_keys
    assert "gate_token_hash" not in payload_keys and "client_secret" not in payload_keys
    for forbidden in ["PROMPT-BODY", "RESPONSE-BODY", "RAW-BODY", "SECRET-KEY", "SECRET-TOKEN", "tok-hash-secret", "sk-12345678901234567890"]:
        assert forbidden not in text
    assert redact_text("api_key=SECRET123 token=SECRET456") != "api_key=SECRET123 token=SECRET456"


def test_offline_kit_allowlist_contains_study_delivery_assets():
    required = set(CONTROL_PLANE_REQUIRED_PATHS)
    assert "inferbench/interfaces/web_ui/app-studies.js" in required
    assert "inferbench/interfaces/web_ui/app-studies-helpers.js" in required
    assert "inferbench/interfaces/web_ui/app-services-helpers.js" in required
    assert "inferbench/adapters/storage/migrations/006_multi_arm_studies.sql" in required


def test_report_renderer_returns_svg_with_ghost_and_hollow_semantics():
    card = {
        "study_id": "STU-R", "final_verdict": "INCONCLUSIVE", "baseline_arm_id": "A",
        "rows": [
            {"arm_id": "A", "label": "A", "role": "control", "verdict": "PASS_GREEN", "concurrency": 4, "metrics": {"goodput_tok_s_per_gpu": 100, "s2b_tpot_p95_ms": 20}},
            {"arm_id": "B", "label": "B", "role": "challenger", "verdict": "DISQUALIFIED", "concurrency": 4, "metrics": {"goodput_tok_s_per_gpu": 800, "s2b_tpot_p95_ms": 10}},
            {"arm_id": "C", "label": "C", "role": "challenger", "verdict": "INCOMPARABLE", "concurrency": 4, "metrics": {"goodput_tok_s_per_gpu": 900, "s2b_tpot_p95_ms": 5}},
        ],
        "pareto_views": [{"axes": [{"metric": "goodput", "direction": "maximize"}, {"metric": "tpot", "direction": "minimize"}],
            "points": [
            {"arm_id": "A", "label": "A", "metadata": {"ghost": False, "hollow": False}, "metrics": {"goodput": 100, "tpot": 20}},
            {"arm_id": "B", "label": "B", "ghost": True, "metrics": {"goodput": 800, "tpot": 10}},
            {"arm_id": "C", "label": "C", "hollow": True, "metrics": {"goodput": 900, "tpot": 5}},
        ]}],
    }
    renderer = ReportRenderer()
    svg = renderer.render_study_scorecard(card, fmt="html")
    assert "<svg" in svg and "stroke-dasharray" in svg and "opacity=\"0.55\"" in svg
    md = renderer.render_study_scorecard(card, fmt="markdown")
    assert "Ghost Pareto Overlay" in md and "requests.jsonl.gz" in md
    assert "<svg" in md and "<!doctype html>" not in md
