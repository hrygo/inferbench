"""Thread-safe ephemeral active-run tracker (time-series SSOT lives in TelemetryStorePort)."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

from inferbench.domain.models import StageSpec


class LiveRunTracker:
    """Tracks ephemeral execution state of active runs for fast mission-control snapshots."""

    def __init__(self, *, max_runs: int = 32) -> None:
        self._max_runs = max(4, int(max_runs))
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
                "latest_telemetry": {},
                "stages": [
                    {
                        "seq_no": s.seq_no,
                        "stage_name": s.stage_name,
                        "status": "PENDING",
                        "gate_verdict": "",
                        "attempt": 0,
                        **(
                            {"atom_id": str((s.extra_params or {}).get("atom_id"))}
                            if (s.extra_params or {}).get("atom_id")
                            else {}
                        ),
                    }
                    for s in stages
                ],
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
            rec["progress"] = {}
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
            rec["latest_telemetry"] = {
                "ts_ns": sample.get("ts_ns"),
                "node_id": sample.get("node_id"),
                "hbm_peak_pct": sample.get("hbm_peak_pct"),
                "card_util_avg_pct": sample.get("card_util_avg_pct"),
                "card_util_imbalance_pct": sample.get("card_util_imbalance_pct"),
                "card_temp_max_c": sample.get("card_temp_max_c"),
                "card_power_total_w": sample.get("card_power_total_w"),
                "host_ram_pct": sample.get("host_ram_pct"),
                "cpu_util_pct": sample.get("cpu_util_pct"),
                "engine_kv_cache_usage_pct": sample.get("engine_kv_cache_usage_pct"),
                "engine_cache_hit_rate": sample.get("engine_cache_hit_rate"),
                "engine_running_requests": sample.get("engine_running_requests"),
                "engine_queue_depth": sample.get("engine_queue_depth"),
                "engine_retracted_total": sample.get("engine_retracted_total"),
            }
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
                "latest_telemetry": dict(rec["latest_telemetry"]),
                "stages": [dict(s) for s in rec["stages"]],
                "updated_at_epoch": rec["updated_at_epoch"],
            }
