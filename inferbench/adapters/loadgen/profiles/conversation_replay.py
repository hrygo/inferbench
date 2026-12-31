"""Deterministic multi-turn conversation and OTel GenAI trace replay loadgen profile."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles._common import (
    build_deterministic_corpus,
    build_in_out_range_rngs,
    default_urls,
    pad_prompt_tokens,
    resolve_chars_per_token,
    resolve_range_ratios,
    resolve_seed,
    sample_token_budget,
)
from inferbench.domain.models import StageSpec

_MAX_TRACE_RECORDS = 100_000


def _coerce_int(value: Any, default: int, *, minimum: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, parsed)


def _load_trace_records(extra_params: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw_records = extra_params.get("trace_records")
    if isinstance(raw_records, list) and raw_records:
        valid = [item for item in raw_records if isinstance(item, dict)]
        if not valid:
            raise ValueError("conversation_replay trace_records contains no dict records")
        return valid[:_MAX_TRACE_RECORDS]

    trace_path_val = extra_params.get("trace_path")
    if isinstance(trace_path_val, str) and trace_path_val.strip():
        path = Path(trace_path_val.strip())
        if not path.is_file():
            raise FileNotFoundError(f"conversation_replay trace_path not found: {path}")
        records: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                try:
                    item = json.loads(s)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"conversation_replay invalid JSON at {path}:{line_no}: {exc.msg}"
                    ) from exc
                if isinstance(item, dict):
                    records.append(item)
                    if len(records) >= _MAX_TRACE_RECORDS:
                        break
        if not records:
            raise ValueError(f"conversation_replay trace_path contains no valid JSON object records: {path}")
        return records
    return None


def _build_from_traces(spec: StageSpec, records: list[dict[str, Any]]) -> list[PlannedRequest]:
    if not records:
        raise ValueError("conversation_replay trace source contains no valid records")
    urls = default_urls(spec)
    cpt = resolve_chars_per_token(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "prose").strip().lower()
    repeat = bool(spec.extra_params.get("repeat", False))
    system_prompt = str(
        spec.extra_params.get("system_prompt")
        or "Shared enterprise assistant system prefix for deterministic trace replay."
    )
    target_count = max(1, int(spec.num_requests)) if spec.num_requests > 0 else len(records)

    source: list[dict[str, Any]] = []
    if repeat and len(records) < target_count:
        for i in range(target_count):
            source.append(records[i % len(records)])
    else:
        source = records[:target_count]

    session_turns: dict[str, int] = {}
    session_history: dict[str, list[dict[str, str]]] = {}
    system_prefix_cache: dict[str, str] = {}
    requests: list[PlannedRequest] = []

    for i, rec in enumerate(source):
        session_id = str(
            rec.get("session_id")
            or rec.get("conversation_id")
            or rec.get("user_id")
            or f"trace_s{i:03d}"
        )
        turn_idx = session_turns.get(session_id, 0)
        session_turns[session_id] = turn_idx + 1

        prompt_tokens_est = _coerce_int(
            rec.get("prompt_tokens", rec.get("gen_ai.usage.input_tokens")),
            spec.prompt_tokens,
            minimum=1,
        )
        max_tokens = _coerce_int(
            rec.get("max_tokens", rec.get("completion_tokens", rec.get("gen_ai.usage.output_tokens"))),
            spec.max_tokens,
            minimum=1,
        )
        template_id = str(rec.get("template_id") or "conversation_replay_trace")
        prefix_key = str(rec.get("prefix_key") or rec.get("shared_prefix") or "default")

        if session_id not in session_history:
            sys_content = f"[{prefix_key}] {system_prompt}"
            if prompt_tokens_est >= 64:
                sys_tokens = min(
                    max(16, int(prompt_tokens_est * 0.4)),
                    max(32, int(max(64, spec.prompt_tokens) * 0.4)),
                )
                cached_sys = system_prefix_cache.get(prefix_key)
                if cached_sys is None:
                    cached_sys = build_deterministic_corpus(
                        sys_tokens,
                        seed=resolve_seed(spec, 42),
                        salt=f"replay-sys-{prefix_key}",
                        domain=domain,
                        chars_per_token=cpt,
                    )
                    system_prefix_cache[prefix_key] = cached_sys
                sys_content = f"[{prefix_key}] {cached_sys}" if len(cached_sys) >= len(sys_content) else sys_content
            session_history[session_id] = [{"role": "system", "content": sys_content}]
        history = session_history[session_id]
        existing_chars = sum(len(m["content"]) for m in history)
        prompt_budget_chars = max(1, int(round(prompt_tokens_est * cpt)))
        if len(history) > 1 and existing_chars >= prompt_budget_chars:
            # Compact prior user/assistant turns back to the shared system prefix when a
            # trace repeats or shrinks (sliding window / context compaction) so repeated
            # cycles never snowball unboundedly past target prompt_tokens_est.
            history[:] = [history[0]]
            existing_chars = len(history[0]["content"])
        rem_chars = max(0, prompt_budget_chars - existing_chars)
        target_turn_tokens = max(16, int(round(rem_chars / cpt)))
        turn_base = str(
            rec.get("prompt_tag")
            or f"[{session_id} turn {turn_idx} est_tokens={prompt_tokens_est}] Continue analysis."
        )
        turn_prompt = pad_prompt_tokens(
            turn_base,
            target_turn_tokens,
            seed=resolve_seed(spec, 42) + i,
            salt=f"replay-trace-{session_id}-t{turn_idx}",
            domain=domain,
            chars_per_token=cpt,
        )
        messages = [*history, {"role": "user", "content": turn_prompt}]
        history.append({"role": "user", "content": turn_prompt})
        history.append({"role": "assistant", "content": f"[{session_id} turn {turn_idx} ack]"})
        actual_est = max(1, int(round(sum(len(m["content"]) for m in messages) / cpt)))
        effective_est = max(prompt_tokens_est, actual_est) if existing_chars > prompt_budget_chars else prompt_tokens_est

        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "messages": messages,
        }
        requests.append(
            PlannedRequest(
                req_id=f"replay_{i:04d}",
                template_id=template_id,
                worker_url=crc32_session_route(session_id, urls),
                payload=payload,
                prompt_tokens_est=effective_est,
                user_id=session_id,
                turn_idx=turn_idx,
                is_cold=(turn_idx == 0),
                causal_group_key=session_id,
            )
        )
    return requests


def _build_synthetic_seeded(spec: StageSpec) -> list[PlannedRequest]:
    urls = default_urls(spec)
    cpt = resolve_chars_per_token(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "prose").strip().lower()
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="conversation_replay")
    seed = resolve_seed(spec, 42)
    sessions = _coerce_int(spec.extra_params.get("sessions"), 8, minimum=1)
    turns_per_session = _coerce_int(
        spec.extra_params.get("turns_per_session", spec.extra_params.get("turns")),
        4,
        minimum=1,
    )
    system_prompt = str(
        spec.extra_params.get("system_prompt")
        or "Shared enterprise coding assistant prefix for deterministic replay."
    )
    rng = random.Random(seed)
    target_count = max(1, int(spec.num_requests)) if spec.num_requests > 0 else sessions * turns_per_session
    base_budget = max(64, int(spec.prompt_tokens))
    sys_tokens = max(32, int(base_budget * 0.35))
    sys_corpus = build_deterministic_corpus(
        sys_tokens,
        seed=seed,
        salt="replay-shared-system",
        domain=domain,
        chars_per_token=cpt,
    )
    sys_target_chars = int(round(sys_tokens * cpt))
    full_system_prompt = (
        f"{system_prompt}\n\n{sys_corpus}" if len(system_prompt) < sys_target_chars else system_prompt
    )
    per_turn_budget = max(32, (base_budget - sys_tokens) // max(1, turns_per_session))

    # Build a causal turn schedule across sessions while shuffling interleaving deterministically.
    session_next_turn: dict[str, int] = {f"replay_s{idx:03d}": 0 for idx in range(sessions)}
    session_history: dict[str, list[dict[str, str]]] = {
        sid: [{"role": "system", "content": full_system_prompt}] for sid in session_next_turn
    }
    session_ids = list(session_next_turn.keys())

    requests: list[PlannedRequest] = []
    for i in range(target_count):
        eligible = [sid for sid in session_ids if session_next_turn[sid] < turns_per_session]
        if not eligible:
            # Wrap cleanly if num_requests exceeds sessions * turns_per_session
            for sid in session_ids:
                session_next_turn[sid] = 0
                session_history[sid] = [{"role": "system", "content": full_system_prompt}]
            eligible = list(session_ids)
        sid = rng.choice(eligible)
        turn_idx = session_next_turn[sid]
        session_next_turn[sid] = turn_idx + 1

        # Deterministic per-turn delta jitter within [0.5x, 1.0x] of per_turn_budget
        jitter_ratio = 0.5 + 0.5 * rng.random()
        base_turn_tokens = max(16, int(round(per_turn_budget * jitter_ratio)))
        turn_tokens = sample_token_budget(base_turn_tokens, in_ratio, in_rng, minimum=16)
        req_max_tokens = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)

        history = session_history[sid]
        user_base = f"[{sid} turn {turn_idx} seed={seed} est_tokens={turn_tokens}] Follow-up step."
        user_msg = pad_prompt_tokens(
            user_base,
            turn_tokens,
            seed=seed + i,
            salt=f"replay-syn-{sid}-t{turn_idx}",
            domain=domain,
            chars_per_token=cpt,
        )
        messages = [*history, {"role": "user", "content": user_msg}]
        history.append({"role": "user", "content": user_msg})
        history.append({"role": "assistant", "content": f"[{sid} turn {turn_idx} reply]"})
        prompt_tokens_est = max(1, int(round(sum(len(m["content"]) for m in messages) / cpt)))

        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": req_max_tokens,
            "temperature": 0.0,
            "messages": messages,
        }
        requests.append(
            PlannedRequest(
                req_id=f"replay_{i:04d}",
                template_id="conversation_replay",
                worker_url=crc32_session_route(sid, urls),
                payload=payload,
                prompt_tokens_est=prompt_tokens_est,
                user_id=sid,
                turn_idx=turn_idx,
                is_cold=(turn_idx == 0),
                causal_group_key=sid,
            )
        )
    return requests


def build_conversation_replay_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Build deterministic multi-turn conversation replay requests (trace JSONL or seeded synthetic)."""
    trace_records = _load_trace_records(dict(spec.extra_params))
    if trace_records is not None:
        return _build_from_traces(spec, trace_records)
    return _build_synthetic_seeded(spec)
