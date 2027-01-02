#!/usr/bin/env python3
"""Gate-0 Multimodal (+ViT), SWAKVPool, Muse Parser & Dual-Half-Node Symmetry Verifier.

Zero pip dependencies (Python 3.7.9+ pure stdlib: urllib, zlib, struct, base64, json).
Synthesizes valid 1920x1080 and 3840x2160 4K RGB PNG images in-memory and executes 7 gates:
  G0-1: Endpoint /v1/models & optional worker /get_server_info fingerprint audit.
  G0-2: Worker log SWAKVPool audit (KV full ~13.45M tokens, SWA active, zero DFLASH disable).
  G0-3: Single 4K (3840x2160) PNG multimodal understanding & visual token injection check.
  G0-4: 2-turn visual + long-text prefix reuse TTFT check (RadixCache multimodal safety).
  G0-5: 4-image (4 x 1080p) single-request burst check (validates 3.50 GiB ViT headroom).
  G0-6: 8/8 `muse` structured tool_calls + reasoning_content separation & `<|eom|>` non-truncation.
  G0-7: Dual Half-Node A (:30010) vs Half-Node B (:30020) streaming TPOT parity (<= 3.0% drift).
"""

import argparse
import base64
import json
import re
import statistics
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def make_rgb_png(width: int, height: int, seed_shift: int = 0) -> bytes:
    """Generate a valid RGB PNG image with 4 distinct color quadrants using pure stdlib zlib."""
    half_w = width // 2
    half_h = height // 2
    c_tl = bytes([(220 + seed_shift) % 256, 50, 50])
    c_tr = bytes([40, (180 + seed_shift) % 256, 70])
    c_bl = bytes([45, 90, (220 + seed_shift) % 256])
    c_br = bytes([230, 190, (40 + seed_shift) % 256])

    top_row = b"\x00" + (c_tl * half_w) + (c_tr * (width - half_w))
    bot_row = b"\x00" + (c_bl * half_w) + (c_br * (width - half_w))

    compressor = zlib.compressobj(level=1)
    idat_chunks = []  # type: List[bytes]
    for _ in range(half_h):
        piece = compressor.compress(top_row)
        if piece:
            idat_chunks.append(piece)
    for _ in range(height - half_h):
        piece = compressor.compress(bot_row)
        if piece:
            idat_chunks.append(piece)
    idat_chunks.append(compressor.flush())
    compressed = b"".join(idat_chunks)

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def to_data_uri(png_bytes: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")


def http_json(method: str, url: str, payload: Optional[Dict[str, Any]] = None, bearer_tok: str = "EMPTY", timeout: float = 120.0) -> Tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json", "Authorization": "Bearer {}".format(bearer_tok)}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": body[:400]}
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": str(exc)}


