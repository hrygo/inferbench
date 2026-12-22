"""S1 A/B profile: multi-worker CRC32 session-affinity and round-robin routing."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import (
    PlannedRequest,
    crc32_session_route,
    round_robin_route,
)
from inferbench.adapters.loadgen.profiles.atomic_profiles import _pad_prompt_tokens
from inferbench.domain.models import StageSpec


def build_ab_requests(spec: StageSpec) -> list[PlannedRequest]:
    urls = spec.target_urls or ("http://127.0.0.1:30000",)
    routing = str(spec.extra_params.get("routing", "session-affinity")).lower()
    users = max(1, int(spec.extra_params.get("users", spec.concurrency)))
    prompt_tokens = max(64, int(spec.prompt_tokens))
    seed = int(spec.extra_params.get("seed", 42))
    requests: list[PlannedRequest] = []

    for i in range(spec.num_requests):
        user_id = f"user_{i % users:03d}"
        worker = (
            crc32_session_route(user_id, urls)
            if routing == "session-affinity"
            else round_robin_route(i, urls)
        )
        prompt_seed = f"[AB-{user_id}-req-{i}] Summarize distributed inference topology trade-offs."
        content = _pad_prompt_tokens(prompt_seed, prompt_tokens, seed=seed + i, salt=user_id)
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": float(spec.extra_params.get("temperature", 0.0)),
            "messages": [{"role": "user", "content": content}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"ab_{i:04d}",
                template_id=f"ab_{routing}",
                worker_url=worker,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                user_id=user_id,
                turn_idx=i // users,
            )
        )
    return requests
