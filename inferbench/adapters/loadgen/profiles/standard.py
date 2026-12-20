"""Standard profiles: smoke, embedding_rerank, soak, and tp_quality_probe."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.domain.models import StageSpec


def build_standard_requests(spec: StageSpec) -> list[PlannedRequest]:
    url = (spec.target_urls or ("http://127.0.0.1:30000",))[0]
    requests: list[PlannedRequest] = []
    for i in range(spec.num_requests):
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": f"[{spec.profile}] Probe request #{i}."}],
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
