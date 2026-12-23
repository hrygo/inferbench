"""Planning emits Stage-A routing policy rather than legacy dp_rank_mode flags."""

from __future__ import annotations

import pytest

from inferbench import __version__ as _version  # noqa: F401
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.inference_service import InferenceService, ServiceSource, TargetKind
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec


def test_planning_freezes_client_routed_policy_and_sensitivity(tmp_path) -> None:
    db = tmp_path / "ctrl.db"
    repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    svc = InferenceService(
        service_id="svc_dp4", display_name="DP4", source=ServiceSource.DISCOVERED,
        target_kind=TargetKind.DIRECT, entry_urls=("http://a.example.invalid:8000",),
        models=("m",), architecture="direct", dp_size=4,
        dp_routing_owner="client_routed", effective_dp_size=4, attn_dp_size=1,
        routing_wire_protocol="json_body", dp_detection_source="server_info",
        discovered_at="2026-01-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
    )
    svc_repo.upsert_service(svc)
    planner = PlanExperimentUseCase(repo, service_repo=svc_repo)
    res = planner.execute(
        name="routing-plan",
        stages=[StageSpec(seq_no=1, stage_name="s1", node_id="", service_id="svc_dp4",
                          profile="prefix_cold_warm", load_mode=LoadMode.REMOTE)],
    )
    st = res.plan.stages[0]
    assert st.extra_params["routing_sensitivity"] == "session_affinity_required"
    assert st.extra_params["routing_policy"]["routing_mode"] == "hash_modulo"
    assert st.extra_params["routing_policy"]["routing_fallback_mode"] == "strict"
    assert st.extra_params["routing_resolution_source"] == "service_topology"
    assert "dp_rank_mode" not in st.extra_params and "dp_size" not in st.extra_params


def test_strict_affinity_planning_fails_fast_when_engine_lacks_routing(tmp_path) -> None:
    db = tmp_path / "ctrl.db"
    repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    svc = InferenceService(
        service_id="svc_dp4", display_name="DP4", source=ServiceSource.DISCOVERED,
        target_kind=TargetKind.DIRECT, entry_urls=("http://a.example.invalid:8000",),
        models=("m",), architecture="direct", dp_size=4,
        dp_routing_owner="client_routed", effective_dp_size=4, attn_dp_size=1,
        routing_wire_protocol="json_body", dp_detection_source="server_info",
        discovered_at="2026-01-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
    )
    svc_repo.upsert_service(svc)
    planner = PlanExperimentUseCase(repo, service_repo=svc_repo)
    stage = StageSpec(
        seq_no=1, stage_name="s1", node_id="", service_id="svc_dp4",
        profile="prefix_cold_warm", load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.EVALSCOPE,
    )
    with pytest.raises(ValueError, match="requires session affinity with strict routing fallback"):
        planner.execute(name="strict-affinity", stages=[stage])

    non_strict = StageSpec(
        seq_no=1, stage_name="s1", node_id="", service_id="svc_dp4",
        profile="baseline_smoke", load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.EVALSCOPE,
        extra_params={"routing_sensitivity": "stateless_load"},
    )
    res = planner.execute(name="degraded-affinity", stages=[non_strict])
    planned = res.plan.stages[0]
    assert planned.extra_params["routing_degraded"] is True
    assert any("routing_degraded" in warning for warning in res.warnings)
