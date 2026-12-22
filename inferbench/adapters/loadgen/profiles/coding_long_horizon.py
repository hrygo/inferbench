"""Multi-user, multi-turn coding session profile with shared repository context."""

from __future__ import annotations

import math

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles.atomic_profiles import _build_repo_context, _pad_prompt_tokens
from inferbench.domain.models import StageSpec


def build_coding_long_horizon_requests(spec: StageSpec) -> list[PlannedRequest]:
    urls = spec.target_urls or ("http://127.0.0.1:30000",)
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
    root_tokens = max(32, int(prompt_tokens * 0.65))
    shared_root = _build_repo_context(root_tokens, seed=seed, salt="repo-root")

    requests: list[PlannedRequest] = []
    histories: list[list[str]] = [[] for _ in range(sessions)]
    for i in range(total_requests):
        session_idx = i % sessions
        turn_idx = i // sessions
        root = (
            _build_repo_context(
                root_tokens,
                seed=seed,
                salt=f"nocache-{session_idx}-{turn_idx}",
            )
            if nocache
            else shared_root
        )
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
        requests.append(
            PlannedRequest(
                req_id=f"coding_lh_{session_idx:03d}_t{turn_idx:03d}",
                template_id="coding_long_horizon_nocache" if nocache else "coding_long_horizon_snowball",
                worker_url=crc32_session_route(user_id, urls),
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                user_id=user_id,
                turn_idx=turn_idx,
                is_cold=(turn_idx == 0 or nocache),
                extra={"tool_pause_ms": tool_pause_ms} if tool_pause_ms > 0 else {},
            )
        )
        histories[session_idx].append(f"- Turn {turn_idx}: refactor and test completed")
    return requests
