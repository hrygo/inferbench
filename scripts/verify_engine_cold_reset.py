#!/usr/bin/env python3
"""Standalone dedicated-replica same-prefix cold-reset acceptance CLI (Issue #202).

Executes the 5-step single-prefix cold-reset + no-flush negative-control protocol
against ONE isolated engine replica without injecting synthetic traffic into normal
benchmark runs:

  1. Warm-up & confirm hot with deterministic prefix P (>= 2048 tokens)
  2. Invoke engine cache flush API (/flush_cache or /reset_prefix_cache)
  3. Replay 1 with exact same prefix P -> verify cold (hit_ratio <= cold_max_ratio)
  4. Replay 2 with exact same prefix P -> verify re-warmed (hit_ratio >= hot_min_ratio)
  5. No-flush negative control with exact same prefix P -> verify remains hot

Hit ratio is computed strictly from server-reported ``usage`` cached tokens
(``cached_tokens / prompt_tokens``); TTFT is never used as hit evidence.

Exit codes:
  0 - VERIFIED (same-prefix cold reset and negative control passed)
  2 - FAILED   (flush endpoint failed or residual prefix hit remained after flush)
  3 - UNVERIFIABLE when --strict is set (otherwise 0 with explicit UNVERIFIABLE verdict)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from inferbench.adapters.transport.cold_reset_probe import HttpColdResetProbe  # noqa: E402
from inferbench.adapters.transport.engine_cache_cleaner import HttpEngineCacheCleaner  # noqa: E402
from inferbench.application.cold_reset_acceptance import (  # noqa: E402
    DEFAULT_COLD_MAX_RATIO,
    DEFAULT_COLD_RESET_PREFIX_TOKENS,
    DEFAULT_HOT_MIN_RATIO,
    MIN_COLD_RESET_PREFIX_TOKENS,
    ColdResetAcceptanceConfig,
    ColdResetAcceptanceUseCase,
)
from inferbench.domain.cache_cleanup import ColdVerificationStatus  # noqa: E402


def _parse_headers(items: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw in items or []:
        if ":" not in raw:
            raise ValueError(f"Invalid --header {raw!r}; expected 'Key: Value'")
        key, val = raw.split(":", 1)
        k = key.strip()
        if not k:
            raise ValueError(f"Invalid empty header name in {raw!r}")
        headers[k] = val.strip()
    return headers


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify single-replica same-prefix KV/prefix cache cold reset and no-flush negative control.",
    )
    parser.add_argument(
        "--url",
        required=True,
        help="Single dedicated inference replica base endpoint origin (<scheme>://<host>:<port>).",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Model ID for /v1/chat/completions (auto-detected from /v1/models when omitted).",
    )
    parser.add_argument(
        "--engine",
        default="",
        choices=("", "sglang", "vllm", "mindie"),
        help="Optional engine hint (sglang | vllm | mindie).",
    )
    parser.add_argument(
        "--prefix-tokens",
        type=int,
        default=DEFAULT_COLD_RESET_PREFIX_TOKENS,
        help=f"Target synthetic prefix length in tokens (>= {MIN_COLD_RESET_PREFIX_TOKENS}, default {DEFAULT_COLD_RESET_PREFIX_TOKENS}).",
    )
    parser.add_argument(
        "--min-prompt-tokens",
        type=int,
        default=MIN_COLD_RESET_PREFIX_TOKENS,
        help=f"Minimum server-tokenized prompt_tokens required (>= {MIN_COLD_RESET_PREFIX_TOKENS}).",
    )
    parser.add_argument(
        "--cold-max-ratio",
        type=float,
        default=DEFAULT_COLD_MAX_RATIO,
        help=f"Maximum allowed cached_tokens/prompt_tokens right after flush (default {DEFAULT_COLD_MAX_RATIO}).",
    )
    parser.add_argument(
        "--hot-min-ratio",
        type=float,
        default=DEFAULT_HOT_MIN_RATIO,
        help=f"Minimum required cached_tokens/prompt_tokens when warm (default {DEFAULT_HOT_MIN_RATIO}).",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=30.0,
        help="Per-request HTTP timeout in seconds (default 30.0).",
    )
    parser.add_argument(
        "--seed-tag",
        default="inferbench-issue202-cold-reset-v1",
        help="Deterministic seed tag for constructing the single reusable prefix P.",
    )
    parser.add_argument(
        "--stream-usage",
        action="store_true",
        help="Use SSE stream=true with stream_options.include_usage=true instead of non-streaming JSON.",
    )
    parser.add_argument(
        "--confirmed-single-rank-routing",
        action="store_true",
        help="Confirm deterministic single-rank routing when effective_dp_size > 1.",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        help="Extra HTTP header 'Key: Value' (repeatable; e.g. routing pin or bearer auth).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero (3) when verdict is UNVERIFIABLE in addition to FAILED (2).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        headers = _parse_headers(args.header)
        cfg = ColdResetAcceptanceConfig(
            target_url=args.url,
            model=args.model,
            engine_hint=args.engine,
            seed_tag=args.seed_tag,
            target_prefix_tokens=args.prefix_tokens,
            min_prompt_tokens=args.min_prompt_tokens,
            cold_max_ratio=args.cold_max_ratio,
            hot_min_ratio=args.hot_min_ratio,
            timeout_sec=args.timeout_sec,
            confirmed_single_rank_routing=args.confirmed_single_rank_routing,
            headers=headers,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    uc = ColdResetAcceptanceUseCase(
        cleaner=HttpEngineCacheCleaner(),
        probe=HttpColdResetProbe(stream_usage=args.stream_usage),
    )
    report = uc.execute(cfg)
    payload = report.to_dict()

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        meta = report.replica_metadata
        print(
            f"[cold-reset] verdict={report.verdict.value.upper()} reason={report.reason} "
            f"basis={report.verification_basis}"
        )
        print(
            f"[replica] url={meta.get('target_url')} engine={meta.get('engine')} "
            f"version={meta.get('engine_version')} model={meta.get('selected_model', '')} "
            f"dp_size={meta.get('effective_dp_size')} tiers={json.dumps(meta.get('cache_tiers', {}), ensure_ascii=False)}"
        )
        print(f"[prefix] sha256={report.prefix_sha256}")
        for step in report.steps:
            ratio_txt = f"{step.hit_ratio:.4f}" if step.hit_ratio is not None else "n/a"
            tok_txt = (
                f"{step.cached_tokens}/{step.prompt_tokens}"
                if step.cached_tokens is not None and step.prompt_tokens is not None
                else "n/a"
            )
            status_tag = "PASS" if step.passed else "FAIL"
            print(
                f"  step {step.step_no} ({step.step_name}): [{status_tag}] "
                f"cached={tok_txt} hit_ratio={ratio_txt} bound=({step.expected_bound}) "
                f"{step.note}".rstrip()
            )
        print(f"[detail] {report.detail}")

    if report.verdict == ColdVerificationStatus.FAILED:
        return 2
    if report.verdict == ColdVerificationStatus.UNVERIFIABLE and args.strict:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
