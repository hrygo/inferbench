"""Phase 3 tests: fan-out multi-node telemetry, dual-caliber card slicing & scoped HBM redline abort."""

from __future__ import annotations

import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.application.service_telemetry import (
    aggregate_member_samples,
    check_service_hbm_abort,
    collect_service_telemetry,
    slice_sample_for_devices,
)
from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.models import (
    CardTelemetry,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    NormalizedBenchResult,
    StageSpec,
    StageStatus,
    TelemetrySample,
    Vendor,
)
from inferbench.ports.loadgen import LoadGenExecutionResult


def _url(scheme: str, host: str, port: int | None = None, path: str = "") -> str:
    base = f"{scheme}://{host}"
    if port is not None:
        base = f"{base}:{port}"
    return f"{base}{path}"


def _make_sample(node_id: str, card_hbms: dict[int, float], *, retracted: int = 0) -> TelemetrySample:
    cards = tuple(
        CardTelemetry(card_index=idx, hbm_pct=hbm, util_pct=50.0 + idx)
        for idx, hbm in sorted(card_hbms.items())
    )
    peak = max(card_hbms.values()) if card_hbms else None
    avg_util = sum(50.0 + idx for idx in card_hbms) / len(card_hbms) if card_hbms else None
    return TelemetrySample(
        ts_ns=time.time_ns(),
        node_id=node_id,
        vendor=Vendor.HYGON,
        hbm_peak_pct=peak,
        card_util_avg_pct=avg_util,
        engine_retracted_total=retracted,
        cards=cards,
    )


def test_slice_sample_for_devices_dual_caliber_and_hbm_redline() -> None:
    # Cards 0..3 belong to our service (max HBM 62%); card 7 belongs to a neighbor service at 98.5%.
    sample = _make_sample(
        "node-shared",
        {0: 55.0, 1: 62.0, 2: 58.0, 3: 60.0, 4: 40.0, 5: 45.0, 6: 50.0, 7: 98.5},
    )
    scoped_hbm, scoped_util, audit_cards = slice_sample_for_devices(sample, device_indices=(0, 1, 2, 3))
    assert scoped_hbm == 62.0
    assert scoped_util == 51.5
    assert len(audit_cards) == 8
    in_scope = [c for c in audit_cards if c["in_service_scope"]]
    out_of_scope = [c for c in audit_cards if not c["in_service_scope"]]
    assert [c["card_index"] for c in in_scope] == [0, 1, 2, 3]
    assert [c["card_index"] for c in out_of_scope] == [4, 5, 6, 7]

    agg = aggregate_member_samples(
        service_id="svc_shared_a",
        samples_by_node={"node-shared": sample},
        member_devices={"node-shared": (0, 1, 2, 3)},
        member_roles={"node-shared": "unified"},
    )
    # Out-of-scope card at 98.5% must NOT falsely abort our device_scoped service.
    should_abort, reason = check_service_hbm_abort(agg, threshold_pct=95.0)
    assert should_abort is False
    assert reason == ""

    # When an in-scope card hits 96.0%, redline triggers with node attribution.
    sample_hot = _make_sample("node-shared", {0: 55.0, 1: 96.0, 2: 58.0, 3: 60.0, 7: 40.0})
    agg_hot = aggregate_member_samples(
        service_id="svc_shared_a",
        samples_by_node={"node-shared": sample_hot},
        member_devices={"node-shared": (0, 1, 2, 3)},
    )
    should_abort2, reason2 = check_service_hbm_abort(agg_hot, threshold_pct=95.0)
    assert should_abort2 is True
    assert "HBM_REDLINE:96.0%@node-shared" in reason2


def test_collect_service_telemetry_pd_role_breakdown() -> None:
    node_p = Node(node_id="node-p", hostname="node-p", host_ip="203.0.113.21", status=NodeStatus.ONLINE)
    node_d = Node(node_id="node-d", hostname="node-d", host_ip="203.0.113.22", status=NodeStatus.ONLINE)

    class _FakeTelTransport:
        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            if node.node_id == "node-p":
                return _make_sample("node-p", {0: 70.0, 1: 74.0}, retracted=1)
            return _make_sample("node-d", {4: 82.0, 5: 88.5}, retracted=2)

    agg = collect_service_telemetry(
        [node_p, node_d],
        service_id="svc_pd_1",
        transport=_FakeTelTransport(),  # type: ignore[arg-type]
        member_devices={"node-p": (0, 1), "node-d": (4, 5)},
        member_roles={"node-p": "prefill", "node-d": "decode"},
    )
    assert agg.hbm_peak_pct == 88.5
    assert agg.hbm_peak_node_id == "node-d"
    assert agg.engine_retracted_total == 3
    assert agg.role_breakdown["prefill"]["hbm_peak_pct"] == 74.0
    assert agg.role_breakdown["decode"]["hbm_peak_pct"] == 88.5


