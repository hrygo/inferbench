"""Offline unit and REST API regression tests for Scorecard v2."""

from __future__ import annotations

import pytest

from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.analysis.scoring_engine import (
    apply_holm_bonferroni_and_decide,
    score_arm_utility,
)
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.application.study_spec_parser import parse_study_spec
from inferbench.domain.scoring_policy import (
    SCORING_PRESETS,
    EvidenceGrade,
    PlatformInvariants,
    ScorecardDecision,
    ScoringPolicy,
    decision_to_canonical_verdict,
    list_scoring_presets,
    recommend_scoring_preset,
)
from inferbench.domain.study import ArmStatus, StudyArmRun, StudyBundle, StudyStatus


def _run_summary(
    *,
    goodput_tps: float = 800.0,
    gpus: int = 8,
    wall: float = 60.0,
    ttft_p95_ms: float = 600.0,
    tpot_p95_ms: float = 30.0,
    itl_p99_ms: float = 80.0,
    cache_hit_rate: float = 0.90,
    hbm_peak_pct: float = 70.0,
    ram_peak_pct: float = 40.0,
    error_count: int = 0,
    total_requests: int = 200,
    retracted_delta: int = 0,
    ttft_gt_120s_count: int = 0,
    quality_score_pct: float | None = None,
    lcb45_delta_vs_quality_anchor: float | None = None,
    concurrency: int = 16,
    node_id: str = "node-01",
    suite_checksum: str | None = None,
    stages: list[dict] | None = None,
) -> dict:
    data: dict = {
        "agg_output_tps": goodput_tps,
        "completion_tokens_total": goodput_tps * wall,
        "total_allocated_gpus": gpus,
        "wall_sec": wall,
        "ttft_p50_ms": ttft_p95_ms * 0.6,
        "ttft_p95_ms": ttft_p95_ms,
        "tpot_p95_ms": tpot_p95_ms,
        "s2b_tpot_p95_ms": tpot_p95_ms,
        "itl_p99_ms": itl_p99_ms,
        "cache_hit_rate": cache_hit_rate,
        "hbm_peak_pct": hbm_peak_pct,
        "ram_peak_pct": ram_peak_pct,
        "error_count": error_count,
        "total_requests": total_requests,
        "ok_count": max(0, total_requests - error_count),
        "retracted_delta": retracted_delta,
        "ttft_gt_120s_count": ttft_gt_120s_count,
        "concurrency": concurrency,
        "node_identity": {"host_serial": node_id, "node_id": node_id},
        "hardware_class_fingerprint": {"vendor": "hygon", "card_model": "BW", "card_count": gpus, "hbm_gib": 64},
        "extra": {"semantic_scope": "full"},
    }
    if quality_score_pct is not None:
        data["quality_score_pct"] = quality_score_pct
    if lcb45_delta_vs_quality_anchor is not None:
        data["lcb45_delta_vs_quality_anchor"] = lcb45_delta_vs_quality_anchor
    if suite_checksum is not None:
        data["suite_checksum"] = suite_checksum
    if stages is not None:
        data["stages"] = stages
    return data


def _make_bundle(arm_labels: list[str], *, replicates: int = 3, scoring_policy: dict | None = None, atoms: list[str] | None = None) -> tuple[StudyBundle, dict[str, list[dict]]]:
    arms = [{"label": lbl, "role": "control" if i == 0 else "challenger", "engine": "sglang"} for i, lbl in enumerate(arm_labels)]
    spec: dict = {
        "study_id": "STU-V2-TEST",
        "name": "Scorecard v2 Test",
        "suite_spec": {"atoms": atoms or ["decode_steady_state"], "replicates": replicates},
        "tracks": [{"name": "exploration", "waves": [{"wave_no": 1, "arms": arms}]}],
    }
    if scoring_policy is not None:
        spec["scoring_policy"] = scoring_policy
    study, tracks, waves, arm_objs = parse_study_spec(spec)
    arm_runs = []
    for a in arm_objs:
        for r_idx in range(1, replicates + 1):
            arm_runs.append(StudyArmRun(a.arm_id, f"RUN-{a.label}-{r_idx}", 1, r_idx, "primary", "COMPLETED", True))
    return StudyBundle(study, tracks, waves, arm_objs, arm_runs, []), {}


