"""Cross-process shard routing context packing + metric merge contract tests."""

from __future__ import annotations

from inferbench.adapters.loadgen.dp_shard_coordinator import (
    aggregate_aborted_shard_metrics,
    build_shard_context,
    merge_shard_metrics,
    pack_shard_context,
    unpack_shard_context,
)
from inferbench.domain.routing_policy import DPRoutingPolicy


def test_shard_context_roundtrip_is_lossless() -> None:
    policy = DPRoutingPolicy(
        dp_routing_owner="client_routed", effective_dp_size=4,
        routing_mode="round_robin", wire_mode="json_body",
    )
    ctx = build_shard_context(policy, shard_id=2, num_shards=3,
                              entry_urls=["http://b.example/v1", "http://a.example/v1"])
    raw = pack_shard_context(ctx)
    assert raw["shard_id"] == 2 and raw["num_shards"] == 3
    assert raw["sorted_urls"] == ["http://a.example/v1", "http://b.example/v1"]
    restored = unpack_shard_context(raw)
    assert restored == ctx


def test_parent_merge_sums_distribution_and_taint() -> None:
    merged = merge_shard_metrics([
        {"shard_id": 0, "dp_rank_distribution": {"0": 2}, "routing_retry_overhead_ms": 4.0,
         "tainted": True, "taint_reason": "dp_routing_rejected", "state": "TAINTED"},
        {"shard_id": 1, "dp_rank_distribution": {"1": 3, "unrouted": 1},
         "dp_rank_fallback_count": 1, "state": "DISABLED_FALLBACK", "fallback_active": True},
    ], effective_dp_size=2)
    assert merged["dp_rank_distribution"] == {"0": 2, "1": 3, "unrouted": 1}
    assert merged["shards_tainted"] == [0]
    assert merged["shards_fallback_count"] == 1
    assert merged["routing_degraded"] is True
    assert merged["dp_skew"]["routed_completed"] == 5


def test_aborted_aggregate_keeps_sibling_metrics_and_terminal_flags() -> None:
    merged = aggregate_aborted_shard_metrics([
        {
            "shard_id": 0, "dp_rank_distribution": {"0": 4},
            "dp_rank_fallback_count": 1, "url_route_fallback_count": 2,
            "routing_retry_overhead_ms": 4.0, "tainted": True,
            "taint_reason": "dp_routing_rejected", "state": "DISABLED_FALLBACK",
            "fallback_active": True, "routing_degraded": True,
            "injected_count": 4, "routed_completed": 4, "unrouted_completed": 0,
        },
        {
            "shard_id": 1, "dp_rank_distribution": {"1": 2, "unrouted": 3},
            "tainted": True, "state": "ABORTED", "aborted": True,
            "injected_count": 2, "routed_completed": 2, "unrouted_completed": 3,
        },
    ], effective_dp_size=2)
    assert merged["dp_rank_distribution"] == {"0": 4, "1": 2, "unrouted": 3}
    assert merged["dp_rank_fallback_count"] == 1
    assert merged["url_route_fallback_count"] == 2
    assert merged["shards_tainted"] == [0, 1]
    assert merged["aborted_shards"] == [1]
    assert merged["injected_count"] == 6
    assert merged["routed_completed"] == 6 and merged["unrouted_completed"] == 3
    assert merged["aborted"] is True and merged["tainted"] is True
    assert merged["state"] == "ABORTED" and merged["routing_degraded"] is True


def test_multiprocess_abort_merges_completed_sibling_shard_metrics(monkeypatch) -> None:
    import threading
    from concurrent.futures import Future
    from types import SimpleNamespace

    import pytest

    from inferbench.adapters.loadgen import httpx_engine as engine_mod
    from inferbench.adapters.loadgen.dp_routing_executor import RoutingAbortedError, RoutingExecutor
    from inferbench.adapters.loadgen.runtime_routing import PreparedRouting
    from inferbench.domain.routing_policy import resolve_routing_policy

    resolved = resolve_routing_policy(
        routing_sensitivity="session_affinity_required", dp_routing_owner="client_routed",
        effective_dp_size=2, routing_wire_protocol="json_body",
    )
    prepared = PreparedRouting(
        executor=RoutingExecutor(resolved.policy, routing_sensitivity="session_affinity_required"),
        policy=resolved.policy, routing_sensitivity="session_affinity_required",
        resolution_source="service_topology", warnings=list(resolved.warnings),
    )
    sibling_metrics = {
        "shard_id": 0, "dp_rank_distribution": {"0": 4},
        "dp_rank_fallback_count": 1, "tainted": True,
        "state": "DISABLED_FALLBACK", "fallback_active": True,
        "routing_degraded": True, "injected_count": 4, "routed_completed": 4,
    }
    abort_metrics = {
        "shard_id": 1, "dp_rank_distribution": {"1": 2, "unrouted": 3},
        "tainted": True, "state": "ABORTED", "aborted": True,
        "injected_count": 2, "routed_completed": 2, "unrouted_completed": 3,
    }
    completed: Future = Future()
    completed.set_result(([], {"routing_shard_metrics": sibling_metrics}))
    aborted: Future = Future()
    aborted.set_exception(RoutingAbortedError("strict abort", shard_metrics=abort_metrics))

    class _FakePool:
        def __init__(self, max_workers: int) -> None:
            self._futures = iter([completed, aborted])

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def submit(self, *args, **kwargs):
            return next(self._futures)

    monkeypatch.setattr(engine_mod, "ProcessPoolExecutor", _FakePool)
    engine = engine_mod.HttpxAsyncLoadGen({})
    spec = SimpleNamespace(
        extra_params={"worker_processes": 2, "request_timeout_sec": 1.0},
        concurrency=2, target_urls=("http://203.0.113.5:30000",),
    )
    with pytest.raises(RoutingAbortedError) as ei:
        engine._execute_requests(
            [object(), object()], spec=spec, stop_ev=threading.Event(),
            prepared_routing=prepared,
        )
    merged = ei.value.shard_metrics
    assert merged["dp_rank_distribution"] == {"0": 4, "1": 2, "unrouted": 3}
    assert merged["dp_rank_fallback_count"] == 1
    assert merged["shards_tainted"] == [0, 1] and merged["aborted_shards"] == [1]
    assert merged["injected_count"] == 6 and merged["routed_completed"] == 6
    assert merged["unrouted_completed"] == 3
    assert merged["aborted"] is True and merged["tainted"] is True
    assert merged["state"] == "ABORTED"
