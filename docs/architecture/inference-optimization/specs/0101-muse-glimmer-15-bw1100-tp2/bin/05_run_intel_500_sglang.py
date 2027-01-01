#!/usr/bin/env python3
"""Run InferBench unified 500-question intelligence gate (`builtin_intelligence_500`) against BW1100 SGLang.

Adapted from `var/intel-bench-qwen4-muse-20261222-182403/run_bench.py` for Muse-Glimmer-1.5-30B (+ViT + DFlash-2):
  - Targets SGLang / sglang-router OpenAI endpoint (`--base-url`, default http://127.0.0.1:30010).
  - Uses SGLang native `chat_template_kwargs={"reasoning_effort": ...}` (low|medium|high|xhigh) and `max_tokens=4096`.
  - Zero hardcoded local credentials (reads optional Bearer token from `--api-key-env`, default `EMPTY`).
  - Supports concurrent workers (`--concurrency 1..8`) with thread-safe `fsync` `.progress.jsonl` resume.
  - Supports `--baseline-summary <summary.json>` to assert pass-rate delta `>= -0.004` (<= 2/500 questions drift).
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
        extra_params={
            "question_set": "full",
            "request_timeout_sec": timeout_sec,
        },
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
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"bad checkpoint line {lineno} in {path}: {exc}") from exc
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
                reason_piece = delta.get("reasoning_content")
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


def verdict_for(
    *,
    total: int,
    passed: int,
    http_ok_count: int,
    empty_content_count: int,
    think_tag_leak_count: int,
    truncated_count: int,
) -> str:
    policy = THRESHOLD_POLICIES[THRESHOLD_POLICY_VERSION]
    if total == 0 or http_ok_count == 0:
        return "INCONCLUSIVE"
    if http_ok_count < total or empty_content_count or think_tag_leak_count or truncated_count:
        return "FAIL"
    rate = passed / total
    if rate >= policy["pass_min_rate"]:
        return "PASS"
    if rate >= policy["equivalent_min_rate"]:
        return "EQUIVALENT"
    if rate >= policy["warn_min_rate"]:
        return "WARN"
    return "FAIL"


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    passed = sum(int(bool(r.get("passed"))) for r in rows)
    http_ok_count = sum(int(bool(r.get("http_ok"))) for r in rows)
    empty_content_count = sum(int(bool(r.get("empty_content"))) for r in rows)
    think_tag_leak_count = sum(int(bool(r.get("think_tag_leak"))) for r in rows)
    truncated_count = sum(int(bool(r.get("truncated"))) for r in rows)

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
            key: {
                **values,
                "pass_rate": round(values["passed"] / values["total"], 4) if values["total"] else None,
            }
            for key, values in sorted(buckets.items())
        }

    elapsed = [float(r.get("elapsed_sec") or 0.0) for r in rows]
    completion_tokens = [int(r.get("completion_tokens") or 0) for r in rows]
    reasoning_tokens = [int(r.get("reasoning_tokens") or 0) for r in rows]
    prompt_tokens = [int(r.get("prompt_tokens") or 0) for r in rows]
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else None,
        "verdict": verdict_for(
            total=total,
            passed=passed,
            http_ok_count=http_ok_count,
            empty_content_count=empty_content_count,
            think_tag_leak_count=think_tag_leak_count,
            truncated_count=truncated_count,
        ),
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


def fmt_pct(rate: Any) -> str:
    return "—" if rate is None else f"{float(rate) * 100:.1f}%"


def main() -> int:
    parser = argparse.ArgumentParser(description="BW1100 SGLang 500-Question Intelligence Gate Runner")
    parser.add_argument("--base-url", default="http://127.0.0.1:30010", help="SGLang router/worker URL")
    parser.add_argument("--model", default="Muse-Glimmer-1.5-30B")
    parser.add_argument("--slug", default="muse-tp2-mm")
    parser.add_argument("--out-dir", default="./intel_500_results")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--reasoning-effort", choices=["low", "medium", "high", "xhigh"], default="high")
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout-sec", type=float, default=600.0)
    parser.add_argument("--limit", type=int, default=0, help="Optional cap for smoke testing (0 = full 500)")
    parser.add_argument("--baseline-summary", default="", help="Optional baseline summary.json for delta >= -0.4%% gate")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    auth_val = os.environ.get(args.api_key_env, "").strip() or "EMPTY"
    chat_url = args.base_url.rstrip("/") + "/v1/chat/completions"

    planned = load_planned(args.base_url, args.model, args.max_tokens, args.timeout_sec)
    digest = bank_digest(planned)
    checkpoint_path = out_dir / f"{args.slug}.progress.jsonl"
    done = load_checkpoints(checkpoint_path)

    pending = [req for req in planned if str(req.extra.get("case_id") or req.req_id) not in done]
    if args.limit > 0:
        remaining_quota = max(args.limit - len(done), 0)
        pending = pending[:remaining_quota]

    print(
        f"[{args.slug}] endpoint={args.base_url} model={args.model} effort={args.reasoning_effort} "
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
            payload["temperature"] = 0.0
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            payload["seed"] = args.seed
            payload["chat_template_kwargs"] = {"reasoning_effort": args.reasoning_effort}

            started = time.monotonic()
            result = call_with_retry(client, chat_url, payload, headers)
            elapsed = time.monotonic() - started
            record = build_scoring_record(req, result)
            with scorer_lock:
                scored = scorer.score_intel_records(
                    [record],
                    source_sha256=digest,
                    suffix=f"{args.model}:{case_id}",
                )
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
                "tool_call_chunks": int(result.get("tool_call_chunks") or 0),
                "attempt_error": str(result.get("error") or "")[:200],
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
    summary["model"] = args.model
    summary["slug"] = args.slug
    summary["bank_sha256"] = digest
    summary["is_partial_smoke"] = len(ordered_rows) < QUESTION_COUNT

    parity_gate = {"checked": False, "passed": True}
    if args.baseline_summary:
        base_doc = json.loads(Path(args.baseline_summary).read_text(encoding="utf-8"))
        base_models = base_doc.get("models") or {}
        base_entry = next(iter(base_models.values())) if base_models else base_doc
        base_rate = float(base_entry.get("pass_rate") or 0.0)
        cur_rate = float(summary.get("pass_rate") or 0.0)
        delta = round(cur_rate - base_rate, 4)
        parity_gate = {
            "checked": True,
            "baseline_pass_rate": base_rate,
            "challenger_pass_rate": cur_rate,
            "delta": delta,
            "min_allowed_delta": -0.004,
            "passed": delta >= -0.004 and summary["think_tag_leak_count"] == 0 and summary["empty_content_count"] == 0,
        }
    summary["anti_degradation_gate"] = parity_gate

    report_doc = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "question_bank": "builtin_intelligence_500",
        "question_count": len(ordered_rows),
        "protocol": {
            "base_url": args.base_url,
            "reasoning_effort": args.reasoning_effort,
            "max_tokens": args.max_tokens,
            "temperature": 0.0,
            "seed": args.seed,
            "concurrency": args.concurrency,
        },
        "scorer_version": SCORER_VERSION,
        "threshold_policy_version": THRESHOLD_POLICY_VERSION,
        "models": {args.slug: summary},
    }
    (out_dir / "summary.json").write_text(
        json.dumps(report_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    md_lines = [
        f"# BW1100 SGLang 500 题智力防退化门禁报告 (`{args.slug}`)",
        "",
        f"- 端点：`{args.base_url}` | 模型：`{args.model}` | `reasoning_effort={args.reasoning_effort}` | `max_tokens={args.max_tokens}`",
        f"- 完成题数：`{summary['total']}/{QUESTION_COUNT}` | 通过：`{summary['passed']}` (`{fmt_pct(summary['pass_rate'])}`) | 判定：`{summary['verdict']}`",
        f"- 标签泄漏：`{summary['think_tag_leak_count']}` | 空回答：`{summary['empty_content_count']}` | 截断：`{summary['truncated_count']}`",
    ]
    if parity_gate["checked"]:
        md_lines.append(
            f"- 相对基线防退化门禁：`Δ = {parity_gate['delta'] * 100:+.2f}%` (允许底线 `-0.40%`) -> **{'PASS' if parity_gate['passed'] else 'FAIL'}**"
        )
    (out_dir / "report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"[{args.slug}] saved {out_dir / 'summary.json'} and {out_dir / 'report.md'}", flush=True)
    return 0 if parity_gate["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
