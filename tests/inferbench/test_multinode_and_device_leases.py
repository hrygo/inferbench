"""Phase 3 tests: multi-node atomic leases, device-scoped isolation, fail-closed downgrade & dp_routing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import LeaseConflictError, SqliteExperimentRepo
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    LeaseScope,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.models import (
    Arch,
    ExperimentStatus,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.agent_api.lease_watchdog import AgentLeaseWatchdog
from inferbench.ports.loadgen import LoadGenExecutionResult


def _url(scheme: str, host: str, port: int | None = None, path: str = "") -> str:
    base = f"{scheme}://{host}"
    if port is not None:
        base = f"{base}:{port}"
    return f"{base}{path}"


def _now_and_exp(ttl_sec: int = 300) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return (
        now.isoformat(timespec="seconds"),
        (now + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds"),
    )


def _make_node(node_id: str, host_ip: str) -> Node:
    return Node(
        node_id=node_id,
        hostname=node_id,
        host_ip=host_ip,
        agent_port=8810,
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        status=NodeStatus.ONLINE,
    )


class _DummyRouter:
    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        norm = NormalizedBenchResult(
            engine=spec.engine,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=spec.num_requests,
            ok_count=spec.num_requests,
            error_count=0,
            wall_sec=0.2,
            ttft_p50_ms=50.0,
            ttft_p95_ms=80.0,
            tpot_p95_ms=15.0,
            agg_output_tps=120.0,
        )
        return LoadGenExecutionResult(normalized=norm, traces=())

    def stop(self, engine: LoadGenEngine, job_id: str) -> None:
        return None


class _RecordingTransport:
    def __init__(self, *, fail_node_id: str = "") -> None:
        self.fail_node_id = fail_node_id
        self.acquired: list[tuple[str, str, tuple[int, ...] | None]] = []
        self.released: list[tuple[str, str]] = []

    def acquire_lease(
        self,
        node: Node,
        *,
        run_id: str,
        idempotency_key: str,
        ttl_sec: int,
        device_scope: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        if node.node_id == self.fail_node_id:
            raise RuntimeError(f"simulated agent failure on {node.node_id}")
        self.acquired.append((node.node_id, run_id, device_scope))
        return {"run_id": run_id, "node_id": node.node_id}

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return {"run_id": run_id}

    def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
        self.released.append((node.node_id, run_id))
        return {"released": True}

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=42.0,
            card_util_avg_pct=55.0,
        )


def test_sqlite_lease_scope_conflict_matrix_and_atomic_rollback(tmp_path: Path) -> None:
    db = tmp_path / "ctrl.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    now_iso, exp_iso = _now_and_exp()

    # 1. Disjoint device_scoped leases on the same node coexist.
    svc_repo.acquire_lease_scopes(
        [
            LeaseScope(
                node_id="node-a",
                service_id="svc_a",
                run_id="run_1",
                experiment_id="exp_1",
                idempotency_key="ik_1",
                holder="alice",
                owner_name="alice",
                device_scope=(0, 1, 2, 3),
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
        ],
        now_iso=now_iso,
    )
    svc_repo.acquire_lease_scopes(
        [
            LeaseScope(
                node_id="node-a",
                service_id="svc_b",
                run_id="run_2",
                experiment_id="exp_2",
                idempotency_key="ik_2",
                holder="bob",
                owner_name="bob",
                device_scope=(4, 5, 6, 7),
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
        ],
        now_iso=now_iso,
    )
    active = svc_repo.list_lease_scopes_for_node("node-a", now_iso=now_iso)
    assert len(active) == 2

    # 2. Overlapping scoped lease fails atomically and leaves node-b unlocked (zero partial locks).
    with pytest.raises(LeaseConflictError):
        svc_repo.acquire_lease_scopes(
            [
                LeaseScope(
                    node_id="node-b",
                    run_id="run_3",
                    idempotency_key="ik_3",
                    holder="carol",
                    device_scope=None,
                    acquired_at=now_iso,
                    expires_at=exp_iso,
                ),
                LeaseScope(
                    node_id="node-a",
                    run_id="run_3",
                    idempotency_key="ik_3",
                    holder="carol",
                    device_scope=(3, 4),
                    acquired_at=now_iso,
                    expires_at=exp_iso,
                ),
            ],
            now_iso=now_iso,
        )
    assert svc_repo.list_lease_scopes_for_node("node-b", now_iso=now_iso) == []
    assert exp_repo.get_lease("node-b") is None

    # 3. Whole-node lease fails against active scoped lease.
    with pytest.raises(LeaseConflictError):
        svc_repo.acquire_lease_scopes(
            [
                LeaseScope(
                    node_id="node-a",
                    run_id="run_4",
                    idempotency_key="ik_4",
                    holder="dave",
                    device_scope=None,
                    acquired_at=now_iso,
                    expires_at=exp_iso,
                )
            ],
            now_iso=now_iso,
        )

    # 4. Whole-node lease mirrors into legacy leases table and releases cleanly.
    svc_repo.acquire_lease_scopes(
        [
            LeaseScope(
                node_id="node-b",
                run_id="run_5",
                experiment_id="exp_5",
                idempotency_key="ik_5",
                holder="erin",
                owner_name="erin",
                device_scope=None,
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
        ],
        now_iso=now_iso,
    )
    legacy = exp_repo.get_lease("node-b")
    assert legacy is not None and legacy.run_id == "run_5"
    svc_repo.release_lease_scopes("run_5")
    assert exp_repo.get_lease("node-b") is None
    assert svc_repo.list_lease_scopes_for_node("node-b", now_iso=now_iso) == []


def test_scoped_lease_visibility_and_legacy_conflict(tmp_path: Path) -> None:
    db = tmp_path / "ctrl.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    now_iso, exp_iso = _now_and_exp()
    svc_repo.acquire_lease_scopes(
        [
            LeaseScope(
                node_id="node-a",
                service_id="svc_a",
                run_id="run_scoped",
                experiment_id="exp_s",
                idempotency_key="ik_s",
                holder="alice",
                owner_name="alice",
                device_scope=(0, 1),
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
        ],
        now_iso=now_iso,
    )
    lease = exp_repo.get_lease("node-a")
    assert lease is not None and lease.run_id == "run_scoped"
    with pytest.raises(LeaseConflictError):
        exp_repo.acquire_lease(
            Lease(
                node_id="node-a",
                run_id="run_legacy",
                idempotency_key="ik_l",
                holder="bob",
                acquired_at=now_iso,
                expires_at=exp_iso,
            )
        )
    svc_repo.release_lease_scopes("run_scoped")
    assert exp_repo.get_lease("node-a") is None
    exp_repo.acquire_lease(
        Lease(
            node_id="node-a",
            run_id="run_legacy",
            idempotency_key="ik_l",
            holder="bob",
            acquired_at=now_iso,
            expires_at=exp_iso,
        )
    )
    with pytest.raises(LeaseConflictError):
        svc_repo.acquire_lease_scopes(
            [
                LeaseScope(
                    node_id="node-a",
                    run_id="run_scoped2",
                    idempotency_key="ik_s2",
                    holder="carol",
                    device_scope=(2, 3),
                    acquired_at=now_iso,
                    expires_at=exp_iso,
                )
            ],
            now_iso=now_iso,
        )


def test_agent_lease_watchdog_disjoint_and_overlapping_scopes() -> None:
    wd = AgentLeaseWatchdog(node_id="node-a")
    try:
        wd.acquire(run_id="run_1", idempotency_key="ik_1", holder="alice", ttl_sec=60, device_scope=(0, 1))
        wd.acquire(run_id="run_2", idempotency_key="ik_2", holder="bob", ttl_sec=60, device_scope=(2, 3))
        assert len(wd.active_leases()) == 2

        with pytest.raises(RuntimeError, match="already leased"):
            wd.acquire(run_id="run_3", idempotency_key="ik_3", holder="carol", ttl_sec=60, device_scope=(1, 4))

        with pytest.raises(RuntimeError, match="already leased"):
            wd.acquire(run_id="run_4", idempotency_key="ik_4", holder="dave", ttl_sec=60, device_scope=None)

        wd.renew(run_id="run_1", ttl_sec=120)
        assert wd.release(run_id="run_1") is True
        assert len(wd.active_leases()) == 1
        assert wd.release(run_id="run_2") is True
        assert wd.active_leases() == []
    finally:
        wd.shutdown()


def test_planning_fail_closed_downgrade_and_dp_routing_injection(tmp_path: Path) -> None:
    db = tmp_path / "ctrl.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    exp_repo.upsert_node(_make_node("node-1", "203.0.113.11"))
    exp_repo.upsert_node(_make_node("node-2", "203.0.113.12"))
    now_iso, _ = _now_and_exp()

    # Service 1: k8s_limit_count (non-authoritative) requesting device_scoped -> MUST fail-closed to exclusive_nodes.
    svc_non_auth = InferenceService(
        service_id="svc_dp4_direct",
        display_name="Direct DP4 Service",
        source=ServiceSource.DISCOVERED,
        target_kind=TargetKind.DIRECT,
        entry_urls=(_url("http", "203.0.113.11", 30000),),
        models=("DeepSeek-V4-Flash",),
        architecture="dp",
        dp_size=4,
        members=(
            ServiceMember(
                node_id="node-1",
                instance_id="inst-1",
                role="unified",
                physical_device_indices=(0, 1, 2, 3),
                device_attribution_source="k8s_limit_count",
            ),
        ),
        isolation_policy=IsolationPolicy.DEVICE_SCOPED,
        topology_fingerprint="fp_1",
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc_non_auth)

    # Service 2: authoritative smi + gateway target_kind.
    svc_auth_gw = InferenceService(
        service_id="svc_gw_auth",
        display_name="Gateway Service",
        source=ServiceSource.COMPOSITE,
        target_kind=TargetKind.GATEWAY,
        entry_urls=(_url("https", "llm-gw.example.invalid"),),
        models=("DeepSeek-V4-Flash",),
        architecture="pd_disaggregated",
        dp_size=1,
        members=(
            ServiceMember(
                node_id="node-1",
                instance_id="p-0",
                role="prefill",
                physical_device_indices=(0, 1, 2, 3),
                device_attribution_source="smi",
            ),
            ServiceMember(
                node_id="node-2",
                instance_id="d-0",
                role="decode",
                physical_device_indices=(4, 5, 6, 7),
                device_attribution_source="device_mount",
            ),
        ),
        isolation_policy=IsolationPolicy.DEVICE_SCOPED,
        topology_fingerprint="fp_2",
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc_auth_gw)

    planner = PlanExperimentUseCase(exp_repo, service_repo=svc_repo)

    res1 = planner.execute(
        name="direct-dp4-plan",
        stages=[
            StageSpec(
                seq_no=1,
                stage_name="s1",
                node_id="",
                service_id="svc_dp4_direct",
                profile="ab",
                load_mode=LoadMode.REMOTE,
            )
        ],
    )
    st1 = res1.plan.stages[0]
    assert st1.isolation_policy == "exclusive_nodes"
    assert any("fail-closed" in w for w in res1.warnings)
    rp1 = st1.extra_params["routing_policy"]
    assert rp1["dp_routing_owner"] == "unknown"
    assert rp1["effective_dp_size"] == 4
    assert rp1["routing_mode"] == "disabled"
    assert st1.extra_params["routing_resolution_source"] == "safe_default"
    assert any("unknown" in w for w in res1.warnings)

    res2 = planner.execute(
        name="gw-pd-plan",
        stages=[
            StageSpec(
                seq_no=1,
                stage_name="s2",
                node_id="",
                service_id="svc_gw_auth",
                profile="ab",
                load_mode=LoadMode.REMOTE,
            )
        ],
    )
    st2 = res2.plan.stages[0]
    assert st2.isolation_policy == "device_scoped"
    assert st2.member_node_ids == ("node-1", "node-2")
    assert st2.member_devices == {"node-1": (0, 1, 2, 3), "node-2": (4, 5, 6, 7)}
    rp2 = st2.extra_params["routing_policy"]
    assert rp2["dp_routing_owner"] == "external_router"
    assert rp2["routing_mode"] == "disabled"
    assert st2.extra_params["routing_sensitivity"] == "stateless_load"


def test_multinode_agent_acquire_rollback_and_blackbox_gateway(tmp_path: Path) -> None:
    db = tmp_path / "ctrl.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    exp_repo.upsert_node(_make_node("node-1", "203.0.113.11"))
    exp_repo.upsert_node(_make_node("node-2", "203.0.113.12"))
    now_iso, _ = _now_and_exp()

    svc_pd = InferenceService(
        service_id="svc_pd",
        display_name="PD Cluster",
        source=ServiceSource.COMPOSITE,
        target_kind=TargetKind.ROUTER,
        entry_urls=(_url("http", "203.0.113.10", 8080),),
        models=("DeepSeek-V4-Flash",),
        architecture="pd_disaggregated",
        members=(
            ServiceMember(node_id="node-1", role="prefill", physical_device_indices=(0, 1), device_attribution_source="smi"),
            ServiceMember(node_id="node-2", role="decode", physical_device_indices=(2, 3), device_attribution_source="smi"),
        ),
        isolation_policy=IsolationPolicy.DEVICE_SCOPED,
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc_pd)

    planner = PlanExperimentUseCase(exp_repo, service_repo=svc_repo)
    planned = planner.execute(
        name="pd-rollback-test",
        stages=[StageSpec(seq_no=1, stage_name="pd_ab", node_id="", service_id="svc_pd", profile="ab")],
    )

    failing_transport = _RecordingTransport(fail_node_id="node-2")
    orch = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=failing_transport,  # type: ignore[arg-type]
        loadgen_router=_DummyRouter(),  # type: ignore[arg-type]
        service_repo=svc_repo,
    )
    with pytest.raises(RuntimeError, match="simulated agent failure on node-2"):
        orch.confirm_and_run(
            planned.experiment.experiment_id,
            expected_version=planned.experiment.resource_version,
            idempotency_key="ik_rollback_1",
        )

    # Node-1 agent lease must have been rolled back and zero control-plane scopes remain.
    assert len(failing_transport.acquired) == 1
    assert failing_transport.acquired[0][0] == "node-1"
    assert failing_transport.acquired[0][2] == (0, 1)
    assert len(failing_transport.released) == 1
    assert failing_transport.released[0][0] == "node-1"
    assert svc_repo.list_active_lease_scopes(now_iso=now_iso) == []

    # Pure black-box external gateway (zero member nodes) runs cleanly without node leases.
    svc_ext = InferenceService(
        service_id="svc_ext_blackbox",
        display_name="External API Gateway",
        source=ServiceSource.EXTERNAL_GATEWAY,
        target_kind=TargetKind.GATEWAY,
        entry_urls=(_url("https", "api.example.invalid"),),
        models=("DeepSeek-V4-Flash",),
        members=(),
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc_ext)
    planned_ext = planner.execute(
        name="ext-gateway-run",
        stages=[StageSpec(seq_no=1, stage_name="ext_ab", node_id="", service_id="svc_ext_blackbox", profile="ab")],
    )
    ok_transport = _RecordingTransport()
    orch_ext = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=ok_transport,  # type: ignore[arg-type]
        loadgen_router=_DummyRouter(),  # type: ignore[arg-type]
        service_repo=svc_repo,
    )
    run = orch_ext.confirm_and_run(
        planned_ext.experiment.experiment_id,
        expected_version=planned_ext.experiment.resource_version,
        idempotency_key="ik_ext_1",
    )
    assert run.status == ExperimentStatus.COMPLETED
    assert ok_transport.acquired == []
