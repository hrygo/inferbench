"""Prometheus /metrics parser for SGLang, vLLM, MindIE, and TRT-LLM inference engines."""

from __future__ import annotations

import re
import urllib.request
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from inferbench.adapters.collectors.container_net import netns_http_get

_PROM_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+"
    r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[Nn][Aa][Nn]|[+-]?[Ii][Nn][Ff])"
    r"(?:\s+[-+]?\d+(?:\.\d+)?)?\s*$"
)
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
_MAX_PROM_RESPONSE_BYTES = 4 * 1024 * 1024

_QUEUE_TIME_BASES = (
    "vllm:request_queue_time_seconds",
    "sglang:queue_time_seconds",
    "mindie_request_queue_time_seconds",
    "mindie:request_queue_time_seconds",
)
_PREFILL_TIME_BASES = (
    "vllm:request_prefill_time_seconds",
    "sglang:prefill_time_seconds",
    "mindie_request_prefill_time_seconds",
    "mindie:request_prefill_time_seconds",
)
_DECODE_TIME_BASES = (
    "vllm:request_decode_time_seconds",
    "sglang:decode_time_seconds",
    "mindie_request_decode_time_seconds",
    "mindie:request_decode_time_seconds",
)

# Ordered latency specifications: (metric_base_name, scale_to_seconds).
_TTFT_METRIC_SPECS: tuple[tuple[str, float], ...] = (
    ("sglang:time_to_first_token_seconds", 1.0),
    ("vllm:time_to_first_token_seconds", 1.0),
    ("vllm:request_time_to_first_token_seconds", 1.0),
    ("mindie_time_to_first_token_seconds", 1.0),
    ("mindie:time_to_first_token_seconds", 1.0),
    ("mindie_llm_first_token_latency_seconds", 1.0),
    ("mindie_ttft_seconds", 1.0),
    ("mindie:ttft_seconds", 1.0),
    ("mindie_llm_first_token_latency_milliseconds", 0.001),
    ("mindie_ttft_ms", 0.001),
    ("mindie:ttft_ms", 0.001),
    ("request_ttft_seconds", 1.0),
    ("trtllm_time_to_first_token_seconds", 1.0),
    ("trtllm:time_to_first_token_seconds", 1.0),
    ("trtllm_time_to_first_token_us", 1e-6),
    ("nv_trt_llm_request_ttft_us", 1e-6),
    ("nv_inference_first_token_response_time_us", 1e-6),
)
_TPOT_METRIC_SPECS: tuple[tuple[str, float], ...] = (
    ("sglang:inter_token_latency_seconds", 1.0),
    ("sglang:time_per_output_token_seconds", 1.0),
    ("vllm:time_per_output_token_seconds", 1.0),
    ("vllm:inter_token_latency_seconds", 1.0),
    ("vllm:request_time_per_output_token_seconds", 1.0),
    ("mindie_time_per_output_token_seconds", 1.0),
    ("mindie:time_per_output_token_seconds", 1.0),
    ("mindie_inter_token_latency_seconds", 1.0),
    ("mindie:inter_token_latency_seconds", 1.0),
    ("mindie_llm_decode_latency_seconds", 1.0),
    ("mindie_tpot_seconds", 1.0),
    ("mindie:tpot_seconds", 1.0),
    ("mindie_llm_decode_latency_milliseconds", 0.001),
    ("mindie_tpot_ms", 0.001),
    ("mindie:tpot_ms", 0.001),
    ("request_tpot_seconds", 1.0),
    ("trtllm_time_per_output_token_seconds", 1.0),
    ("trtllm:time_per_output_token_seconds", 1.0),
    ("trtllm_inter_token_latency_seconds", 1.0),
    ("trtllm_inter_token_latency_us", 1e-6),
    ("nv_trt_llm_inter_token_latency_us", 1e-6),
)
_TTFT_TIME_BASES = tuple(base for base, _ in _TTFT_METRIC_SPECS)
_TPOT_TIME_BASES = tuple(base for base, _ in _TPOT_METRIC_SPECS)
_BUCKET_SCALE_BY_METRIC: dict[str, tuple[str, float]] = {
    **{f"{base}_bucket": (base, scale) for base, scale in _TTFT_METRIC_SPECS},
    **{f"{base}_bucket": (base, scale) for base, scale in _TPOT_METRIC_SPECS},
}
_KV_TRANSFER_TIME_BASES = (
    "sglang:kv_transfer_time_seconds",
    "vllm:kv_transfer_time_seconds",
    "sglang:disagg_kv_transfer_time_seconds",
    "mooncake_kv_transfer_seconds",
)


