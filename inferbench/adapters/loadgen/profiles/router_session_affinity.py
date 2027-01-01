"""Session-aware router KV-cache affinity benchmark profile (sgl-router --policy session_aware).

Constructs multi-session, multi-turn traffic with strictly session-unique prefixes
(zero cross-session prefix sharing) so KV cache hits depend causally on the router
pinning each session's turns back to the same backend worker via a custom HTTP header
(e.g. ``x-deepseek-harness-session-id``).
"""

from __future__ import annotations

import math

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, round_robin_route
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    _build_repo_context,
    _chat_payload,
    _default_urls,
)
from inferbench.domain.models import StageSpec

_VALID_AFFINITY_MODES = frozenset({"sticky", "unpinned"})
_VALID_UNPINNED_MODES = frozenset({"omit_header", "random_session"})


def build_router_session_affinity_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Build session-unique multi-turn requests for router KV-cache affinity testing."""
    urls = _default_urls(spec)
    extra = spec.extra_params or {}

    affinity_mode = str(extra.get("affinity_mode", "sticky") or "sticky").strip().lower()
    if affinity_mode not in _VALID_AFFINITY_MODES:
        raise ValueError(
            f"Unsupported affinity_mode {affinity_mode!r}; supported={sorted(_VALID_AFFINITY_MODES)}"
        )

    unpinned_mode = str(extra.get("unpinned_mode", "omit_header") or "omit_header").strip().lower()
    if unpinned_mode not in _VALID_UNPINNED_MODES:
        raise ValueError(
            f"Unsupported unpinned_mode {unpinned_mode!r}; supported={sorted(_VALID_UNPINNED_MODES)}"
        )

    total_requests = max(1, int(spec.num_requests))
    turns_per_session = max(1, int(extra.get("turns_per_session", 4) or 4))
    raw_sessions = extra.get("sessions")
    if raw_sessions is not None and str(raw_sessions).strip() != "":
        sessions = max(1, min(total_requests, int(raw_sessions)))
    else:
        sessions = max(1, min(total_requests, math.ceil(total_requests / turns_per_session)))

    ratio = min(0.95, max(0.30, float(extra.get("shared_prefix_ratio", 0.85) or 0.85)))
    turn_growth_tokens = max(0, int(extra.get("turn_growth_tokens", 256) or 0))
    turn_pause_ms = max(0, int(extra.get("turn_pause_ms", 0) or 0))
    raw_ordered = extra.get("ordered_by_session", True)
    ordered_by_session = (
        raw_ordered
        if isinstance(raw_ordered, bool)
        else str(raw_ordered).strip().lower() not in ("0", "false", "no", "off")
    )
    default_seed = 131 if affinity_mode == "sticky" else 271
    seed = int(extra.get("seed", default_seed) or default_seed)
    session_salt = str(extra.get("session_salt") or affinity_mode).strip()

    prompt_tokens = max(128, int(spec.prompt_tokens))
    base_prefix_tokens = max(64, int(prompt_tokens * ratio))
    suffix_tokens = max(32, prompt_tokens - base_prefix_tokens)

    # Strictly session-unique base prefixes eliminate cross-session false hits when
    # a router misroutes or spills a warm turn onto a different backend worker.
    session_prefixes = [
        _build_repo_context(
            base_prefix_tokens,
            seed=seed + s * 31,
            salt=f"rsa-{session_salt}-session-{s:03d}",
        )
        for s in range(sessions)
    ]
    session_histories: list[list[str]] = [[] for _ in range(sessions)]

    requests: list[PlannedRequest] = []
    for i in range(total_requests):
        session_idx = i % sessions
        turn_idx = i // sessions
        session_group = f"rsa_{session_salt}_s{session_idx:03d}"

        if affinity_mode == "sticky":
            user_id = session_group
        elif unpinned_mode == "random_session":
            user_id = f"{session_group}_t{turn_idx:02d}_r{i:04d}"
        else:
            user_id = ""

        prior_blocks = "\n".join(session_histories[session_idx])
        turn_suffix = _build_repo_context(
            suffix_tokens,
            seed=seed + 10_000 + i,
            salt=f"rsa-{session_salt}-s{session_idx:03d}-t{turn_idx:02d}",
        )
        if prior_blocks:
            content = (
                f"{session_prefixes[session_idx]}\n\n"
                f"# Session {session_idx} History\n{prior_blocks}\n\n"
                f"# Turn {turn_idx}\nContinue analyzing SchedulerQueue invariants:\n{turn_suffix}"
            )
        else:
            content = (
                f"{session_prefixes[session_idx]}\n\n"
                f"# Turn {turn_idx}\nAnalyze SchedulerQueue invariants and summarize risks:\n{turn_suffix}"
            )

        is_cold = turn_idx == 0
        tmpl_id = f"{affinity_mode}_turn_0_cold" if is_cold else f"{affinity_mode}_turn_warm"
        est_tokens = prompt_tokens + turn_idx * turn_growth_tokens
        req_extra: dict[str, object] = {
            "affinity_mode": affinity_mode,
            "unpinned_mode": unpinned_mode,
            "session_group": session_group,
            "session_idx": session_idx,
            "shared_prefix_ratio": ratio,
            "ordered_by_session": ordered_by_session,
        }
        if turn_pause_ms > 0:
            req_extra["turn_pause_ms"] = turn_pause_ms
            req_extra["tool_pause_ms"] = turn_pause_ms

        requests.append(
            PlannedRequest(
                req_id=f"rsa_{affinity_mode[:3]}_s{session_idx:03d}_t{turn_idx:02d}_{i:04d}",
                template_id=tmpl_id,
                worker_url=round_robin_route(session_idx, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=est_tokens,
                user_id=user_id,
                turn_idx=turn_idx,
                is_cold=is_cold,
                causal_group_key=session_group if ordered_by_session else "",
                extra=req_extra,
            )
        )

        if turn_growth_tokens > 0:
            growth_block = _build_repo_context(
                turn_growth_tokens,
                seed=seed + 20_000 + i,
                salt=f"rsa-{session_salt}-hist-s{session_idx:03d}-t{turn_idx:02d}",
            )
            session_histories[session_idx].append(f"## Prior Turn {turn_idx}\n{growth_block}")
        else:
            session_histories[session_idx].append(f"- Prior Turn {turn_idx}: analyzed.")

    return requests
