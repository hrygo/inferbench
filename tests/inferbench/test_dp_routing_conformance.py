"""Conformance tests for topology-aware atomic routing domain + executor contracts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from inferbench.adapters.loadgen.dp_routing_executor import (
    MissingSessionKeyError,
    RoutingAbortedError,
    RoutingExecutor,
    RoutingResponse,
)
from inferbench.adapters.loadgen.dp_routing_wire import classify_routing_rejection
from inferbench.domain.routing_metrics import evaluate_dp_skew, merge_shard_routing_metrics
from inferbench.domain.routing_policy import (
    DPRoutingPolicy,
    canonical_crc32,
    crc32_session_route,
    normalize_entry_urls,
    normalize_legacy_routing_inputs,
    resolve_routing_policy,
    rr_rank,
)


def _req(uid: str = "u-1"):
    return SimpleNamespace(
        req_id="r1",
        user_id=uid,
        worker_url="http://a.example.invalid/v1/chat/completions",
        payload={"messages": [{"role": "user", "content": "hi"}]},
    )


def test_policy_derived_capabilities_and_normalization() -> None:
    p = DPRoutingPolicy(
        dp_routing_owner="client_routed", effective_dp_size=4,
        routing_mode="hash_modulo", wire_mode="json_body",
    )
    assert p.injects_dp_rank and not p.injects_session_header
    p2 = DPRoutingPolicy(
        dp_routing_owner="external_router", routing_mode="session_header_only",
        wire_mode="session_header",
    )
    assert not p2.injects_dp_rank and p2.injects_session_header
    assert normalize_entry_urls([
        "HTTP://B.Example.INVALID:80/v1/", "http://a.example.invalid:443/v1",
        "http://b.example.invalid/v1", "https://c.example.invalid:443/x",
    ]) == (
        "http://a.example.invalid:443/v1", "http://b.example.invalid/v1",
        "https://c.example.invalid/x",
    )


def test_matrix_and_url_axis() -> None:
    client = resolve_routing_policy(
        routing_sensitivity="stateless_load", dp_routing_owner="client_routed",
        effective_dp_size=4, routing_wire_protocol="json_body", entry_urls=["http://b.example/v1", "http://a.example/v1"],
    )
    assert client.policy.routing_mode == "round_robin"
    assert client.policy.routing_fallback_mode == "best_effort"
    assert client.policy.url_routing_mode == "round_robin"
    assert client.resolution_source == "multi_endpoint"

    aff = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="client_routed",
        effective_dp_size=4, routing_wire_protocol="http_header", entry_urls=["http://b.example/v1", "http://a.example/v1"],
    )
    assert aff.policy.routing_mode == "hash_modulo"
    assert aff.policy.routing_fallback_mode == "strict"
    assert aff.policy.wire_mode == "http_header"
    assert aff.policy.url_routing_mode == "crc32_session_route"

    internal = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="service_internal", effective_dp_size=4,
    )
    assert (internal.policy.routing_mode, internal.policy.wire_mode) == ("session_header_only", "session_header")

    unknown = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="unknown", effective_dp_size=4,
    )
    assert (unknown.policy.routing_mode, unknown.policy.wire_mode) == ("disabled", "none")
    assert unknown.warnings
    assert rr_rank(1, 0, 3, 4) == 1 and rr_rank(1, 1, 3, 4) == 0


def test_crc32_and_routing_rejection_narrowing() -> None:
    assert canonical_crc32("u-1") == __import__("zlib").crc32(b"u-1") & 0xFFFFFFFF
    urls = ("http://a.example/v1", "http://b.example/v1")
    assert crc32_session_route("u-1", urls) == urls[canonical_crc32("u-1") % 2]
    assert classify_routing_rejection(422, '{"detail":{"code":"DPRoutingUnavailable","message":"routed_dp_rank not supported"}}')
    assert classify_routing_rejection(422, '{"detail":"x-data-parallel-rank unexpected keyword"}')
    assert not classify_routing_rejection(503, "service unavailable")
    assert not classify_routing_rejection(422, '{"detail":"type error: int expected"}')
    cfg, warns = normalize_legacy_routing_inputs({"dp_rank_mode": "auto", "dp_size": 4})
    assert cfg.get("effective_dp_size") == 4 and warns
    with pytest.raises(ValueError):
        normalize_legacy_routing_inputs({"dp_rank_mode": "auto", "topology_auto": False})


def test_executor_dp_fallback_then_disabled_and_url_fallback() -> None:
    policy = DPRoutingPolicy(
        dp_routing_owner="client_routed", effective_dp_size=4,
        routing_mode="round_robin", wire_mode="json_body",
        routing_fallback_mode="best_effort", url_routing_mode="round_robin",
    )
    ex = RoutingExecutor(policy, urls=["http://b.example/v1", "http://a.example/v1"], routing_sensitivity="stateless_load")
    calls = []
    def send(att):
        calls.append((att.url, att.body.get("routed_dp_rank"), att.headers.get("X-Session-Id")))
        if len(calls) == 1:
            return RoutingResponse(422, '{"detail":"routed_dp_rank not supported"}')
        return RoutingResponse(200)
    _res, outcome = ex.execute(_req(), send)
    assert outcome.state == "DISABLED_FALLBACK"
    assert calls[0][0] == calls[1][0] and calls[1][1] is None
    m = ex.shard_metrics()
    assert m["dp_rank_fallback_count"] == 1 and m["dp_rank_distribution"] == {"unrouted": 1}
    # Subsequent requests are not injected at all.
    ex.execute(_req("u-2"), send)
    assert calls[-1][1] is None and ex.dp_rank_distribution["unrouted"] >= 2

    ex2 = RoutingExecutor(policy, urls=["http://b.example/v1", "http://a.example/v1"], routing_sensitivity="stateless_load")
    seq: list[str] = []
    def send2(att):
        seq.append(att.url)
        if len(seq) == 1:
            return RoutingResponse(503, "upstream unavailable")
        return RoutingResponse(200)
    ex2.execute(_req(), send2)
    assert len(seq) == 2 and seq[0] != seq[1]
    assert ex2.url_route_fallback_count == 1


def test_executor_strict_aborts_and_affinity_fails_fast() -> None:
    strict = DPRoutingPolicy(
        dp_routing_owner="client_routed", effective_dp_size=4,
        routing_mode="hash_modulo", wire_mode="json_body", routing_fallback_mode="strict",
    )
    ex = RoutingExecutor(strict, routing_sensitivity="session_affinity_required")
    with pytest.raises(MissingSessionKeyError):
        ex.execute(_req(uid=""), lambda att: RoutingResponse(200))
    for i in range(2):
        _r, outcome = ex.execute(_req(f"u-{i}"), lambda att: RoutingResponse(422, '{"detail":"routed_dp_rank not supported"}'))
        assert outcome.tainted and outcome.state in ("ACTIVE", "TAINTED")
    with pytest.raises(RoutingAbortedError) as ei:
        ex.execute(_req("u-3"), lambda att: RoutingResponse(422, '{"detail":"routed_dp_rank not supported"}'))
    assert ei.value.shard_metrics["state"] == "ABORTED"


def test_metrics_merge_and_skew_starvation() -> None:
    skew = evaluate_dp_skew({"0": 40, "1": 0}, 2)
    assert skew["evaluated"] and skew["skewed"] and skew["zero_traffic_ranks"] == [1] and skew["skew_ratio"] is None
    assert not evaluate_dp_skew({"0": 5, "1": 0}, 2)["evaluated"]
    merged = merge_shard_routing_metrics([
        {"shard_id": 0, "dp_rank_distribution": {"0": 2, "1": 1}, "dp_rank_fallback_count": 1,
         "tainted": True, "taint_reason": "dp_routing_rejected", "state": "DISABLED_FALLBACK", "fallback_active": True, "routing_degraded": True},
        {"shard_id": 1, "dp_rank_distribution": {"unrouted": 3}, "state": "ACTIVE"},
    ], effective_dp_size=2)
    assert merged["dp_rank_distribution"] == {"0": 2, "1": 1, "unrouted": 3}
    assert merged["dp_rank_fallback_count"] == 1 and merged["shards_tainted"] == [0]
    assert merged["shards_fallback_count"] == 1 and merged["routing_degraded"] and merged["tainted"]


def test_merge_infers_dp_width_from_highest_rank_not_key_count() -> None:
    # Rank 1 got zero traffic, so it is absent from the distribution.
    # Inferring dp from the number of distinct rank keys (2) would drop
    # rank 2's samples from routed_completed and lower the sample floor.
    merged = merge_shard_routing_metrics([
        {"shard_id": 0, "dp_rank_distribution": {"0": 60, "2": 60}},
    ])
    assert merged["effective_dp_size"] == 3
    skew = merged["dp_skew"]
    assert skew["routed_completed"] == 120
    assert skew["evaluated"] and skew["skewed"] and skew["zero_traffic_ranks"] == [1]


def test_merge_canonicalizes_numeric_rank_keys() -> None:
    merged = merge_shard_routing_metrics([
        {"shard_id": 0, "dp_rank_distribution": {"01": 30}},
        {"shard_id": 1, "dp_rank_distribution": {"1": 30, "0": 60}},
    ])
    assert merged["dp_rank_distribution"] == {"0": 60, "1": 60}
    assert merged["effective_dp_size"] == 2
    assert merged["dp_skew"]["routed_completed"] == 120
    assert not merged["dp_skew"]["skewed"]


def test_merge_inferred_dp_width_is_capped_for_corrupt_rank_keys() -> None:
    # A corrupt huge rank key must not infer a billion-wide DP and make
    # skew evaluation iterate that many ranks.
    merged = merge_shard_routing_metrics([
        {"shard_id": 0, "dp_rank_distribution": {"0": 60, "1000000000": 60}},
    ])
    assert merged["effective_dp_size"] == 1
    assert not merged["dp_skew"]["evaluated"]


def test_attn_dp_size_survives_stage_a_without_gate0_probe() -> None:
    from inferbench.adapters.loadgen.runtime_routing import (
        PreparedRouting,
        attach_routing_metadata,
    )

    resolved = resolve_routing_policy(
        routing_sensitivity="stateless_load", dp_routing_owner="client_routed",
        effective_dp_size=4, attn_dp_size=4, routing_wire_protocol="json_body",
    )
    assert resolved.policy.attn_dp_size == 4
    executor = RoutingExecutor(resolved.policy)
    prepared = PreparedRouting(
        executor=executor,
        policy=resolved.policy,
        routing_sensitivity="stateless_load",
        resolution_source=resolved.resolution_source,
        warnings=list(resolved.warnings),
        gate0_probe=None,
    )
    meta = attach_routing_metadata({}, prepared)
    assert meta["attn_dp_size"] == 4
    assert meta["dp_rank_routing"]["attn_dp_size"] == 4

    probe = {
        "attn_dp_size": 2, "effective_dp_size": 2, "dp_routing_owner": "client_routed",
        "reachable": True, "skipped_due_auth": False,
    }
    prepared.gate0_probe = probe
    meta = attach_routing_metadata({}, prepared)
    assert meta["attn_dp_size"] == 2


@pytest.mark.parametrize(
    "probe_result",
    [
        {
            "reachable": False, "status_code": 503, "dp_routing_owner": "unknown",
            "effective_dp_size": 1, "attn_dp_size": 1, "wire_mode": "none",
            "detection_source": "unknown",
        },
        {
            "reachable": True, "status_code": 403, "dp_routing_owner": "unknown",
            "effective_dp_size": 1, "attn_dp_size": 1, "wire_mode": "none",
            "detection_source": "unknown", "skipped_due_auth": True,
        },
    ],
)
def test_failed_gate0_probe_preserves_stage_a_attn_metadata(probe_result) -> None:
    from types import SimpleNamespace

    from inferbench.adapters.loadgen.runtime_routing import (
        attach_routing_metadata,
        prepare_runtime_executor,
    )
    from inferbench.ports.routing_probe import RoutingProbeResult

    resolved = resolve_routing_policy(
        routing_sensitivity="stateless_load", dp_routing_owner="client_routed",
        effective_dp_size=4, attn_dp_size=4, routing_wire_protocol="json_body",
    )
    spec = SimpleNamespace(
        extra_params={
            "routing_policy": resolved.policy.to_dict(),
            "routing_resolution_source": "service_topology",
        },
        target_urls=("http://203.0.113.5:30000",),
        profile="",
    )
    result = RoutingProbeResult(**probe_result)
    prepared = prepare_runtime_executor(spec, [], probe=SimpleNamespace(probe=lambda *a, **k: result))

    assert prepared.gate0_probe is not None
    assert prepared.gate0_probe["attn_dp_size"] == 1
    assert prepared.policy.attn_dp_size == 4
    meta = attach_routing_metadata({}, prepared)
    assert meta["attn_dp_size"] == 4
    assert meta["dp_rank_routing"]["attn_dp_size"] == 4


def test_conflicting_dp_and_attn_observations_fall_back_to_effective_one() -> None:
    from inferbench.application.topology_service import derive_cluster_routing_metadata
    from inferbench.domain.topology import compute_effective_dp_size

    res = compute_effective_dp_size(4, 8)
    assert res.effective_dp_size == 1 and res.conflict and res.warnings

    # Discovery-collapsed shape: dp_size already reduced to 1, attn_dp_size kept
    # at the observed 8 with the conflict flag set by the collector.
    conflict_member = {
        "node_id": "n1",
        "engine": "sglang",
        "role": "unified",
        "parallelism": {"dp_size": 1, "attn_dp_size": 8},
        "ext": {
            "dp_topology_conflict": True,
            "dp_warnings": ["topology dp conflict"],
            "dp_detection_source": "server_info",
        },
    }
    meta = derive_cluster_routing_metadata([conflict_member], "standalone")
    assert meta["effective_dp_size"] == 1
    assert meta["dp_routing_owner"] == "unknown"
    assert meta["routing_wire_protocol"] == "none"
    assert meta["routing_warnings"]

    # A raw unequal pair without the discovery flag is a conflict as well.
    raw_member = {
        "node_id": "n1",
        "engine": "sglang",
        "role": "unified",
        "parallelism": {"dp_size": 4, "attn_dp_size": 8},
        "ext": {},
    }
    raw = derive_cluster_routing_metadata([raw_member], "standalone")
    assert raw["effective_dp_size"] == 1
    assert raw["dp_routing_owner"] == "unknown"
    assert raw["routing_wire_protocol"] == "none"


def test_collector_conflict_survives_into_service_routing_metadata() -> None:
    import json
    from pathlib import Path

    from inferbench.adapters.collectors.inference_discovery import collect_node_topology
    from inferbench.application.topology_service import derive_cluster_routing_metadata

    responses = {
        "http://127.0.0.1:30000/v1/models": (200, json.dumps({"data": [{"id": "DeepSeek-R1"}]})),
        "http://127.0.0.1:30000/health": (200, "{}"),
        "http://127.0.0.1:30000/server_info": (
            200,
            json.dumps({"version": "0.5.0", "dp_size": 4, "attn_dp_size": 8, "tp_size": 8}),
        ),
        "http://127.0.0.1:30000/metrics": (
            200,
            "# HELP sglang:num_running_reqs r\nsglang:num_running_reqs 4\n",
        ),
    }

    def fake_get(url: str, _timeout: float) -> tuple[int, str]:
        if url in responses:
            return responses[url]
        raise ConnectionRefusedError(url)

    snap = collect_node_topology(
        node_id="HG-01",
        host_ip="10.0.0.1",
        process_entries=[(30000, 555, "python3", ["python3", "-m", "sglang.launch_server", "--tp-size", "8"])],
        http_get=fake_get,
        fs_root=Path("/nonexistent-fs-root"),
    )
    svc = snap.services[0]
    assert (svc.parallelism.dp_size, svc.parallelism.attn_dp_size) == (1, 8)
    assert svc.ext.get("dp_topology_conflict") is True
    meta = derive_cluster_routing_metadata([svc.to_dict()], "standalone")
    assert meta["effective_dp_size"] == 1
    assert meta["dp_routing_owner"] == "unknown"
    assert meta["routing_wire_protocol"] == "none"

def test_strict_routing_abort_marks_failed_stage_tainted(tmp_path) -> None:
    from types import SimpleNamespace

    from inferbench.application.atom_catalog import compose_experiment_spec
    from inferbench.domain.models import ActorKind, ExperimentStatus, StageStatus
    from inferbench.interfaces.control_api.service import ControlPlaneService
    from tests.inferbench.test_engine_capability_matrix import _StubTransport

    class _AbortRouter:
        def availability(self, engine_type):
            return SimpleNamespace(available=True, version="", source="", detail="")

        def run(self, spec, *, work_dir, job_id="", progress_cb=None):
            raise RoutingAbortedError(
                "strict DP routing rejection abort threshold reached",
                shard_metrics={
                    "shard_id": 0,
                    "state": "ABORTED",
                    "aborted": True,
                    "tainted": True,
                    "dp_rank_distribution": {"0": 3},
                },
            )

        def stop(self, engine_type, job_id):
            return True

    svc = ControlPlaneService(
        state_dir=tmp_path / "ctrl",
        transport=_StubTransport(),
        loadgen_router=_AbortRouter(),
    )
    svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
    spec = compose_experiment_spec(node_id="node-a", atom_ids=["baseline_smoke"], engine="httpx")
    planned = svc.plan_experiment(spec)
    svc.orchestrator._max_retries = 0
    run = svc.orchestrator.confirm_and_run(
        planned["experiment"]["experiment_id"],
        expected_version=1,
        idempotency_key="idem-routing-abort-1",
        actor=ActorKind.HUMAN,
    )
    assert run.status == ExperimentStatus.FAILED
    stage = svc.repo.list_run_stages(run.run_id)[0]
    assert stage.status == StageStatus.FAILED
    assert stage.error is not None and stage.error.code == "DP_ROUTING_ABORTED"
    assert stage.metrics["tainted"] is True
    assert stage.metrics["state"] == "ABORTED"


def test_attach_single_process_metrics_runs_skew_detection() -> None:
    from inferbench.adapters.loadgen.runtime_routing import PreparedRouting, attach_routing_metadata

    resolved = resolve_routing_policy(
        routing_sensitivity="stateless_load", dp_routing_owner="client_routed",
        effective_dp_size=2, routing_wire_protocol="json_body",
    )
    executor = RoutingExecutor(resolved.policy)
    executor.dp_rank_distribution = {"0": 40, "1": 0}
    executor.routed_completed = 40
    prepared = PreparedRouting(
        executor=executor, policy=resolved.policy,
        routing_sensitivity="stateless_load", resolution_source="service_topology",
        warnings=list(resolved.warnings),
    )
    meta = attach_routing_metadata({}, prepared)
    assert meta["dp_skew"]["evaluated"] is True
    assert meta["dp_skew"]["skewed"] is True
    assert meta["dp_skew"]["zero_traffic_ranks"] == [1]
    assert meta["dp_skew"]["routed_completed"] == 40
    assert meta["routing_skew"] == meta["dp_skew"]
    assert meta["dp_rank_routing"]["dp_skew"]["skewed"] is True
    assert len(meta["routing_shards"]) == 1 and meta["routing_shards"][0]["shard_id"] == 0
    assert meta["routing_degraded"] is True


@pytest.mark.parametrize(
    ("kind", "architecture"),
    [("gateway", "direct"), ("router", "direct"), ("direct", "pd_disaggregated")],
)
def test_gateway_router_kinds_override_persisted_routing_owner(kind, architecture) -> None:
    resolved = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="client_routed",
        effective_dp_size=4, routing_wire_protocol="json_body",
        target_kind=kind, architecture=architecture,
    )
    assert resolved.policy.dp_routing_owner == "external_router"
    assert resolved.policy.routing_mode == "session_header_only"
    assert resolved.policy.wire_mode == "session_header"

    explicit = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="client_routed",
        effective_dp_size=4, routing_wire_protocol="json_body",
        target_kind=kind, architecture=architecture,
        explicit_overrides={"dp_routing_owner": "client_routed"},
    )
    assert explicit.policy.dp_routing_owner == "client_routed"
    assert explicit.policy.routing_mode == "hash_modulo"
    assert explicit.policy.wire_mode == "json_body"


class _Gate0Probe:
    def __init__(self, result, wire_result=("none", ())):
        self.result = result
        self.wire_result = wire_result
        self.probe_calls: list[dict] = []
        self.wire_calls: list[dict] = []

    def probe(self, base_url, **kwargs):
        self.probe_calls.append({"base_url": base_url, **kwargs})
        return self.result

    def probe_wire_mode(self, base_url, **kwargs):
        self.wire_calls.append({"base_url": base_url, **kwargs})
        return self.wire_result


def _gate0_spec(extra: dict | None = None):
    policy = resolve_routing_policy(
        routing_sensitivity="stateless_load", dp_routing_owner="client_routed",
        effective_dp_size=4, routing_wire_protocol="json_body",
    ).policy
    return SimpleNamespace(
        extra_params={
            "routing_policy": policy.to_dict(),
            "routing_resolution_source": "service_topology",
            "routing_sensitivity": "stateless_load",
            "api_key": "probe-key",
            "gate0_probe_timeout_sec": 1.25,
            **(extra or {}),
        },
        target_urls=("http://203.0.113.5:30000",),
        model="probe-model",
        profile="",
    )


def test_gate0_undeclared_wire_warns_without_default_post() -> None:
    from inferbench.adapters.loadgen.runtime_routing import prepare_runtime_executor
    from inferbench.ports.routing_probe import RoutingProbeResult

    result = RoutingProbeResult(
        reachable=True, status_code=200, dp_routing_owner="client_routed",
        effective_dp_size=4, attn_dp_size=1, wire_mode="json_body",
        detection_source="server_info", wire_mode_declared=False,
    )
    probe = _Gate0Probe(result)
    prepared = prepare_runtime_executor(_gate0_spec(), [], probe=probe)
    assert probe.wire_calls == []
    assert prepared.policy.wire_mode == "json_body"
    assert prepared.gate0_probe is not None and prepared.gate0_probe["wire_mode_declared"] is False
    assert any("did not declare" in w and "gate0_wire_probe=true" in w for w in prepared.warnings)


def test_gate0_opt_in_probe_handles_only_undeclared_wire() -> None:
    from inferbench.adapters.loadgen.runtime_routing import prepare_runtime_executor
    from inferbench.ports.routing_probe import RoutingProbeResult

    undeclared = RoutingProbeResult(
        reachable=True, status_code=200, dp_routing_owner="client_routed",
        effective_dp_size=4, attn_dp_size=1, wire_mode="json_body",
        detection_source="server_info", wire_mode_declared=False,
    )
    probe = _Gate0Probe(undeclared, ("http_header", ("wire probe selected http_header",)))
    prepared = prepare_runtime_executor(
        _gate0_spec({"gate0_wire_probe": True}), [], probe=probe,
    )
    assert len(probe.wire_calls) == 1
    call = probe.wire_calls[0]
    assert call["model"] == "probe-model" and call["api_key"] == "probe-key"
    assert call["timeout_sec"] == 1.25 and call["preferred"] == "json_body"
    assert prepared.policy.wire_mode == "http_header"
    assert "wire probe selected http_header" in prepared.warnings

    declared = RoutingProbeResult(
        reachable=True, status_code=200, dp_routing_owner="client_routed",
        effective_dp_size=4, attn_dp_size=1, wire_mode="http_header",
        detection_source="server_info", wire_mode_declared=True,
    )
    declared_probe = _Gate0Probe(declared)
    declared_prepared = prepare_runtime_executor(
        _gate0_spec({"gate0_wire_probe": True}), [], probe=declared_probe,
    )
    assert declared_probe.wire_calls == []
    assert declared_prepared.policy.wire_mode == "http_header"
    assert not any("did not declare" in w for w in declared_prepared.warnings)


def test_vllm_external_lb_cli_hint_is_advisory_only() -> None:
    from inferbench.application.topology_service import derive_cluster_routing_metadata

    member = {
        "node_id": "n1", "engine": "vllm", "role": "unified",
        "parallelism": {"dp_size": 4, "attn_dp_size": 1},
        "key_flags": {
            "--data-parallel-size": "4",
            "--data-parallel-size-local": "2",
            "--data-parallel-start-rank": "0",
        },
        "ext": {"dp_detection_source": "cli_flags"},
    }
    hinted = derive_cluster_routing_metadata([member], "standalone")
    assert hinted["dp_routing_owner"] == "service_internal"
    assert hinted["routing_wire_protocol"] == "session_header"
    assert any("external load balancer" in w and "confirm" in w for w in hinted["routing_warnings"])

    no_hint = derive_cluster_routing_metadata(
        [{**member, "key_flags": {"--data-parallel-size": "4"}}], "standalone",
    )
    assert no_hint["dp_routing_owner"] == "service_internal"
    assert not any("external load balancer" in w for w in no_hint["routing_warnings"])

    from pathlib import Path

    from inferbench.adapters.collectors.inference_discovery import collect_node_topology

    def no_http(url, timeout):
        raise ConnectionRefusedError(url)

    snap = collect_node_topology(
        node_id="node-1", host_ip="203.0.113.5",
        process_entries=[
            (
                30000, 555, "python3",
                [
                    "python3", "-m", "vllm.entrypoints.openai.api_server",
                    "--model", "unit-model", "--data-parallel-size", "4",
                    "--data-parallel-size-local", "2", "--data-parallel-start-rank", "0",
                ],
            )
        ],
        http_get=no_http, fs_root=Path("/nonexistent-fs-root"),
    )
    instance = next(svc for svc in snap.services if svc.engine == "vllm")
    assert instance.ext.get("external_lb_cli_hint") is True
