"""Shared request planning, body flags, warmup, and execution context helpers for loadgen transports."""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
import secrets
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from inferbench.adapters.loadgen.resilience import (
    CircuitBreaker,
    PoissonPacer,
    SoakCheckpointStore,
)
from inferbench.adapters.loadgen.runtime_routing import PreparedRouting, attach_routing_metadata
from inferbench.adapters.loadgen.soak_runtime import SoakSessionState, should_enable_soak_mode
from inferbench.domain.models import StageSpec

MAX_IN_MEMORY_TRACES = 50_000

ProgressCallback = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class PlannedRequest:
    req_id: str
    template_id: str
    worker_url: str
    payload: dict[str, Any]
    prompt_tokens_est: int
    user_id: str = ""
    turn_idx: int = 0
    is_cold: bool = True
    extra: dict[str, Any] = field(default_factory=dict)
    causal_group_key: str = ""


ProfileBuilder = Callable[[StageSpec], list[PlannedRequest]]


def has_causal_groups(planned: list[PlannedRequest]) -> bool:
    seen: dict[str, int] = {}
    for req in planned:
        key = str(getattr(req, "causal_group_key", "") or "").strip()
        if not key:
            continue
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            return True
    return False


def build_causal_queues(
    planned: list[PlannedRequest],
) -> tuple[list[str], dict[str, deque[tuple[int, PlannedRequest]]]]:
    order: list[str] = []
    queues: dict[str, deque[tuple[int, PlannedRequest]]] = {}
    for seq, req in enumerate(planned):
        raw_key = req.causal_group_key.strip()
        gkey = f"grp:{raw_key}" if raw_key else f"solo:{seq}"
        if gkey not in queues:
            queues[gkey] = deque()
            order.append(gkey)
        queues[gkey].append((seq, req))
    return order, queues


