"""Standard chat profiles: smoke and long_context."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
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


def build_standard_requests(spec: StageSpec) -> list[PlannedRequest]:
    url = default_urls(spec)[0]
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="standard")
    requests: list[PlannedRequest] = []
    for i in range(spec.num_requests):
        ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=16)
        mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        content = pad_prompt_tokens(
            f"[{spec.profile}] Probe request #{i}.",
            ptok,
            seed=seed + i,
            salt=f"{spec.profile}-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": mtok,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": content}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"{spec.profile}_{i:04d}",
                template_id=spec.profile,
                worker_url=url,
                payload=payload,
                prompt_tokens_est=ptok,
            )
        )
    return requests
