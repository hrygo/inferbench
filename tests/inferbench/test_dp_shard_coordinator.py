"""Cross-process shard routing context packing + metric merge contract tests."""

from __future__ import annotations

from inferbench.adapters.loadgen.dp_shard_coordinator import (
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