def test_scoped_slice_missing_cards_is_unknown_and_errors_are_preserved() -> None:
    sample = _make_sample("node-shared", {7: 98.5})
    scoped_hbm, scoped_util, _audit = slice_sample_for_devices(sample, device_indices=(0, 1))
    assert scoped_hbm is None
    assert scoped_util is None
    agg = aggregate_member_samples(
        service_id="svc_err",
        samples_by_node={},
        member_devices={"node-x": (0,)},
        errors_by_node={"node-x": "metrics timeout"},
    )
    assert agg.errors == {"node-x": "metrics timeout"}
    assert agg.to_dict()["errors"] == {"node-x": "metrics timeout"}


def test_orchestrator_multinode_fanout_and_hbm_abort(tmp_path: Path) -> None:
    db = tmp_path / "ctrl.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    exp_repo.upsert_node(Node(node_id="node-p", hostname="node-p", host_ip="203.0.113.21", status=NodeStatus.ONLINE))
    exp_repo.upsert_node(Node(node_id="node-d", hostname="node-d", host_ip="203.0.113.22", status=NodeStatus.ONLINE))
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    svc = InferenceService(
        service_id="svc_pd_run",
        display_name="PD Run Service",
        source=ServiceSource.COMPOSITE,
        target_kind=TargetKind.ROUTER,
        entry_urls=(_url("http", "203.0.113.20", 8080),),
        models=("DeepSeek-V4-Flash",),
        architecture="pd_disaggregated",
        members=(
            ServiceMember(node_id="node-p", role="prefill", physical_device_indices=(0, 1), device_attribution_source="smi"),
            ServiceMember(node_id="node-d", role="decode", physical_device_indices=(2, 3), device_attribution_source="smi"),
        ),
        isolation_policy=IsolationPolicy.DEVICE_SCOPED,
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc)
    planner = PlanExperimentUseCase(exp_repo, service_repo=svc_repo)

    class _SlowRouter:
        def __init__(self, sleep_sec: float = 0.05) -> None:
            self.sleep_sec = sleep_sec
            self.stopped = False

        def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
            deadline = time.monotonic() + self.sleep_sec
            while time.monotonic() < deadline and not self.stopped:
                time.sleep(0.02)
            norm = NormalizedBenchResult(
                engine=spec.engine,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=0.1,
                ttft_p50_ms=40.0,
                ttft_p95_ms=70.0,
                tpot_p95_ms=12.0,
                agg_output_tps=150.0,
            )
            return LoadGenExecutionResult(normalized=norm, traces=())

        def stop(self, engine: LoadGenEngine, job_id: str) -> None:
            self.stopped = True

    class _ServiceTransport:
        def __init__(self, *, hot_decode: bool = False, static_decode: bool = False) -> None:
            self.hot_decode = hot_decode
            self.static_decode = static_decode
            self.calls_by_node: dict[str, int] = {}

        def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, device_scope: tuple[int, ...] | None = None) -> dict[str, Any]:
            return {"run_id": run_id}

        def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
            return {"run_id": run_id}

        def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
            return {"released": True}

        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            cnt = self.calls_by_node.get(node.node_id, 0) + 1
            self.calls_by_node[node.node_id] = cnt
            if node.node_id == "node-p":
                return _make_sample("node-p", {0: 61.0, 1: 64.0, 7: 99.0})
            hbm_d = 97.5 if (self.static_decode or (self.hot_decode and cnt >= 2)) else 72.0
            return _make_sample("node-d", {2: 70.0, 3: hbm_d})

    # 1. Normal run: fan-out collects both nodes, out-of-scope card 7 @ 99% does NOT abort, summary persisted.
    plan_ok = planner.execute(
        name="pd-ok",
        stages=[StageSpec(seq_no=1, stage_name="s1", node_id="", service_id="svc_pd_run", profile="ab")],
    )
    t_ok = _ServiceTransport(hot_decode=False)
    orch_ok = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=t_ok,  # type: ignore[arg-type]
        loadgen_router=_SlowRouter(0.05),  # type: ignore[arg-type]
        service_repo=svc_repo,
        telemetry_interval_sec=0.05,
    )
    run_ok = orch_ok.confirm_and_run(
        plan_ok.experiment.experiment_id,
        expected_version=plan_ok.experiment.resource_version,
        idempotency_key="ik_pd_ok",
    )
    assert run_ok.status == ExperimentStatus.COMPLETED
    assert t_ok.calls_by_node["node-p"] >= 2
    assert t_ok.calls_by_node["node-d"] >= 2
    stages = exp_repo.list_run_stages(run_ok.run_id)
    svc_tel = stages[0].metrics["extra"]["service_telemetry"]
    assert svc_tel["service_id"] == "svc_pd_run"
    assert svc_tel["hbm_peak_pct"] == 72.0
    assert "prefill" in svc_tel["role_breakdown"]
    assert "decode" in svc_tel["role_breakdown"]

    # 1b. Stable high static reservation (97.5% floor and 97.5% measured) must not emit a false high-water warning.
    plan_static = planner.execute(
        name="pd-static",
        stages=[StageSpec(seq_no=1, stage_name="s1_static", node_id="", service_id="svc_pd_run", profile="ab")],
    )
    static_events: list[dict[str, Any]] = []
    router_static = _SlowRouter(0.15)
    orch_static = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=_ServiceTransport(hot_decode=True, static_decode=True),  # type: ignore[arg-type]
        loadgen_router=router_static,  # type: ignore[arg-type]
        service_repo=svc_repo,
        telemetry_interval_sec=0.05,
        event_callback=static_events.append,
    )
    run_static = orch_static.confirm_and_run(
        plan_static.experiment.experiment_id,
        expected_version=plan_static.experiment.resource_version,
        idempotency_key="ik_pd_static",
    )
    assert run_static.status == ExperimentStatus.COMPLETED
    assert router_static.stopped is False
    assert not [e for e in static_events if e.get("type") == "hbm_high_water"]
    assert not [e for e in static_events if e.get("type") == "safety_gate_tripped"]

    # 2a. Default warn-only mode: hot decode member (card 3 @ 97.5%) emits hbm_high_water WARN once without aborting.
    plan_warn = planner.execute(
        name="pd-hot-warn",
        stages=[StageSpec(seq_no=1, stage_name="s2_warn", node_id="", service_id="svc_pd_run", profile="ab")],
    )
    warn_events: list[dict[str, Any]] = []
    router_warn = _SlowRouter(0.2)
    orch_warn = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=_ServiceTransport(hot_decode=True),  # type: ignore[arg-type]
        loadgen_router=router_warn,  # type: ignore[arg-type]
        service_repo=svc_repo,
        telemetry_interval_sec=0.05,
        event_callback=warn_events.append,
    )
    run_warn = orch_warn.confirm_and_run(
        plan_warn.experiment.experiment_id,
        expected_version=plan_warn.experiment.resource_version,
        idempotency_key="ik_pd_hot_warn",
    )
    assert run_warn.status == ExperimentStatus.FAILED
    assert router_warn.stopped is False
    hbm_warns = [e for e in warn_events if e.get("type") == "hbm_high_water"]
    assert len(hbm_warns) == 1
    assert hbm_warns[0].get("node_id") == "node-d"
    assert hbm_warns[0].get("pressure_pct") == 97.5
    assert not [e for e in warn_events if e.get("type") == "safety_gate_tripped"]
    warn_stages = exp_repo.list_run_stages(run_warn.run_id)
    assert warn_stages[0].error is None
    assert warn_stages[0].gate_verdict.value == "FAIL"

    # 2b. Explicit hbm_abort_pct: hot decode member (card 3 @ 97.5%) triggers LIVE_SAFETY_GATE_TRIPPED and stops the stage!
    plan_hot = planner.execute(
        name="pd-hot",
        stages=[
            StageSpec(
                seq_no=1,
                stage_name="s2",
                node_id="",
                service_id="svc_pd_run",
                profile="ab",
                extra_params={"execution_policy": {"hbm_abort_pct": 95.0}},
            )
        ],
    )
    router_hot = _SlowRouter(1.5)
    orch_hot = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=_ServiceTransport(hot_decode=True),  # type: ignore[arg-type]
        loadgen_router=router_hot,  # type: ignore[arg-type]
        service_repo=svc_repo,
        telemetry_interval_sec=0.05,
    )
    run_hot = orch_hot.confirm_and_run(
        plan_hot.experiment.experiment_id,
        expected_version=plan_hot.experiment.resource_version,
        idempotency_key="ik_pd_hot",
    )
    assert run_hot.status == ExperimentStatus.FAILED
    assert router_hot.stopped is True
    hot_stages = exp_repo.list_run_stages(run_hot.run_id)
    assert hot_stages[0].error is not None
    assert hot_stages[0].error.code == "LIVE_SAFETY_GATE_TRIPPED"
    assert "node-d" in hot_stages[0].error.message