@dataclass(frozen=True)
class EngineMetricsSnapshot:
    retracted_total: int | None = None
    cache_hit_rate: float | None = None
    queue_depth: int | None = None
    running_requests: int | None = None
    kv_cache_usage_pct: float | None = None
    prompt_tokens_total: int | None = None
    generation_tokens_total: int | None = None
    cached_tokens_total: int | None = None
    hicache_host_used_tokens: int | None = None
    hicache_load_back_tokens_total: int | None = None
    queue_time_avg_ms: float | None = None
    prefill_time_avg_ms: float | None = None
    decode_time_avg_ms: float | None = None
    ttft_sum_s: float | None = None
    ttft_count: int | None = None
    tpot_sum_s: float | None = None
    tpot_count: int | None = None
    ttft_buckets: list[list[float | str]] | None = None
    tpot_buckets: list[list[float | str]] | None = None
    spec_accept_length: float | None = None
    spec_accept_rate: float | None = None
    spec_draft_tokens_total: int | None = None
    spec_accepted_tokens_total: int | None = None
    kv_transfer_time_avg_ms: float | None = None
    raw_metrics: dict[str, float] | None = None
    per_endpoint: dict[str, EngineMetricsSnapshot] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "retracted_total": self.retracted_total,
            "cache_hit_rate": self.cache_hit_rate,
            "queue_depth": self.queue_depth,
            "running_requests": self.running_requests,
            "kv_cache_usage_pct": self.kv_cache_usage_pct,
            "prompt_tokens_total": self.prompt_tokens_total,
            "generation_tokens_total": self.generation_tokens_total,
            "cached_tokens_total": self.cached_tokens_total,
            "hicache_host_used_tokens": self.hicache_host_used_tokens,
            "hicache_load_back_tokens_total": self.hicache_load_back_tokens_total,
            "queue_time_avg_ms": self.queue_time_avg_ms,
            "prefill_time_avg_ms": self.prefill_time_avg_ms,
            "decode_time_avg_ms": self.decode_time_avg_ms,
            "ttft_sum_s": self.ttft_sum_s,
            "ttft_count": self.ttft_count,
            "tpot_sum_s": self.tpot_sum_s,
            "tpot_count": self.tpot_count,
            "spec_accept_length": self.spec_accept_length,
            "spec_accept_rate": self.spec_accept_rate,
            "spec_draft_tokens_total": self.spec_draft_tokens_total,
            "spec_accepted_tokens_total": self.spec_accepted_tokens_total,
            "kv_transfer_time_avg_ms": self.kv_transfer_time_avg_ms,
        }
        if self.ttft_buckets:
            out["ttft_buckets"] = [list(b) for b in self.ttft_buckets]
        if self.tpot_buckets:
            out["tpot_buckets"] = [list(b) for b in self.tpot_buckets]
        return out


def _normalize_le_key(raw_le: str, scale_to_sec: float) -> float | str | None:
    """Convert Prometheus le label to seconds float or RFC 8259 JSON-safe '+Inf'."""
    txt = raw_le.strip()
    if not txt:
        return None
    low = txt.lower()
    if low in ("+inf", "inf"):
        return "+Inf"
    if low in ("-inf", "nan"):
        return None
    try:
        bound = float(txt)
    except ValueError:
        return None
    if bound != bound or bound < 0.0:
        return None
    if bound == float("inf"):
        return "+Inf"
    return round(bound * scale_to_sec, 9)


def _finalize_sparse_buckets(
    bucket_map: Mapping[float | str, float],
) -> list[list[float | str]] | None:
    """Order cumulative histogram buckets with finite bounds ascending and '+Inf' last."""
    if not bucket_map:
        return None
    finite_keys = sorted(k for k in bucket_map if isinstance(k, (int, float)))
    ordered_keys: list[float | str] = list(finite_keys)
    if "+Inf" in bucket_map:
        ordered_keys.append("+Inf")
    if len(ordered_keys) < 2:
        return None
    total = bucket_map[ordered_keys[-1]]
    if total < 0.0:
        return None
    out: list[list[float | str]] = []
    running_max = 0.0
    for k in ordered_keys:
        # Guard minor FP drift across summed multi-DP worker lines so cumulative property holds
        cnt = max(running_max, round(float(bucket_map[k]), 6))
        running_max = cnt
        out.append([k, cnt])
    return out


