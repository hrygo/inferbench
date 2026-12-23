"""Cross-process shard routing context packing and parent-side metric merge."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from inferbench.domain.routing_metrics import (
    DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    DEFAULT_DP_SKEW_RATIO_THRESHOLD,
    evaluate_dp_skew,
    merge_shard_routing_metrics,
)
from inferbench.domain.routing_policy import (
    DPRoutingPolicy,
    ShardRoutingContext,
    normalize_entry_urls,
)


def build_shard_context(
    policy: DPRoutingPolicy,
    *,
    shard_id: int,
    num_shards: int,
    entry_urls: Sequence[str] = (),
) -> ShardRoutingContext:
    return ShardRoutingContext(
        policy=policy,
        shard_id=max(0, int(shard_id)),
        num_shards=max(1, int(num_shards)),
        sorted_urls=normalize_entry_urls(entry_urls),
    )


def pack_shard_context(ctx: ShardRoutingContext | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if ctx is None:
        return None
    if isinstance(ctx, Mapping):
        return ShardRoutingContext.from_dict(ctx).to_dict()
    return ctx.to_dict()


def unpack_shard_context(raw: ShardRoutingContext | Mapping[str, Any] | None) -> ShardRoutingContext | None:
    if raw is None:
        return None
    if isinstance(raw, ShardRoutingContext):
        return raw
    if isinstance(raw, Mapping):
        return ShardRoutingContext.from_dict(raw)
    return None


def merge_shard_metrics(
    shards: Sequence[Mapping[str, Any]],
    *,
    effective_dp_size: int | None = None,
    min_samples_per_rank: int = DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    ratio_threshold: float = DEFAULT_DP_SKEW_RATIO_THRESHOLD,
) -> dict[str, Any]:
    return merge_shard_routing_metrics(
        shards,
        effective_dp_size=effective_dp_size,
        min_samples_per_rank=min_samples_per_rank,
        ratio_threshold=ratio_threshold,
    )


def aggregate_aborted_shard_metrics(
    shards: Sequence[Mapping[str, Any]],
    *,
    effective_dp_size: int | None = None,
) -> dict[str, Any]:
    """Merge all returned/aborted shards into one terminal failure snapshot."""
    sources = tuple(shards)
    merged = merge_shard_metrics(sources, effective_dp_size=effective_dp_size)
    merged["injected_count"] = sum(int(m.get("injected_count", 0) or 0) for m in sources)
    merged["routed_completed"] = int((merged.get("dp_skew") or {}).get("routed_completed", 0) or 0)
    merged["unrouted_completed"] = sum(int(m.get("unrouted_completed", 0) or 0) for m in sources)
    merged["aborted"] = True
    merged["tainted"] = True
    merged["state"] = "ABORTED"
    return merged


__all__ = [
    "DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK",
    "DEFAULT_DP_SKEW_RATIO_THRESHOLD",
    "DPRoutingPolicy",
    "ShardRoutingContext",
    "aggregate_aborted_shard_metrics",
    "build_shard_context",
    "evaluate_dp_skew",
    "merge_shard_metrics",
    "merge_shard_routing_metrics",
    "pack_shard_context",
    "unpack_shard_context",
]