def check_open_file_limit(min_fd: int = 65535) -> dict[str, int | bool]:
    """Check POSIX RLIMIT_NOFILE against the recommended floor for high-concurrency SSE loadgen."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return {"soft": int(soft), "hard": int(hard), "min_required": min_fd, "ok": soft >= min_fd}
    except (ImportError, ValueError, OSError):
        return {"soft": -1, "hard": -1, "min_required": min_fd, "ok": False}


def crc32_session_route(user_id: str, urls: tuple[str, ...]) -> str:
    if not urls:
        return ""
    return urls[(zlib.crc32(user_id.encode("utf-8")) & 0xFFFFFFFF) % len(urls)]


def round_robin_route(seq_idx: int, urls: tuple[str, ...]) -> str:
    if not urls:
        return ""
    return urls[seq_idx % len(urls)]


def normalize_chat_url(base_url: str) -> str:
    u = base_url.rstrip("/")
    if u.endswith("/v1/chat/completions") or u.endswith("/v1/completions"):
        return u
    return f"{u}/chat/completions" if u.endswith("/v1") else f"{u}/v1/chat/completions"


def resolve_endpoint_url(base_url: str, endpoint_path: str = "") -> str:
    """Resolve an explicit API endpoint path (e.g. ``/v1/embeddings``, ``/v1/rerank``) safely."""
    ep = str(endpoint_path or "").strip()
    if not ep:
        return normalize_chat_url(base_url)
    u = base_url.rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/rerank", "/v1"):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
            break
    if not ep.startswith("/"):
        ep = "/" + ep
    return f"{u}{ep}"


def parse_non_stream_json_response(
    endpoint_path: str,
    raw_text: str,
) -> tuple[bool, int, int, str]:
    """Parse non-streaming ``/v1/embeddings`` or ``/v1/rerank`` JSON payload.

    Returns ``(valid, prompt_tokens, output_tokens, err_code)``.
    """
    try:
        obj = json.loads(raw_text)
    except (ValueError, TypeError):
        return False, 0, 0, "INVALID_JSON"
    if not isinstance(obj, dict):
        return False, 0, 0, "INVALID_JSON"
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    p_tok = int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
    if endpoint_path == "/v1/embeddings":
        data = obj.get("data")
        if not isinstance(data, list):
            return False, p_tok, 0, "INVALID_EMBEDDING_PAYLOAD"
        return True, p_tok, max(1, len(data)), ""
    if endpoint_path == "/v1/rerank":
        rows = obj.get("results") if isinstance(obj.get("results"), list) else obj.get("data")
        if not isinstance(rows, list):
            return False, p_tok, 0, "INVALID_RERANK_PAYLOAD"
        return True, p_tok, max(1, len(rows)), ""
    return True, p_tok, max(0, int(usage.get("completion_tokens") or 0)), ""


def append_logprob_steps(target: list[dict[str, Any]], raw_logprobs: Any) -> None:
    """Extract normalized token ``top_logprobs`` items from one SSE chunk."""
    if not isinstance(raw_logprobs, dict):
        return
    content = raw_logprobs.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if not isinstance(item, dict):
            continue
        top = item.get("top_logprobs")
        norm_top: list[dict[str, Any]] = []
        if isinstance(top, list):
            for cand in top[:5]:
                if isinstance(cand, dict) and cand.get("token") is not None and cand.get("logprob") is not None:
                    norm_top.append({"token": str(cand["token"]), "logprob": float(cand["logprob"])})
        target.append(
            {
                "token": str(item.get("token") or ""),
                "logprob": float(item["logprob"]) if isinstance(item.get("logprob"), (int, float)) else None,
                "top_logprobs": norm_top,
            }
        )


def prompt_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        payload.get("messages") or payload.get("prompt") or "",
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def partition_requests(planned: list[PlannedRequest], shards: int) -> list[list[PlannedRequest]]:
    count = max(1, min(shards, len(planned))) if planned else 1
    if count == 1:
        return [list(planned)]
    size, rem = divmod(len(planned), count)
    chunks: list[list[PlannedRequest]] = []
    offset = 0
    for i in range(count):
        step = size + (1 if i < rem else 0)
        chunks.append(planned[offset : offset + step])
        offset += step
    return [c for c in chunks if c]


def partition_requests_lpt(
    planned: list[PlannedRequest],
    shards: int,
) -> tuple[list[list[PlannedRequest]], str]:
    """Partition requests across worker processes, switching to LPT balancing when token weights vary."""
    count = max(1, min(shards, len(planned))) if planned else 1
    if count == 1:
        return [list(planned)], "contiguous"
    weights = [
        max(1, int(getattr(r, "prompt_tokens_est", 0) or 0))
        + 2
        * max(
            0,
            int(
                (
                    getattr(r, "payload", None)
                    if isinstance(getattr(r, "payload", None), dict)
                    else {}
                ).get("max_tokens")
                or 0
            ),
        )
        for r in planned
    ]
    if not weights or min(weights) == max(weights):
        return partition_requests(planned, count), "contiguous"
    indexed = sorted(enumerate(planned), key=lambda item: (-weights[item[0]], item[0]))
    heap: list[tuple[int, int, int]] = [(0, 0, sid) for sid in range(count)]
    buckets: list[list[tuple[int, PlannedRequest]]] = [[] for _ in range(count)]
    for orig_idx, req in indexed:
        cur_w, cur_len, sid = heapq.heappop(heap)
        buckets[sid].append((orig_idx, req))
        heapq.heappush(heap, (cur_w + weights[orig_idx], cur_len + 1, sid))
    chunks = [[req for _idx, req in sorted(bucket, key=lambda x: x[0])] for bucket in buckets if bucket]
    return chunks, "lpt"


_STREAM_OPTIONS_REJECT_HINTS: tuple[str, ...] = (
    "stream_options",
    "include_usage",
    "extra_forbidden",
    "extra inputs",
    "unrecognized",
    "unknown field",
    "unexpected keyword",
    "additional properties",
)


def is_stream_options_rejection(http_status: int, error_body: str) -> bool:
    if http_status not in (400, 422):
        return False
    low = (error_body or "").strip().lower()
    if not low:
        return True
    return any(hint in low for hint in _STREAM_OPTIONS_REJECT_HINTS)


def request_body_with_flags(
    payload: dict[str, Any],
    extra_params: dict[str, Any] | None = None,
    *,
    disable_stream_options: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Return (payload_copy, injected_stream_options) with streaming usage and chat-template kwargs."""
    extra = extra_params or {}
    if "messages" not in payload and "prompt" not in payload and payload.get("stream") is not True:
        return payload, False
    body: dict[str, Any] | None = None
    injected_stream_options = False
    if not disable_stream_options and payload.get("stream") and "stream_options" not in payload:
        flag = extra.get("include_usage")
        if not (flag is False or (flag is not None and str(flag).strip().lower() in ("0", "false", "no", "off"))):
            body = dict(payload)
            body["stream_options"] = {"include_usage": True}
            injected_stream_options = True
    if "ignore_eos" not in payload:
        ignore_eos_val = extra.get("ignore_eos")
        if ignore_eos_val is True or (
            ignore_eos_val is not None and str(ignore_eos_val).strip().lower() in ("1", "true", "yes", "on")
        ):
            if body is None:
                body = dict(payload)
            body["ignore_eos"] = True
    if "temperature" in extra and extra.get("temperature") is not None:
        if body is None:
            body = dict(payload)
        body["temperature"] = float(extra["temperature"])
    if "seed" not in payload and extra.get("seed") is not None:
        if body is None:
            body = dict(payload)
        body["seed"] = int(extra["seed"])
    extra_kwargs = extra.get("chat_template_kwargs")
    if isinstance(extra_kwargs, dict) and extra_kwargs:
        if body is None:
            body = dict(payload)
        existing = body.get("chat_template_kwargs")
        merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        merged.update(extra_kwargs)
        body["chat_template_kwargs"] = merged
    if "disable_thinking" in extra and extra.get("disable_thinking") is True:
        current = payload if body is None else body
        existing_ctk = current.get("chat_template_kwargs")
        if not isinstance(existing_ctk, dict) or "enable_thinking" not in existing_ctk:
            if body is None:
                body = dict(payload)
            merged_ctk = dict(existing_ctk) if isinstance(existing_ctk, dict) else {}
            merged_ctk["enable_thinking"] = False
            body["chat_template_kwargs"] = merged_ctk
    return (payload if body is None else body), injected_stream_options


