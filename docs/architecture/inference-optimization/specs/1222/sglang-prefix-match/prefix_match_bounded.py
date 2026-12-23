"""Bounded-load session/prefix-match DP dispatcher reference patch for SGLang DataParallelController.

Integration targets in SGLang 0.5.18+dtk2604:
1. python/sglang/srt/server_args.py:
   Add "prefix_match_bounded" to --load-balance-method choices.
2. python/sglang/srt/managers/data_parallel_controller.py:
   Add LoadBalanceMethod.PREFIX_MATCH_BOUNDED = "prefix_match_bounded" and wire
   dispatching_prefix_match_bounded into DataParallelController dispatch table.
   Ensure OpenAI serving forwards X-Session-Id / x-smg-routing-key to req.routing_key.
"""

from __future__ import annotations

import hashlib
import os
import struct
from typing import Any, Sequence

# Fixed prefix window for no-session fallback; never use a sliding tail window
# because multi-turn conversations grow monotonically and a tail hash would
# change every turn and break prefix cache locality.
PREFIX_WINDOW_TOKENS = int(os.getenv("SGLANG_DP_PREFIX_WINDOW_TOKENS", "2048"))
PAGE_ALIGN = 256  # Aligned with common invariant page_size=256

LONG_PROMPT_THRESHOLD_TOKENS = int(os.getenv("SGLANG_DP_LONG_PROMPT_TOKENS", "8192"))
SHORT_OVERFLOW_RATIO = float(os.getenv("SGLANG_DP_OVERFLOW_RATIO", "1.5"))
SHORT_OVERFLOW_MIN_REQS = int(os.getenv("SGLANG_DP_OVERFLOW_MIN_REQS", "4"))
SHORT_OVERFLOW_MIN_DELTA = int(os.getenv("SGLANG_DP_OVERFLOW_MIN_DELTA", "2"))
DEFAULT_PER_RANK_MRR = int(os.getenv("SGLANG_DP_PER_RANK_MRR", "8"))


def hash_routing_key_rank(routing_key: str, dp_size: int) -> int:
    """Hash a stable session/routing key into [0, dp_size).

    Preferred path: evenly distributes sessions even when all clients share an
    identical large (>4K) system prompt, while pinning every turn of a session
    to the exact same DP rank.
    """
    if dp_size <= 1:
        return 0
    h = hashlib.blake2b(routing_key.encode("utf-8"), digest_size=8)
    return int.from_bytes(h.digest(), "little") % dp_size


def hash_fixed_prefix_rank(input_ids: Sequence[int], dp_size: int) -> int:
    """Prefix-invariant fallback hash when no X-Session-Id / routing_key is present.

    Hashes the fixed page-aligned prefix [0 : aligned(min(len, PREFIX_WINDOW_TOKENS))]
    so later turns of the same growing conversation always map to the same rank.
    """
    if dp_size <= 1:
        return 0
    n = min(len(input_ids), PREFIX_WINDOW_TOKENS)
    aligned_n = (n // PAGE_ALIGN) * PAGE_ALIGN
    window = input_ids[: aligned_n if aligned_n > 0 else n]
    h = hashlib.blake2b(digest_size=8)
    h.update(struct.pack(f"<{len(window)}I", *(int(tok) & 0xFFFFFFFF for tok in window)))
    return int.from_bytes(h.digest(), "little") % dp_size


def select_tiered_bounded_rank(
    primary_rank: int,
    rank_loads: Sequence[int],
    prompt_len: int,
    per_rank_mrr: int = DEFAULT_PER_RANK_MRR,
) -> int:
    """Tiered bounded-load overflow policy:
    - Long prompts (>= LONG_PROMPT_THRESHOLD_TOKENS): strong affinity to avoid ~20s
      cold prefill thrashing; overflow only when primary_rank hits per_rank_mrr cap.
    - Short prompts (< LONG_PROMPT_THRESHOLD_TOKENS): proactive load balancing.
    """
    if not rank_loads or primary_rank < 0 or primary_rank >= len(rank_loads):
        return 0
    min_load = min(rank_loads)
    primary_load = rank_loads[primary_rank]

    if prompt_len >= LONG_PROMPT_THRESHOLD_TOKENS:
        if primary_load >= per_rank_mrr and min_load < primary_load:
            return int(rank_loads.index(min_load))
        return primary_rank

    threshold = max(min_load * SHORT_OVERFLOW_RATIO, min_load + SHORT_OVERFLOW_MIN_DELTA)
    if primary_load >= SHORT_OVERFLOW_MIN_REQS and primary_load > threshold:
        return int(rank_loads.index(min_load))
    return primary_rank


def dispatching_prefix_match_bounded(controller: Any, req: Any) -> None:
    """DataParallelController dispatch hook:
    explicit routed_dp_rank > session routing_key > fixed prefix > round_robin,
    followed by prompt-length-tiered bounded overflow.
    """
    explicit_rank = getattr(req, "data_parallel_rank", None)
    if explicit_rank is not None and 0 <= explicit_rank < controller.dp_size:
        controller._send_to_worker(explicit_rank, req)
        return

    input_ids = getattr(req, "input_ids", None) or ()
    routing_key = getattr(req, "routing_key", None) or getattr(req, "session_id", None)

    if isinstance(routing_key, str) and routing_key.strip():
        primary_rank = hash_routing_key_rank(routing_key.strip(), controller.dp_size)
    elif input_ids:
        primary_rank = hash_fixed_prefix_rank(input_ids, controller.dp_size)
    else:
        controller.round_robin_dispatching(req)
        return

    # Replace with the actual load vector maintained by DataParallelController in 0.5.18
    rank_loads = controller.get_current_rank_loads()
    per_rank_mrr = getattr(controller, "per_rank_max_running_requests", DEFAULT_PER_RANK_MRR)
    target_rank = select_tiered_bounded_rank(
        primary_rank=primary_rank,
        rank_loads=rank_loads,
        prompt_len=len(input_ids),
        per_rank_mrr=per_rank_mrr,
    )
    controller._send_to_worker(target_rank, req)
