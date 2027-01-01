"""Regression tests for Study creation Studio tuning overrides and unified ScoringPolicy contracts."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.application.study_service import parse_study_spec
from inferbench.application.study_validator import StudyValidator
from inferbench.domain.scoring_policy import PRESET_ALIASES, SCORING_PRESETS, ScoringPolicy
from inferbench.domain.study import ArmRole, StudyArmRun, StudyBundle, StudySuiteSpec
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


def _base_spec(**overrides):
    spec = {
        "name": "studio-tuning-test",
        "topology_mode": "two_arm_ab",
        "suite_spec": {"atoms": ["baseline_smoke", "context_length_ladder"], "replicates": 3},
        "tracks": [
            {
                "name": "exploration",
                "waves": [
                    {
                        "wave_no": 1,
                        "arms": [
                            {"label": "A0", "role": "control", "service_id": "svc-1", "cli_params": {"chunk": 4096}},
                            {"label": "B0", "role": "challenger", "service_id": "svc-1", "cli_params": {"chunk": 8192}},
                        ],
                    }
                ],
            }
        ],
    }
    spec.update(overrides)
    return spec


def test_legacy_suite_checksum_stability_and_recipe_id_omission() -> None:
    legacy = StudySuiteSpec(atoms=("baseline_smoke", "context_length_ladder"), replicates=3)
    with_recipe = StudySuiteSpec(
        atoms=("baseline_smoke", "context_length_ladder"),
        replicates=3,
        recipe_id="long_context_recipe",
    )
    assert set(legacy.to_dict().keys()) == {
        "atoms",
        "ignore_eos_perf",
        "max_tokens_by_atom",
        "rounds_by_atom",
        "replicates",
        "warmup_requests",
        "prompt_seed",
        "telemetry_t1_enabled",
        "telemetry_interval_sec",
        "suite_checksum",
    }
    assert with_recipe.suite_checksum == legacy.suite_checksum
    assert with_recipe.to_dict()["recipe_id"] == "long_context_recipe"
    assert "recipe_id" not in with_recipe.checksum_payload()


def test_subset_checksum_filters_atom_overrides_per_atom() -> None:
    base = StudySuiteSpec(
        atoms=("baseline_smoke", "context_length_ladder"),
        replicates=3,
        atom_overrides={"baseline_smoke": {"concurrency": 1}},
    )
    other_tuned = StudySuiteSpec(
        atoms=("baseline_smoke", "context_length_ladder"),
        replicates=3,
        atom_overrides={
            "baseline_smoke": {"concurrency": 1},
            "context_length_ladder": {"max_tokens": 256},
        },
    )
    assert base.subset_checksum(("baseline_smoke",)) == other_tuned.subset_checksum(("baseline_smoke",))
    assert base.subset_checksum(("context_length_ladder",)) != other_tuned.subset_checksum(("context_length_ladder",))


def test_scoring_policy_presets_aliases_validation_sha_and_comparator() -> None:
    assert set(SCORING_PRESETS) == {
        "interactive_chat",
        "throughput_first",
        "long_context_reasoning",
        "offline_batch",
        "quality_locked",
        "strict_pareto",
    }
    assert PRESET_ALIASES["long_ctx_thinking"] == "long_context_reasoning"
    raw = {
        "preset_id": "long_ctx_thinking",
        "weights": {"goodput": 0.35, "ttft_p95": 0.25, "cache_hit_rate": 0.20, "tpot_p95": 0.15, "hbm_headroom": 0.05},
        "slo_targets": {
            "ttft_p95_ms": {"green_max": 8000, "yellow_max": 15000},
            "tpot_p95_ms": {"green_max": 45, "yellow_max": 60},
            "cache_hit_rate": {"green_min": 0.85, "yellow_min": 0.75},
        },
        "guardrail_violation_mode": "hard_veto",
        "stage_weights": {"baseline_smoke": 0.0, "context_length_ladder": 1.0},
    }
    pol = ScoringPolicy.from_dict(raw)
    assert pol.preset_id == "long_context_reasoning"
    assert pol.policy_sha256
    as_dict = pol.to_dict()
    assert ScoringPolicy.from_dict(as_dict) == pol

    bad_sha = dict(as_dict, scoring_policy_sha256="0" * 64)
    with pytest.raises(ValueError, match="policy_sha256"):
        ScoringPolicy.from_dict(bad_sha)

    study, tracks, waves, arms = parse_study_spec(_base_spec(scoring_policy=as_dict))
    assert study.scoring_policy == pol
    assert study.scoring_policy_sha256 == pol.policy_sha256

    ctrl, chal = arms[0], arms[1]
    arm_runs = [
        StudyArmRun(ctrl.arm_id, "RUN-A0-1", 1, 1, "primary", "COMPLETED", True),
        StudyArmRun(chal.arm_id, "RUN-B0-1", 1, 1, "primary", "COMPLETED", True),
    ]
    bundle = StudyBundle(study, tracks, waves, arms, arm_runs, [])
    ck = study.suite_spec.suite_checksum
    run_summaries = {
        "RUN-A0-1": {
            "agg_output_tps": 800.0,
            "total_allocated_gpus": 8,
            "wall_sec": 60.0,
            "ttft_p95_ms": 1200.0,
            "tpot_p95_ms": 28.0,
            "s2b_tpot_p95_ms": 28.0,
            "error_count": 0,
            "total_requests": 100,
            "suite_checksum": ck,
        },
        "RUN-B0-1": {
            "agg_output_tps": 1040.0,
            "total_allocated_gpus": 8,
            "wall_sec": 60.0,
            "ttft_p95_ms": 1100.0,
            "tpot_p95_ms": 26.0,
            "s2b_tpot_p95_ms": 26.0,
            "error_count": 0,
            "total_requests": 100,
            "suite_checksum": ck,
        },
    }
    scorecard = MultiArmComparator().evaluate_study(bundle, run_summaries=run_summaries)
    assert scorecard.verdict_detail["scoring_policy_sha256"] == pol.policy_sha256
    assert scorecard.verdict_detail["scoring_policy"]["preset_id"] == "long_context_reasoning"


def test_validator_checks_overrides_execution_policy_stage_weights_and_long_ctx_slo() -> None:
    with pytest.raises(ValueError, match="Unknown execution_policy keys"):
        parse_study_spec(_base_spec(suite_spec={"atoms": ["baseline_smoke"], "execution_policy": {"unknown_knob": 1}}))

    bad_spec = _base_spec(
        suite_spec={
            "atoms": ["baseline_smoke", "context_length_ladder"],
            "replicates": 3,
            "atom_overrides": {
                "nonexistent_atom": {"concurrency": 2},
                "baseline_smoke": {"unknown_override_key": 1},
                "context_length_ladder": {
                    "stages": [{"prompt_tokens": 131072, "max_tokens": 256, "concurrency": 1, "num_requests": 4}]
                },
            },
        },
        scoring_policy={
            "preset_id": "realtime_chat",
            "slo_targets": {"ttft_p95_ms": {"green_max": 800, "yellow_max": 1500}},
            "stage_weights": {"phantom_atom": 1.0},
        },
    )
    study, tracks, waves, arms = parse_study_spec(bad_spec)
    object.__setattr__(study.suite_spec, "execution_policy", {"unknown_knob": 1})
    res = StudyValidator().validate(study, tracks, waves, arms)
    err_codes = {e.code for e in res.errors}
    warn_codes = {w.code for w in res.warnings}
    assert "UNKNOWN_OVERRIDE_ATOM" in err_codes
    assert "INVALID_ATOM_OVERRIDE" in err_codes
    assert "INVALID_EXECUTION_POLICY" in err_codes
    assert "SCORING_WEIGHT_UNKNOWN_ATOM" in warn_codes
    assert "SLO_TTFT_TIGHT_FOR_LONG_CTX" in warn_codes


def test_study_execution_forwards_custom_stages_to_compose_experiment_spec(tmp_path) -> None:
    repo = StudySqliteRepo(SqliteExperimentRepo(tmp_path / "study.db"))
    stages = [
        {
            "stage_label": f"{tok // 1024}K",
            "prompt_tokens": tok,
            "max_tokens": 256,
            "concurrency": 1 if tok >= 65536 else 2,
            "num_requests": 4,
        }
        for tok in (4096, 16384, 32768, 65536, 131072)
    ]
    spec = _base_spec(
        suite_spec={
            "atoms": ["context_length_ladder"],
            "recipe_id": "should_not_be_passed_to_compose",
            "intensity": "heavy",
            "engine": "httpx",
            "load_mode": "local_agent",
            "atom_overrides": {"context_length_ladder": {"stages": stages}},
            "execution_policy": {"max_stage_retries": 1},
            "replicates": 3,
        }
    )
    study, tracks, waves, arms = parse_study_spec(spec)
    repo.create_study(study, tracks, waves, arms)
    loaded = repo.get_study(study.study_id)
    assert loaded is not None
    assert loaded.study.suite_spec.recipe_id == "should_not_be_passed_to_compose"
    assert loaded.study.suite_spec.engine == "httpx"
    assert loaded.study.suite_spec.load_mode == "local_agent"
    assert loaded.study.suite_spec.intensity == "heavy"

    runner = ExperimentStudyRunner(repo, plan=lambda *a, **k: {}, confirm=lambda *a, **k: {}, get_job=lambda *a, **k: {})
    kwargs = runner._build_compose_kwargs(loaded.study, loaded.arms[0])
    assert "recipe_id" not in kwargs
    assert kwargs["engine"] == "httpx"
    assert kwargs["load_mode"] == "local_agent"
    assert kwargs["intensity"] == "heavy"
    assert kwargs["execution_policy"]["max_stage_retries"] == 1
    composed = compose_experiment_spec(**kwargs)
    assert len(composed["stages"]) == 5
    assert composed["stages"][-1]["prompt_tokens"] == 131072
    assert all(s["max_tokens"] == 256 for s in composed["stages"])


def test_sqlite_and_control_api_roundtrip_with_patch(tmp_path) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok-test", auto_start_fleet_observer=False)
    app = create_control_fastapi_app(svc)
    client = TestClient(app)
    headers = {"X-Cluster-Token": "tok-test", "X-Actor": "human"}
    spec = _base_spec(
        tracks=[
            {
                "name": "exploration",
                "waves": [
                    {
                        "wave_no": 1,
                        "arms": [
                            {"label": "A0", "role": "control", "cli_params": {"chunk": 4096}},
                            {"label": "B0", "role": "challenger", "cli_params": {"chunk": 8192}},
                        ],
                    }
                ],
            }
        ],
        suite_spec={
            "atoms": ["baseline_smoke", "context_length_ladder"],
            "recipe_id": "long_ctx_demo",
            "engine": "httpx",
            "intensity": "standard",
            "atom_overrides": {"context_length_ladder": {"max_tokens": 256}},
            "replicates": 3,
        },
        scoring_policy={
            "preset_id": "long_ctx_thinking",
            "guardrail_violation_mode": "hard_veto",
        },
        validate=True,
    )
    created = client.post("/v1/studies", json=spec, headers=headers)
    assert created.status_code == 201, created.text
    body = created.json()
    study_obj = body.get("study", body)
    study_id = study_obj["study_id"]
    sha_v1 = study_obj["scoring_policy_sha256"]
    assert sha_v1
    assert study_obj["scoring_policy"]["preset_id"] == "long_context_reasoning"
    assert study_obj["suite_spec"]["atom_overrides"]["context_length_ladder"]["max_tokens"] == 256

    fetched = client.get(f"/v1/studies/{study_id}", headers=headers)
    assert fetched.status_code == 200
    fetched_obj = fetched.json().get("study", fetched.json())
    assert fetched_obj["scoring_policy_sha256"] == sha_v1

    new_policy = {
        "preset_id": "throughput_cost",
        "guardrail_violation_mode": "soft_penalty",
    }
    patched = client.patch(
        f"/v1/studies/{study_id}",
        json={"scoring_policy": new_policy},
        headers={**headers, "If-Match": str(study_obj["resource_version"])},
    )
    assert patched.status_code == 200, patched.text
    patched_obj = patched.json().get("study", patched.json())
    assert patched_obj["scoring_policy"]["preset_id"] == "throughput_first"
    assert patched_obj["scoring_policy_sha256"] != sha_v1
    reloaded = svc.study_service.get(study_id)
    reloaded_obj = reloaded.get("study", reloaded) if isinstance(reloaded, dict) else reloaded.study.to_dict()
    assert reloaded_obj["scoring_policy"] is not None
    assert reloaded_obj["scoring_policy"]["guardrail_violation_mode"] == "soft_penalty"
    assert ArmRole.CONTROL.value == "control"