def request_body(
    payload: dict[str, Any],
    extra_params: dict[str, Any] | None = None,
    *,
    disable_stream_options: bool = False,
) -> dict[str, Any]:
    """Return a payload copy with streaming usage and optional chat-template kwargs applied."""
    body, _ = request_body_with_flags(payload, extra_params, disable_stream_options=disable_stream_options)
    return body


def clone_for_cycle(req: PlannedRequest, cycle: int) -> PlannedRequest:
    if cycle == 0:
        return req
    return PlannedRequest(
        req_id=f"{req.req_id}_c{cycle}",
        template_id=req.template_id,
        worker_url=req.worker_url,
        payload=req.payload,
        prompt_tokens_est=req.prompt_tokens_est,
        user_id=f"{req.user_id}_c{cycle}",
        turn_idx=req.turn_idx,
        is_cold=False,
        extra=req.extra,
        causal_group_key=f"{req.causal_group_key}_c{cycle}" if req.causal_group_key else "",
    )


def build_warmup_requests(
    planned: list[PlannedRequest],
    count: int,
    *,
    use_cache_salt: bool = False,
) -> list[PlannedRequest]:
    """Build synthetic warmup probes with unique high-entropy content and no measured prompt/prefix."""
    from inferbench.adapters.loadgen.profiles._common import build_deterministic_corpus

    out: list[PlannedRequest] = []
    for ordinal in range(max(0, min(int(count), len(planned)))):
        req = planned[ordinal]
        payload = copy.deepcopy(req.payload)
        salt_hex = secrets.token_hex(8)
        target_tokens = max(16, min(65_536, int(req.prompt_tokens_est or 0)))
        marker = f"[inferbench warmup probe {ordinal} salt={salt_hex}]\n"
        corpus = build_deterministic_corpus(
            target_tokens + 24,
            seed=1000 + ordinal,
            salt=f"warmup-{ordinal}-{salt_hex}",
            domain="prose",
        )
        # Drop the corpus snapshot header so synthetic warmups share no framing with measured prompts.
        corpus_body = corpus.split("\n", 1)[1] if "\n" in corpus else corpus
        content = marker + corpus_body[: max(0, target_tokens * 4 - len(marker))]
        if isinstance(payload.get("messages"), list):
            payload["messages"] = [{"role": "user", "content": content}]
        elif isinstance(payload.get("prompt"), str):
            payload["prompt"] = content
        else:
            payload["messages"] = [{"role": "user", "content": content}]
        payload.pop("system", None)
        if use_cache_salt:
            payload["cache_salt"] = f"warmup-{ordinal}-{salt_hex}"
        out.append(
            PlannedRequest(
                req_id=f"{req.req_id}__warmup_{ordinal}",
                template_id=req.template_id,
                worker_url=req.worker_url,
                payload=payload,
                prompt_tokens_est=req.prompt_tokens_est,
                user_id=req.user_id,
                turn_idx=req.turn_idx,
                is_cold=False,
                extra=dict(req.extra),
            )
        )
    return out