def parse_prometheus_text(text: str) -> EngineMetricsSnapshot:
    """Parse Prometheus exposition format accurately into key inference engine gauges, counters & histograms."""
    agg: dict[str, float] = {}
    counts: dict[str, int] = {}
    raw_buckets: dict[str, dict[float | str, float]] = defaultdict(dict)
    prefill_eff_input = 0.0
    prefill_eff_hit = 0.0
    has_prefill_eff = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        metric_name, raw_labels, raw_val = m.group(1), m.group(2) or "", m.group(3)
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if val != val or val in (float("inf"), float("-inf")):  # NaN / Inf
            continue

        agg[metric_name] = agg.get(metric_name, 0.0) + val
        counts[metric_name] = counts.get(metric_name, 0) + 1

        if raw_labels:
            if metric_name == "sglang:prefill_effective_tokens_total":
                labels = dict(_LABEL_PAIR_RE.findall(raw_labels))
                mode = labels.get("mode", "")
                if mode == "input":
                    prefill_eff_input += val
                    has_prefill_eff = True
                elif mode.endswith("_hit"):
                    prefill_eff_hit += val
                    has_prefill_eff = True
            elif metric_name in _BUCKET_SCALE_BY_METRIC:
                base_name, scale = _BUCKET_SCALE_BY_METRIC[metric_name]
                labels = dict(_LABEL_PAIR_RE.findall(raw_labels))
                le_raw = labels.get("le")
                if le_raw is not None:
                    le_key = _normalize_le_key(le_raw, scale)
                    if le_key is not None:
                        bmap = raw_buckets[base_name]
                        # Scale ONLY finite le bound to seconds; bucket request/token count is never scaled!
                        bmap[le_key] = bmap.get(le_key, 0.0) + val

    retracted = _pick_int(
        agg,
        (
            "sglang:num_retracted_reqs",
            "sglang:retracted_reqs_total",
            "vllm:num_preemptions_total",
            "vllm:num_requests_swapped",
            "mindie_num_preemptions_total",
        ),
    )
    cache_hit = _normalize_ratio(
        _pick_avg_float(
            agg,
            counts,
            (
                "sglang:cache_hit_rate",
                "vllm:gpu_prefix_cache_hit_rate",
                "vllm:prefix_cache_hit_rate",
                "mindie_prefix_cache_hit_rate",
            ),
        )
    )
    queue_depth = _pick_int(
        agg,
        (
            "sglang:num_queue_reqs",
            "vllm:num_requests_waiting",
            "mindie_num_requests_waiting",
            "mindie:num_requests_waiting",
            "trtllm_num_requests_waiting",
        ),
    )
    running = _pick_int(
        agg,
        (
            "sglang:num_running_reqs",
            "vllm:num_requests_running",
            "mindie_num_requests_running",
            "mindie:num_requests_running",
            "trtllm_num_requests_running",
        ),
    )
    kv_usage_raw = _pick_avg_float(
        agg,
        counts,
        (
            "sglang:kv_cache_usage_perc",
            "sglang:gpu_cache_usage_perc",
            "sglang:token_usage",
            "vllm:kv_cache_usage_perc",
            "vllm:gpu_cache_usage_perc",
            "npu_cache_usage_perc",
            "mindie_kv_cache_usage_perc",
            "mindie:kv_cache_usage_perc",
            "trtllm_kv_cache_usage_perc",
        ),
    )
    kv_usage_pct = _normalize_pct(kv_usage_raw)

    if has_prefill_eff:
        prompt_tokens_total: int | None = int(round(prefill_eff_input + prefill_eff_hit))
        cached_tokens_total: int | None = int(round(prefill_eff_hit))
    else:
        prompt_tokens_total = _pick_int(
            agg,
            (
                "sglang:prompt_tokens_total",
                "vllm:prompt_tokens_total",
                "mindie_prompt_tokens_total",
                "mindie:prompt_tokens_total",
                "mindie_llm_prompt_tokens_total",
                "trtllm_prompt_tokens_total",
            ),
        )
        cached_tokens_total = _pick_int(
            agg,
            (
                "sglang:cached_tokens_total",
                "vllm:prompt_tokens_cached_total",
                "vllm:prefix_cache_hits_total",
                "mindie_prompt_tokens_cached_total",
            ),
        )

    generation_tokens_total = _pick_int(
        agg,
        (
            "sglang:generation_tokens_total",
            "vllm:generation_tokens_total",
            "mindie_generation_tokens_total",
            "mindie:generation_tokens_total",
            "mindie_llm_generation_tokens_total",
            "trtllm_generation_tokens_total",
        ),
    )

    if cache_hit is None:
        prefix_hits = agg.get("vllm:prefix_cache_hits_total")
        prefix_queries = agg.get("vllm:prefix_cache_queries_total")
        if prefix_hits is not None and prefix_queries is not None and prefix_queries > 0:
            cache_hit = _normalize_ratio(prefix_hits / prefix_queries)
        elif prompt_tokens_total and cached_tokens_total is not None and prompt_tokens_total > 0:
            cache_hit = _normalize_ratio(cached_tokens_total / prompt_tokens_total)

    hicache_host_used = _pick_int(agg, ("sglang:hicache_host_used_tokens",))
    hicache_load_back = _pick_int(agg, ("sglang:load_back_tokens_total",))

    queue_time_avg_ms = _pick_avg_duration_ms(agg, _QUEUE_TIME_BASES)
    prefill_time_avg_ms = _pick_avg_duration_ms(agg, _PREFILL_TIME_BASES)
    decode_time_avg_ms = _pick_avg_duration_ms(agg, _DECODE_TIME_BASES)
    ttft_sum_s, ttft_count, ttft_buckets = _pick_scaled_latency(agg, raw_buckets, _TTFT_METRIC_SPECS)
    tpot_sum_s, tpot_count, tpot_buckets = _pick_scaled_latency(agg, raw_buckets, _TPOT_METRIC_SPECS)
    kv_transfer_time_avg_ms = _pick_avg_duration_ms(agg, _KV_TRANSFER_TIME_BASES)
    if kv_transfer_time_avg_ms is None:
        raw_kv_ms = _pick_avg_float(
            agg,
            counts,
            ("sglang:kv_transfer_latency_ms", "vllm:kv_transfer_latency_ms"),
        )
        if raw_kv_ms is not None:
            kv_transfer_time_avg_ms = round(raw_kv_ms, 2)
    spec_accept_length = _pick_avg_float(
        agg,
        counts,
        (
            "sglang:spec_accept_length",
            "vllm:spec_decode_mean_acceptance_length",
        ),
    )
    spec_accept_rate = _normalize_ratio(
        _pick_avg_float(
            agg,
            counts,
            (
                "sglang:spec_accept_rate",
                "vllm:spec_decode_draft_acceptance_rate",
            ),
        )
    )
    spec_draft_tokens_total = _pick_int(
        agg,
        (
            "draft_tokens_total",
            "sglang:spec_draft_tokens_total",
            "vllm:spec_decode_num_draft_tokens_total",
        ),
    )
    spec_accepted_tokens_total = _pick_int(
        agg,
        (
            "accepted_tokens_total",
            "sglang:spec_accepted_tokens_total",
            "vllm:spec_decode_num_accepted_tokens_total",
        ),
    )

    return EngineMetricsSnapshot(
        retracted_total=retracted,
        cache_hit_rate=round(cache_hit, 4) if cache_hit is not None else None,
        queue_depth=queue_depth,
        running_requests=running,
        kv_cache_usage_pct=kv_usage_pct,
        prompt_tokens_total=prompt_tokens_total,
        generation_tokens_total=generation_tokens_total,
        cached_tokens_total=cached_tokens_total,
        hicache_host_used_tokens=hicache_host_used,
        hicache_load_back_tokens_total=hicache_load_back,
        queue_time_avg_ms=queue_time_avg_ms,
        prefill_time_avg_ms=prefill_time_avg_ms,
        decode_time_avg_ms=decode_time_avg_ms,
        ttft_sum_s=ttft_sum_s,
        ttft_count=ttft_count,
        tpot_sum_s=tpot_sum_s,
        tpot_count=tpot_count,
        ttft_buckets=ttft_buckets,
        tpot_buckets=tpot_buckets,
        spec_accept_length=round(spec_accept_length, 4) if spec_accept_length is not None else None,
        spec_accept_rate=round(spec_accept_rate, 4) if spec_accept_rate is not None else None,
        spec_draft_tokens_total=spec_draft_tokens_total,
        spec_accepted_tokens_total=spec_accepted_tokens_total,
        kv_transfer_time_avg_ms=kv_transfer_time_avg_ms,
        raw_metrics=agg,
    )


