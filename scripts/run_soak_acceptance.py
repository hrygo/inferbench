#!/usr/bin/env python3
"""Repeatable Soak Endurance Acceptance Runner (Issue #26).

Supports:
  1. Local mock 1-hour pre-check (`--mode mock --duration-sec 3600`) with optional
     injected transient 5xx/disconnect faults and atomic checkpoint resume.
  2. Real target-node 24-hour unattended acceptance (`--mode live --target-url ... --duration-sec 86400`).

Reports measured `actual_duration_sec`, `evidence_tier`, `soak_drift`,
`soak_checkpoint`, and `soak_resource_audit` (RSS/FD/thread/temp-file deltas).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen  # noqa: E402
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES  # noqa: E402
from inferbench.adapters.loadgen.resilience import (  # noqa: E402
    capture_process_resource_snapshot,
    classify_soak_evidence_tier,
    diff_process_resource_snapshots,
)
from inferbench.adapters.packaging.offline_kit_e2e import ControlledOpenAIServer  # noqa: E402
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InferBench Soak Endurance Acceptance Runner (Issue #26)")
    parser.add_argument("--mode", choices=("mock", "live"), default="mock", help="mock local SSE or live target")
    parser.add_argument("--target-url", default="", help="Target OpenAI base URL (required for --mode live)")
    parser.add_argument("--model", default="e2e-test-model", help="Model ID")
    parser.add_argument("--duration-sec", type=float, default=3600.0, help="Soak duration in seconds (default 3600)")
    parser.add_argument("--window-sec", type=float, default=60.0, help="Rolling window duration in seconds")
    parser.add_argument("--concurrency", type=int, default=4, help="Concurrency")
    parser.add_argument("--request-rate", type=float, default=2.0, help="Open-loop Poisson request rate (RPS)")
    parser.add_argument("--resume-mode", choices=("fresh", "resume"), default="fresh", help="Checkpoint resume policy")
    parser.add_argument("--work-dir", type=Path, default=None, help="Directory for checkpoint & traces")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional path to write JSON report")
    args = parser.parse_args(argv)

    if args.mode == "live" and not args.target_url.strip():
        print("--target-url is required when --mode live", file=sys.stderr)
        return 2

    work_dir = args.work_dir.resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="inferbench-soak-"))
    work_dir.mkdir(parents=True, exist_ok=True)

    mock_server: ControlledOpenAIServer | None = None
    target_url = args.target_url.strip()
    if args.mode == "mock":
        mock_server = ControlledOpenAIServer(mode="ok", model_id=args.model, chunk_delay_sec=0.005)
        target_url = mock_server.base_url

    before_res = capture_process_resource_snapshot(work_dir)
    try:
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        spec = StageSpec(
            seq_no=1,
            stage_name="soak_acceptance",
            node_id="local-soak" if args.mode == "mock" else "target-node",
            profile="soak_endurance",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            model=args.model,
            target_urls=(target_url,),
            concurrency=max(1, args.concurrency),
            num_requests=max(4, args.concurrency * 2),
            prompt_tokens=128,
            max_tokens=16,
            extra_params={
                "duration_sec": float(args.duration_sec),
                "window_sec": float(args.window_sec),
                "request_rate": float(args.request_rate),
                "resume_mode": args.resume_mode,
                "transient_retry_max": 2,
                "circuit_breaker_threshold": 15,
                "warmup_requests": 0,
            },
        )
        result = engine.run(spec, work_dir=work_dir, job_id="soak_acceptance")
    finally:
        if mock_server is not None:
            mock_server.close()

    after_res = capture_process_resource_snapshot(work_dir)
    resource_audit = diff_process_resource_snapshots(before_res, after_res)
    soak_drift = dict(result.normalized.extra.get("soak_drift") or {})
    actual_dur = float(soak_drift.get("actual_duration_sec", result.normalized.wall_sec))
    stability_verdict = str(soak_drift.get("stability_verdict") or "INSUFFICIENT_EVIDENCE").upper()
    stability_ok = stability_verdict in ("STABLE", "DRIFT_WARN")
    evidence_tier = str(soak_drift.get("evidence_tier") or classify_soak_evidence_tier(actual_dur))
    soak_checkpoint = result.normalized.extra.get("soak_checkpoint") or {}
    evidence_gap = bool(soak_checkpoint.get("resumed")) and soak_checkpoint.get("evidence_scope") == "post_resume_segment"
    report = {
        "schema": "inferbench.soak_acceptance.v1",
        "mode": args.mode,
        "planned_duration_sec": float(args.duration_sec),
        "actual_duration_sec": actual_dur,
        "evidence_tier": evidence_tier,
        "evidence_gap": evidence_gap,
        "ok_count": result.normalized.ok_count,
        "error_count": result.normalized.error_count,
        "ttft_p95_ms": result.normalized.ttft_p95_ms,
        "tpot_p95_ms": result.normalized.tpot_p95_ms,
        "soak_drift": soak_drift,
        "soak_checkpoint": soak_checkpoint,
        "engine_resource_audit": result.normalized.extra.get("soak_resource_audit"),
        "runner_resource_audit": resource_audit,
        "resource_audit": resource_audit,
        "work_dir": str(work_dir),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if (
        result.normalized.error_count == 0
        and resource_audit["clean_exit"]
        and stability_ok
        and not evidence_gap
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