_SHARD_TRANSPORT_EXTRA_KEYS: tuple[str, ...] = (
    "ignore_eos",
    "include_usage",
    "temperature",
    "seed",
    "chat_template_kwargs",
    "disable_thinking",
    "read_timeout_sec",
    "transient_retry_max",
    "circuit_breaker_threshold",
    "event_loop_lag_interval_sec",
)


def parse_optional_bool(value: Any, *, default: bool = False) -> bool:
    """Coerce optional boolean policy/extra flags consistently across string and native bools."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    low = str(value).strip().lower()
    if low in ("0", "false", "no", "off"):
        return False
    if low in ("1", "true", "yes", "on"):
        return True
    return bool(value)


def extract_shard_transport_extra(extra_params: dict[str, Any] | None) -> dict[str, Any]:
    """Extract picklable transport/request-body policy keys forwarded to multiprocess shards."""
    if not isinstance(extra_params, dict):
        return {}
    return {key: extra_params[key] for key in _SHARD_TRANSPORT_EXTRA_KEYS if key in extra_params}


def _make_prefix_prime_probe(req: PlannedRequest, probe_idx: int) -> PlannedRequest:
    extra = req.extra if isinstance(req.extra, dict) else {}
    payload = copy.deepcopy(req.payload)
    prime_chars = int(extra.get("prefix_prime_chars", 0) or 0)
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        orig = str(messages[0].get("content") or "")
        prefix_text = orig[:prime_chars] if prime_chars > 0 else orig
        messages[0]["content"] = f"{prefix_text}\n\n# Prefix Cache Prime\nAcknowledge readiness."
    elif isinstance(payload.get("prompt"), str):
        orig = str(payload["prompt"])
        prefix_text = orig[:prime_chars] if prime_chars > 0 else orig
        payload["prompt"] = f"{prefix_text}\n\n# Prefix Cache Prime\nAcknowledge readiness."
    payload["max_tokens"] = min(16, max(1, int(payload.get("max_tokens") or 16)))
    return PlannedRequest(
        req_id=f"{req.req_id}__prefix_prime_{probe_idx}",
        template_id=req.template_id,
        worker_url=req.worker_url,
        payload=payload,
        prompt_tokens_est=max(1, prime_chars // 4) if prime_chars > 0 else req.prompt_tokens_est,
        user_id=req.user_id,
        turn_idx=0,
        is_cold=True,
        extra={"prefix_prime_probe": True, "probe_seq": probe_idx},
    )


def build_prefix_prime_requests(
    planned: list[PlannedRequest],
    *,
    routing_policy: Any = None,
) -> list[PlannedRequest]:
    """Build serial shared-prefix prime barrier requests covering target URLs and active DP ranks."""
    from inferbench.domain.routing_policy import compute_dp_rank

    injects_dp = bool(getattr(routing_policy, "injects_dp_rank", False))
    dp_size = max(1, int(getattr(routing_policy, "effective_dp_size", 1) or 1)) if injects_dp else 1
    routing_mode = str(getattr(routing_policy, "routing_mode", "") or "").strip().lower()
    primes: list[PlannedRequest] = []

    if dp_size > 1 and routing_mode == "round_robin":
        by_url: dict[str, list[PlannedRequest]] = {}
        for req in planned:
            extra = req.extra if isinstance(req.extra, dict) else {}
            if extra.get("prefix_prime_barrier") is True:
                by_url.setdefault(str(req.worker_url or ""), []).append(req)
        for candidates in by_url.values():
            target_count = min(dp_size, len(candidates))
            for rank_idx in range(target_count):
                primes.append(_make_prefix_prime_probe(candidates[rank_idx], len(primes)))
        return primes

    seen_targets: set[tuple[str, int]] = set()
    for idx, req in enumerate(planned):
        extra = req.extra if isinstance(req.extra, dict) else {}
        if extra.get("prefix_prime_barrier") is not True:
            continue
        url_key = str(req.worker_url or "")
        if dp_size > 1:
            session_key = str(req.user_id or "").strip()
            rank_key = compute_dp_rank(session_key, dp_size) if session_key else (idx % dp_size)
        else:
            rank_key = 0
        dedup_key = (url_key, rank_key)
        if dedup_key in seen_targets:
            continue
        seen_targets.add(dedup_key)
        primes.append(_make_prefix_prime_probe(req, len(primes)))
    return primes


def should_measure_event_loop_lag(spec: StageSpec) -> bool:
    """Enable event-loop lag monitoring automatically at high concurrency or RPS."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    raw = extra.get("measure_event_loop_lag")
    if raw is not None:
        return parse_optional_bool(raw, default=False)
    eff_conc = 1 if bool(extra.get("single_stream")) else max(1, int(spec.concurrency or 0))
    req_rate = float(extra.get("request_rate", 0.0) or 0.0)
    return eff_conc >= 16 or req_rate >= 10.0


