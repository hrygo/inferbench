"""Thread-safe LiveRunTracker storing active stage progress & downsampled telemetry series."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Sequence

from inferbench.domain.models import StageSpec


class LiveRunTracker:
    """In-memory bounded tracker for real-time observability across 24h runs."""

    def __init__(self, *, max_runs: int = 32, max_points: int = 180) -> None:
        self._max_runs = max(4, int(max_runs))
        self._max_points = max(20, int(max_points))
        self._lock = threading.Lock()
        self._runs: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def init_run(
        self,
        run_id: str,
        experiment_id: str,
        stages: Sequence[StageSpec],
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._runs[run_id] = {
                "run_id": run_id,
                "experiment_id": experiment_id,
                "status": "RUNNING",
                "started_monotonic": now,
                "active_seq_no": None,
                "active_stage_name": "",
                "progress": {},
                "stages": [
                    {
                        "seq_no": s.seq_no,
                        "stage_name": s.stage_name,
                        "status": "PENDING",
                        "gate_verdict": "",
                        "attempt": 0,
                    }
                    for s in stages
                ],
                "telemetry": [],
                "telemetry_stride": 1,
                "telemetry_seen": 0,
                "updated_at_epoch": time.time(),
            }
            self._runs.move_to_end(run_id)
            while len(self._runs) > self._max_runs:
                self._runs.popitem(last=False)

    def mark_stage_running(
        self,
        run_id: str,
        seq_no: int,
        stage_name: str,
        attempt: int = 0,
    ) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            rec["active_seq_no"] = seq_no
            rec["active_stage_name"] = stage_name
            rec["updated_at_epoch"] = time.time()
            for st in rec["stages"]:
                if st["seq_no"] == seq_no:
                    st["status"] = "RUNNING"
                    st["attempt"] = attempt
                    break

    def update_stage_progress(
        self,
        run_id: str,
        seq_no: int,
        progress: dict[str, Any],
    ) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            rec["active_seq_no"] = seq_no
            rec["progress"] = dict(progress)
            rec["updated_at_epoch"] = time.time()

    def record_telemetry(self, run_id: str, sample: dict[str, Any]) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            seen = rec["telemetry_seen"] + 1
            rec["telemetry_seen"] = seen
            stride = rec["telemetry_stride"]
            if (seen - 1) % stride != 0:
                return
            series: list[dict[str, Any]] = rec["telemetry"]
            series.append(
                {
                    "elapsed_sec": round(time.monotonic() - rec["started_monotonic"], 1),
                    "ts_ns": sample.get("ts_ns"),
                    "hbm_peak_pct": sample.get("hbm_peak_pct"),
                    "host_ram_pct": sample.get("host_ram_pct"),
                    "host_cpu_pct": sample.get("host_cpu_pct"),
                    "engine_cache_hit_rate": sample.get("engine_cache_hit_rate"),
                    "engine_retracted_total": sample.get("engine_retracted_total"),
                    "ttft_p95_ms": rec["progress"].get("ttft_p95_ms"),
                    "current_tps": rec["progress"].get("current_tps"),
                }
            )
            if len(series) > self._max_points:
                # Stride compaction preserves start-to-current timeline over 24h runs
                rec["telemetry"] = series[::2]
                rec["telemetry_stride"] = stride * 2
            rec["updated_at_epoch"] = time.time()

    def mark_stage_finished(
        self,
        run_id: str,
        seq_no: int,
        status: str,
        verdict: str = "",
        metrics: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            rec["updated_at_epoch"] = time.time()
            for st in rec["stages"]:
                if st["seq_no"] == seq_no:
                    st["status"] = status
                    st["gate_verdict"] = verdict
                    if metrics:
                        st["ttft_p95_ms"] = metrics.get("ttft_p95_ms")
                        st["tpot_p95_ms"] = metrics.get("tpot_p95_ms")
                        st["agg_output_tps"] = metrics.get("agg_output_tps")
                    break

    def finish_run(self, run_id: str, status: str) -> None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return
            rec["status"] = status
            rec["updated_at_epoch"] = time.time()

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return None
            return {
                "run_id": rec["run_id"],
                "experiment_id": rec["experiment_id"],
                "status": rec["status"],
                "elapsed_sec": round(time.monotonic() - rec["started_monotonic"], 1),
                "active_seq_no": rec["active_seq_no"],
                "active_stage_name": rec["active_stage_name"],
                "progress": dict(rec["progress"]),
                "stages": [dict(s) for s in rec["stages"]],
                "telemetry_points": len(rec["telemetry"]),
                "updated_at_epoch": rec["updated_at_epoch"],
            }

    def telemetry_series(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rec = self._runs.get(run_id)
            if rec is None:
                return []
            return [dict(pt) for pt in rec["telemetry"]]