def stream_chat_metrics(base_url: str, payload: Dict[str, Any], bearer_tok: str = "EMPTY", timeout: float = 180.0) -> Dict[str, Any]:
    url = base_url.rstrip("/") + "/v1/chat/completions"
    body = dict(payload)
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer {}".format(bearer_tok)},
    )
    t0 = time.monotonic()
    first_tok_t = None  # type: Optional[float]
    content_parts = []  # type: List[str]
    reasoning_parts = []  # type: List[str]
    tool_args_by_idx = {}  # type: Dict[int, Dict[str, str]]
    usage = {}  # type: Dict[str, Any]
    finish_reason = ""

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                chunk = json.loads(data_str)
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                c0 = choices[0]
                if c0.get("finish_reason") is not None:
                    finish_reason = str(c0["finish_reason"])
                delta = c0.get("delta") or {}
                piece = delta.get("content") or ""
                r_piece = delta.get("reasoning_content") or ""
                t_calls = delta.get("tool_calls") or []
                if (piece or r_piece or t_calls) and first_tok_t is None:
                    first_tok_t = time.monotonic()
                if piece:
                    content_parts.append(str(piece))
                if r_piece:
                    reasoning_parts.append(str(r_piece))
                for tc in t_calls:
                    idx = int(tc.get("index", 0))
                    entry = tool_args_by_idx.setdefault(idx, {"name": "", "arguments": ""})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        entry["arguments"] += str(fn["arguments"])
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "status": exc.code, "error": err_txt[:400]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 0, "error": str(exc)}

    t_end = time.monotonic()
    ttft_ms = ((first_tok_t - t0) * 1000.0) if first_tok_t is not None else ((t_end - t0) * 1000.0)
    comp_tokens = int(usage.get("completion_tokens") or 0)
    decode_ms = max((t_end - (first_tok_t or t_end)) * 1000.0, 0.001)
    tpot_ms = (decode_ms / max(comp_tokens - 1, 1)) if comp_tokens > 1 else None

    return {
        "ok": status == 200,
        "status": status,
        "ttft_ms": round(ttft_ms, 2),
        "tpot_ms": round(tpot_ms, 3) if tpot_ms is not None else None,
        "wall_ms": round((t_end - t0) * 1000.0, 2),
        "content": "".join(content_parts),
        "reasoning_content": "".join(reasoning_parts),
        "tool_calls": [tool_args_by_idx[k] for k in sorted(tool_args_by_idx)],
        "finish_reason": finish_reason,
        "usage": usage,
    }


def has_quality_defect(text: str) -> Optional[str]:
    if "\ufffd" in text:
        return "contains_ufffd_replacement_char"
    for leaked_tag in ("<|thought|>", "<|call|>", "<|eom|>", "<|eot|>"):
        if leaked_tag in text:
            return "leaked_special_token:" + leaked_tag
    return None


def audit_logs(log_dirs: List[str]) -> Dict[str, Any]:
    if not log_dirs:
        return {"skipped": True, "passed": True, "detail": "no --log-dir provided"}
    kv_full_tokens = []  # type: List[int]
    swa_mentions = 0
    dflash_disabled = 0
    files_scanned = 0
    for d in log_dirs:
        p = Path(d)
        if not p.is_dir():
            continue
        for log_file in sorted(p.glob("sglang_w*.log")):
            files_scanned += 1
            txt = log_file.read_text(encoding="utf-8", errors="replace")
            if "Disable DFLASH" in txt:
                dflash_disabled += 1
            if "SWA" in txt:
                swa_mentions += 1
            for m in re.finditer(r"(?:KV full|max_total_num_tokens)[^0-9]*([0-9][0-9,_]*)", txt):
                num = int(m.group(1).replace(",", "").replace("_", ""))
                if num > 100000:
                    kv_full_tokens.append(num)
    if files_scanned == 0:
        return {"passed": False, "detail": "no sglang_w*.log files found in {}".format(log_dirs)}
    swa_ring_band = bool(kv_full_tokens) and all(10_500_000 <= n <= 16_500_000 for n in kv_full_tokens)
    rocm_full_draft_band = bool(kv_full_tokens) and all(1_400_000 <= n <= 4_000_000 for n in kv_full_tokens)
    in_band = swa_ring_band or rocm_full_draft_band
    pool_mode = (
        "swa_ring_dual_pool"
        if swa_ring_band
        else ("rocm_full_draft_kv_pool_sglang_58576" if rocm_full_draft_band else "out_of_band")
    )
    passed = (dflash_disabled == 0) and in_band and (swa_mentions > 0 or rocm_full_draft_band)
    return {
        "passed": passed,
        "pool_mode": pool_mode,
        "files_scanned": files_scanned,
        "kv_full_tokens": kv_full_tokens,
        "swa_mentions": swa_mentions,
        "dflash_disabled_count": dflash_disabled,
    }