def format_client_saturation_warning(lag_summary: dict[str, Any]) -> str:
    return (
        f"Load generator event loop saturated (lag_p95={lag_summary.get('lag_p95_ms')}ms, "
        f"lag_max={lag_summary.get('lag_max_ms')}ms); consider increasing worker_processes or lowering concurrency."
    )


def has_dual_streams(planned: list[PlannedRequest]) -> bool:
    """Return True when planned requests contain both ``bg_decode`` and ``burst_prefill`` roles."""
    roles = {
        str(req.extra.get("stream_role") or "").strip()
        for req in planned
        if isinstance(req.extra, dict)
    }
    return "bg_decode" in roles and "burst_prefill" in roles


def split_dual_streams(
    planned: list[PlannedRequest],
) -> tuple[list[tuple[int, PlannedRequest]], list[tuple[int, PlannedRequest]]]:
    """Split planned requests into indexed ``(bg_decode, burst_prefill)`` lists."""
    bg: list[tuple[int, PlannedRequest]] = []
    burst: list[tuple[int, PlannedRequest]] = []
    for seq, req in enumerate(planned):
        role = str(req.extra.get("stream_role") or "").strip() if isinstance(req.extra, dict) else ""
        if role == "burst_prefill":
            burst.append((seq, req))
        else:
            bg.append((seq, req))
    return bg, burst


