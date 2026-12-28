"""DSpark Parity profile: temp=0 top-5 logprob drift + 32-way temp=1.0 burst anti-hang."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.domain.models import StageSpec


def build_parity_requests(spec: StageSpec) -> list[PlannedRequest]:
    url = (spec.target_urls or ("http://127.0.0.1:30000",))[0]
    deterministic_n = int(spec.extra_params.get("deterministic_samples", min(24, spec.num_requests)))
    burst_n = int(spec.extra_params.get("burst_samples", max(0, spec.num_requests - deterministic_n)))
    requests: list[PlannedRequest] = []

    for i in range(deterministic_n):
        pair_idx = i // 2 if deterministic_n >= 2 else i
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "logprobs": True,
            "top_logprobs": 5,
            "messages": [{"role": "user", "content": f"Parity deterministic probe #{pair_idx}: compute 17 * {pair_idx + 3}."}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"parity_det_{i:03d}",
                template_id="parity_temp0_logprob",
                worker_url=url,
                payload=payload,
                prompt_tokens_est=64,
                extra={"pair_id": pair_idx, "repeat_idx": i % 2},
            )
        )

    for j in range(burst_n):
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 1.0,
            "messages": [{"role": "user", "content": f"Parity burst probe #{j}: draft a concise release note."}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"parity_burst_{j:03d}",
                template_id="parity_burst_temp1",
                worker_url=url,
                payload=payload,
                prompt_tokens_est=64,
            )
        )
    return requests
