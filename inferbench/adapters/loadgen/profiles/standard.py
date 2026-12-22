"""Standard profiles: smoke, embedding_rerank, soak, and tp_quality_probe."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.adapters.loadgen.profiles.atomic_profiles import _pad_prompt_tokens
from inferbench.domain.models import StageSpec


def build_standard_requests(spec: StageSpec) -> list[PlannedRequest]:
    url = (spec.target_urls or ("http://127.0.0.1:30000",))[0]
    seed = int(spec.extra_params.get("seed", 42))
    requests: list[PlannedRequest] = []
    for i in range(spec.num_requests):
        content = _pad_prompt_tokens(
            f"[{spec.profile}] Probe request #{i}.",
            spec.prompt_tokens,
            seed=seed + i,
            salt=f"{spec.profile}-{i}",
        )
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": content}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"{spec.profile}_{i:04d}",
                template_id=spec.profile,
                worker_url=url,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
            )
        )
    return requests