def split_root_barrier_requests(
    planned: list[PlannedRequest],
) -> tuple[list[tuple[int, PlannedRequest]], list[tuple[int, PlannedRequest]]]:
    """Split requests flagged with ``root_warmup_barrier`` to run before concurrent branches."""
    barrier = [
        (seq, req)
        for seq, req in enumerate(planned)
        if isinstance(req.extra, dict) and req.extra.get("root_warmup_barrier")
    ]
    if not barrier:
        return [], list(enumerate(planned))
    barrier_seqs = {seq for seq, _req in barrier}
    rest = [(seq, req) for seq, req in enumerate(planned) if seq not in barrier_seqs]
    return barrier, rest


def build_pacer(spec: StageSpec) -> PoissonPacer | None:
    rr = float(spec.extra_params.get("request_rate", 0.0) or 0.0)
    if rr <= 0:
        return None
    return PoissonPacer(
        rr,
        seed=int(spec.extra_params.get("seed", 42)),
        burst_multiplier=float(spec.extra_params.get("burst_multiplier", 1.0) or 1.0),
        burst_every=int(spec.extra_params.get("burst_every", 0) or 0),
        burstiness=float(spec.extra_params.get("burstiness", 1.0) or 1.0),
        burst_window_requests=int(spec.extra_params.get("burst_window_requests", 1) or 1),
    )


@dataclass
class TransportExecutionContext:
    timeout_sec: float
    read_timeout: float
    duration_sec: float
    window_sec: float
    warmup_n: int
    warmup_reqs: list[PlannedRequest]
    prefix_prime_reqs: list[PlannedRequest]
    max_retry: int
    api_key: str
    headers: dict[str, str]
    cb: CircuitBreaker | None
    soak_state: SoakSessionState
    pacer: PoissonPacer | None = None
    soak_enabled: bool = False


