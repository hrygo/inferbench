#!/usr/bin/env python3
"""Run InferBench unified 500-question intelligence gate (`builtin_intelligence_500`) against BW1100 HCU vLLM Qwen4-35B-A3B.

Tailored for Qwen4-35B-A3B (`SlimQuant W8A8` + `ReplaySSM MTP` + `sglang-router`):
  - Supports both `delta.reasoning_content` and `delta.reasoning` dual field names across HCU vLLM builds.
  - Never sends conflicting `enable_thinking: false` + `reasoning_effort: "high"` fields (prevents HTTP 400).
  - Uses InferBench `IntelSandboxScorer` (`\\boxed{}`-first answer parser, avoiding >20 pp naive last-number regex false negatives).
  - Enforces anchor floor `>= 90.0%` (relative to `456/500 = 91.2%` anchor) or `--baseline-summary` delta check.
  - Supports concurrent workers (`--concurrency 1..8`) with thread-safe `fsync` `.progress.jsonl` checkpoint resume.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import statistics
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

for _cand in Path(__file__).resolve().parents:
    if (_cand / "inferbench" / "__init__.py").is_file():
        if str(_cand) not in sys.path:
            sys.path.insert(0, str(_cand))
        break

from inferbench.adapters.analysis.intel_scorer import (  # noqa: E402
    SCORER_VERSION,
    THRESHOLD_POLICIES,
    THRESHOLD_POLICY_VERSION,
    IntelSandboxScorer,
)
from inferbench.adapters.loadgen.profiles.intel import build_intel_requests  # noqa: E402
from inferbench.domain.models import StageSpec  # noqa: E402

QUESTION_COUNT = 500
RETRY_DELAYS = (2.0, 5.0)
QWEN4_ANCHOR_PASS_RATE = 0.912
QWEN4_P0_FLOOR_PASS_RATE = 0.900


def load_planned(base_url: str, model: str, max_tokens: int, timeout_sec: float) -> list[Any]:
    spec = StageSpec(
        seq_no=1,
        stage_name=f"bw1100_intel_500_{model}",
        node_id="bw1100-halfnode",
        profile="intel",
        model=model,
        concurrency=1,
        num_requests=QUESTION_COUNT,
        prompt_tokens=2048,
        max_tokens=max_tokens,
        target_urls=(base_url,),
        extra_params={"question_set": "full", "request_timeout_sec": timeout_sec},
    )
    planned = build_intel_requests(spec)
    if len(planned) != QUESTION_COUNT:
        raise RuntimeError(f"expected {QUESTION_COUNT} planned requests, got {len(planned)}")
    return planned


def bank_digest(planned: list[Any]) -> str:
    h = hashlib.sha256()
    for req in planned:
        h.update(str(req.req_id).encode("utf-8"))
        h.update(b"\0")
        messages = req.payload.get("messages") or []
        h.update(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        h.update(b"\0")
        h.update(json.dumps(req.extra, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def load_checkpoints(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        case_id = str(row.get("case_id") or "")
        if case_id:
            latest[case_id] = row
    return latest


def append_checkpoint(path: Path, row: dict[str, Any], lock: threading.Lock) -> None:
    encoded = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    with lock:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())


def _decode_sse_line(line: str) -> dict[str, Any] | None:
    if not line.startswith("data:"):
        return None
    raw = line[5:].strip()
    if not raw or raw == "[DONE]":
        return {"__done__": True}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def stream_chat(
    client: httpx.Client,
    chat_url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason = ""
    usage: dict[str, Any] = {}
    tool_call_chunks = 0
    status = 0

    try:
        with client.stream("POST", chat_url, json=payload, headers=headers) as resp:
            status = resp.status_code
            if status >= 400:
                body = resp.read().decode("utf-8", errors="replace")
                return {
                    "status": status,
                    "ok": False,
                    "error": f"HTTP_{status}:{body[:200]}",
                    "content": "",
                    "reasoning": "",
                    "finish_reason": "",
                    "usage": {},
                    "tool_call_chunks": 0,
                }
            for line in resp.iter_lines():
                parsed = _decode_sse_line(line)
                if parsed is None:
                    continue
                if parsed.get("__done__"):
                    break
                if isinstance(parsed.get("usage"), dict) and parsed["usage"]:
                    usage = parsed["usage"]
                choices = parsed.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                choice = choices[0]
                if not isinstance(choice, dict):
                    continue
                if choice.get("finish_reason") is not None:
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    content_parts.append(piece)
                reason_piece = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reason_piece, str) and reason_piece:
                    reasoning_parts.append(reason_piece)
                if delta.get("tool_calls"):
                    tool_call_chunks += 1
    except Exception as exc:  # noqa: BLE001
        return {
            "status": status,
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}",
            "content": "".join(content_parts),
            "reasoning": "".join(reasoning_parts),
            "finish_reason": finish_reason,
            "usage": usage,
            "tool_call_chunks": tool_call_chunks,
        }

    return {
        "status": status,
        "ok": True,
        "error": "",
        "content": "".join(content_parts),
        "reasoning": "".join(reasoning_parts),
        "finish_reason": finish_reason,
        "usage": usage,
        "tool_call_chunks": tool_call_chunks,
    }


def call_with_retry(
    client: httpx.Client,
    chat_url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    last: dict[str, Any] = {}
    for attempt in range(len(RETRY_DELAYS) + 1):
        result = stream_chat(client, chat_url, payload, headers)
        last = result
        retryable = not result.get("ok") and (
            int(result.get("status") or 0) in (0, 429) or int(result.get("status") or 0) >= 500
        )
        if not retryable or attempt >= len(RETRY_DELAYS):
            return result
        time.sleep(RETRY_DELAYS[attempt])
    return last


def build_scoring_record(req: Any, result: dict[str, Any]) -> dict[str, Any]:
    extra = req.extra
    status = int(result.get("status") or 0)
    ok = bool(result.get("ok")) and status == 200
    finish_reason = str(result.get("finish_reason") or "")
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    record: dict[str, Any] = {
        "case_id": str(extra.get("case_id") or req.req_id),
        "dimension": str(extra.get("dimension") or ""),
        "answer": str(result.get("content") or ""),
        "http_status": status,
        "ok": ok,
        "finish_reason": finish_reason,
        "truncated": finish_reason.lower() in {"length", "max_tokens"},
        "completion_tokens": int(usage.get("completion_tokens") or 0),
    }
    for key in (
        "grader_type",
        "expected",
        "tests",
        "needles",
        "expected_needles",
        "difficulty",
        "category",
        "suite_version",
        "source_suite",
        "source_version",
        "lang",
    ):
        if key in extra:
            record[key] = extra[key]
    return record


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct / 100.0
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    policy = THRESHOLD_POLICIES[THRESHOLD_POLICY_VERSION]
    total = len(rows)
    passed = sum(int(bool(r.get("passed"))) for r in rows)
    http_ok_count = sum(int(bool(r.get("http_ok"))) for r in rows)
    empty_content_count = sum(int(bool(r.get("empty_content"))) for r in rows)
    think_tag_leak_count = sum(int(bool(r.get("think_tag_leak"))) for r in rows)
    truncated_count = sum(int(bool(r.get("truncated"))) for r in rows)

    rate = (passed / total) if total else 0.0
    if total == 0 or http_ok_count == 0:
        verdict = "INCONCLUSIVE"
    elif http_ok_count < total or empty_content_count or think_tag_leak_count or truncated_count:
        verdict = "FAIL"
    elif rate >= max(policy["pass_min_rate"], QWEN4_P0_FLOOR_PASS_RATE):
        verdict = "PASS"
    elif rate >= QWEN4_P0_FLOOR_PASS_RATE:
        verdict = "EQUIVALENT"
    else:
        verdict = "FAIL"

    by_dim: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
    by_difficulty: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
    by_grader: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
    for row in rows:
        is_passed = int(bool(row.get("passed")))
        for bucket, key in (
            (by_dim, str(row.get("dimension") or "unknown")),
            (by_difficulty, str(row.get("difficulty") or "unknown")),
            (by_grader, str(row.get("grader_type") or "unknown")),
        ):
            bucket[key]["total"] += 1
            bucket[key]["passed"] += is_passed

    def with_rates(buckets: dict[str, dict[str, int]]) -> dict[str, dict[str, Any]]:
        return {
            k: {**v, "pass_rate": round(v["passed"] / v["total"], 4) if v["total"] else None}
            for k, v in sorted(buckets.items())
        }

    elapsed = [float(r.get("elapsed_sec") or 0.0) for r in rows]
    prompt_tokens = [int(r.get("prompt_tokens") or 0) for r in rows]
    completion_tokens = [int(r.get("completion_tokens") or 0) for r in rows]
    reasoning_tokens = [int(r.get("reasoning_tokens") or 0) for r in rows]
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(rate, 4) if total else None,
        "anchor_pass_rate": QWEN4_ANCHOR_PASS_RATE,
        "p0_floor_pass_rate": QWEN4_P0_FLOOR_PASS_RATE,
        "verdict": verdict,
        "http_ok_count": http_ok_count,
        "empty_content_count": empty_content_count,
        "think_tag_leak_count": think_tag_leak_count,
        "truncated_count": truncated_count,
        "dimensions": with_rates(by_dim),
        "difficulty_breakdown": with_rates(by_difficulty),
        "graders": with_rates(by_grader),
        "metrics": {
            "wall_sec": round(sum(elapsed), 2),
            "latency_sec_p50": round(percentile(elapsed, 50) or 0.0, 2),
            "latency_sec_p95": round(percentile(elapsed, 95) or 0.0, 2),
            "prompt_tokens_sum": sum(prompt_tokens),
            "completion_tokens_sum": sum(completion_tokens),
            "reasoning_tokens_sum": sum(reasoning_tokens),
            "avg_completion_tokens": round(statistics.mean(completion_tokens), 2) if completion_tokens else 0.0,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="BW1100 HCU vLLM Qwen4-35B-A3B 500-Question Intelligence Gate Runner")
    parser.add_argument("--host", default="127.0.0.1", help="Router/worker host")
    parser.add_argument("--port", type=int, default=30010, help="Router/worker port (default 30010; merged pool 8000)")
    parser.add_argument("--base-url", default="", help="Optional full base URL override")
    parser.add_argument("--model", default="Qwen4-35B-A3B")
    parser.add_argument("--slug", default="qwen4-tp2ep2-w8a8")
    parser.add_argument("--out-dir", default="./intel_500_results")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--enable-thinking", action="store_true", default=True, help="Keep Qwen4 thinking enabled (default True)")
    parser.add_argument("--disable-thinking", action="store_true", help="Explicitly test non-thinking mode")
    parser.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default 0.0 deterministic; overridden by --official-sampling)")
    parser.add_argument("--official-sampling", action="store_true", help="Use Qwen4 dual-mode sampling (thinking: 1.0/0.95/20; non-thinking: 0.7/0.80/20/presence_penalty=1.5)")
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout-sec", type=float, default=600.0)
    parser.add_argument("--limit", type=int, default=0, help="Optional cap for smoke testing (0 = full 500)")
    parser.add_argument("--baseline-summary", default="", help="Optional baseline summary.json for delta check")
    args = parser.parse_args()

    scheme = "http"
    base_url = args.base_url.strip().rstrip("/") if args.base_url.strip() else f"{scheme}://{args.host}:{args.port}"
    chat_url = base_url + "/v1/chat/completions"
    thinking_on = not args.disable_thinking

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    auth_val = os.environ.get(args.api_key_env, "").strip() or "EMPTY"

    planned = load_planned(base_url, args.model, args.max_tokens, args.timeout_sec)
    digest = bank_digest(planned)
    checkpoint_path = out_dir / f"{args.slug}.progress.jsonl"
    done = load_checkpoints(checkpoint_path)

    pending = [req for req in planned if str(req.extra.get("case_id") or req.req_id) not in done]
    if args.limit > 0:
        pending = pending[: max(args.limit - len(done), 0)]

    print(
        f"[{args.slug}] endpoint={base_url} model={args.model} thinking={thinking_on} "
        f"resume={len(done)} to_run={len(pending)} concurrency={args.concurrency}",
        flush=True,
    )

    headers = {"Authorization": f"Bearer {auth_val}", "Content-Type": "application/json"}
    timeout = httpx.Timeout(connect=15.0, read=args.timeout_sec, write=60.0, pool=60.0)
    limits = httpx.Limits(max_connections=max(args.concurrency * 2, 4), max_keepalive_connections=args.concurrency)
    ckpt_lock = threading.Lock()
    scorer_lock = threading.Lock()
    scorer = IntelSandboxScorer(code_timeout_sec=5.0)

    with httpx.Client(timeout=timeout, limits=limits, trust_env=False) as client:

        def _process_one(req: Any) -> dict[str, Any]:
            extra = req.extra
            case_id = str(extra.get("case_id") or req.req_id)
            payload = dict(req.payload)
            payload["model"] = args.model
            payload["max_tokens"] = args.max_tokens
            if args.official_sampling:
                if thinking_on:
                    payload.update({"temperature": 1.0, "top_p": 0.95, "top_k": 20, "presence_penalty": 0.0})
                else:
                    payload.update({"temperature": 0.7, "top_p": 0.80, "top_k": 20, "presence_penalty": 1.5})
            else:
                payload["temperature"] = args.temperature
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            payload["seed"] = args.seed
            payload["chat_template_kwargs"] = {"enable_thinking": thinking_on}

            started = time.monotonic()
            result = call_with_retry(client, chat_url, payload, headers)
            elapsed = time.monotonic() - started
            record = build_scoring_record(req, result)
            with scorer_lock:
                scored = scorer.score_intel_records([record], source_sha256=digest, suffix=f"{args.model}:{case_id}")
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
            row = {
                "case_id": case_id,
                "dimension": str(extra.get("dimension") or ""),
                "category": str(extra.get("category") or ""),
                "difficulty": str(extra.get("difficulty") or ""),
                "grader_type": str(extra.get("grader_type") or ""),
                "passed": int(scored.get("passed_count") or 0),
                "http_ok": int(scored.get("http_ok_count") or 0),
                "empty_content": int(scored.get("empty_content_count") or 0),
                "think_tag_leak": int(scored.get("think_tag_leak_count") or 0),
                "truncated": int(scored.get("truncated_count") or 0),
                "http_status": int(result.get("status") or 0),
                "finish_reason": str(result.get("finish_reason") or ""),
                "elapsed_sec": round(elapsed, 3),
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "reasoning_tokens": int(details.get("reasoning_tokens") or 0),
            }
            append_checkpoint(checkpoint_path, row, ckpt_lock)
            return row

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(args.concurrency, 1)) as pool:
            futures = [pool.submit(_process_one, req) for req in pending]
            for idx, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
                row = fut.result()
                done[row["case_id"]] = row
                if idx % 10 == 0 or idx == len(futures):
                    cur_pass = sum(int(bool(v.get("passed"))) for v in done.values())
                    print(f"[{args.slug}] {len(done)} scored (passed={cur_pass}) last={row['case_id']}", flush=True)

    ordered_rows = [
        done[str(req.extra.get("case_id") or req.req_id)]
        for req in planned
        if str(req.extra.get("case_id") or req.req_id) in done
    ]
    summary = aggregate(ordered_rows)
    cur_rate = float(summary.get("pass_rate") or 0.0)
    base_rate = QWEN4_ANCHOR_PASS_RATE
    if args.baseline_summary:
        base_doc = json.loads(Path(args.baseline_summary).read_text(encoding="utf-8"))
        base_models = base_doc.get("models") or {}
        base_entry = next(iter(base_models.values())) if base_models else base_doc
        base_rate = float(base_entry.get("pass_rate") or QWEN4_ANCHOR_PASS_RATE)

    delta = round(cur_rate - base_rate, 4)
    gate_ok = (
        cur_rate >= QWEN4_P0_FLOOR_PASS_RATE
        and delta >= -0.012
        and summary["think_tag_leak_count"] == 0
        and summary["empty_content_count"] == 0
    )
    summary["anti_degradation_gate"] = {
        "anchor_or_baseline_rate": base_rate,
        "challenger_pass_rate": cur_rate,
        "delta": delta,
        "p0_floor_rate": QWEN4_P0_FLOOR_PASS_RATE,
        "passed": gate_ok,
    }

    report_doc = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "question_bank": "builtin_intelligence_500",
        "question_count": len(ordered_rows),
        "scorer_version": SCORER_VERSION,
        "models": {args.slug: summary},
    }
    (out_dir / "summary.json").write_text(json.dumps(report_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    eff_temp = (1.0 if thinking_on else 0.7) if args.official_sampling else args.temperature
    md_lines = [
        f"# BW1100 HCU vLLM 500 题智力防降智门禁报告 (`{args.slug}`)",
        "",
        f"- 端点：`{base_url}` | 模型：`{args.model}` | `enable_thinking={thinking_on}` | `temperature={eff_temp}` | `max_tokens={args.max_tokens}`",
        f"- 完成题数：`{summary['total']}/{QUESTION_COUNT}` | 通过：`{summary['passed']}` (`{cur_rate * 100:.1f}%`) | 判定：`{summary['verdict']}`",
        f"- 标签泄漏：`{summary['think_tag_leak_count']}` | 空回答：`{summary['empty_content_count']}` | 截断：`{summary['truncated_count']}`",
        f"- 防退化门禁：`Δ = {delta * 100:+.2f}%` (底线 `{QWEN4_P0_FLOOR_PASS_RATE * 100:.1f}%`) -> **{'PASS' if gate_ok else 'FAIL'}**",
    ]
    (out_dir / "report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"[{args.slug}] saved {out_dir / 'summary.json'} and {out_dir / 'report.md'} (pass_rate={cur_rate:.4f}, gate_ok={gate_ok})", flush=True)
    return 0 if gate_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
