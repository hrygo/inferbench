"""MECE orthogonal loadgen profiles (Issue #120).

Provides real HTTP protocol requests for ``embedding_rerank`` (``/v1/embeddings``
and ``/v1/rerank``) and the 3 new orthogonal industry profiles:
``disaggregated_pd_transfer``, ``slo_knee_point_finder``, and
``multi_lora_adapter_switch``.
"""

from __future__ import annotations

import random

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, round_robin_route
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    _build_repo_context,
    _chat_payload,
    _default_urls,
    _pad_prompt_tokens,
)
from inferbench.adapters.loadgen.profiles.extended_profiles import _zipf_index
from inferbench.domain.models import StageSpec


def build_embedding_rerank_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Build real non-streaming ``/v1/embeddings`` and/or ``/v1/rerank`` HTTP requests."""
    urls = _default_urls(spec)
    extra = spec.extra_params or {}
    mode = str(extra.get("mode", "mixed")).strip().lower()
    if mode not in ("embedding", "rerank", "mixed"):
        mode = "mixed"
    batch_size = max(1, min(64, int(extra.get("batch_size", 4) or 4)))
    rerank_docs = max(2, min(64, int(extra.get("rerank_docs", 8) or 8)))
    seed = int(extra.get("seed", 61))
    total = max(1, int(spec.num_requests))
    per_doc_tokens = max(16, (spec.prompt_tokens or 256) // max(1, batch_size))

    requests: list[PlannedRequest] = []
    for i in range(total):
        use_rerank = (mode == "rerank") or (mode == "mixed" and (i % 2 == 1))
        url = round_robin_route(i, urls)
        if use_rerank:
            docs = [
                _pad_prompt_tokens(
                    f"Passage {d} for rerank probe {i}.",
                    max(16, (spec.prompt_tokens or 256) // rerank_docs),
                    seed=seed + i * 31 + d,
                    salt=f"rerank-{i}-{d}",
                )
                for d in range(rerank_docs)
            ]
            payload = {
                "model": spec.model,
                "query": f"Find key latency bottleneck evidence for trace #{i}.",
                "documents": docs,
                "top_n": min(5, rerank_docs),
            }
            requests.append(
                PlannedRequest(
                    req_id=f"rerank_{i:04d}",
                    template_id="rerank",
                    worker_url=url,
                    payload=payload,
                    prompt_tokens_est=spec.prompt_tokens or 256,
                    extra={
                        "endpoint_path": "/v1/rerank",
                        "task_type": "rerank",
                        "doc_count": rerank_docs,
                    },
                )
            )
        else:
            inputs = [
                _pad_prompt_tokens(
                    f"Embedding chunk {b} for request {i}.",
                    per_doc_tokens,
                    seed=seed + i * 17 + b,
                    salt=f"embed-{i}-{b}",
                )
                for b in range(batch_size)
            ]
            payload = {
                "model": spec.model,
                "input": inputs,
                "encoding_format": "float",
            }
            requests.append(
                PlannedRequest(
                    req_id=f"embed_{i:04d}",
                    template_id="embedding",
                    worker_url=url,
                    payload=payload,
                    prompt_tokens_est=spec.prompt_tokens or 256,
                    extra={
                        "endpoint_path": "/v1/embeddings",
                        "task_type": "embedding",
                        "batch_size": batch_size,
                    },
                )
            )
    return requests


def build_disaggregated_pd_transfer_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Two-phase Disaggregated Prefill/Decode probe (KV transfer latency vs decode bandwidth)."""
    urls = _default_urls(spec)
    extra = spec.extra_params or {}
    phase = str(extra.get("pd_phase", "mixed")).strip().lower()
    seed = int(extra.get("seed", 67))
    total = max(1, int(spec.num_requests))
    base_tokens = max(128, int(spec.prompt_tokens or 4096))

    requests: list[PlannedRequest] = []
    for i in range(total):
        is_kv_transfer = (
            phase == "kv_transfer_short_out"
            or (phase not in ("decode_pool_bandwidth",) and (i % 2 == 0))
        )
        if is_kv_transfer:
            ctx = _build_repo_context(base_tokens, seed=seed + i * 13, salt=f"pd-kv-{i}")
            content = f"{ctx}\n\n# PD KV transfer probe {i}\nEmit a concise one-line status."
            max_tok = int(extra.get("kv_transfer_max_tokens", min(16, spec.max_tokens or 16)) or 16)
            tid = "pd_kv_transfer"
            req_phase = "kv_transfer_short_out"
        else:
            ctx = _build_repo_context(base_tokens, seed=seed + i * 19, salt=f"pd-dec-{i}")
            content = f"{ctx}\n\n# PD decode bandwidth probe {i}\nWrite a detailed architecture walkthrough."
            max_tok = int(extra.get("decode_pool_max_tokens", max(256, spec.max_tokens or 512)) or 512)
            tid = "pd_decode_pool"
            req_phase = "decode_pool_bandwidth"
        requests.append(
            PlannedRequest(
                req_id=f"{tid}_{i:04d}",
                template_id=tid,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=max_tok),
                prompt_tokens_est=base_tokens,
                extra={"pd_phase": req_phase},
            )
        )
    return requests


