"""Extended best-practice loadgen profiles (Design v1.3).

Covers 6 industry-standard profiles for reasoning, KV eviction, RAG shared blocks,
Poisson burst arrivals, nested JSON Schema constrained decoding, and 24h soak stability.
"""

from __future__ import annotations

import random

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, round_robin_route
from inferbench.adapters.loadgen.profiles._common import (
    build_in_out_range_rngs,
    resolve_chars_per_token,
    resolve_range_ratios,
    resolve_seed,
    sample_token_budget,
)
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    _apply_thinking_control,
    _build_repo_context,
    _chat_payload,
    _default_urls,
    _pad_prompt_tokens,
    _slice_prefix_for_budget,
)
from inferbench.adapters.loadgen.resilience import is_burst_index
from inferbench.domain.models import StageSpec


def build_reasoning_cot_asymmetric_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Short/medium reasoning prompts eliciting long Chain-of-Thought output."""

    urls = _default_urls(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="rcot")
    tasks = (
        "Derive the closed-form memory footprint of grouped-query attention KV cache with FP8 quantization, "
        "compare TP4 vs TP8 bandwidth bottlenecks on 64K context, and verify with a worked numeric example step by step.",
        "Given a distributed lock service experiencing intermittent split-brain under 250ms clock skew, "
        "enumerate every failure sequence, prove why fencing tokens resolve each case, and write a minimal state machine.",
        "Design a lock-free bounded ring buffer for 1Hz telemetry samples with stride downsampling over 24 hours. "
        "Analyze memory ordering, overflow invariants, and edge cases step by step.",
        "A continuous-batching LLM server shows stable TTFT P50 but spiking ITL P99 every 90 seconds. "
        "Analyze 5 distinct root causes across prefill chunking, KV eviction, GC pauses, and thermal throttling.",
    )
    max_ctx_tokens = max(64, int(round(max(128, spec.prompt_tokens) * (1.0 + in_ratio))) - 96)
    context = _build_repo_context(
        max_ctx_tokens,
        seed=313,
        salt="reasoning-ref",
        domain=domain,
        chars_per_token=cpt,
    )
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        req_ptok = sample_token_budget(max(128, spec.prompt_tokens), in_ratio, in_rng, minimum=128)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        ctx_tokens = max(64, req_ptok - 96)
        ctx_chars = max(32, int(round(ctx_tokens * cpt)))
        prompt = f"{context[: min(len(context), ctx_chars)]}\n\nProblem #{i + 1}:\n{tasks[i % len(tasks)]}"
        requests.append(
            PlannedRequest(
                req_id=f"rcot_{i:03d}",
                template_id="reasoning_cot_asymmetric",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(
                    model=spec.model,
                    system="Think carefully step by step before providing a structured final conclusion.",
                    content=prompt,
                    max_tokens=req_mtok,
                ),
                prompt_tokens_est=req_ptok,
                user_id=f"rcot_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=(i == 0),
                extra={"expect_reasoning": True},
            )
        )
    return requests


def _zipf_index(rng: random.Random, count: int, alpha: float = 1.2) -> int:
    weights = [1.0 / ((k + 1) ** alpha) for k in range(count)]
    total = sum(weights)
    pick = rng.random() * total
    acc = 0.0
    for idx, w in enumerate(weights):
        acc += w
        if pick <= acc:
            return idx
    return count - 1


def build_kv_cache_eviction_thrash_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Rotate across K distinct shared-prefix pools (round_robin or zipf) to trigger KV eviction."""

    urls = _default_urls(spec)
    pool_count = max(2, min(64, int(spec.extra_params.get("pool_count", 3))))
    ratio = min(0.95, max(0.3, float(spec.extra_params.get("shared_prefix_ratio", 0.80))))
    dist = str(spec.extra_params.get("pool_distribution", "round_robin")).strip().lower()
    seed = resolve_seed(spec, 53)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="kv_evict")
    rng = random.Random(seed)
    base_prefix_tokens = max(64, int(spec.prompt_tokens * ratio))
    pools = [
        _build_repo_context(
            base_prefix_tokens,
            seed=seed + p * 17,
            salt=f"evict-pool-{p}",
            domain=domain,
            chars_per_token=cpt,
        )
        for p in range(pool_count)
    ]

    requests: list[PlannedRequest] = []
    seen_pools: set[int] = set()
    for i in range(max(1, spec.num_requests)):
        pool_idx = _zipf_index(rng, pool_count) if dist == "zipf" else (i % pool_count)
        is_cold = pool_idx not in seen_pools
        seen_pools.add(pool_idx)
        req_ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=80)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        eff_prefix_tok = min(base_prefix_tokens, max(32, req_ptok - 16))
        suffix_tokens = max(16, req_ptok - eff_prefix_tok)
        pool_prefix = (
            pools[pool_idx]
            if eff_prefix_tok == base_prefix_tokens
            else _slice_prefix_for_budget(pools[pool_idx], eff_prefix_tok, cpt)
        )
        tail = _build_repo_context(
            suffix_tokens,
            seed=seed + i + 100,
            salt=f"evict-tail-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        content = f"{pool_prefix}\n\n# Query {i} (pool {pool_idx})\n{tail}\nAudit memory lifecycle."
        requests.append(
            PlannedRequest(
                req_id=f"kve_p{pool_idx}_{i:03d}",
                template_id=f"kv_pool_{pool_idx}",
                worker_url=round_robin_route(pool_idx, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=req_mtok),
                prompt_tokens_est=req_ptok,
                user_id=f"kve_pool_{pool_idx:02d}",
                turn_idx=i // pool_count,
                is_cold=is_cold,
                extra={"pool_idx": pool_idx, "pool_count": pool_count, "shared_prefix_ratio": ratio, "pool_distribution": dist},
            )
        )
    return requests


def build_rag_shared_knowledge_qa_requests(spec: StageSpec) -> list[PlannedRequest]:
    """70% shared knowledge doc block + 30% unique retrieval QA suffix with doc-bound session IDs."""

    urls = _default_urls(spec)
    ratio = min(0.9, max(0.3, float(spec.extra_params.get("shared_prefix_ratio", 0.70))))
    doc_blocks = max(1, min(6, int(spec.extra_params.get("doc_blocks", 2))))
    dist = str(spec.extra_params.get("doc_distribution", "round_robin")).strip().lower()
    seed = resolve_seed(spec, 89)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="rag_qa")
    rng = random.Random(seed)
    base_doc_tokens = max(64, int(spec.prompt_tokens * ratio))
    docs = [
        _build_repo_context(
            base_doc_tokens,
            seed=seed + d * 13,
            salt=f"rag-kb-doc-{d}",
            domain=domain,
            chars_per_token=cpt,
        )
        for d in range(doc_blocks)
    ]

    requests: list[PlannedRequest] = []
    seen_docs: set[int] = set()
    for i in range(max(1, spec.num_requests)):
        doc_idx = _zipf_index(rng, doc_blocks) if dist == "zipf" else (i % doc_blocks)
        is_cold = doc_idx not in seen_docs
        seen_docs.add(doc_idx)
        req_ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=96)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        eff_doc_tok = min(base_doc_tokens, max(32, req_ptok - 32))
        q_tokens = max(32, req_ptok - eff_doc_tok)
        doc_text = (
            docs[doc_idx]
            if eff_doc_tok == base_doc_tokens
            else _slice_prefix_for_budget(docs[doc_idx], eff_doc_tok, cpt)
        )
        question_ctx = _build_repo_context(
            q_tokens,
            seed=seed + 500 + i,
            salt=f"rag-q-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        q_chars = max(32, int(round(q_tokens * cpt)))
        content = (
            f"Knowledge Base Document #{doc_idx}:\n{doc_text}\n\n"
            f"User Question #{i}: Based strictly on the document above, identify failure boundaries.\n"
            f"Extra Context:\n{question_ctx[: min(len(question_ctx), q_chars)]}"
        )
        requests.append(
            PlannedRequest(
                req_id=f"rag_d{doc_idx}_{i:03d}",
                template_id=f"rag_doc_{doc_idx}",
                worker_url=round_robin_route(doc_idx, urls),
                payload=_chat_payload(
                    model=spec.model,
                    system="Answer concisely with citations to the provided knowledge base block.",
                    content=content,
                    max_tokens=req_mtok,
                ),
                prompt_tokens_est=req_ptok,
                user_id=f"rag_doc_{doc_idx:02d}",
                turn_idx=i // doc_blocks,
                is_cold=is_cold,
                extra={"doc_idx": doc_idx, "shared_prefix_ratio": ratio, "doc_distribution": dist},
            )
        )
    return requests


def build_poisson_burst_arrival_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Open-loop Poisson/Gamma arrival workload decoupled from prompt-length jitter."""

    urls = _default_urls(spec)
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="poisson_burst")
    rng = random.Random(seed)
    burst_every = max(2, int(spec.extra_params.get("burst_every", 10)))
    burst_window = max(1, int(spec.extra_params.get("burst_window_requests", 1) or 1))
    burst_multiplier = max(1.0, float(spec.extra_params.get("burst_multiplier", 3.0)))
    length_jitter = max(0.0, min(0.8, float(spec.extra_params.get("length_jitter", 0.0) or 0.0)))
    has_explicit_in_ratio = "input_range_ratio" in spec.extra_params and spec.extra_params.get("input_range_ratio") is not None
    base_tokens = max(128, int(spec.prompt_tokens))

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        is_burst = is_burst_index(i, burst_every=burst_every, burst_window=burst_window)
        if has_explicit_in_ratio:
            ptok = sample_token_budget(base_tokens, in_ratio, in_rng, minimum=64)
        else:
            scale = rng.uniform(1.0 - length_jitter, 1.0 + length_jitter) if length_jitter > 0 else 1.0
            ptok = max(128, int(base_tokens * scale))
        mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        content = _build_repo_context(
            ptok,
            seed=seed + i,
            salt=f"poisson-{'burst' if is_burst else 'steady'}-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        tmpl = "poisson_burst" if is_burst else "poisson_steady"
        requests.append(
            PlannedRequest(
                req_id=f"pois_{i:03d}",
                template_id=tmpl,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=mtok),
                prompt_tokens_est=ptok,
                user_id=f"pois_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=True,
                extra={
                    "is_burst": is_burst,
                    "burst_multiplier": burst_multiplier,
                    "burst_window_requests": burst_window,
                    "length_jitter": in_ratio if has_explicit_in_ratio else length_jitter,
                },
            )
        )
    return requests


_TRIAGE_REPORT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "severity": {"type": "string", "enum": ["low", "medium", "high"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "component": {"type": "string"},
                    "risk": {"type": "string"},
                },
                "required": ["id", "component", "risk"],
            },
        },
        "actions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "severity", "findings", "actions"],
}


def build_structured_json_constrained_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Nested JSON Schema constrained decoding regression check (strict json_schema default)."""

    urls = _default_urls(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="structured_json")
    use_rf = bool(spec.extra_params.get("use_response_format", True))
    use_json_schema = bool(spec.extra_params.get("use_json_schema", True))
    system = (
        "Return ONLY a valid JSON object matching this exact schema: "
        '{"summary": "<string>", "severity": "low"|"medium"|"high", '
        '"findings": [{"id": "<string>", "component": "<string>", "risk": "<string>"}], '
        '"actions": ["<string>"]}. Do not wrap with extra prose or raw </think> tags. '
        "Keep every string concise (one sentence each) and return at most 2 findings and 2 actions."
    )
    topics = (
        "Audit HBM peak utilization climbing from 78% to 94% during 32K prefill bursts.",
        "Evaluate prefix cache hit rate dropping after rotating across 4 system prompt templates.",
        "Review HTTP 503 retries and tail latency spikes caused by head-of-line blocking.",
        "Inspect tool-call parser errors after switching speculative decoding batch threshold.",
    )
    sys_tok_est = max(1, int(round(len(system) / cpt)))
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        prompt = f"Incident #{i + 1}: {topics[i % len(topics)]}\nEmit the structured triage report JSON."
        req_ptok = sample_token_budget(max(128, spec.prompt_tokens), in_ratio, in_rng, minimum=128)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=64)
        padded_prompt = _pad_prompt_tokens(
            prompt,
            max(128, req_ptok - sys_tok_est),
            seed=2000 + i,
            salt="structured-json-context",
            domain=domain,
            chars_per_token=cpt,
        )
        payload = _chat_payload(model=spec.model, system=system, content=padded_prompt, max_tokens=req_mtok)
        payload = _apply_thinking_control(payload, spec)
        if use_rf:
            if use_json_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "triage_report",
                        "strict": True,
                        "schema": _TRIAGE_REPORT_SCHEMA,
                    },
                }
            else:
                payload["response_format"] = {"type": "json_object"}
        requests.append(
            PlannedRequest(
                req_id=f"jsons_{i:03d}",
                template_id="structured_json_constrained",
                worker_url=round_robin_route(i, urls),
                payload=payload,
                prompt_tokens_est=req_ptok,
                user_id=f"jsons_u{i}",
                turn_idx=0,
                is_cold=True,
                extra={"expect_json_schema": True, "use_json_schema": use_json_schema},
            )
        )
    return requests