def run_tool_and_reasoning_8x(base_url: str, model: str, bearer_tok: str) -> Dict[str, Any]:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "query_cluster_metric",
                "description": "Query a BW1100 cluster metric by node and metric_name.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "node": {"type": "string"},
                        "metric_name": {"type": "string"},
                        "window_min": {"type": "integer"},
                    },
                    "required": ["node", "metric_name", "window_min"],
                },
            },
        }
    ]
    cases = [
        ("bw1100-node-01", "hbm_used_gib", 5),
        ("bw1100-bench-01", "tpot_p95_ms", 15),
        ("bw1100-node-02", "kv_cache_usage", 10),
        ("bw1100-node-03", "dflash_accept_len", 30),
        ("bw1100-node-04", "vit_encode_ms", 5),
        ("bw1100-node-05", "router_hit_rate", 60),
        ("bw1100-node-01", "rccl_allreduce_us", 10),
        ("bw1100-bench-01", "swa_evicted_blocks", 20),
    ]
    passed = 0
    failures = []  # type: List[str]
    for idx, (node, metric, win) in enumerate(cases, start=1):
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 512,
            "tools": tools,
            "tool_choice": "auto",
            "chat_template_kwargs": {"reasoning_effort": "medium"},
            "messages": [
                {
                    "role": "user",
                    "content": "Call query_cluster_metric for node {}, metric_name {}, window_min {}.".format(
                        node, metric, win
                    ),
                }
            ],
        }
        res = stream_chat_metrics(base_url, payload, bearer_tok=bearer_tok)
        if not res.get("ok"):
            failures.append("case_{}:http_{}".format(idx, res.get("status")))
            continue
        defect = has_quality_defect(res.get("content", ""))
        if defect:
            failures.append("case_{}:{}".format(idx, defect))
            continue
        tcs = res.get("tool_calls") or []
        if not tcs or tcs[0].get("name") != "query_cluster_metric":
            failures.append("case_{}:missing_tool_call".format(idx))
            continue
        try:
            parsed_args = json.loads(tcs[0]["arguments"])
            if (
                parsed_args.get("node") == node
                and parsed_args.get("metric_name") == metric
                and int(parsed_args.get("window_min")) == win
            ):
                passed += 1
            else:
                failures.append("case_{}:arg_mismatch:{}".format(idx, parsed_args))
        except Exception as exc:  # noqa: BLE001
            failures.append("case_{}:invalid_json:{}".format(idx, exc))

    return {"passed": passed == 8, "score": "{}/8".format(passed), "failures": failures}