def test_platform_invariants_are_strictly_tighten_only() -> None:
    with pytest.raises(ValueError):
        PlatformInvariants(hbm_live_abort_pct_max=96.0)
    with pytest.raises(ValueError):
        PlatformInvariants(ram_live_abort_pct_max=95.0)
    with pytest.raises(ValueError):
        PlatformInvariants(error_rate_hard_max=0.10)
    with pytest.raises(ValueError):
        PlatformInvariants(ttft_hard_timeout_ms=200_000.0)
    with pytest.raises(ValueError):
        ScoringPolicy.from_dict({"preset_id": "interactive_chat", "max_error_rate": 0.08})
    # Tightening is allowed.
    inv = PlatformInvariants(hbm_live_abort_pct_max=88.0, error_rate_hard_max=0.005)
    assert inv.hbm_live_abort_pct_max == 88.0


def test_rank_reversal_invariance_and_baseline_anchor_60() -> None:
    comp = MultiArmComparator()
    pol = SCORING_PRESETS["interactive_chat"]

    b3, _ = _make_bundle(["A0", "B0", "B1"], replicates=3, scoring_policy=pol.to_dict())
    ck = b3.study.suite_spec.suite_checksum
    summaries_3 = {
        "RUN-A0-1": _run_summary(goodput_tps=800, ttft_p95_ms=500, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-A0-2": _run_summary(goodput_tps=805, ttft_p95_ms=505, tpot_p95_ms=30.2, suite_checksum=ck),
        "RUN-A0-3": _run_summary(goodput_tps=795, ttft_p95_ms=495, tpot_p95_ms=29.8, suite_checksum=ck),
        "RUN-B0-1": _run_summary(goodput_tps=1100, ttft_p95_ms=380, tpot_p95_ms=26, suite_checksum=ck),
        "RUN-B0-2": _run_summary(goodput_tps=1110, ttft_p95_ms=385, tpot_p95_ms=26.1, suite_checksum=ck),
        "RUN-B0-3": _run_summary(goodput_tps=1095, ttft_p95_ms=378, tpot_p95_ms=25.9, suite_checksum=ck),
        "RUN-B1-1": _run_summary(goodput_tps=950, ttft_p95_ms=650, tpot_p95_ms=32, suite_checksum=ck),
        "RUN-B1-2": _run_summary(goodput_tps=955, ttft_p95_ms=655, tpot_p95_ms=32.1, suite_checksum=ck),
        "RUN-B1-3": _run_summary(goodput_tps=945, ttft_p95_ms=645, tpot_p95_ms=31.9, suite_checksum=ck),
    }
    card3 = comp.evaluate_study(b3, run_summaries=summaries_3)
    by3 = {r["label"]: r for r in card3.rows}
    assert by3["A0"]["utility_score"] == 60.0

    # Add an extreme 4th outlier arm; A0, B0, B1 scores and breakdowns must be byte-for-byte identical.
    b4, _ = _make_bundle(["A0", "B0", "B1", "OUTLIER"], replicates=3, scoring_policy=pol.to_dict())
    summaries_4 = {
        **summaries_3,
        "RUN-OUTLIER-1": _run_summary(goodput_tps=4800, ttft_p95_ms=80, tpot_p95_ms=8, suite_checksum=ck),
        "RUN-OUTLIER-2": _run_summary(goodput_tps=4900, ttft_p95_ms=79, tpot_p95_ms=8, suite_checksum=ck),
        "RUN-OUTLIER-3": _run_summary(goodput_tps=4750, ttft_p95_ms=81, tpot_p95_ms=8, suite_checksum=ck),
    }
    card4 = comp.evaluate_study(b4, run_summaries=summaries_4)
    by4 = {r["label"]: r for r in card4.rows}
    for lbl in ("A0", "B0", "B1"):
        assert by3[lbl]["utility_score"] == by4[lbl]["utility_score"]
        assert by3[lbl]["score_breakdown"] == by4[lbl]["score_breakdown"]


def test_six_presets_semantics_and_strict_pareto_compatibility() -> None:
    comp = MultiArmComparator()

    # 1. long_context_reasoning allows TTFT=6500ms (no legacy 2000ms veto/None goodput)
    bl, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "long_context_reasoning"}, atoms=["long_context_ladder"])
    ck = bl.study.suite_spec.suite_checksum
    sl = {
        f"RUN-A0-{i}": _run_summary(goodput_tps=600, ttft_p95_ms=7200, tpot_p95_ms=40, cache_hit_rate=0.80, suite_checksum=ck)
        for i in (1, 2, 3)
    } | {
        f"RUN-B0-{i}": _run_summary(goodput_tps=760, ttft_p95_ms=6500, tpot_p95_ms=36, cache_hit_rate=0.92, suite_checksum=ck)
        for i in (1, 2, 3)
    }
    cl = comp.evaluate_study(bl, run_summaries=sl)
    b0 = next(r for r in cl.rows if r["label"] == "B0")
    assert b0["verdict"] == "PASS_GREEN"
    assert b0["metrics"]["goodput_tok_s_per_gpu"] == pytest.approx(95.0, abs=0.1)
    assert cl.scoring_summary["decision"] == ScorecardDecision.CLEAR_WINNER.value

    # 2. offline_batch allows TPOT=95ms and 0.05% error rate
    bb, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "offline_batch"})
    ck = bb.study.suite_spec.suite_checksum
    sb = {
        f"RUN-A0-{i}": _run_summary(goodput_tps=1000, ttft_p95_ms=12000, tpot_p95_ms=98, error_count=1, total_requests=2000, suite_checksum=ck)
        for i in (1, 2, 3)
    } | {
        f"RUN-B0-{i}": _run_summary(goodput_tps=1400, ttft_p95_ms=15000, tpot_p95_ms=95, error_count=1, total_requests=2000, suite_checksum=ck)
        for i in (1, 2, 3)
    }
    cb = comp.evaluate_study(bb, run_summaries=sb)
    b0b = next(r for r in cb.rows if r["label"] == "B0")
    assert b0b["verdict"] == "PASS_GREEN"
    assert b0b["metrics"]["goodput_tok_s_per_gpu"] > 0

    # 3. quality_locked disqualifies > 0.5pp quality regression
    bq, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "quality_locked"})
    ck = bq.study.suite_spec.suite_checksum
    sq = {
        f"RUN-A0-{i}": _run_summary(goodput_tps=800, quality_score_pct=90.0, suite_checksum=ck)
        for i in (1, 2, 3)
    } | {
        f"RUN-B0-{i}": _run_summary(goodput_tps=1400, quality_score_pct=89.1, lcb45_delta_vs_quality_anchor=-0.009, suite_checksum=ck)
        for i in (1, 2, 3)
    }
    cq = comp.evaluate_study(bq, run_summaries=sq)
    assert next(r for r in cq.rows if r["label"] == "B0")["verdict"] == "DISQUALIFIED"
    assert cq.scoring_summary["decision"] == ScorecardDecision.NO_VIABLE_CANDIDATE.value

    # 4. interactive_chat includes ttft_p95_ms in primary significance checks
    bi, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "interactive_chat"})
    ck = bi.study.suite_spec.suite_checksum
    si = {
        "RUN-A0-1": _run_summary(goodput_tps=800, ttft_p95_ms=700, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-A0-2": _run_summary(goodput_tps=800, ttft_p95_ms=705, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-A0-3": _run_summary(goodput_tps=800, ttft_p95_ms=695, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-B0-1": _run_summary(goodput_tps=800, ttft_p95_ms=420, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-B0-2": _run_summary(goodput_tps=800, ttft_p95_ms=425, tpot_p95_ms=30, suite_checksum=ck),
        "RUN-B0-3": _run_summary(goodput_tps=800, ttft_p95_ms=415, tpot_p95_ms=30, suite_checksum=ck),
    }
    ci = comp.evaluate_study(bi, run_summaries=si)
    b0i = next(r for r in ci.rows if r["label"] == "B0")
    assert b0i["comparison"]["metrics"]["ttft_p95_ms"]["stat_status"] == "SEPARATED"
    assert b0i["stat_status"] == "SEPARATED"

    # 5. throughput_first prioritizes throughput over mild TTFT trade-off -> TRADEOFF_WINNER
    bt, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "throughput_first"})
    ck = bt.study.suite_spec.suite_checksum
    st = {
        "RUN-A0-1": _run_summary(goodput_tps=800, ttft_p95_ms=1000, tpot_p95_ms=32, suite_checksum=ck),
        "RUN-A0-2": _run_summary(goodput_tps=805, ttft_p95_ms=1010, tpot_p95_ms=32, suite_checksum=ck),
        "RUN-A0-3": _run_summary(goodput_tps=795, ttft_p95_ms=990, tpot_p95_ms=32, suite_checksum=ck),
        "RUN-B0-1": _run_summary(goodput_tps=1300, ttft_p95_ms=1400, tpot_p95_ms=36, suite_checksum=ck),
        "RUN-B0-2": _run_summary(goodput_tps=1310, ttft_p95_ms=1410, tpot_p95_ms=36, suite_checksum=ck),
        "RUN-B0-3": _run_summary(goodput_tps=1290, ttft_p95_ms=1390, tpot_p95_ms=36, suite_checksum=ck),
    }
    ct = comp.evaluate_study(bt, run_summaries=st)
    assert ct.scoring_summary["decision"] == ScorecardDecision.TRADEOFF_WINNER.value
    assert ct.final_verdict == "SINGLE_WINNER"

    # 6. strict_pareto matches None (legacy default) verdict exactly
    b_leg, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy=None)
    b_sp, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "strict_pareto"})
    ck_l, ck_s = b_leg.study.suite_spec.suite_checksum, b_sp.study.suite_spec.suite_checksum
    s_l = {k: {**v, "suite_checksum": ck_l} for k, v in st.items()}
    s_s = {k: {**v, "suite_checksum": ck_s} for k, v in st.items()}
    c_leg = comp.evaluate_study(b_leg, run_summaries=s_l)
    c_sp = comp.evaluate_study(b_sp, run_summaries=s_s)
    assert c_leg.final_verdict == c_sp.final_verdict
    assert c_sp.scoring_summary["preset_id"] == "strict_pareto"


