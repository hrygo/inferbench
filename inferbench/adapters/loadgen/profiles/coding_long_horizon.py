"""Multi-user, multi-turn coding session profile with shared or per-session long prefixes."""

from __future__ import annotations

import math

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles._common import build_deterministic_corpus as _build_repo_context
from inferbench.adapters.loadgen.profiles._common import default_urls
from inferbench.adapters.loadgen.profiles._common import pad_prompt_tokens as _pad_prompt_tokens
from inferbench.domain.models import StageSpec


def build_coding_long_horizon_requests(spec: StageSpec) -> list[PlannedRequest]:
    urls = default_urls(spec)
    total_requests = max(1, int(spec.num_requests))
    turns_per_user = max(
        1,
        int(spec.extra_params.get("turns_per_user", spec.extra_params.get("turns", 4))),
    )
    raw_sessions = spec.extra_params.get("sessions")
    sessions = max(
        1,
        min(
            total_requests,
            int(raw_sessions) if raw_sessions is not None else math.ceil(total_requests / turns_per_user),
        ),
    )
    nocache = bool(spec.extra_params.get("nocache_ablation", False))
    tool_pause_ms = max(0, int(spec.extra_params.get("tool_pause_ms", 0)))
    prompt_tokens = max(64, int(spec.prompt_tokens))
    seed = int(spec.extra_params.get("seed", 42))

    prefix_mode_raw = str(spec.extra_params.get("session_prefix_mode", "shared_root")).strip().lower()
    prefix_mode = "per_session" if prefix_mode_raw == "per_session" else "shared_root"
    prefix_ratio = min(0.95, max(0.10, float(spec.extra_params.get("shared_prefix_ratio", 0.65))))
    root_tokens = max(32, int(prompt_tokens * prefix_ratio))
    raw_sys_tokens = max(0, int(spec.extra_params.get("shared_system_tokens", 0)))
    shared_sys_tokens = min(raw_sys_tokens, max(0, root_tokens - 32)) if prefix_mode == "per_session" else 0

    shared_root = (
        _build_repo_context(root_tokens, seed=seed, salt="repo-root")
        if prefix_mode == "shared_root" and not nocache
        else ""
    )
    shared_sys = (
        _build_repo_context(shared_sys_tokens, seed=seed, salt="shared-system-prefix")
        if shared_sys_tokens > 0 and not nocache
        else ""
    )
    session_root_tokens = max(32, root_tokens - shared_sys_tokens)
    per_session_roots: list[str] = (
        [
            (f"{shared_sys}\n\n" if shared_sys else "")
            + _build_repo_context(
                session_root_tokens,
                seed=seed + s * 31,
                salt=f"session-root-{s}",
            )
            for s in range(sessions)
        ]
        if prefix_mode == "per_session" and not nocache
        else []
    )

    requests: list[PlannedRequest] = []
    histories: list[list[str]] = [[] for _ in range(sessions)]
    is_single_stream = int(spec.concurrency or 0) <= 1
    if is_single_stream:
        if raw_sessions is not None:
            base_turns, rem_turns = divmod(total_requests, sessions)
            session_turn_pairs = [
                (s, t)
                for s in range(sessions)
                for t in range(base_turns + (1 if s < rem_turns else 0))
            ]
        else:
            session_turn_pairs = []
            remaining = total_requests
            s_idx = 0
            while remaining > 0:
                count = min(turns_per_user, remaining)
                for t_idx in range(count):
                    session_turn_pairs.append((s_idx, t_idx))
                remaining -= count
                s_idx += 1
    else:
        session_turn_pairs = [(i % sessions, i // sessions) for i in range(total_requests)]

    for i, (session_idx, turn_idx) in enumerate(session_turn_pairs):
        if nocache:
            root = _build_repo_context(
                root_tokens,
                seed=seed,
                salt=f"nocache-{session_idx}-{turn_idx}",
            )
        elif prefix_mode == "per_session":
            root = per_session_roots[session_idx]
        else:
            root = shared_root

        history_block = "\n".join(histories[session_idx]) or "(new session)"
        instruction = (
            f"\nSession {session_idx} prior turns:\n{history_block}\n"
            f"Turn {turn_idx}: refactor module and add unit tests for edge cases."
        )
        content = _pad_prompt_tokens(
            f"{root}\n\n{instruction}",
            prompt_tokens,
            seed=seed + 100 + i,
            salt=f"coding-session-{session_idx}-{turn_idx}",
        )
        user_id = f"coding_session_{session_idx:03d}"
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": content}],
        }
        template_id = (
            "coding_long_horizon_nocache"
            if nocache
            else (
                "coding_long_horizon_per_session"
                if prefix_mode == "per_session"
                else "coding_long_horizon_snowball"
            )
        )
        req_extra: dict[str, object] = {}
        if tool_pause_ms > 0:
            req_extra["tool_pause_ms"] = tool_pause_ms
        if is_single_stream:
            req_extra["single_stream"] = True
        if prefix_mode == "per_session":
            req_extra["session_prefix_mode"] = prefix_mode
            req_extra["shared_prefix_ratio"] = prefix_ratio
            if shared_sys_tokens > 0:
                req_extra["shared_system_tokens"] = shared_sys_tokens
        requests.append(
            PlannedRequest(
                req_id=f"coding_lh_{session_idx:03d}_t{turn_idx:03d}",
                template_id=template_id,
                worker_url=crc32_session_route(user_id, urls),
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                user_id=user_id,
                turn_idx=turn_idx,
                is_cold=(turn_idx == 0 or nocache),
                extra=req_extra,
                causal_group_key=user_id,
            )
        )
        histories[session_idx].append(f"- Turn {turn_idx}: refactor and test completed")
    return requests
