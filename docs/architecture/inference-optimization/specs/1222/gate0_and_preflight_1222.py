#!/usr/bin/env python3
"""Standalone Gate-0 wire-protocol probe, /get_server_info arm assertion, and cache flush utility.

Python 3 stdlib only. Intended for the 1222 DeepSeek-V4-Flash Wave 1/Wave 2 experiment matrix.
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
    "B0": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 4,
        "ep_size": 4,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": "DSPARK",
        "speculative_dspark_block_size": 3,
        "max_running_requests": 32,
    },
    "B1": {
        **COMMON_INVARIANTS,
        "tp_size": 4,
        "dp_size": 4,
        "ep_size": 4,
        "schedule_policy": "fcfs",
        "chunked_prefill_size": 4096,
        "speculative_algorithm": None,
        "speculative_dspark_block_size": None,
        "max_running_requests": 32,
    },
}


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


def assert_arm_info(server_info: dict[str, Any], arm: str) -> dict[str, Any]:
    """Compare a /get_server_info dictionary against the expected arm spec."""
    arm_key = arm.upper()
    if arm_key not in EXPECTED_ARMS:
        raise ValueError(f"Unknown arm {arm!r}; expected one of {sorted(EXPECTED_ARMS)}")
    expected = EXPECTED_ARMS[arm_key]
    mismatches: dict[str, dict[str, Any]] = {}
    for key, exp_val in expected.items():
        act_val = server_info.get(key)
        if not _values_equal(exp_val, act_val):
            mismatches[key] = {"expected": exp_val, "actual": act_val}
    return {
        "ok": len(mismatches) == 0,
        "arm": arm_key,
        "checked_keys": len(expected),
        "mismatches": mismatches,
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


def _probe_wire_mode(
    base_url: str,
    model: str,
    rank: int,
    wire_mode: str,
    timeout: float,
) -> dict[str, Any]:
    flush_info = _run_flush_cache(base_url, timeout=min(timeout, 30.0))
    prefix = f"[gate0:{wire_mode}:rank={rank}]\n" + ("code context line for prefix cache affinity check\n" * 2400)
    calls: list[dict[str, Any]] = []
    dp_unavailable = False

    for idx in (1, 2):
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": f"{prefix}\nquestion {idx}: reply OK"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        headers: dict[str, str] = {}
        if wire_mode == "json_body":
            payload["routed_dp_rank"] = rank
        elif wire_mode == "http_header":
            headers["x-data-parallel-rank"] = str(rank)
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

        calls.append({
            "call": idx,
            "http_status": status,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "dp_routing_unavailable": "DPRoutingUnavailable" in body_text,
            "error_preview": error_preview,
        })

    call2 = calls[1]
    p2 = call2["prompt_tokens"]
    c2 = call2["cached_tokens"]
    hit_ratio = (c2 / p2) if (isinstance(p2, (int, float)) and p2 > 0 and isinstance(c2, (int, float))) else 0.0
    effective = (
        calls[0]["http_status"] == 200
        and call2["http_status"] == 200
        and not dp_unavailable
        and isinstance(c2, int)
        and hit_ratio >= 0.5
    )

    return {
        "wire_mode": wire_mode,
        "flush_ok": flush_info["ok"],
        "flush_http_status": flush_info["flush_http_status"],
        "after_flush_kv_evictable_tokens": flush_info["after"]["kv_evictable_tokens_total"],
        "calls": calls,
        "call2_cache_hit_ratio": round(hit_ratio, 4),
        "dp_routing_unavailable_seen": dp_unavailable,
        "effective": effective,
    }


def cmd_gate0(args: argparse.Namespace) -> int:
    base_url = _normalize_base_url(args.url)
    results = [
        _probe_wire_mode(base_url, args.model, args.rank, mode, args.timeout)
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
        "recommended_wire_mode": recommended,
        "probes": results,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if output["ok"] else 1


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

    result = assert_arm_info(server_info, args.arm)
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
        description="Gate-0 routed_dp_rank probe, /get_server_info arm assertion, and /flush_cache verifier.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_g0 = sub.add_parser("gate0", help="Probe json_body vs http_header routed_dp_rank support.")
    p_g0.add_argument("--url", required=True, help="Target base URL, e.g. http://<B_POD_IP>:8000")
    p_g0.add_argument("--model", default="deepseek-v4-flash", help="Model name for chat completions.")
    p_g0.add_argument("--rank", type=int, default=0, help="Target DP rank to pin during probe.")
    p_g0.add_argument("--timeout", type=float, default=120.0, help="Per-request timeout in seconds.")
    p_g0.set_defaults(func=cmd_gate0)

    p_aa = sub.add_parser("assert-arm", help="Assert /get_server_info matches the expected arm spec.")
    p_aa.add_argument("--url", required=True, help="Target base URL, e.g. http://<POD_IP>:8000")
    p_aa.add_argument("--arm", required=True, choices=sorted(EXPECTED_ARMS), help="Expected arm ID.")
    p_aa.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds.")
    p_aa.set_defaults(func=cmd_assert_arm)

    p_fc = sub.add_parser("flush-cache", help="Call POST /flush_cache and verify kv_evictable_tokens == 0.")
    p_fc.add_argument("--url", required=True, help="Target base URL, e.g. http://<POD_IP>:8000")
    p_fc.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    p_fc.set_defaults(func=cmd_flush_cache)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
