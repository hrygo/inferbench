"""Shared deterministic prompt, payload, and URL helpers for built-in loadgen profiles."""

from __future__ import annotations

import hashlib
import random
from typing import Any

from inferbench.domain.models import StageSpec

_MODULES = (
    "scheduler", "kv_router", "radix_tree", "batch_planner", "spec_decoder",
    "prefix_index", "tensor_comm", "chunked_prefill", "page_allocator", "metrics_sink",
    "admission_ctrl", "session_affinity", "ring_buffer", "health_probe", "token_sampler",
    "graph_capture", "weight_loader", "cache_evictor", "stream_mux", "policy_guard",
)

_ENTITIES = (
    "Queue", "Pool", "Index", "Tracker", "Planner", "Guard", "Router", "Broker",
    "Window", "Registry", "Shard", "Cursor", "Ledger", "Buffer", "Gate", "Coordinator",
)

_ACTIONS = (
    "admit", "evict", "schedule", "compact", "probe", "rebalance", "checkpoint",
    "dispatch", "throttle", "drain", "hydrate", "verify", "snapshot", "coalesce",
    "allocate", "release", "promote", "demote", "validate", "reconcile",
)

_METRICS = (
    "ttft_ms", "tpot_ms", "itl_p95_ms", "kv_usage_pct", "prefix_hit_rate",
    "queue_depth", "batch_tokens", "hbm_used_gib", "retracted_reqs", "goodput_rps",
    "decode_tps", "prefill_chunks", "draft_accept_rate", "active_sessions", "stall_ms",
)

_PROSE_TOPICS = (
    "distributed KV-cache eviction under bursty multi-tenant workloads",
    "chunked prefill scheduling trade-offs between TTFT and decode ITL",
    "session-sticky load balancing across data-parallel inference replicas",
    "prefix-tree memory fragmentation during long-horizon agentic coding",
    "speculative decoding draft length adaptation under rising batch sizes",
    "tail-latency amplification from garbage collection and host-to-device copies",
    "strict JSON schema decoding overhead with finite-state machine masks",
    "disaggregated prefill-decode transfer bandwidth saturation and backpressure",
)


def default_urls(spec: StageSpec, *, default_port: int = 30000) -> tuple[str, ...]:
    """Resolve target URLs from StageSpec with a consistent loopback fallback."""
    if spec.target_urls:
        return spec.target_urls
    loopback = "127.0.0.1"
    port = int(spec.extra_params.get("target_port", default_port))
    return (f"http://{loopback}:{port}",)


def build_chat_payload(
    *,
    model: str,
    content: str,
    max_tokens: int,
    system: str = "",
    temperature: float = 0.0,
    stream: bool = True,
) -> dict[str, Any]:
    """Build a standard OpenAI-compatible chat completions request body."""
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})
    return {
        "model": model,
        "stream": stream,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": messages,
    }


def apply_thinking_control(payload: dict[str, Any], spec: StageSpec) -> dict[str, Any]:
    """Disable chain-of-thought for strict structured-output gates unless overridden."""
    flag = spec.extra_params.get("disable_thinking", True)
    if flag is False or str(flag).strip().lower() in ("0", "false", "no", "off"):
        return payload
    payload.setdefault("chat_template_kwargs", {"enable_thinking": False})
    return payload


def _code_block(rng: random.Random, block_idx: int) -> str:
    mod = rng.choice(_MODULES)
    ent = rng.choice(_ENTITIES)
    cls_name = f"{mod.title().replace('_', '')}{ent}{block_idx}"
    act1, act2 = rng.sample(_ACTIONS, 2)
    m1, m2, m3 = rng.sample(_METRICS, 3)
    cap = rng.randint(16, 4096)
    budget = rng.randint(512, 32768)
    thresh = round(rng.uniform(0.15, 0.95), 3)
    weight = round(rng.uniform(0.5, 4.5), 2)
    tag = f"{mod}_{rng.randint(1000, 9999)}"
    return (
        f"# module={tag} budget={budget} threshold={thresh}\n"
        f"class {cls_name}:\n"
        f"    def __init__(self, limit: int = {cap}, watermark: float = {thresh}) -> None:\n"
        f"        self.limit = limit\n"
        f"        self.watermark = watermark\n"
        f"        self.entries: dict[str, tuple[int, float]] = {{}}\n"
        f"        self.{m1}: float = 0.0\n"
        f"    def {act1}(self, key: str, tokens: int, priority: float = {weight}) -> bool:\n"
        f"        if len(self.entries) >= self.limit and priority < self.watermark:\n"
        f"            return False\n"
        f"        self.entries[key] = (tokens, priority)\n"
        f"        self.{m1} = round((self.{m1} + tokens) * {thresh}, 3)\n"
        f"        return True\n"
        f"    def {act2}(self, {m2}: float, {m3}: int) -> dict[str, float]:\n"
        f"        load = ({m2} * {weight}) / max(1, {m3} + len(self.entries))\n"
        f"        return {{'{m1}': self.{m1}, '{m2}': round(load, 4), 'active': float(len(self.entries))}}\n\n"
    )


def _prose_block(rng: random.Random, block_idx: int) -> str:
    topic = rng.choice(_PROSE_TOPICS)
    m1, m2 = rng.sample(_METRICS, 2)
    val1 = round(rng.uniform(10.0, 980.0), 2)
    val2 = round(rng.uniform(0.05, 0.99), 3)
    node_num = rng.randint(1, 64)
    return (
        f"Section {block_idx}: Analysis of {topic} on replica-{node_num:02d} showed "
        f"{m1}={val1} and {m2}={val2}. Operators adjusted admission watermarks, "
        f"verified deterministic replay ordering, and isolated noisy neighbors before "
        f"recording percentile stability across concurrent decoding streams.\n\n"
    )


def build_deterministic_corpus(
    target_tokens: int,
    *,
    seed: int = 42,
    salt: str = "",
    domain: str = "code",
) -> str:
    """Build deterministic high-entropy synthetic corpus (~4 chars/token) without naive repetition.

    Identical (seed, salt, domain) yields identical output (and shared prefixes), while
    distinct salts diverge on line 1 and across every generated block.
    """
    target_chars = max(64, int(target_tokens) * 4)
    salt_norm = str(salt or "default")
    domain_norm = str(domain or "code").strip().lower()
    digest = hashlib.sha256(f"{int(seed)}|{salt_norm}|{domain_norm}".encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))

    header = f"# Repo Snapshot seed={seed} salt={salt_norm} domain={domain_norm}\n"
    parts: list[str] = [header]
    total_len = len(header)
    block_idx = 0
    while total_len < target_chars:
        if domain_norm == "prose":
            chunk = _prose_block(rng, block_idx)
        else:
            chunk = _code_block(rng, block_idx)
        parts.append(chunk)
        total_len += len(chunk)
        block_idx += 1
    return "".join(parts)[:target_chars]


def pad_prompt_tokens(
    base_text: str,
    target_tokens: int,
    *,
    seed: int = 42,
    salt: str = "context",
    domain: str = "code",
) -> str:
    """Pad a deterministic prompt so its ~4-char/token size matches the stage budget."""
    target_chars = max(0, int(target_tokens)) * 4
    need_chars = target_chars - len(base_text) - 24
    if need_chars <= 0:
        return base_text
    filler = build_deterministic_corpus(
        max(1, (need_chars + 3) // 4),
        seed=seed,
        salt=salt,
        domain=domain,
    )
    return f"{base_text}\n\n{filler[:need_chars]}"
