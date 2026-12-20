"""Pure domain calculators: binary GiB conversions, KV capacity, percentiles & cache ablation."""

from __future__ import annotations

import math
from typing import Sequence

BYTES_PER_GIB = 1024**3
BYTES_PER_MIB = 1024**2


def bytes_to_gib(num_bytes: float) -> float:
    return float(num_bytes) / BYTES_PER_GIB


def mib_to_gib(num_mib: float) -> float:
    return float(num_mib) / 1024.0


def percentile(values: Sequence[float], q: float) -> float | None:
    """Compute linear-interpolated percentile (q in [0, 100]) without external deps."""
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    pct = max(0.0, min(100.0, float(q))) / 100.0
    pos = pct * (len(clean) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return clean[lo]
    frac = pos - lo
    return clean[lo] + (clean[hi] - clean[lo]) * frac


def estimate_kv_gib_per_request(
    *,
    bytes_per_token_per_rank: float,
    context_tokens: int,
    tp_size: int = 1,
    replicated_across_ranks: bool = False,
) -> float:
    """Estimate KV cache footprint in binary GiB for one request at `context_tokens`."""
    if bytes_per_token_per_rank < 0 or context_tokens < 0 or tp_size < 1:
        raise ValueError("Invalid negative or zero parameter for KV estimation")
    multiplier = tp_size if replicated_across_ranks else 1
    total_bytes = bytes_per_token_per_rank * context_tokens * multiplier
    return bytes_to_gib(total_bytes)


def compute_prefix_cache_speedup(
    *,
    nocache_ttft_p95_ms: float | None,
    cached_ttft_p95_ms: float | None,
) -> float | None:
    """Compute prefix-cache ablation speedup ratio (nocache / cached)."""
    if (
        nocache_ttft_p95_ms is None
        or cached_ttft_p95_ms is None
        or cached_ttft_p95_ms <= 0
        or nocache_ttft_p95_ms <= 0
    ):
        return None
    return round(nocache_ttft_p95_ms / cached_ttft_p95_ms, 3)


def compute_hbm_utilization_pct(used_gib: float, total_gib: float) -> float | None:
    if total_gib <= 0 or used_gib < 0:
        return None
    return round((used_gib / total_gib) * 100.0, 2)