def init_execution_context(
    planned: list[PlannedRequest],
    *,
    spec: StageSpec,
    checkpoint_store: SoakCheckpointStore | None,
    default_timeout_sec: float,
    routing_policy: Any = None,
) -> TransportExecutionContext:
    """Parse shared execution parameters, pacer, circuit breaker, warmup probes, and soak state."""
    extra = spec.extra_params
    timeout_sec = float(extra.get("request_timeout_sec", default_timeout_sec))
    read_timeout = float(extra.get("read_timeout_sec", min(timeout_sec, 120.0)))
    duration_sec = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
    window_sec = max(5.0, float(extra.get("window_sec", 60.0) or 60.0))
    warmup_n = max(0, int(extra.get("warmup_requests", 0) or 0))
    warmup_reqs = (
        build_warmup_requests(
            planned,
            min(warmup_n, len(planned)),
            use_cache_salt=bool(extra.get("warmup_use_cache_salt", False)),
        )
        if warmup_n > 0 and spec.profile not in ("env_probe", "intel") and planned
        else []
    )
    prefix_prime_reqs = (
        build_prefix_prime_requests(planned, routing_policy=routing_policy)
        if spec.profile not in ("env_probe", "intel", "cache_cleanup")
        and parse_optional_bool(extra.get("prefix_prime_barrier"), default=True)
        and planned
        else []
    )
    max_retry = max(0, int(extra.get("transient_retry_max", 0) or 0))
    cb = (
        CircuitBreaker(int(extra.get("circuit_breaker_threshold", 15) or 15))
        if extra.get("circuit_breaker_threshold")
        else None
    )
    api_key = str(extra.get("api_key") or "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    soak_enabled = should_enable_soak_mode(spec, resolved_profile=spec.profile)
    soak_state = SoakSessionState(
        spec=spec,
        duration_sec=duration_sec,
        checkpoint_store=checkpoint_store if soak_enabled else None,
    )
    return TransportExecutionContext(
        timeout_sec=timeout_sec,
        read_timeout=read_timeout,
        duration_sec=duration_sec,
        window_sec=window_sec,
        warmup_n=warmup_n,
        warmup_reqs=warmup_reqs,
        prefix_prime_reqs=prefix_prime_reqs,
        max_retry=max_retry,
        api_key=api_key,
        headers=headers,
        cb=cb,
        pacer=None,
        soak_state=soak_state,
        soak_enabled=soak_enabled,
    )


def finalize_execution_meta(
    *,
    transport: str,
    ctx: TransportExecutionContext,
    prepared: PreparedRouting,
    warmup_sec: float,
    measurement_wall_sec: float | None,
    stream_options_fallback_count: int,
    total_comp_tokens: int,
    reasoning_tokens: int,
    acc: Any,
    include_zero_warmup: bool = False,
    lag_summary: dict[str, Any] | None = None,
    prefix_prime_sec: float = 0.0,
    prefix_prime_ok_count: int | None = None,
    aborted: bool = False,
    open_loop_pacing: dict[str, Any] | None = None,
    collected_count: int | None = None,
) -> dict[str, Any]:
    """Assemble standardized transport result metadata shared by httpx2 and urllib paths."""
    meta: dict[str, Any] = {
        "transport": transport,
        "circuit_breaker_tripped": bool(ctx.cb and ctx.cb.tripped),
        "warmup_sec": round(warmup_sec, 4),
    }
    if include_zero_warmup or ctx.warmup_reqs:
        meta["warmup_requests"] = len(ctx.warmup_reqs)
    if ctx.prefix_prime_reqs:
        total_primes = len(ctx.prefix_prime_reqs)
        meta["prefix_prime_requests"] = total_primes
        meta["prefix_prime_sec"] = round(prefix_prime_sec, 4)
        if prefix_prime_ok_count is not None:
            meta["prefix_prime_ok_count"] = int(prefix_prime_ok_count)
            if int(prefix_prime_ok_count) < total_primes and not aborted:
                meta["prefix_prime_warning"] = (
                    f"Shared-prefix prime barrier incomplete ({int(prefix_prime_ok_count)}/{total_primes} "
                    "succeeded); warm KV prefix cache state is unverified."
                )
    if measurement_wall_sec is not None:
        meta["_measurement_wall_sec"] = measurement_wall_sec
    meta = attach_routing_metadata(meta, prepared)
    if open_loop_pacing is not None:
        meta["open_loop_pacing"] = open_loop_pacing
    if lag_summary is not None:
        meta["event_loop_lag"] = lag_summary
        if bool(lag_summary.get("saturated")):
            meta["client_saturation_warning"] = format_client_saturation_warning(lag_summary)
    if stream_options_fallback_count > 0:
        meta["stream_options_rejected"] = True
        meta["stream_options_fallback_count"] = int(stream_options_fallback_count)
    if total_comp_tokens > 0 and reasoning_tokens > 0:
        meta["reasoning_tokens_ratio"] = round(reasoning_tokens / total_comp_tokens, 4)
    traces_truncated = collected_count is not None and acc is not None and acc.count > collected_count
    if traces_truncated and acc is not None and collected_count is not None:
        meta["_stream_stats"] = acc
        meta["traces_truncated_from_ram"] = int(acc.count - collected_count)
    if ctx.soak_enabled and ctx.duration_sec > 0 and acc is not None and acc.soak is not None:
        windows, drift = acc.soak.finalize()
        meta["soak_windows"] = windows
        meta["soak_drift"] = drift
        meta["_stream_stats"] = acc
        cp_meta_out = ctx.soak_state.build_meta()
        if cp_meta_out is not None:
            meta["soak_checkpoint"] = cp_meta_out
    return meta
