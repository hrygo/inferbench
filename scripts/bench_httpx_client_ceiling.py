#!/usr/bin/env python3
"""Repeatable httpx2 Client Throughput Ceiling & worker_processes Scaling Benchmark (Issue #25).

Runs a deterministic local SSE server with a fixed token timetable (TTFT + TPOT),
sweeps `worker_processes=1,2,4,8` in ping-pong order across concurrency tiers after
warmup, and records:
  - Client RPS, ok_count, error_count, server_requests_received
  - TTFT / TPOT p50, p95, p99
  - Client CPU usage, max RSS (MB), and asyncio event-loop lag (p50/p95/max)
  - Scaling plateau & CPU-based worker_processes recommendation
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlunsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from inferbench.adapters.loadgen.client_scaling import (  # noqa: E402
    analyze_scaling_plateau,
    build_ping_pong_schedule,
    recommend_client_execution_plan,
)
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen  # noqa: E402
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES  # noqa: E402
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec  # noqa: E402


class FixedTimetableSSEServer:
    """Deterministic local SSE server with exact TTFT/TPOT timetable and request counter."""

    def __init__(self, *, ttft_ms: float = 10.0, tpot_ms: float = 2.0, tokens: int = 8) -> None:
        self.ttft_sec = max(0.0, ttft_ms / 1000.0)
        self.tpot_sec = max(0.0, tpot_ms / 1000.0)
        self.tokens = max(2, int(tokens))
        self._lock = threading.Lock()
        self.requests_received = 0
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 0:
                    self.rfile.read(length)
                with parent._lock:
                    parent.requests_received += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                if parent.ttft_sec > 0:
                    time.sleep(parent.ttft_sec)
                for idx in range(parent.tokens):
                    if idx > 0 and parent.tpot_sec > 0:
                        time.sleep(parent.tpot_sec)
                    chunk: dict[str, Any] = {
                        "choices": [
                            {
                                "delta": {"content": f"t{idx} "},
                                "finish_reason": "stop" if idx == parent.tokens - 1 else None,
                            }
                        ]
                    }
                    if idx == parent.tokens - 1:
                        chunk["usage"] = {"prompt_tokens": 32, "completion_tokens": parent.tokens}
                    line = f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    self.wfile.write(line)
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self.base_url = urlunsplit(("http", f"127.0.0.1:{self.port}", "", "", ""))
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def reset_counter(self) -> int:
        with self._lock:
            prev = self.requests_received
            self.requests_received = 0
            return prev

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _total_cpu_time_sec() -> float:
    self_ru = resource.getrusage(resource.RUSAGE_SELF)
    child_ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return float(self_ru.ru_utime + self_ru.ru_stime + child_ru.ru_utime + child_ru.ru_stime)


def _rss_mb(who: int = resource.RUSAGE_SELF) -> float:
    rss = int(resource.getrusage(who).ru_maxrss)
    return round((rss / (1024 * 1024)) if sys.platform == "darwin" else (rss / 1024.0), 2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InferBench httpx2 Client Throughput Ceiling Benchmark (Issue #25)")
    parser.add_argument("--worker-processes", default="1,2,4,8", help="Comma-separated worker process counts")
    parser.add_argument("--concurrencies", default="16,64,128", help="Comma-separated concurrency tiers")
    parser.add_argument("--repeats", type=int, default=2, help="Ping-pong repeat count (default 2)")
    parser.add_argument("--requests-per-point", type=int, default=200, help="Requests per measurement point")
    parser.add_argument("--ttft-ms", type=float, default=10.0, help="Server fixed TTFT delay (ms)")
    parser.add_argument("--tpot-ms", type=float, default=2.0, help="Server fixed TPOT delay (ms)")
    parser.add_argument("--tokens", type=int, default=8, help="Server fixed tokens per request")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional JSON report path")
    args = parser.parse_args(argv)

    workers_list = [int(x.strip()) for x in args.worker_processes.split(",") if x.strip()]
    conc_list = [int(x.strip()) for x in args.concurrencies.split(",") if x.strip()]
    schedule = build_ping_pong_schedule(workers_list, repeats=args.repeats)

    server = FixedTimetableSSEServer(ttft_ms=args.ttft_ms, tpot_ms=args.tpot_ms, tokens=args.tokens)
    points: list[dict[str, Any]] = []
    try:
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with tempfile.TemporaryDirectory(prefix="inferbench-ceiling-") as td:
            work_dir = Path(td)
            for conc in conc_list:
                # Warmup
                warm_spec = StageSpec(
                    seq_no=0,
                    stage_name="warmup",
                    node_id="local",
                    profile="throughput_sweep",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    model="timetable-mock",
                    target_urls=(server.base_url,),
                    concurrency=min(conc, 8),
                    num_requests=min(16, args.requests_per_point),
                    max_tokens=args.tokens,
                    extra_params={"worker_processes": 1, "warmup_requests": 0},
                )
                engine.run(warm_spec, work_dir=work_dir, job_id=f"warm_{conc}")

                for run_idx, wp in enumerate(schedule):
                    server.reset_counter()
                    cpu_t0 = _total_cpu_time_sec()
                    wall_t0 = time.monotonic()
                    spec = StageSpec(
                        seq_no=run_idx + 1,
                        stage_name=f"c{conc}_w{wp}_r{run_idx}",
                        node_id="local",
                        profile="throughput_sweep",
                        load_mode=LoadMode.REMOTE,
                        engine=LoadGenEngine.HTTPX,
                        model="timetable-mock",
                        target_urls=(server.base_url,),
                        concurrency=conc,
                        num_requests=args.requests_per_point,
                        max_tokens=args.tokens,
                        extra_params={"worker_processes": wp, "warmup_requests": 0, "measure_event_loop_lag": True},
                    )
                    res = engine.run(spec, work_dir=work_dir, job_id=f"c{conc}_w{wp}_{run_idx}")
                    wall = max(0.001, time.monotonic() - wall_t0)
                    cpu_used = max(0.0, _total_cpu_time_sec() - cpu_t0)
                    srv_count = server.reset_counter()
                    norm = res.normalized
                    lag = norm.extra.get("event_loop_lag") if isinstance(norm.extra.get("event_loop_lag"), dict) else {}
                    points.append(
                        {
                            "concurrency": conc,
                            "worker_processes": wp,
                            "repeat_idx": run_idx,
                            "transport": norm.extra.get("transport", ""),
                            "wall_sec": round(wall, 3),
                            "rps": round(norm.ok_count / wall, 3),
                            "ok_count": norm.ok_count,
                            "error_count": norm.error_count,
                            "server_requests_received": srv_count,
                            "ttft_p50_ms": norm.ttft_p50_ms,
                            "ttft_p95_ms": norm.ttft_p95_ms,
                            "ttft_p99_ms": norm.ttft_p99_ms,
                            "tpot_p50_ms": norm.tpot_p50_ms,
                            "tpot_p95_ms": norm.tpot_p95_ms,
                            "tpot_p99_ms": norm.tpot_p99_ms,
                            "client_cpu_pct": round((cpu_used / wall) * 100.0, 1),
                            "client_rss_mb": _rss_mb(resource.RUSAGE_SELF),
                            "children_rss_mb": _rss_mb(resource.RUSAGE_CHILDREN),
                            "event_loop_lag_p50_ms": float(lag.get("lag_p50_ms", 0.0)),
                            "event_loop_lag_p95_ms": float(lag.get("lag_p95_ms", 0.0)),
                            "event_loop_lag_max_ms": float(lag.get("lag_max_ms", 0.0)),
                        }
                    )
    finally:
        server.close()

    plateau = analyze_scaling_plateau(points)
    report = {
        "schema": "inferbench.client_ceiling.v1",
        "cpu_count": os.cpu_count() or 1,
        "timetable": {"ttft_ms": args.ttft_ms, "tpot_ms": args.tpot_ms, "tokens": args.tokens},
        "ping_pong_schedule": schedule,
        "points": points,
        "plateau_analysis": plateau,
        "recommended_rules": [
            recommend_client_execution_plan(concurrency=c) for c in conc_list
        ],
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