def test_decisions_exploratory_equivalent_dual_pool_and_stage_weights() -> None:
    comp = MultiArmComparator()

    # EXPLORATORY_LEAD (n=1) must forbid auto_promotable and suggest rerun_3_replicates
    be, _ = _make_bundle(["A0", "B0"], replicates=1, scoring_policy={"preset_id": "interactive_chat"})
    ck = be.study.suite_spec.suite_checksum
    ce = comp.evaluate_study(
        be,
        run_summaries={
            "RUN-A0-1": _run_summary(goodput_tps=800, ttft_p95_ms=600, tpot_p95_ms=32, suite_checksum=ck),
            "RUN-B0-1": _run_summary(goodput_tps=1200, ttft_p95_ms=400, tpot_p95_ms=26, suite_checksum=ck),
        },
    )
    assert ce.scoring_summary["evidence_grade"] == EvidenceGrade.EXPLORATORY.value
    assert ce.scoring_summary["decision"] == ScorecardDecision.EXPLORATORY_LEAD.value
    assert ce.scoring_summary["recommended_action"] == "rerun_3_replicates"
    assert decision_to_canonical_verdict(ce.scoring_summary["decision"]) == "INCONCLUSIVE"

    # EQUIVALENT when arms are nearly identical
    bq, _ = _make_bundle(["A0", "B0"], replicates=3, scoring_policy={"preset_id": "interactive_chat"})
    ck = bq.study.suite_spec.suite_checksum
    sq = {
        f"RUN-A0-{i}": _run_summary(goodput_tps=800 + i, ttft_p95_ms=500, tpot_p95_ms=30, suite_checksum=ck) for i in (1, 2, 3)
    } | {
        f"RUN-B0-{i}": _run_summary(goodput_tps=802 + i, ttft_p95_ms=499, tpot_p95_ms=30, suite_checksum=ck) for i in (1, 2, 3)
    }
    cq = comp.evaluate_study(bq, run_summaries=sq)
    assert cq.scoring_summary["decision"] == ScorecardDecision.EQUIVALENT.value

    # DUAL_POOL_COMPLEMENTARY via direct Holm decision check
    pol = SCORING_PRESETS["interactive_chat"]
    rows = [
        {"arm_id": "A0", "label": "A0", "verdict": "PASS_GREEN", "winner_eligible": True, "replicas": 3, "utility_score": 60.0, "metrics": {"goodput_tok_s_per_gpu": 100.0, "s2b_tpot_p95_ms": 20.0, "concurrency": 8}, "replicate_metrics": []},
        {"arm_id": "B0", "label": "B0", "verdict": "PASS_GREEN", "winner_eligible": True, "replicas": 3, "utility_score": 61.0, "metrics": {"goodput_tok_s_per_gpu": 180.0, "s2b_tpot_p95_ms": 34.0, "concurrency": 32}, "replicate_metrics": []},
    ]
    res = apply_holm_bonferroni_and_decide(rows, rows[0], pol, [])
    assert res["decision"] == ScorecardDecision.DUAL_POOL_COMPLEMENTARY.value
    assert res["routing_split_policy"] is not None

    # Multi-stage traffic weighting
    pol_sw = ScoringPolicy.from_dict({"preset_id": "interactive_chat", "stage_weights": {"short_chat": 0.9, "long_rag": 0.1}})
    s_short = score_arm_utility(
        {"goodput_tok_s_per_gpu": 100}, {"goodput_tok_s_per_gpu": 100}, pol_sw,
        arm_stage_rows=[{"stage_name": "short_chat", "goodput_tok_s_per_gpu": 150}, {"stage_name": "long_rag", "goodput_tok_s_per_gpu": 80}],
        base_stage_rows=[{"stage_name": "short_chat", "goodput_tok_s_per_gpu": 100}, {"stage_name": "long_rag", "goodput_tok_s_per_gpu": 100}],
    )
    assert s_short["utility_score"] > 60.0