def test_orchestrator_fanout_handles_none_retracted_delta_from_external_engine(tmp_path: Path) -> None:
    """External engines (evalscope/vllm/sglang) set retracted_delta=None; fanout merge must not crash on int(None)."""
    db = tmp_path / "ctrl_none_ret.db"
    exp_repo = SqliteExperimentRepo(db)
    svc_repo = SqliteServiceRepo(db)
    artifacts = LocalArtifactStore(tmp_path / "artifacts_none_ret")
    exp_repo.upsert_node(Node(node_id="HG-231", hostname="HG-231", host_ip="203.0.113.31", status=NodeStatus.ONLINE))
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    svc = InferenceService(
        service_id="svc_hg231_smoke",
        display_name="HG-231 Smoke Service",
        source=ServiceSource.DISCOVERED,
        target_kind=TargetKind.DIRECT,
        entry_urls=(_url("http", "203.0.113.31", 30000),),
        models=("Qwen3-Coder",),
        architecture="single_node",
        members=(
            ServiceMember(node_id="HG-231", role="unified", physical_device_indices=(0, 1, 2, 3), device_attribution_source="smi"),
        ),
        isolation_policy=IsolationPolicy.DEVICE_SCOPED,
        created_at=now_iso,
        updated_at=now_iso,
    )
    svc_repo.upsert_service(svc)
    planner = PlanExperimentUseCase(exp_repo, service_repo=svc_repo)

    class _ExternalNoneRetractedRouter:
        def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
            norm = NormalizedBenchResult(
                engine=LoadGenEngine.EVALSCOPE,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=0.2,
                ttft_p50_ms=35.0,
                ttft_p95_ms=55.0,
                tpot_p95_ms=10.0,
                agg_output_tps=180.0,
                retracted_delta=None,
                ttft_gt_120s_count=None,
                extra={"semantic_scope": "generic"},
            )
            return LoadGenExecutionResult(normalized=norm, traces=())

        def stop(self, engine: LoadGenEngine, job_id: str) -> None:
            return None

    class _SingleNodeTransport:
        def __init__(self) -> None:
            self.retracted_calls = 0

        def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, device_scope: tuple[int, ...] | None = None) -> dict[str, Any]:
            return {"run_id": run_id}

        def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
            return {"run_id": run_id}

        def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
            return {"released": True}

        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            self.retracted_calls += 1
            retracted = 1 if self.retracted_calls == 1 else 4
            return _make_sample("HG-231", {0: 60.0, 1: 62.0, 2: 61.0, 3: 63.0}, retracted=retracted)

    plan = planner.execute(
        name="baseline-smoke-none-retracted",
        stages=[
                StageSpec(
                    seq_no=1,
                    stage_name="02_baseline_smoke",
                    node_id="",
                    service_id="svc_hg231_smoke",
                    profile="smoke",
                    engine=LoadGenEngine.EVALSCOPE,
                    extra_params={"acceptance_criteria": {"retracted_delta_max": 3}},
                )
        ],
    )
    transport = _SingleNodeTransport()
    orch = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=transport,  # type: ignore[arg-type]
        loadgen_router=_ExternalNoneRetractedRouter(),  # type: ignore[arg-type]
        service_repo=svc_repo,
        # Keep the background monitor from polling so the only two samples are
        # the pre-stage and post-stage fanout aggregates.
        telemetry_interval_sec=60.0,
    )
    run = orch.confirm_and_run(
        plan.experiment.experiment_id,
        expected_version=plan.experiment.resource_version,
        idempotency_key="ik_smoke_none_ret",
    )
    assert run.status == ExperimentStatus.COMPLETED
    stages = exp_repo.list_run_stages(run.run_id)
    assert stages[0].error is None
    assert transport.retracted_calls == 2
    assert stages[0].metrics["retracted_delta"] == 3
    assert stages[0].metrics["ttft_gt_120s_count"] is None