def fetch_engine_metrics(
    metrics_url: str,
    *,
    timeout_sec: float = 3.0,
    max_bytes: int = _MAX_PROM_RESPONSE_BYTES,
    netns_pid: int | None = None,
) -> EngineMetricsSnapshot:
    limit = max(1, int(max_bytes))
    body = ""
    if netns_pid:
        try:
            try:
                status, raw = netns_http_get(int(netns_pid), metrics_url, timeout_sec, max_bytes=limit)
            except TypeError:
                status, raw = netns_http_get(int(netns_pid), metrics_url, timeout_sec)
        except Exception:
            status, raw = 0, ""
        if status == 200 and raw:
            body = raw[:limit]
    if not body:
        req = urllib.request.Request(metrics_url, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
            body = resp.read(limit).decode("utf-8", errors="replace")
    return parse_prometheus_text(body)


def _add_opt(acc: int | None, val: int | None) -> int | None:
    if val is None:
        return acc
    return (acc or 0) + val


def _add_opt_float(acc: float | None, val: float | None) -> float | None:
    if val is None:
        return acc
    return (acc or 0.0) + val


def _sum_gauge_dedup_by_instance(
    samples: list[tuple[str | None, int | None]],
) -> int | None:
    """Sum gauge values, counting an instance's URL aliases once.

    Samples with an ``instance_id`` are grouped and reduced with the
    conservative maximum across aliases. Samples without an identity keep the
    legacy per-URL additive behavior. Only gauges (running/queue) use this:
    cumulative counters stay additive to avoid baseline drops (#235).
    """
    anonymous: int | None = None
    by_instance: dict[str, int] = {}
    for instance_id, value in samples:
        if value is None:
            continue
        if instance_id:
            prev = by_instance.get(instance_id)
            by_instance[instance_id] = value if prev is None else max(prev, value)
        else:
            anonymous = (anonymous or 0) + value
    if anonymous is None and not by_instance:
        return None
    return (anonymous or 0) + sum(by_instance.values())


def aggregate_engine_metrics(
    metrics_urls: tuple[str, ...],
    *,
    timeout_sec: float = 3.0,
    netns_pid_by_url: Mapping[str, int] | None = None,
    endpoint_identities: Mapping[str, Mapping[str, Any]] | None = None,
) -> EngineMetricsSnapshot:
    """Scrape one or more local /metrics endpoints and combine counters/gauges accurately.

    ``endpoint_identities`` optionally maps each URL to its topology instance
    metadata; when present, ``running_requests``/``queue_depth`` are deduped
    across URL aliases of the same instance. ``per_instance`` keeps one row per
    scraped URL.
    """
    unique_urls = tuple(dict.fromkeys(str(u).strip() for u in (metrics_urls or ()) if str(u).strip()))
    if not unique_urls:
        return EngineMetricsSnapshot()

    retracted_total: int | None = None
    queue_samples: list[tuple[str | None, int | None]] = []
    running_samples: list[tuple[str | None, int | None]] = []
    prompt_tokens_total: int | None = None
    generation_tokens_total: int | None = None
    cached_tokens_total: int | None = None
    hicache_host_used: int | None = None
    hicache_load_back: int | None = None
    spec_draft_tokens_total: int | None = None
    spec_accepted_tokens_total: int | None = None
    agg_ttft_sum_s: float | None = None
    agg_ttft_count: int | None = None
    agg_tpot_sum_s: float | None = None
    agg_tpot_count: int | None = None
    cache_hits: list[float] = []
    kv_usages: list[float] = []
    queue_times: list[float] = []
    prefill_times: list[float] = []
    decode_times: list[float] = []
    spec_lengths: list[float] = []
    spec_rates: list[float] = []
    kv_transfer_times: list[float] = []
    combined_raw: dict[str, float] = {}
    per_endpoint: dict[str, EngineMetricsSnapshot] = {}

    for murl in unique_urls:
        try:
            netns_pid = (netns_pid_by_url or {}).get(murl)
            em = fetch_engine_metrics(murl, timeout_sec=timeout_sec, netns_pid=netns_pid)
        except Exception:
            continue
        per_endpoint[murl] = em
        if em.raw_metrics:
            for k, v in em.raw_metrics.items():
                combined_raw[k] = combined_raw.get(k, 0.0) + v
        identity = ""
        ident_meta = (endpoint_identities or {}).get(murl)
        if isinstance(ident_meta, Mapping):
            identity = str(ident_meta.get("instance_id") or "").strip()
        identity_key = identity or None
        queue_samples.append((identity_key, em.queue_depth))
        running_samples.append((identity_key, em.running_requests))
        retracted_total = _add_opt(retracted_total, em.retracted_total)
        prompt_tokens_total = _add_opt(prompt_tokens_total, em.prompt_tokens_total)
        generation_tokens_total = _add_opt(generation_tokens_total, em.generation_tokens_total)
        cached_tokens_total = _add_opt(cached_tokens_total, em.cached_tokens_total)
        hicache_host_used = _add_opt(hicache_host_used, em.hicache_host_used_tokens)
        hicache_load_back = _add_opt(hicache_load_back, em.hicache_load_back_tokens_total)
        spec_draft_tokens_total = _add_opt(spec_draft_tokens_total, em.spec_draft_tokens_total)
        spec_accepted_tokens_total = _add_opt(spec_accepted_tokens_total, em.spec_accepted_tokens_total)
        if em.ttft_sum_s is not None and em.ttft_count is not None:
            agg_ttft_sum_s = _add_opt_float(agg_ttft_sum_s, em.ttft_sum_s)
            agg_ttft_count = _add_opt(agg_ttft_count, em.ttft_count)
        if em.tpot_sum_s is not None and em.tpot_count is not None:
            agg_tpot_sum_s = _add_opt_float(agg_tpot_sum_s, em.tpot_sum_s)
            agg_tpot_count = _add_opt(agg_tpot_count, em.tpot_count)
        if em.cache_hit_rate is not None:
            cache_hits.append(em.cache_hit_rate)
        if em.kv_cache_usage_pct is not None:
            kv_usages.append(em.kv_cache_usage_pct)
        if em.queue_time_avg_ms is not None:
            queue_times.append(em.queue_time_avg_ms)
        if em.prefill_time_avg_ms is not None:
            prefill_times.append(em.prefill_time_avg_ms)
        if em.decode_time_avg_ms is not None:
            decode_times.append(em.decode_time_avg_ms)
        if em.spec_accept_length is not None:
            spec_lengths.append(em.spec_accept_length)
        if em.spec_accept_rate is not None:
            spec_rates.append(em.spec_accept_rate)
        if em.kv_transfer_time_avg_ms is not None:
            kv_transfer_times.append(em.kv_transfer_time_avg_ms)

    weighted_queue_ms = _pick_avg_duration_ms(combined_raw, _QUEUE_TIME_BASES)
    weighted_prefill_ms = _pick_avg_duration_ms(combined_raw, _PREFILL_TIME_BASES)
    weighted_decode_ms = _pick_avg_duration_ms(combined_raw, _DECODE_TIME_BASES)
    weighted_kv_transfer_ms = _pick_avg_duration_ms(combined_raw, _KV_TRANSFER_TIME_BASES)
    if agg_ttft_sum_s is None or agg_ttft_count is None:
        agg_ttft_sum_s, agg_ttft_count, _ = _pick_scaled_latency(combined_raw, {}, _TTFT_METRIC_SPECS)
    if agg_tpot_sum_s is None or agg_tpot_count is None:
        agg_tpot_sum_s, agg_tpot_count, _ = _pick_scaled_latency(combined_raw, {}, _TPOT_METRIC_SPECS)

    agg_cache_hit: float | None = None
    prefix_hits = combined_raw.get("vllm:prefix_cache_hits_total")
    prefix_queries = combined_raw.get("vllm:prefix_cache_queries_total")
    if prompt_tokens_total and cached_tokens_total is not None and prompt_tokens_total > 0:
        agg_cache_hit = _normalize_ratio(cached_tokens_total / prompt_tokens_total)
    elif prefix_hits is not None and prefix_queries is not None and prefix_queries > 0:
        agg_cache_hit = _normalize_ratio(prefix_hits / prefix_queries)
    elif cache_hits:
        agg_cache_hit = round(sum(cache_hits) / len(cache_hits), 4)

    return EngineMetricsSnapshot(
        retracted_total=retracted_total,
        cache_hit_rate=round(agg_cache_hit, 4) if agg_cache_hit is not None else None,
        queue_depth=_sum_gauge_dedup_by_instance(queue_samples),
        running_requests=_sum_gauge_dedup_by_instance(running_samples),
        kv_cache_usage_pct=round(max(kv_usages), 2) if kv_usages else None,
        prompt_tokens_total=prompt_tokens_total,
        generation_tokens_total=generation_tokens_total,
        cached_tokens_total=cached_tokens_total,
        hicache_host_used_tokens=hicache_host_used,
        hicache_load_back_tokens_total=hicache_load_back,
        queue_time_avg_ms=(
            weighted_queue_ms
            if weighted_queue_ms is not None
            else (round(sum(queue_times) / len(queue_times), 2) if queue_times else None)
        ),
        prefill_time_avg_ms=(
            weighted_prefill_ms
            if weighted_prefill_ms is not None
            else (round(sum(prefill_times) / len(prefill_times), 2) if prefill_times else None)
        ),
        decode_time_avg_ms=(
            weighted_decode_ms
            if weighted_decode_ms is not None
            else (round(sum(decode_times) / len(decode_times), 2) if decode_times else None)
        ),
        ttft_sum_s=agg_ttft_sum_s,
        ttft_count=agg_ttft_count,
        tpot_sum_s=agg_tpot_sum_s,
        tpot_count=agg_tpot_count,
        spec_accept_length=(round(sum(spec_lengths) / len(spec_lengths), 4) if spec_lengths else None),
        spec_accept_rate=(round(sum(spec_rates) / len(spec_rates), 4) if spec_rates else None),
        spec_draft_tokens_total=spec_draft_tokens_total,
        spec_accepted_tokens_total=spec_accepted_tokens_total,
        kv_transfer_time_avg_ms=(
            weighted_kv_transfer_ms
            if weighted_kv_transfer_ms is not None
            else (round(sum(kv_transfer_times) / len(kv_transfer_times), 2) if kv_transfer_times else None)
        ),
        per_endpoint=per_endpoint or None,
    )


def _pick_float(agg: dict[str, float], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in agg:
            return agg[k]
    return None


def _pick_avg_float(
    agg: dict[str, float],
    counts: dict[str, int],
    keys: tuple[str, ...],
) -> float | None:
    for k in keys:
        if k in agg and counts.get(k, 0) > 0:
            return agg[k] / counts[k]
    return None


def _pick_int(agg: dict[str, float], keys: tuple[str, ...]) -> int | None:
    v = _pick_float(agg, keys)
    return int(round(v)) if v is not None else None


def _normalize_ratio(val: float | None) -> float | None:
    if val is None:
        return None
    ratio = val / 100.0 if val > 1.0 else val
    return max(0.0, min(1.0, ratio))


def _normalize_pct(val: float | None) -> float | None:
    if val is None:
        return None
    pct = val * 100.0 if val <= 1.0 else val
    return round(max(0.0, min(100.0, pct)), 2)


def _pick_avg_duration_ms(agg: dict[str, float], base_keys: tuple[str, ...]) -> float | None:
    for base in base_keys:
        s_key = f"{base}_sum"
        c_key = f"{base}_count"
        if s_key in agg and c_key in agg and agg[c_key] > 0:
            return round((agg[s_key] / agg[c_key]) * 1000.0, 2)
    return None


def _pick_scaled_latency(
    agg: Mapping[str, float],
    raw_buckets: Mapping[str, Mapping[float | str, float]],
    specs: tuple[tuple[str, float], ...],
) -> tuple[float | None, int | None, list[list[float | str]] | None]:
    for base, scale in specs:
        s_key = f"{base}_sum"
        c_key = f"{base}_count"
        bmap = raw_buckets.get(base)
        buckets = _finalize_sparse_buckets(bmap) if bmap else None
        if s_key in agg and c_key in agg:
            return float(agg[s_key]) * scale, int(round(agg[c_key])), buckets
        if buckets:
            # Histogram exposed _bucket without _sum/_count: recover count from +Inf/top bucket
            return None, int(round(float(buckets[-1][1]))), buckets
    return None, None, None
