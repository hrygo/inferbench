"""Pure parent-side aggregation and DP rank skew detection (no IPC, zero I/O)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK = 16
DEFAULT_DP_SKEW_RATIO_THRESHOLD = 2.0


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def evaluate_dp_skew(
    distribution: Mapping[str, Any] | None,
    effective_dp_size: int,
    *,
    min_samples_per_rank: int = DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    ratio_threshold: float = DEFAULT_DP_SKEW_RATIO_THRESHOLD,
) -> dict[str, Any]:
    """Evaluate routed-request skew against the documented sample floor."""
    dp = max(1, _to_int(effective_dp_size, 1))
    dist = {str(k): max(0, _to_int(v, 0)) for k, v in dict(distribution or {}).items()}
    counts = [dist.get(str(rank), 0) for rank in range(dp)]
    routed_completed = sum(counts)
    min_required = dp * max(1, int(min_samples_per_rank))
    base: dict[str, Any] = {
        "evaluated": False,
        "skewed": False,
        "skew_ratio": None,
        "zero_traffic_ranks": [],
        "routed_completed": routed_completed,
        "effective_dp_size": dp,
        "min_samples_per_rank": int(min_samples_per_rank),
        "ratio_threshold": float(ratio_threshold),
        "warning": "",
    }
    if dp <= 1:
        base["reason"] = "effective_dp_size<=1"
        return base
    if routed_completed < min_required:
        base["reason"] = "insufficient_samples"
        base["min_required_samples"] = min_required
        return base
    zero_ranks = [rank for rank, count in enumerate(counts) if count == 0]
    base["evaluated"] = True
    if zero_ranks:
        base.update(
            skewed=True,
            zero_traffic_ranks=zero_ranks,
            warning=(
                f"DP rank starvation skew: zero routed completions for rank(s) {zero_ranks} "
                f"out of {routed_completed} routed samples (dp={dp})"
            ),
        )
        return base
    min_count = min(counts)
    max_count = max(counts)
    ratio = float(max_count) / float(min_count) if min_count > 0 else None
    base["skew_ratio"] = round(ratio, 4) if ratio is not None else None
    if ratio is not None and ratio > float(ratio_threshold):
        base["skewed"] = True
        base["warning"] = (
            f"DP rank skew detected: max/min={ratio:.3f} exceeds threshold {ratio_threshold} "
            f"(counts={counts})"
        )
    return base


def merge_shard_routing_metrics(
    shards: Sequence[Mapping[str, Any]],
    *,
    effective_dp_size: int | None = None,
    min_samples_per_rank: int = DEFAULT_DP_SKEW_MIN_SAMPLES_PER_RANK,
    ratio_threshold: float = DEFAULT_DP_SKEW_RATIO_THRESHOLD,
) -> dict[str, Any]:
    """Reduce per-shard routing metric dicts into one parent-side summary."""
    distribution: dict[str, int] = {}
    dp_rank_fallback_count = 0
    url_route_fallback_count = 0
    routing_retry_overhead_ms = 0.0
    shards_tainted: list[int] = []
    shards_fallback_count = 0
    aborted_shards: list[int] = []
    taint_reasons: list[str] = []
    degraded = False
    tainted = False
    for idx, raw in enumerate(shards):
        item = dict(raw or {})
        shard_id = _to_int(item.get("shard_id", idx), idx)
        for key, count in dict(item.get("dp_rank_distribution") or {}).items():
            k = str(key)
            distribution[k] = distribution.get(k, 0) + max(0, _to_int(count, 0))
        dp_rank_fallback_count += max(0, _to_int(item.get("dp_rank_fallback_count"), 0))
        url_route_fallback_count += max(0, _to_int(item.get("url_route_fallback_count"), 0))
        try:
            routing_retry_overhead_ms += float(item.get("routing_retry_overhead_ms") or 0.0)
        except (TypeError, ValueError):
            pass
        if bool(item.get("tainted")):
            shards_tainted.append(shard_id)
            tainted = True
            reason = str(item.get("taint_reason") or "").strip()
            if reason and reason not in taint_reasons:
                taint_reasons.append(reason)
        state_norm = str(item.get("state") or "").strip().lower()
        if state_norm == "disabled_fallback" or bool(item.get("fallback_active")):
            shards_fallback_count += 1
        if state_norm == "aborted" or bool(item.get("aborted")):
            aborted_shards.append(shard_id)
        if bool(item.get("routing_degraded")):
            degraded = True
    if dp_rank_fallback_count > 0 or url_route_fallback_count > 0 or shards_fallback_count > 0 or tainted:
        degraded = True
    if aborted_shards:
        degraded = True
        tainted = True
    dp = int(effective_dp_size) if effective_dp_size else max(
        1, sum(1 for k in distribution if k.isdigit())
    )
    ordered = {k: distribution[k] for k in sorted(distribution, key=lambda s: (not s.isdigit(), int(s) if s.isdigit() else 0, s))}
    skew = evaluate_dp_skew(
        ordered,
        dp,
        min_samples_per_rank=min_samples_per_rank,
        ratio_threshold=ratio_threshold,
    )
    if skew.get("skewed"):
        degraded = True
    return {
        "dp_rank_distribution": ordered,
        "dp_rank_fallback_count": dp_rank_fallback_count,
        "url_route_fallback_count": url_route_fallback_count,
        "routing_retry_overhead_ms": round(routing_retry_overhead_ms, 3),
        "shards_tainted": sorted(shards_tainted),
        "shards_fallback_count": shards_fallback_count,
        "aborted_shards": sorted(aborted_shards),
        "tainted": tainted,
        "taint_reasons": taint_reasons,
        "routing_degraded": degraded,
        "routing_skew": skew,
        "dp_skew": skew,
        "effective_dp_size": dp,
    }