def build_slo_knee_point_finder_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Build representative open-loop probe requests for one SLO knee binary-search step."""
    urls = _default_urls(spec)
    extra = spec.extra_params or {}
    seed = int(extra.get("seed", 73))
    total = max(1, int(spec.num_requests))
    base_tokens = max(64, int(spec.prompt_tokens or 4096))
    slo_ttft_ms = float(extra.get("slo_ttft_ms", 2000.0) or 2000.0)
    slo_tpot_ms = float(extra.get("slo_tpot_ms", 50.0) or 50.0)
    slo_attainment_min = float(extra.get("slo_attainment_min", 0.95) or 0.95)

    requests: list[PlannedRequest] = []
    for i in range(total):
        ctx = _build_repo_context(base_tokens, seed=seed + i * 11, salt=f"slo-knee-{i}")
        content = f"{ctx}\n\n# SLO knee probe {i}\nSummarize bottlenecks and recommend next tuning knob."
        requests.append(
            PlannedRequest(
                req_id=f"slo_knee_{i:04d}",
                template_id="slo_knee_probe",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=base_tokens,
                extra={
                    "slo_ttft_ms": slo_ttft_ms,
                    "slo_tpot_ms": slo_tpot_ms,
                    "slo_attainment_min": slo_attainment_min,
                },
            )
        )
    return requests


def build_multi_lora_adapter_switch_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Build multi-LoRA dynamic adapter-switching requests (uniform or Zipf selection)."""
    urls = _default_urls(spec)
    extra = spec.extra_params or {}
    raw_models = extra.get("lora_models")
    if isinstance(raw_models, (list, tuple)) and any(str(m).strip() for m in raw_models):
        adapters = [str(m).strip() for m in raw_models if str(m).strip()]
    else:
        base = spec.model or "base-model"
        adapters = [f"{base}:lora-{suffix}" for suffix in ("code", "sql", "review", "doc")]
    strategy = str(extra.get("selection_strategy", "zipf")).strip().lower()
    if strategy not in ("uniform", "zipf"):
        strategy = "zipf"
    alpha = max(0.5, float(extra.get("zipf_alpha", 1.2) or 1.2))
    seed = int(extra.get("seed", 71))
    rng = random.Random(seed)
    total = max(1, int(spec.num_requests))
    base_tokens = max(64, int(spec.prompt_tokens or 2048))

    requests: list[PlannedRequest] = []
    prev_idx: int | None = None
    for i in range(total):
        if strategy == "zipf":
            idx = _zipf_index(rng, len(adapters), alpha=alpha)
        else:
            idx = i % len(adapters)
        chosen = adapters[idx]
        is_switch = prev_idx is not None and idx != prev_idx
        prev_idx = idx
        ctx = _build_repo_context(base_tokens, seed=seed + i * 7, salt=f"lora-{idx}-{i}")
        content = f"{ctx}\n\n# LoRA adapter request {i} ({chosen})\nProduce a concise technical review."
        requests.append(
            PlannedRequest(
                req_id=f"lora_a{idx}_{i:04d}",
                template_id=f"lora_{idx}",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=chosen, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=base_tokens,
                extra={
                    "adapter_id": chosen,
                    "adapter_idx": idx,
                    "selection_strategy": strategy,
                    "is_adapter_switch": is_switch,
                },
            )
        )
    return requests
