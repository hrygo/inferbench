"""Multi-user, multi-turn coding session profile with fixed-budget or true snowball growth."""

from __future__ import annotations

import math
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles._common import (
    build_deterministic_corpus as _build_repo_context,
)
from inferbench.adapters.loadgen.profiles._common import (
    build_in_out_range_rngs,
    default_urls,
    resolve_chars_per_token,
    resolve_range_ratios,
    resolve_seed,
    sample_token_budget,
)
from inferbench.adapters.loadgen.profiles._common import (
    pad_prompt_tokens as _pad_prompt_tokens,
)
from inferbench.domain.models import StageSpec


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = int(float(raw)) if isinstance(raw, (int, float)) and math.isfinite(float(raw)) else int(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return val if val > 0 else None


def _estimate_messages_tokens(messages: list[dict[str, str]], cpt: float) -> int:
    total_chars = sum(len(m.get("content", "")) for m in messages)
    return max(1, int(round(total_chars / cpt)) + 4 * len(messages))


def _build_session_turn_pairs(
    *,
    total_requests: int,
    sessions: int,
    turns_per_user: int,
    raw_sessions: Any,
    is_single_stream: bool,
) -> list[tuple[int, int]]:
    if is_single_stream:
        if raw_sessions is not None:
            base_turns, rem_turns = divmod(total_requests, sessions)
            return [
                (s, t)
                for s in range(sessions)
                for t in range(base_turns + (1 if s < rem_turns else 0))
            ]
        pairs: list[tuple[int, int]] = []
        remaining = total_requests
        s_idx = 0
        while remaining > 0:
            count = min(turns_per_user, remaining)
            for t_idx in range(count):
                pairs.append((s_idx, t_idx))
            remaining -= count
            s_idx += 1
        return pairs
    return [(i % sessions, i // sessions) for i in range(total_requests)]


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
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="coding_long_horizon")

    growth_raw = str(spec.extra_params.get("context_growth_mode") or "fixed_budget").strip().lower()
    growth_mode = "snowball" if growth_raw == "snowball" else "fixed_budget"

    prefix_mode_raw = str(spec.extra_params.get("session_prefix_mode", "shared_root")).strip().lower()
    prefix_mode = "per_session" if prefix_mode_raw == "per_session" else "shared_root"
    prefix_ratio = min(0.95, max(0.10, float(spec.extra_params.get("shared_prefix_ratio", 0.65))))
    root_tokens = max(32, int(prompt_tokens * prefix_ratio))
    raw_sys_tokens = max(0, int(spec.extra_params.get("shared_system_tokens", 0)))
    shared_sys_tokens = min(raw_sys_tokens, max(0, root_tokens - 32)) if prefix_mode == "per_session" else 0

    shared_root = (
        _build_repo_context(root_tokens, seed=seed, salt="repo-root", domain=domain, chars_per_token=cpt)
        if prefix_mode == "shared_root" and not nocache
        else ""
    )
    shared_sys = (
        _build_repo_context(
            shared_sys_tokens,
            seed=seed,
            salt="shared-system-prefix",
            domain=domain,
            chars_per_token=cpt,
        )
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
                domain=domain,
                chars_per_token=cpt,
            )
            for s in range(sessions)
        ]
        if prefix_mode == "per_session" and not nocache
        else []
    )

    is_single_stream = int(spec.concurrency or 0) <= 1
    session_turn_pairs = _build_session_turn_pairs(
        total_requests=total_requests,
        sessions=sessions,
        turns_per_user=turns_per_user,
        raw_sessions=raw_sessions,
        is_single_stream=is_single_stream,
    )
    max_session_idx = max((s for s, _t in session_turn_pairs), default=0)
    slot_count = max(sessions, max_session_idx + 1)
    if prefix_mode == "per_session" and not nocache and len(per_session_roots) < slot_count:
        for s in range(len(per_session_roots), slot_count):
            per_session_roots.append(
                (f"{shared_sys}\n\n" if shared_sys else "")
                + _build_repo_context(
                    session_root_tokens,
                    seed=seed + s * 31,
                    salt=f"session-root-{s}",
                    domain=domain,
                    chars_per_token=cpt,
                )
            )

    template_id = (
        "coding_long_horizon_nocache"
        if nocache
        else (
            "coding_long_horizon_per_session"
            if prefix_mode == "per_session"
            else "coding_long_horizon_snowball"
        )
    )

    if growth_mode == "snowball":
        parsed_delta = _parse_positive_int(spec.extra_params.get("turn_delta_tokens"))
        max_ctx_tokens = _parse_positive_int(
            spec.extra_params.get("max_context_tokens", spec.extra_params.get("max_model_len"))
        )
        growth_budget = max(32 * turns_per_user, prompt_tokens - root_tokens)
        base_delta_tokens = (
            max(32, parsed_delta)
            if parsed_delta is not None
            else max(32, growth_budget // max(1, turns_per_user))
        )
        frozen_histories: list[list[dict[str, str]]] = [[] for _ in range(slot_count)]
        requests: list[PlannedRequest] = []
        for i, (session_idx, turn_idx) in enumerate(session_turn_pairs):
            if nocache:
                root_text = _build_repo_context(
                    root_tokens,
                    seed=seed,
                    salt=f"nocache-snowball-root-{session_idx}-{turn_idx}",
                    domain=domain,
                    chars_per_token=cpt,
                )
                prior_msgs = [
                    {
                        "role": m["role"],
                        "content": f"[nocache-t{turn_idx}] {m['content']}",
                    }
                    for m in frozen_histories[session_idx][1:]
                ]
                base_msgs = [{"role": "system", "content": root_text}, *prior_msgs]
            else:
                if not frozen_histories[session_idx]:
                    root_text = per_session_roots[session_idx] if prefix_mode == "per_session" else shared_root
                    frozen_histories[session_idx].append({"role": "system", "content": root_text})
                base_msgs = list(frozen_histories[session_idx])

            turn_delta = sample_token_budget(base_delta_tokens, in_ratio, in_rng, minimum=32)
            mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
            user_tokens = max(16, int(round(turn_delta * 0.65)))
            reply_tokens = max(16, turn_delta - user_tokens)
            user_msg = _pad_prompt_tokens(
                f"Session {session_idx} Turn {turn_idx}: refactor module and add unit tests for edge cases.",
                user_tokens,
                seed=seed + 100 + i,
                salt=f"snowball-user-{session_idx}-{turn_idx}",
                domain=domain,
                chars_per_token=cpt,
            )
            synth_reply = _pad_prompt_tokens(
                f"Session {session_idx} Turn {turn_idx} patch applied and unit tests verified.",
                reply_tokens,
                seed=seed + 10_000 + i,
                salt=f"snowball-assistant-{session_idx}-{turn_idx}",
                domain=domain,
                chars_per_token=cpt,
            )
            if max_ctx_tokens is not None:
                input_ceiling = max(root_tokens + 64, max_ctx_tokens - mtok)
                while len(base_msgs) >= 3 and _estimate_messages_tokens(
                    [*base_msgs, {"role": "user", "content": user_msg}], cpt
                ) > input_ceiling:
                    del base_msgs[1:3]
                    if len(frozen_histories[session_idx]) >= 3:
                        del frozen_histories[session_idx][1:3]
            messages = [*base_msgs, {"role": "user", "content": user_msg}]
            if nocache and not frozen_histories[session_idx]:
                frozen_histories[session_idx].append({"role": "system", "content": base_msgs[0]["content"]})
            frozen_histories[session_idx].append({"role": "user", "content": user_msg})
            frozen_histories[session_idx].append({"role": "assistant", "content": synth_reply})

            est_tokens = _estimate_messages_tokens(messages, cpt)
            user_id = f"coding_session_{session_idx:03d}"
            payload = {
                "model": spec.model,
                "stream": True,
                "max_tokens": mtok,
                "temperature": 0.0,
                "messages": messages,
            }
            req_extra: dict[str, object] = {
                "context_growth_mode": "snowball",
                "turn_delta_tokens": base_delta_tokens,
            }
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
                    prompt_tokens_est=est_tokens,
                    user_id=user_id,
                    turn_idx=turn_idx,
                    is_cold=(turn_idx == 0 or nocache),
                    extra=req_extra,
                    causal_group_key=user_id,
                )
            )
        return requests

    requests = []
    histories: list[list[str]] = [[] for _ in range(slot_count)]
    for i, (session_idx, turn_idx) in enumerate(session_turn_pairs):
        if nocache:
            root = _build_repo_context(
                root_tokens,
                seed=seed,
                salt=f"nocache-{session_idx}-{turn_idx}",
                domain=domain,
                chars_per_token=cpt,
            )
        elif prefix_mode == "per_session":
            root = per_session_roots[session_idx]
        else:
            root = shared_root

        target_ptok = sample_token_budget(prompt_tokens, in_ratio, in_rng, minimum=max(64, root_tokens + 16))
        mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        history_block = "\n".join(histories[session_idx]) or "(new session)"
        instruction = (
            f"\nSession {session_idx} prior turns:\n{history_block}\n"
            f"Turn {turn_idx}: refactor module and add unit tests for edge cases."
        )
        content = _pad_prompt_tokens(
            f"{root}\n\n{instruction}",
            target_ptok,
            seed=seed + 100 + i,
            salt=f"coding-session-{session_idx}-{turn_idx}",
            domain=domain,
            chars_per_token=cpt,
        )
        user_id = f"coding_session_{session_idx:03d}"
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": mtok,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": content}],
        }
        req_extra = {}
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
                prompt_tokens_est=target_ptok if in_ratio > 0.0 else spec.prompt_tokens,
                user_id=user_id,
                turn_idx=turn_idx,
                is_cold=(turn_idx == 0 or nocache),
                extra=req_extra,
                causal_group_key=user_id,
            )
        )
        histories[session_idx].append(f"- Turn {turn_idx}: refactor and test completed")
    return requests
