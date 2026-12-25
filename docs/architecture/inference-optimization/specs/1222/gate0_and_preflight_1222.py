#!/usr/bin/env python3
"""Standalone Gate-0 wire-protocol probe, /get_server_info arm assertion, and cache flush utility.

Python 3 stdlib only. Intended for the 1222 DeepSeek-V4-Flash two-track experiment matrix.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any

COMMON_INVARIANTS: dict[str, Any] = {
    "cuda_graph_max_bs_decode": 64,
    "mem_fraction_static": 0.85,
    "kv_cache_dtype": "fp8_e4m3",
    "page_size": 256,
    "enable_mixed_chunk": False,
    "chat_template": None,
    "context_length": 262144,
}

# Verified if present in /get_server_info; emits warning if omitted by minor SGLang builds.
OPTIONAL_INVARIANTS: dict[str, Any] = {
    "dist_timeout": 1800,
    "watchdog_timeout": 600,
}

DP_BACKEND_COMMON: dict[str, Any] = {
    "tp_size": 4,
    "dp_size": 4,
    "ep_size": 4,
    "enable_dp_attention": True,
    "enable_dp_lm_head": True,
    "load_balance_method": "total_tokens",
    "moe_a2a_backend": "deepep",
    "moe_runner_backend": "deep_gemm",
}

DP_SPEC_BACKEND: dict[str, Any] = {
    "speculative_moe_a2a_backend": "deepep",
    "speculative_moe_runner_backend": "deep_gemm",
}

EXPECTED_ARMS: dict[str, dict[str, Any]] = {
    "A0": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 8192,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 16,
    },
    "A1": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 16,
    },
    "A2": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "lpm",
        "chunked_prefill_size": 8192,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 16,
    },
    "A3": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 8192,
        "speculative_algorithm": None,
        "speculative_dspark_block_size": None,
        "max_running_requests": 16,
    },
    "A_W2_CHUNK2048": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 2048,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 16,
    },
    "A_W2_B3": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 3,
        "max_running_requests": 16,
    },
    "A_W2_MRR24": {
        **COMMON_INVARIANTS,
        "cuda_graph_max_bs_decode": 96,
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 24,
    },
    "B_CUR": {
        "kv_cache_dtype": "fp8_e4m3",
        "page_size": 256,
        "enable_mixed_chunk": False,
        "chat_template": None,
        "context_length": 262144,
        "mem_fraction_static": 0.80,
        "cuda_graph_max_bs_decode": 16,
        **DP_BACKEND_COMMON,
        **DP_SPEC_BACKEND,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 2048,
        "speculative_algorithm": "DSPARK",
        "max_running_requests": 100,
    },
    "B0": {
        **COMMON_INVARIANTS,
        **DP_BACKEND_COMMON,
        **DP_SPEC_BACKEND,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 3,
        "max_running_requests": 32,
    },
    "B1": {
        **COMMON_INVARIANTS,
        **DP_BACKEND_COMMON,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": None,
        "speculative_dspark_block_size": None,
        "max_running_requests": 32,
    },
    "B2": {
        **COMMON_INVARIANTS,
        **DP_BACKEND_COMMON,
        **DP_SPEC_BACKEND,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 32,
    },
    "B3": {
        **COMMON_INVARIANTS,
        **DP_BACKEND_COMMON,
        **DP_SPEC_BACKEND,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 2048,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 2,
        "max_running_requests": 32,
    },
}

DP_BASE_ARMS = ("B0", "B1", "B2", "B3")


def _normalize_base_url(url: str) -> str:
    return url.rstrip("/")


def _http_request(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, str]:
    req_headers = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, float) and isinstance(actual, (int, float)) and not isinstance(actual, bool):
        return abs(float(expected) - float(actual)) < 1e-6
    return expected == actual


def resolve_expected_spec(
    arm: str,
    base_arm: str | None = None,
    schedule_policy: str | None = None,
    load_balance_method: str | None = None,
) -> tuple[str, dict[str, Any]]:
    arm_key = arm.upper()
    if arm_key == "B_PROD":
        chosen_base = (base_arm or "B3").upper()
        if chosen_base not in DP_BASE_ARMS:
            raise ValueError(f"--base-arm for B_PROD must be one of {DP_BASE_ARMS}, got {chosen_base!r}")
        lb_method = load_balance_method or "total_tokens"
        spec = {**EXPECTED_ARMS[chosen_base], "load_balance_method": lb_method}
        label = f"B_PROD({chosen_base},{lb_method})"
    elif arm_key in EXPECTED_ARMS:
        spec = dict(EXPECTED_ARMS[arm_key])
        if load_balance_method is not None:
            spec["load_balance_method"] = load_balance_method
        label = arm_key
    else:
        raise ValueError(f"Unknown arm {arm!r}; expected one of {sorted(EXPECTED_ARMS) + ['B_PROD']}")

    if schedule_policy is not None:
        policy = schedule_policy.lower()
        if policy not in ("fcfs", "lpm"):
            raise ValueError(f"--schedule-policy must be 'fcfs' or 'lpm', got {schedule_policy!r}")
        spec["schedule_policy"] = policy
        label = f"{label}[{policy}]"
    return label, spec


def assert_arm_info(
    server_info: dict[str, Any],
    arm: str,
    base_arm: str | None = None,
    schedule_policy: str | None = None,
    load_balance_method: str | None = None,
) -> dict[str, Any]:
    """Compare a /get_server_info dictionary against the expected arm spec."""
    label, expected = resolve_expected_spec(
        arm,
        base_arm=base_arm,
        schedule_policy=schedule_policy,
        load_balance_method=load_balance_method,
    )
    mismatches: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    for key, exp_val in expected.items():
        act_val = server_info.get(key)
        if not _values_equal(exp_val, act_val):
            mismatches[key] = {"expected": exp_val, "actual": act_val}

    optional_invariants = {} if arm.upper() == "B_CUR" else OPTIONAL_INVARIANTS
    for key, exp_val in optional_invariants.items():
        if key not in server_info:
            warnings.append(f"optional invariant {key!r} not exposed by /get_server_info; verify via launch script")
        else:
            act_val = server_info.get(key)
            if not _values_equal(exp_val, act_val):
                mismatches[key] = {"expected": exp_val, "actual": act_val}

    return {
        "ok": len(mismatches) == 0,
        "arm": label,
        "checked_keys": len(expected) + len(optional_invariants),
        "mismatches": mismatches,
        "warnings": warnings,
    }


def parse_evictable_tokens(metrics_text: str) -> tuple[float, list[dict[str, Any]]]:
    """Sum sglang:kv_evictable_tokens across all metric lines."""
    total = 0.0
    samples: list[dict[str, Any]] = []
    for raw_line in metrics_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or not line.startswith("sglang:kv_evictable_tokens"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            val = float(parts[-1])
        except ValueError:
            continue
        total += val
        samples.append({"series": parts[0], "value": val})
    return total, samples


def _extract_cached_tokens(body: dict[str, Any]) -> int | None:
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), (int, float)):
        return int(details["cached_tokens"])
    if isinstance(usage.get("cached_tokens"), (int, float)):
        return int(usage["cached_tokens"])
    return None


def _run_flush_cache(base_url: str, timeout: float = 30.0) -> dict[str, Any]:
    before_status, before_text = _http_request("GET", f"{base_url}/metrics", timeout=timeout)
    before_total, before_series = (
        parse_evictable_tokens(before_text) if before_status == 200 else (None, [])
    )

    flush_status, flush_body = _http_request("POST", f"{base_url}/flush_cache", payload={}, timeout=timeout)

    after_status, after_text = _http_request("GET", f"{base_url}/metrics", timeout=timeout)
    after_total, after_series = (
        parse_evictable_tokens(after_text) if after_status == 200 else (None, [])
    )

    ok = flush_status == 200 and after_status == 200 and after_total == 0.0
    return {
        "ok": ok,
        "flush_http_status": flush_status,
        "flush_response_preview": flush_body[:200],
        "before": {"http_status": before_status, "kv_evictable_tokens_total": before_total, "series": before_series},
        "after": {"http_status": after_status, "kv_evictable_tokens_total": after_total, "series": after_series},
    }


def _calc_hit_ratio(prompt_tokens: Any, cached_tokens: Any) -> float:
    if isinstance(prompt_tokens, (int, float)) and prompt_tokens > 0 and isinstance(cached_tokens, (int, float)):
        return float(cached_tokens) / float(prompt_tokens)
    return 0.0


def _probe_wire_mode(
    base_url: str,
    model: str,
    rank: int,
    alt_rank: int,
    wire_mode: str,
    timeout: float,
) -> dict[str, Any]:
    """Three-step probe with cross-rank negative control:
    call#1 (rank) warm -> call#2 (alt_rank) must MISS -> call#3 (rank) must HIT.
    """
    flush_info = _run_flush_cache(base_url, timeout=min(timeout, 30.0))
    prefix = f"[gate0:{wire_mode}:rank={rank}:alt={alt_rank}]\n" + (
        "code context line for prefix cache affinity check\n" * 2400
    )
    steps = [
        (1, rank, "warmup_primary"),
        (2, alt_rank, "negative_control_alt_rank"),
        (3, rank, "positive_control_primary_rank"),
    ]
    calls: list[dict[str, Any]] = []
    dp_unavailable = False

    for idx, target_rank, role in steps:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": f"{prefix}\nquestion {idx}: reply OK"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        headers: dict[str, str] = {}
        if wire_mode == "json_body":
            payload["routed_dp_rank"] = target_rank
        elif wire_mode == "http_header":
            headers["x-data-parallel-rank"] = str(target_rank)
        else:
            raise ValueError(f"Unsupported wire_mode: {wire_mode}")

        status, body_text = _http_request(
            "POST",
            f"{base_url}/v1/chat/completions",
            payload=payload,
            headers=headers,
            timeout=timeout,
        )
        if "DPRoutingUnavailable" in body_text:
            dp_unavailable = True

        prompt_tokens = None
        cached_tokens = None
        error_preview = None
        if status == 200:
            try:
                parsed = json.loads(body_text)
                usage = parsed.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                cached_tokens = _extract_cached_tokens(parsed)
            except json.JSONDecodeError:
                error_preview = body_text[:200]
        else:
            error_preview = body_text[:200]

        ratio = _calc_hit_ratio(prompt_tokens, cached_tokens)
        calls.append({
            "call": idx,
            "role": role,
            "target_rank": target_rank,
            "http_status": status,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "cache_hit_ratio": round(ratio, 4),
            "dp_routing_unavailable": "DPRoutingUnavailable" in body_text,
            "error_preview": error_preview,
        })

    c1, c2, c3 = calls
    neg_miss = c2["http_status"] == 200 and c2["cache_hit_ratio"] < 0.1
    pos_hit = c3["http_status"] == 200 and isinstance(c3["cached_tokens"], int) and c3["cache_hit_ratio"] >= 0.5
    effective = (
        flush_info["ok"]
        and c1["http_status"] == 200
        and neg_miss
        and pos_hit
        and not dp_unavailable
    )

    return {
        "wire_mode": wire_mode,
        "flush_ok": flush_info["ok"],
        "flush_http_status": flush_info["flush_http_status"],
        "after_flush_kv_evictable_tokens": flush_info["after"]["kv_evictable_tokens_total"],
        "calls": calls,
        "call2_alt_rank_miss_ok": neg_miss,
        "call3_primary_rank_hit_ok": pos_hit,
        "dp_routing_unavailable_seen": dp_unavailable,
        "effective": effective,
    }


def cmd_gate0(args: argparse.Namespace) -> int:
    base_url = _normalize_base_url(args.url)
    alt_rank = args.alt_rank if args.alt_rank is not None else (args.rank + 1) % args.dp_size
    if alt_rank == args.rank:
        raise ValueError("alt_rank must differ from rank for cross-rank negative control.")
    results = [
        _probe_wire_mode(base_url, args.model, args.rank, alt_rank, mode, args.timeout)
        for mode in ("json_body", "http_header")
    ]
    recommended = "UNSUPPORTED_SKIP_B0"
    for item in results:
        if item["effective"]:
            recommended = item["wire_mode"]
            break
    output = {
        "ok": recommended != "UNSUPPORTED_SKIP_B0",
        "url": base_url,
        "model": args.model,
        "rank": args.rank,
        "alt_rank": alt_rank,
        "recommended_wire_mode": recommended,
        "probes": results,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if output["ok"] else 1


def _query_router_workers(router_url: str, timeout: float) -> tuple[str | None, list[str]]:
    for mode, path in (("rest", "/workers"), ("legacy", "/list_workers")):
        status, body_text = _http_request("GET", f"{router_url}{path}", timeout=timeout)
        if status != 200:
            continue
        try:
            parsed = json.loads(body_text)
        except json.JSONDecodeError:
            return mode, []
        workers: list[str] = []
        items: Any = parsed
        if isinstance(parsed, dict):
            for key in ("workers", "urls", "data"):
                if isinstance(parsed.get(key), list):
                    items = parsed[key]
                    break
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    workers.append(item)
                elif isinstance(item, dict) and isinstance(item.get("url"), str):
                    workers.append(item["url"])
        return mode, workers
    return None, []


def cmd_gate0_router(args: argparse.Namespace) -> int:
    """Gate-0B: verify sglang-router (--policy cache_aware --dp-aware) readiness,
    registered workers, and two-turn prefix cache affinity without DPRoutingUnavailable.
    """
    router_url = _normalize_base_url(args.router_url)
    worker_url = _normalize_base_url(args.worker_url) if args.worker_url else None

    ready_status, ready_body = _http_request("GET", f"{router_url}/readiness", timeout=min(args.timeout, 15.0))
    api_mode, workers = _query_router_workers(router_url, timeout=min(args.timeout, 15.0))

    flush_info = _run_flush_cache(worker_url, timeout=min(args.timeout, 30.0)) if worker_url else None

    prefix = "[gate0b:sglang-router:dp-aware]\n" + (
        "router cache-aware dp-rank affinity verification line\n" * 2400
    )
    calls: list[dict[str, Any]] = []
    dp_unavailable = False

    for idx in (1, 2):
        payload: dict[str, Any] = {
            "model": args.model,
            "messages": [{"role": "user", "content": f"{prefix}\nquestion {idx}: reply OK"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        headers = {"X-Session-Id": args.session_id}
        status, body_text = _http_request(
            "POST",
            f"{router_url}/v1/chat/completions",
            payload=payload,
            headers=headers,
            timeout=args.timeout,
        )
        if "DPRoutingUnavailable" in body_text:
            dp_unavailable = True

        prompt_tokens = None
        cached_tokens = None
        error_preview = None
        if status == 200:
            try:
                parsed = json.loads(body_text)
                usage = parsed.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                cached_tokens = _extract_cached_tokens(parsed)
            except json.JSONDecodeError:
                error_preview = body_text[:200]
        else:
            error_preview = body_text[:200]

        ratio = _calc_hit_ratio(prompt_tokens, cached_tokens)
        calls.append({
            "call": idx,
            "http_status": status,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "cache_hit_ratio": round(ratio, 4),
            "dp_routing_unavailable": "DPRoutingUnavailable" in body_text,
            "error_preview": error_preview,
        })

    c1, c2 = calls
    call2_hit_ok = c2["http_status"] == 200 and isinstance(c2["cached_tokens"], int) and c2["cache_hit_ratio"] >= 0.5
    flush_ok = True if flush_info is None else bool(flush_info["ok"])
    ok = (
        ready_status == 200
        and len(workers) > 0
        and flush_ok
        and c1["http_status"] == 200
        and call2_hit_ok
        and not dp_unavailable
    )
    output = {
        "ok": ok,
        "router_url": router_url,
        "worker_url": worker_url,
        "readiness_http_status": ready_status,
        "readiness_preview": ready_body[:160],
        "router_api_mode": api_mode,
        "registered_workers": workers,
        "flush_info": flush_info,
        "calls": calls,
        "call2_hit_ok": call2_hit_ok,
        "dp_routing_unavailable_seen": dp_unavailable,
        "recommendation": "PROCEED_ROUTER_MAINLINE" if ok else "FALLBACK_TO_PREFIX_MATCH_BOUNDED",
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_assert_arm(args: argparse.Namespace) -> int:
    base_url = _normalize_base_url(args.url)
    status, body_text = _http_request("GET", f"{base_url}/get_server_info", timeout=args.timeout)
    if status != 200:
        print(json.dumps({
            "ok": False,
            "arm": args.arm.upper(),
            "http_status": status,
            "error": body_text[:300],
        }, ensure_ascii=False, indent=2))
        return 1
    try:
        server_info = json.loads(body_text)
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "arm": args.arm.upper(),
            "error": f"invalid JSON from /get_server_info: {exc}",
        }, ensure_ascii=False, indent=2))
        return 1

    result = assert_arm_info(
        server_info,
        args.arm,
        base_arm=args.base_arm,
        schedule_policy=args.schedule_policy,
        load_balance_method=args.load_balance_method,
    )
    result["url"] = base_url
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def cmd_flush_cache(args: argparse.Namespace) -> int:
    base_url = _normalize_base_url(args.url)
    result = _run_flush_cache(base_url, timeout=args.timeout)
    result["url"] = base_url
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gate-0 routed_dp_rank probe (with cross-rank negative control), /get_server_info arm assertion, and /flush_cache verifier.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_g0 = sub.add_parser("gate0", help="Probe json_body vs http_header routed_dp_rank support.")
    p_g0.add_argument("--url", required=True, help="Target direct Pod base URL, e.g. http://<B_POD_IP>:8000")
    p_g0.add_argument("--model", default="deepseek-v4-flash", help="Model name for chat completions.")
    p_g0.add_argument("--rank", type=int, default=0, help="Primary DP rank to pin during probe.")
    p_g0.add_argument("--alt-rank", type=int, default=None, help="Alternate DP rank for negative control (default: (rank+1)%%dp_size).")
    p_g0.add_argument("--dp-size", type=int, default=4, help="DP size for default alt-rank calculation.")
    p_g0.add_argument("--timeout", type=float, default=120.0, help="Per-request timeout in seconds.")
    p_g0.set_defaults(func=cmd_gate0)

    p_g0r = sub.add_parser("gate0-router", help="Gate-0B: probe sglang-router (--dp-aware) readiness and cache affinity.")
    p_g0r.add_argument("--router-url", required=True, help="Target sglang-router base URL, e.g. http://<ROUTER_IP>:8000")
    p_g0r.add_argument("--worker-url", default=None, help="Optional direct worker Pod URL for pre-probe /flush_cache.")
    p_g0r.add_argument("--model", default="deepseek-v4-flash", help="Model name for chat completions.")
    p_g0r.add_argument("--session-id", default="gate0b-router-probe-001", help="X-Session-Id header sent on both calls.")
    p_g0r.add_argument("--timeout", type=float, default=120.0, help="Per-request timeout in seconds.")
    p_g0r.set_defaults(func=cmd_gate0_router)

    p_aa = sub.add_parser("assert-arm", help="Assert /get_server_info matches the expected arm spec.")
    p_aa.add_argument("--url", required=True, help="Target direct Pod base URL, e.g. http://<POD_IP>:8000")
    p_aa.add_argument("--arm", required=True, choices=sorted(EXPECTED_ARMS) + ["B_PROD"], help="Expected arm ID.")
    p_aa.add_argument("--base-arm", choices=list(DP_BASE_ARMS), default=None, help="Base DP arm inherited by B_PROD (default: B3).")
    p_aa.add_argument("--schedule-policy", choices=["fcfs", "lpm"], default=None, help="Optional override for schedule_policy (e.g. Wave 2 TP or DP-Best with lpm).")
    p_aa.add_argument("--load-balance-method", default=None, help="Optional override for load_balance_method (B_PROD defaults to total_tokens; use prefix_match_bounded for fallback).")
    p_aa.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds.")
    p_aa.set_defaults(func=cmd_assert_arm)

    p_fc = sub.add_parser("flush-cache", help="Call POST /flush_cache and verify kv_evictable_tokens == 0.")
    p_fc.add_argument("--url", required=True, help="Target direct Pod base URL, e.g. http://<POD_IP>:8000")
    p_fc.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    p_fc.set_defaults(func=cmd_flush_cache)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