def test_presets_api_simulate_readonly_and_patch_lock(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    assert recommend_scoring_preset(["long_context_ladder"])[0] == "long_context_reasoning"
    assert len(list_scoring_presets()["presets"]) == 6

    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="admin-tok", user_tokens={"u-tok": "alice"}, auto_start_fleet_observer=False)
    client = TestClient(create_control_fastapi_app(svc))
    uh = {"X-Cluster-Token": "u-tok", "X-Actor": "alice"}

    # Presets endpoint accessible with personal token
    pr = client.get("/v1/scoring-presets?atoms=long_context_ladder", headers=uh)
    assert pr.status_code == 200
    assert pr.json()["recommended_preset_id"] == "long_context_reasoning"
    assert len(pr.json()["presets"]) == 6

    # Create study with interactive_chat policy and persisted run summaries
    spec = {
        "study_id": "STU-SIM",
        "name": "Sim Study",
        "scoring_policy": {"preset_id": "interactive_chat"},
        "suite_spec": {"atoms": ["decode_steady_state"], "replicates": 3},
        "tracks": [{"name": "exploration", "waves": [{"wave_no": 1, "arms": [
            {"label": "A0", "role": "control"},
            {"label": "B0", "role": "challenger"},
            {"label": "B1", "role": "challenger"},
        ]}]}],
    }
    cr = client.post("/v1/studies", headers=uh, json=spec)
    assert cr.status_code == 201
    ck = cr.json()["study"]["suite_checksum"]
    orig_sha = cr.json()["study"]["scoring_policy_sha256"]
    repo = StudySqliteRepo(SqliteExperimentRepo(tmp_path / "inferbench.db"))
    bundle = repo.get_study("STU-SIM")
    profiles = {
        "A0": _run_summary(goodput_tps=800, ttft_p95_ms=550, tpot_p95_ms=30, suite_checksum=ck),
        "B0": _run_summary(goodput_tps=920, ttft_p95_ms=380, tpot_p95_ms=26, suite_checksum=ck),
        "B1": _run_summary(goodput_tps=1500, ttft_p95_ms=1100, tpot_p95_ms=34, suite_checksum=ck),
    }
    for arm in bundle.arms:
        cur = repo.get_study("STU-SIM").study
        rep_runs = {}
        for i in (1, 2, 3):
            rid = f"RUN-{arm.label}-{i}"
            repo.attach_arm_run(StudyArmRun(arm.arm_id, rid, 1, i, "primary", "COMPLETED", True), expected_study_version=cur.resource_version)
            cur = repo.get_study("STU-SIM").study
            rep_runs[rid] = {"summary": profiles[arm.label]}
        repo.update_arm("STU-SIM", arm.arm_id, expected_study_version=cur.resource_version, updates={"status": ArmStatus.COMPLETED, "verdict_detail": {"replicate_runs": rep_runs}})

    # Transition study out of DRAFT -> patching scoring_policy must fail
    cur = repo.get_study("STU-SIM").study
    repo.transition_study("STU-SIM", expected_version=cur.resource_version, new_status=StudyStatus.ANALYZING)
    cur = repo.get_study("STU-SIM").study
    bad_patch = client.patch("/v1/studies/STU-SIM", headers={**uh, "If-Match": str(cur.resource_version)}, json={"scoring_policy": {"preset_id": "offline_batch"}})
    assert bad_patch.status_code == 400

    # Simulate with throughput_first: read-only, is_simulation=True, rank_diff present, locked policy untouched
    sim = client.post("/v1/studies/STU-SIM/scorecard/simulate", headers=uh, json={"scoring_policy": {"preset_id": "throughput_first"}})
    assert sim.status_code == 200
    body = sim.json()
    assert body["is_simulation"] is True
    assert body["locked_policy_sha256"] == orig_sha
    assert body["simulated_policy_sha256"] != orig_sha
    assert len(body["rank_diff"]) == 3
    assert repo.get_study("STU-SIM").study.scoring_policy.policy_sha256 == orig_sha