def build_soak_endurance_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Diverse cyclic seed pool for bounded or 24h continuous endurance soak."""

    urls = _default_urls(spec)
    seed = resolve_seed(spec, 2026)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="soak_endurance")
    base_tokens = max(256, int(spec.prompt_tokens))
    shared_prefix = _build_repo_context(
        max(128, base_tokens // 2),
        seed=seed,
        salt="soak-shared-prefix",
        domain=domain,
        chars_per_token=cpt,
    )
    pool_size = max(8, min(64, int(spec.num_requests)))

    requests: list[PlannedRequest] = []
    for i in range(pool_size):
        bucket = i % 4
        if bucket == 0:
            tmpl, base_ptok, base_mtok, is_cold = "soak_short_chat", max(128, base_tokens // 4), min(128, spec.max_tokens), True
            ptok = sample_token_budget(base_ptok, in_ratio, in_rng, minimum=64)
            mtok = sample_token_budget(base_mtok, out_ratio, out_rng, minimum=1)
            content = _build_repo_context(ptok, seed=seed + i, salt=f"soak-short-{i}", domain=domain, chars_per_token=cpt) + "\nGive a concise summary."
        elif bucket == 1:
            tmpl, base_ptok, base_mtok, is_cold = "soak_shared_prefix", base_tokens, spec.max_tokens, (i < 4)
            ptok = sample_token_budget(base_ptok, in_ratio, in_rng, minimum=max(128, base_tokens // 2))
            mtok = sample_token_budget(base_mtok, out_ratio, out_rng, minimum=1)
            tail_tok = max(0, ptok - max(128, base_tokens // 2))
            tail = (
                "\n" + _build_repo_context(tail_tok, seed=seed + 1000 + i, salt=f"soak-shared-tail-{i}", domain=domain, chars_per_token=cpt)
                if tail_tok >= 16
                else ""
            )
            content = f"{shared_prefix}\n# Soak Turn {i}\nCheck queue fairness under sustained load.{tail}"
        elif bucket == 2:
            tmpl, base_ptok, base_mtok, is_cold = "soak_long_ctx", min(16384, base_tokens * 2), min(192, spec.max_tokens), True
            ptok = sample_token_budget(base_ptok, in_ratio, in_rng, minimum=128)
            mtok = sample_token_budget(base_mtok, out_ratio, out_rng, minimum=1)
            content = _build_repo_context(ptok, seed=seed + i, salt=f"soak-long-{i}", domain=domain, chars_per_token=cpt) + "\nExtract key invariants."
        else:
            tmpl, base_ptok, base_mtok, is_cold = "soak_code_gen", max(256, base_tokens // 2), spec.max_tokens, True
            ptok = sample_token_budget(base_ptok, in_ratio, in_rng, minimum=64)
            mtok = sample_token_budget(base_mtok, out_ratio, out_rng, minimum=1)
            content = _build_repo_context(ptok, seed=seed + i, salt=f"soak-code-{i}", domain=domain, chars_per_token=cpt) + "\nWrite a unit test for admit()."
        requests.append(
            PlannedRequest(
                req_id=f"soak_{bucket}_{i:03d}",
                template_id=tmpl,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=mtok),
                prompt_tokens_est=ptok,
                user_id=f"soak_u{i % max(1, spec.concurrency)}",
                turn_idx=i // 4,
                is_cold=is_cold,
                extra={"soak_bucket": tmpl},
            )
        )
    return requests
