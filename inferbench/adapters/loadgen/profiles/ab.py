"""S1 A/B profile: multi-worker CRC32 session-affinity and round-robin routing."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import (
    PlannedRequest,
    crc32_session_route,
    round_robin_route,
)
from inferbench.adapters.loadgen.profiles._common import (
    build_in_out_range_rngs,
    default_urls,
    pad_prompt_tokens,
    resolve_chars_per_token,
    resolve_range_ratios,
    resolve_seed,
    sample_token_budget,
)
from inferbench.domain.models import StageSpec


def build_ab_requests(spec: StageSpec) -> list[PlannedRequest]:
    urls = default_urls(spec)
    routing = str(spec.extra_params.get("routing", "session-affinity")).lower()
    users = max(1, int(spec.extra_params.get("users", spec.concurrency)))
    base_prompt_tokens = max(64, int(spec.prompt_tokens))
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="ab")
    requests: list[PlannedRequest] = []

    for i in range(spec.num_requests):
        user_id = f"user_{i % users:03d}"
        worker = (
            crc32_session_route(user_id, urls)
            if routing == "session-affinity"
            else round_robin_route(i, urls)
        )
        ptok = sample_token_budget(base_prompt_tokens, in_ratio, in_rng, minimum=32)
        mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        prompt_seed = f"[AB-{user_id}-req-{i}] Summarize distributed inference topology trade-offs."
        content = pad_prompt_tokens(
            prompt_seed,
            ptok,
            seed=seed + i,
            salt=user_id,
            domain=domain,
            chars_per_token=cpt,
        )
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": mtok,
            "temperature": float(spec.extra_params.get("temperature", 0.0)),
            "messages": [{"role": "user", "content": content}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"ab_{i:04d}",
                template_id=f"ab_{routing}",
                worker_url=worker,
                payload=payload,
                prompt_tokens_est=ptok if in_ratio > 0.0 else spec.prompt_tokens,
                user_id=user_id,
                turn_idx=i // users,
            )
        )
    return requests