def test_poll_local_bench_handles_explicit_null_integer_fields(tmp_path: Path) -> None:
    """LOCAL_AGENT result and trace JSON may carry explicit nulls for integer fields."""
    db = tmp_path / "ctrl_local_null.db"
    exp_repo = SqliteExperimentRepo(db)
    artifacts = LocalArtifactStore(tmp_path / "artifacts_local_null")
    exp_repo.upsert_node(Node(node_id="node-local", hostname="node-local", host_ip="203.0.113.40", status=NodeStatus.ONLINE))
    planner = PlanExperimentUseCase(exp_repo)

    class _NullIntsLocalTransport:
        def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, device_scope: tuple[int, ...] | None = None) -> dict[str, Any]:
            return {"run_id": run_id}

        def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
            return {"run_id": run_id}

        def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
            return {"released": True}

        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            return TelemetrySample(
                ts_ns=time.time_ns(),
                node_id=node.node_id,
                vendor=Vendor.HYGON,
                hbm_peak_pct=60.0,
                host_ram_pct=55.0,
                engine_retracted_total=None,
            )

        def start_local_bench(self, node: Node, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
            return {"ok": True, "job_id": job_id, "status": "running"}

        def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
            return {
                "status": "completed",
                "result": {
                    "model": "DeepSeek-V4-Flash",
                    "concurrency": None,
                    "total_requests": None,
                    "ok_count": None,
                    "error_count": None,
                    "wall_sec": None,
                    "ttft_p50_ms": 35.0,
                    "ttft_p95_ms": 55.0,
                    "tpot_p95_ms": 10.0,
                    "agg_output_tps": 180.0,
                    "hbm_peak_pct": 60.0,
                    "ram_peak_pct": 55.0,
                    "cache_hit_rate": None,
                    "retracted_delta": None,
                    "ttft_gt_120s_count": None,
                },
                "traces": [
                    {
                        "req_id": "trace-explicit-null-ints",
                        "ts_start_ns": None,
                        "ts_end_ns": None,
                        "template_id": "chat",
                        "prompt_sha256": "0" * 64,
                        "prompt_tokens": None,
                        "completion_tokens": None,
                        "ttft_ms": 40.0,
                        "tpot_ms": 12.0,
                        "itl_ms": None,
                        "e2e_ms": None,
                        "finish_reason": "stop",
                        "http_status": None,
                        "error_code": "",
                        "worker_url": "",
                        "user_id": "",
                        "turn_idx": None,
                        "content_empty": False,
                        "tag_leak_flag": False,
                    }
                ],
            }

        def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
            return True

    class _UnusedRouter:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("LOCAL_AGENT stage must not call the remote loadgen router")

        def stop(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("LOCAL_AGENT stage must not call the remote loadgen router")

    plan = planner.execute(
        name="local-bench-null-integers",
        stages=[
            StageSpec(
                seq_no=1,
                stage_name="local_smoke_null_ints",
                node_id="node-local",
                profile="smoke",
                load_mode=LoadMode.LOCAL_AGENT,
                concurrency=7,
                num_requests=11,
            )
        ],
    )
    transport = _NullIntsLocalTransport()
    orch = AutonomousRunUseCase(
        repo=exp_repo,
        artifacts=artifacts,
        transport=transport,  # type: ignore[arg-type]
        loadgen_router=_UnusedRouter(),  # type: ignore[arg-type]
        telemetry_interval_sec=60.0,
    )
    run = orch.confirm_and_run(
        plan.experiment.experiment_id,
        expected_version=plan.experiment.resource_version,
        idempotency_key="ik_local_null_ints",
    )

    assert run.status == ExperimentStatus.COMPLETED
    stages = exp_repo.list_run_stages(run.run_id)
    assert len(stages) == 1
    stage = stages[0]
    assert stage.status == StageStatus.COMPLETED
    # Explicit nulls stay "unobserved": they warn instead of hard-failing the gate.
    assert stage.gate_verdict == GateVerdict.WARN
    assert stage.error is None
    metrics = stage.metrics
    assert metrics["concurrency"] == 7
    assert metrics["total_requests"] == 11
    assert metrics["ok_count"] == 0
    assert metrics["error_count"] == 0
    assert metrics["wall_sec"] == 0.0
    assert metrics["retracted_delta"] is None
    assert metrics["ttft_gt_120s_count"] is None
    checks = {check["name"]: check for check in metrics["gate_checks"]}
    for metric_name in ("retracted_delta", "ttft_gt_120s_count"):
        assert checks[metric_name]["actual"] == "unavailable"
        assert checks[metric_name]["passed"] is False

    run_dir = artifacts.init_run_dir(plan.experiment.experiment_id, run.run_id)
    with gzip.open(run_dir / "requests.jsonl.gz", "rt", encoding="utf-8") as fh:
        traces = [json.loads(line) for line in fh if line.strip()]
    assert len(traces) == 1
    trace = traces[0]
    assert trace["req_id"] == "trace-explicit-null-ints"
    assert trace["ts_start_ns"] == 0
    assert trace["ts_end_ns"] == 0
    assert trace["prompt_tokens"] == 0
    assert trace["completion_tokens"] == 0
    assert trace["http_status"] == 200
    assert trace["turn_idx"] == 0


def test_collect_service_telemetry_falls_back_to_auto_discovery_on_http_400() -> None:
    from inferbench.application.service_telemetry import _clear_rejected_metrics_url_cache
    from inferbench.domain.models import ErrorEnvelope, ErrorLayer
    from inferbench.ports.transport import NodeTransportError

    _clear_rejected_metrics_url_cache()
    calls: list[tuple[str, tuple[str, ...]]] = []
    explicit_url = f"http://{node_ip}:8000/metrics" if (node_ip := "10.0.0.99") else ""

    class _RejectExplicitUrlsTransport:
        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            calls.append((node.node_id, tuple(metrics_urls)))
            if metrics_urls:
                raise NodeTransportError(
                    ErrorEnvelope(
                        layer=ErrorLayer.NODE_AGENT,
                        code="AGENT_HTTP_400",
                        message=f"Node {node.node_id} returned HTTP 400 on /v1/collect/metrics",
                        retryable=False,
                    )
                )
            return _make_sample(node.node_id, {0: 55.0, 1: 58.0}, retracted=2)

    node = Node(node_id="HG-231", hostname="HG-231", host_ip="203.0.113.31", status=NodeStatus.ONLINE)
    agg = collect_service_telemetry(
        [node],
        service_id="svc_hg231_fallback",
        transport=_RejectExplicitUrlsTransport(),  # type: ignore[arg-type]
        member_devices={"HG-231": (0, 1)},
        member_metrics_urls={"HG-231": (explicit_url,)},
        member_roles={"HG-231": "unified"},
    )
    assert not agg.errors
    assert len(agg.records) == 1
    assert agg.records[0].scoped_hbm_peak_pct == 58.0
    assert agg.records[0].metrics_fallback == "auto_discovery"
    assert agg.records[0].to_dict()["metrics_fallback"] == "auto_discovery"
    assert agg.engine_retracted_total == 2
    assert calls == [
        ("HG-231", (explicit_url,)),
        ("HG-231", ()),
    ]

    # Second immediate poll skips the rejected explicit URL within cooldown window.
    calls.clear()
    agg2 = collect_service_telemetry(
        [node],
        service_id="svc_hg231_fallback",
        transport=_RejectExplicitUrlsTransport(),  # type: ignore[arg-type]
        member_devices={"HG-231": (0, 1)},
        member_metrics_urls={"HG-231": (explicit_url,)},
        member_roles={"HG-231": "unified"},
    )
    assert not agg2.errors
    assert agg2.records[0].metrics_fallback == "auto_discovery"
    assert calls == [("HG-231", ())]

    # Non-400 errors (e.g. auth failure) must never silently fall back.
    calls.clear()

    class _AuthErrorTransport:
        def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
            calls.append((node.node_id, tuple(metrics_urls)))
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="AGENT_HTTP_401",
                    message=f"Node {node.node_id} returned HTTP 401 on /v1/collect/metrics",
                    retryable=False,
                )
            )

    agg_auth = collect_service_telemetry(
        [node],
        service_id="svc_hg231_auth",
        transport=_AuthErrorTransport(),  # type: ignore[arg-type]
        member_devices={"HG-231": (0, 1)},
        member_metrics_urls={"HG-231": (explicit_url,)},
        member_roles={"HG-231": "unified"},
    )
    assert "HG-231" in agg_auth.errors
    assert calls == [("HG-231", (explicit_url,))]