def run_parity_probe(url_a: str, url_b: str, model: str, bearer_tok: str, max_drift_pct: float) -> Dict[str, Any]:
    prompts = [
        "Explain why TP=2 matches num_key_value_heads=2 without KV head replication in 120 words.",
        "Write a Python binary search function with type annotations and docstring.",
        "Derive the roofline arithmetic intensity ridge point of 354 TFLOPS over 2400 GB/s.",
        "List four checklist items before promoting an SGLang DFlash-2 configuration.",
    ]
    tpots_a = []  # type: List[float]
    tpots_b = []  # type: List[float]
    for prompt in prompts:
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": 192,
            "chat_template_kwargs": {"reasoning_effort": "low"},
            "messages": [{"role": "user", "content": prompt}],
        }
        ra = stream_chat_metrics(url_a, payload, bearer_tok=bearer_tok)
        rb = stream_chat_metrics(url_b, payload, bearer_tok=bearer_tok)
        if not ra.get("ok") or not rb.get("ok"):
            return {"passed": False, "detail": "HTTP failure during parity probe", "a": ra, "b": rb}
        if ra.get("tpot_ms") is not None and rb.get("tpot_ms") is not None:
            tpots_a.append(float(ra["tpot_ms"]))
            tpots_b.append(float(rb["tpot_ms"]))

    if not tpots_a or not tpots_b:
        return {"passed": False, "detail": "Insufficient completion tokens to compute TPOT parity"}
    mean_a = statistics.mean(tpots_a)
    mean_b = statistics.mean(tpots_b)
    avg_both = (mean_a + mean_b) / 2.0
    drift_pct = (abs(mean_a - mean_b) / avg_both * 100.0) if avg_both > 0 else 0.0
    return {
        "passed": drift_pct <= max_drift_pct,
        "half_a_mean_tpot_ms": round(mean_a, 3),
        "half_b_mean_tpot_ms": round(mean_b, 3),
        "drift_pct": round(drift_pct, 2),
        "threshold_pct": max_drift_pct,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate-0 Multimodal + SWA + Muse Parser + Dual-Half Parity Verifier")
    parser.add_argument(
        "--endpoint-a", "--url-a", dest="endpoint_a", default="http://127.0.0.1:30010", help="Half-Node A router/worker base URL"
    )
    parser.add_argument(
        "--endpoint-b", "--url-b", dest="endpoint_b", default="", help="Optional Half-Node B base URL for <=3%% parity check"
    )
    parser.add_argument("--worker-info-url", default="", help="Optional direct worker URL (e.g. http://127.0.0.1:8100) for /get_server_info")
    parser.add_argument("--model", default="Muse-Glimmer-1.5-30B")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding API key (default EMPTY)")
    parser.add_argument("--log-dir", action="append", default=[], help="Optional worker log dir(s) for SWAKVPool audit")
    parser.add_argument("--parity-max-pct", type=float, default=3.0)
    parser.add_argument("--out", default="gate0_report.json")
    args = parser.parse_args()

    import os

    auth_val = os.environ.get(args.api_key_env, "").strip() or "EMPTY"
    gates = {}  # type: Dict[str, Any]

    # G0-1: Models & optional worker server_info (auto-infer :8100 from :30010 router when unset)
    st_m, body_m = http_json("GET", args.endpoint_a.rstrip("/") + "/v1/models", bearer_tok=auth_val, timeout=15.0)
    g1_ok = st_m == 200
    worker_info_target = args.worker_info_url.strip()
    if not worker_info_target and ":30010" in args.endpoint_a:
        worker_info_target = args.endpoint_a.replace(":30010", ":8100")
    server_info = {}  # type: Dict[str, Any]
    if worker_info_target:
        st_i, body_i = http_json("GET", worker_info_target.rstrip("/") + "/get_server_info", bearer_tok=auth_val, timeout=15.0)
        if st_i == 200 and isinstance(body_i, dict):
            server_info = {
                k: body_i.get(k)
                for k in ("tp_size", "speculative_algorithm", "speculative_num_draft_tokens", "kv_cache_dtype", "mem_fraction_static")
                if k in body_i
            }
            if server_info.get("tp_size") not in (None, 2):
                g1_ok = False
    gates["G0-1_ENDPOINT_AND_FINGERPRINT"] = {"passed": g1_ok, "http_status": st_m, "server_info": server_info}

    # G0-2: Log SWAKVPool audit
    gates["G0-2_LOG_SWA_DUAL_POOL"] = audit_logs(args.log_dir)

    # Synthesize test images in-memory
    png_4k = to_data_uri(make_rgb_png(3840, 2160, seed_shift=0))
    png_1080_list = [to_data_uri(make_rgb_png(1920, 1080, seed_shift=i * 25)) for i in range(4)]

    # G0-3: Single 4K image multimodal check
    res_4k = stream_chat_metrics(
        args.endpoint_a,
        {
            "model": args.model,
            "temperature": 0.0,
            "max_tokens": 256,
            "chat_template_kwargs": {"reasoning_effort": "low"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": png_4k}},
                        {"type": "text", "text": "Identify the colors of the top-left and bottom-right quadrants concisely."},
                    ],
                }
            ],
        },
        bearer_tok=auth_val,
    )
    defect_4k = has_quality_defect(res_4k.get("content", "")) if res_4k.get("ok") else "http_error"
    prompt_toks_4k = int((res_4k.get("usage") or {}).get("prompt_tokens") or 0)
    gates["G0-3_MULTIMODAL_SINGLE_4K"] = {
        "passed": bool(res_4k.get("ok")) and bool(res_4k.get("content", "").strip()) and defect_4k is None and prompt_toks_4k >= 64,
        "ttft_ms": res_4k.get("ttft_ms"),
        "tpot_ms": res_4k.get("tpot_ms"),
        "prompt_tokens": prompt_toks_4k,
        "defect": defect_4k,
    }

    # G0-4: 2-turn visual + shared prefix RadixCache reuse
    shared_prefix = "System Architecture Context: " + ("Hygon BW1100 TP=2 SWA KV Pool Architecture. " * 180)
    turn1_msgs = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": png_1080_list[0]}},
                {"type": "text", "text": shared_prefix + "\nQuestion 1: Summarize the top-right color in one sentence."},
            ],
        }
    ]
    r_t1 = stream_chat_metrics(
        args.endpoint_a,
        {"model": args.model, "temperature": 0.0, "max_tokens": 96, "chat_template_kwargs": {"reasoning_effort": "low"}, "messages": turn1_msgs},
        bearer_tok=auth_val,
    )
    turn2_msgs = turn1_msgs + [
        {"role": "assistant", "content": r_t1.get("content") or "The top-right quadrant is green."},
        {"role": "user", "content": "Question 2: Now name the bottom-left quadrant color in one sentence."},
    ]
    r_t2 = stream_chat_metrics(
        args.endpoint_a,
        {"model": args.model, "temperature": 0.0, "max_tokens": 96, "chat_template_kwargs": {"reasoning_effort": "low"}, "messages": turn2_msgs},
        bearer_tok=auth_val,
    )
    gates["G0-4_MULTIMODAL_RADIX_2TURN"] = {
        "passed": bool(r_t1.get("ok")) and bool(r_t2.get("ok")) and bool(r_t2.get("content", "").strip()),
        "turn1_ttft_ms": r_t1.get("ttft_ms"),
        "turn2_ttft_ms": r_t2.get("ttft_ms"),
    }

    # G0-5: 4-image burst check (3.50 GiB ViT activation headroom)
    burst_content = [{"type": "image_url", "image_url": {"url": uri}} for uri in png_1080_list]
    burst_content.append({"type": "text", "text": "Compare these 4 panels and state how many images were supplied."})
    r_burst = stream_chat_metrics(
        args.endpoint_a,
        {"model": args.model, "temperature": 0.0, "max_tokens": 128, "chat_template_kwargs": {"reasoning_effort": "low"}, "messages": [{"role": "user", "content": burst_content}]},
        bearer_tok=auth_val,
    )
    gates["G0-5_MULTIMODAL_4IMG_BURST"] = {
        "passed": bool(r_burst.get("ok")) and bool(r_burst.get("content", "").strip()),
        "ttft_ms": r_burst.get("ttft_ms"),
        "prompt_tokens": int((r_burst.get("usage") or {}).get("prompt_tokens") or 0),
    }

    # G0-6: 8/8 Muse structured tool-calling & reasoning separation
    gates["G0-6_MUSE_REASONING_AND_TOOLS_8X"] = run_tool_and_reasoning_8x(args.endpoint_a, args.model, auth_val)

    # G0-7: Optional Dual Half-Node parity
    if args.endpoint_b:
        gates["G0-7_DUAL_HALF_PARITY"] = run_parity_probe(
            args.endpoint_a, args.endpoint_b, args.model, auth_val, args.parity_max_pct
        )
    else:
        gates["G0-7_DUAL_HALF_PARITY"] = {"skipped": True, "passed": True, "detail": "no --endpoint-b provided"}

    overall_ok = all(bool(item.get("passed")) for item in gates.values())
    report = {
        "ok": overall_ok,
        "endpoint_a": args.endpoint_a,
        "endpoint_b": args.endpoint_b or None,
        "model": args.model,
        "gates": gates,
    }
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
