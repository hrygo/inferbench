"""100-user Zipf multi-turn prefix-cache working-set profile."""

from __future__ import annotations

import math

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, crc32_session_route
from inferbench.adapters.loadgen.profiles._common import default_urls
from inferbench.domain.models import StageSpec


def build_zipf_multiturn_requests(spec: StageSpec) -> list[PlannedRequest]:
    urls = default_urls(spec)
    users = max(1, int(spec.extra_params.get("users", 100)))
    alpha = float(spec.extra_params.get("zipf_alpha", 1.0))
    weights = [1.0 / math.pow(i + 1, alpha) for i in range(users)]
    total_w = sum(weights)
    cdf: list[float] = []
    acc = 0.0
    for w in weights:
        acc += w / total_w
        cdf.append(acc)

    user_turns: dict[int, int] = {}
    requests: list[PlannedRequest] = []
    for i in range(spec.num_requests):
        # Deterministic quasi-random sampling over Zipf CDF
        u = ((i * 2654435761) & 0xFFFFFFFF) / 4294967296.0
        uidx = next((idx for idx, c in enumerate(cdf) if u <= c), users - 1)
        turn = user_turns.get(uidx, 0)
        user_turns[uidx] = turn + 1
        user_id = f"zipf_u{uidx:03d}"
        worker = crc32_session_route(user_id, urls)
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "Shared enterprise coding assistant prefix."},
                {"role": "user", "content": f"[{user_id} turn {turn}] Analyze cache hit behavior."},
            ],
        }
        requests.append(
            PlannedRequest(
                req_id=f"zipf_{i:04d}",
                template_id="prefix_cache_zipf",
                worker_url=worker,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                user_id=user_id,
                turn_idx=turn,
                is_cold=(turn == 0),
                causal_group_key=user_id,
            )
        )
    return requests
