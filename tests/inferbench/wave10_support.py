"""Shared fake transport and load-generator helpers for wave10 closed-loop tests."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from inferbench.domain.models import (
    LoadGenEngine,
    LoadMode,
    Node,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
)
from inferbench.ports.loadgen import LoadGenExecutionResult


class _TripTransport:
    """Fake transport that triggers HBM >= 95% on the second metrics poll when trip_hbm=True."""

    def __init__(self, *, trip_hbm: bool = True, trip_retracted: bool = False) -> None:
        self.calls = 0
        self.trip_hbm = trip_hbm
        self.trip_retracted = trip_retracted

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True}

    def capabilities(self, node: Node) -> Any:
        raise NotImplementedError

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.calls += 1
        hbm = 96.5 if (self.trip_hbm and self.calls >= 2) else 72.0
        retracted = 2 if (self.trip_retracted and self.calls >= 2) else 0
        return TelemetrySample(
            ts_ns=1700000000_000_000_000 + self.calls * 1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=hbm,
            engine_retracted_total=retracted,
        )

    def collect_preflight(self, node: Node) -> bytes:
        return b""

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def start_local_bench(self, node: Node, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"ok": True, "job_id": job_id}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {
            "status": "completed",
            "result": {
                "model": "DeepSeek-V4-Flash",
                "concurrency": 2,
                "total_requests": 2,
                "ok_count": 2,
                "error_count": 0,
                "wall_sec": 1.0,
                "ttft_p95_ms": 120.0,
                "tpot_p95_ms": 18.0,
                "agg_output_tps": 95.0,
                "hbm_peak_pct": 70.0,
            },
            "traces": [
                {
                    "req_id": "loc_1",
                    "ts_start_ns": 100,
                    "ts_end_ns": 200,
                    "template_id": "ab_0",
                    "prompt_sha256": "abc",
                    "prompt_tokens": 512,
                    "completion_tokens": 64,
                    "ttft_ms": 110.0,
                    "tpot_ms": 16.0,
                    "e2e_ms": 500.0,
                    "http_status": 200,
                    "finish_reason": "stop",
                }
            ],
        }

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        return True


class _BlockingLoadGen:
    """Fake loadgen that blocks until stop() is called by the 1Hz live safety gate."""

    def __init__(self, *, max_wait_sec: float = 3.0, ok_on_timeout: bool = False) -> None:
        self.stop_event = threading.Event()
        self.stopped_job_ids: list[str] = []
        self.max_wait_sec = max_wait_sec
        self.ok_on_timeout = ok_on_timeout

    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def stop(self, job_id: str) -> bool:
        self.stopped_job_ids.append(job_id)
        self.stop_event.set()
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        stopped = self.stop_event.wait(timeout=self.max_wait_sec)
        ok = (not stopped) and self.ok_on_timeout
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.REMOTE,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=1,
                ok_count=1 if ok else 0,
                error_count=0 if ok else 1,
                wall_sec=0.2,
            ),
            traces=(),
        )
