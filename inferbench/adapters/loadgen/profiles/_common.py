"""Shared deterministic prompt, payload, calibration, and token-variance helpers for loadgen profiles."""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any

from inferbench.domain.models import StageSpec

DEFAULT_CHARS_PER_TOKEN = 4.0
DOMAIN_HEURISTIC_CHARS_PER_TOKEN: dict[str, float] = {
    "code": 3.0,
    "cjk": 1.8,
    "prose": 4.0,
}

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

_CJK_TOPICS = (
    "多租户突发流量下的分布式 KV 缓存驱逐与工作集防抖策略",
    "分块预填充调度在首字时延 TTFT 与解码帧间延迟 ITL 之间的权衡",
    "数据并行推理副本间的会话亲和路由与前缀缓存命中率保持",
    "长程多轮编码 Agent 场景下的前缀树显存碎片整理与滑动窗口控制",
    "批大小上升阶段的投机解码草稿长度自适应调节与接受率退化门禁",
    "分离式预填充与解码节点间的 KV 带宽饱和、反压及尾延迟隔离",
)


def default_urls(spec: StageSpec, *, default_port: int = 30000) -> tuple[str, ...]:
    """Resolve target URLs from StageSpec with a consistent loopback fallback."""
    if spec.target_urls:
        return spec.target_urls
    loopback = "127.0.0.1"
    port = int(spec.extra_params.get("target_port", default_port))
    return (f"http://{loopback}:{port}",)


def _clamp_finite_float(raw: Any, *, lo: float, hi: float, default: float) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(val):
        return default
    return max(lo, min(hi, val))


def resolve_chars_per_token(spec: StageSpec, *, default: float = DEFAULT_CHARS_PER_TOKEN) -> float:
    """Resolve effective character-per-token density for synthetic prompt construction."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    if extra.get("_calibrated_chars_per_token") is not None:
        return _clamp_finite_float(extra["_calibrated_chars_per_token"], lo=0.5, hi=12.0, default=default)
    if extra.get("chars_per_token_override") is not None:
        return _clamp_finite_float(extra["chars_per_token_override"], lo=0.5, hi=12.0, default=default)
    return default


def resolve_range_ratios(spec: StageSpec) -> tuple[float, float]:
    """Return clamped ``(input_range_ratio, output_range_ratio)`` in ``[0.0, 0.95]``."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    in_r = _clamp_finite_float(extra.get("input_range_ratio"), lo=0.0, hi=0.95, default=0.0)
    out_r = _clamp_finite_float(extra.get("output_range_ratio"), lo=0.0, hi=0.95, default=0.0)
    return round(in_r, 4), round(out_r, 4)


def resolve_seed(spec: StageSpec, default: int = 42) -> int:
    """Resolve deterministic integer seed while preserving ``0`` and rejecting empty/boolean/invalid values."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    raw_seed = extra.get("seed")
    if raw_seed is None or isinstance(raw_seed, bool):
        return default
    if isinstance(raw_seed, str) and raw_seed.strip() == "":
        return default
    try:
        return int(raw_seed)
    except (TypeError, ValueError, OverflowError):
        return default


_resolve_seed = resolve_seed


def build_range_rng(spec: StageSpec, *, salt: str = "") -> random.Random:
    """Build an isolated deterministic RNG for ISL/OSL sampling so defaults never shift base seeds."""
    seed = resolve_seed(spec, 42)
    digest = hashlib.sha256(f"range|{seed}|{spec.profile}|{salt}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def build_in_out_range_rngs(spec: StageSpec, *, salt: str = "") -> tuple[random.Random, random.Random]:
    """Build decoupled deterministic RNG streams for ISL and OSL so OFAT toggles remain independent."""
    return (
        build_range_rng(spec, salt=f"{salt}:in"),
        build_range_rng(spec, salt=f"{salt}:out"),
    )


def sample_token_budget(
    base_tokens: int,
    ratio: float,
    rng: random.Random,
    *,
    minimum: int = 1,
) -> int:
    """Sample a deterministic uniform integer token budget in ``[base*(1-r), base*(1+r)]``."""
    base = max(minimum, int(base_tokens or 0))
    if ratio <= 0.0:
        return base
    lo = max(minimum, int(round(base * (1.0 - ratio))))
    hi = max(lo, int(round(base * (1.0 + ratio))))
    if lo == hi:
        return lo
    return rng.randint(lo, hi)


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


def _cjk_block(rng: random.Random, block_idx: int) -> str:
    topic = rng.choice(_CJK_TOPICS)
    m1, m2 = rng.sample(_METRICS, 2)
    val1 = round(rng.uniform(10.0, 980.0), 2)
    val2 = round(rng.uniform(0.05, 0.99), 3)
    node_num = rng.randint(1, 64)
    return (
        f"第 {block_idx} 节：针对节点副本 {node_num:02d} 的「{topic}」实测表明，"
        f"关键指标 {m1}={val1}、{m2}={val2}。运维团队校准了准入水位线、验证了确定性回放顺序，"
        f"并在隔离干扰流量后记录了多路并发解码流的分位数稳定性。\n\n"
    )


def build_deterministic_corpus(
    target_tokens: int,
    *,
    seed: int = 42,
    salt: str = "",
    domain: str = "code",
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> str:
    """Build deterministic high-entropy synthetic corpus without naive repetition.

    Identical (seed, salt, domain, chars_per_token) yields identical output (and shared
    prefixes), while distinct salts diverge on line 1 and across every generated block.
    """
    cpt = _clamp_finite_float(chars_per_token, lo=0.5, hi=12.0, default=DEFAULT_CHARS_PER_TOKEN)
    if abs(cpt - DEFAULT_CHARS_PER_TOKEN) < 1e-9:
        target_chars = max(64, int(target_tokens) * 4)
    else:
        target_chars = max(32, int(round(max(1, int(target_tokens)) * cpt)))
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
        elif domain_norm == "cjk":
            chunk = _cjk_block(rng, block_idx)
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
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> str:
    """Pad a deterministic prompt so its calibrated character length matches the token budget."""
    cpt = _clamp_finite_float(chars_per_token, lo=0.5, hi=12.0, default=DEFAULT_CHARS_PER_TOKEN)
    if abs(cpt - DEFAULT_CHARS_PER_TOKEN) < 1e-9:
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

    effective_tokens = max(1, int(target_tokens) - 6)
    target_chars = max(0, int(round(effective_tokens * cpt)))
    need_chars = target_chars - len(base_text) - 2
    if need_chars <= 0:
        return base_text
    filler = build_deterministic_corpus(
        max(1, int(math.ceil(need_chars / cpt)) + 8),
        seed=seed,
        salt=salt,
        domain=domain,
        chars_per_token=cpt,
    )
    return f"{base_text}\n\n{filler[:need_chars]}"
