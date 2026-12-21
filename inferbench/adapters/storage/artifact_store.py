"""Immutable artifact store writing .jsonl.gz traces & telemetry with raw-body guard."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Iterable

from inferbench.domain.models import RequestTraceRecord, TelemetrySample
from inferbench.domain.policies import assert_no_raw_prompt_body


class LocalArtifactStore:
    """Stores immutable run artifacts under <root>/<experiment_id>/<run_id>/."""

    def __init__(self, root_dir: Path | str) -> None:
        self._root = Path(root_dir)
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root

    def init_run_dir(self, experiment_id: str, run_id: str) -> Path:
        run_dir = (self._root / experiment_id / run_id).resolve()
        if not run_dir.is_relative_to(self._root.resolve()):
            raise ValueError("Invalid experiment_id or run_id path traversal")
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir

    def write_json(self, run_dir: Path, relative_name: str, payload: dict[str, Any]) -> Path:
        target = self._safe_child(run_dir, relative_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return target

    def append_request_traces(self, run_dir: Path, records: Iterable[RequestTraceRecord]) -> Path:
        target = self._safe_child(run_dir, "requests.jsonl.gz")
        with gzip.open(target, "at", encoding="utf-8") as fh:
            for rec in records:
                row = rec.to_dict()
                assert_no_raw_prompt_body(row)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return target

    def append_telemetry(self, run_dir: Path, samples: Iterable[TelemetrySample]) -> Path:
        target = self._safe_child(run_dir, "telemetry.jsonl.gz")
        with gzip.open(target, "at", encoding="utf-8") as fh:
            for sample in samples:
                fh.write(json.dumps(sample.to_dict(), ensure_ascii=False) + "\n")
        return target

    def read_telemetry_series(self, run_dir: Path, *, limit: int = 180) -> list[dict[str, Any]]:
        """Read telemetry.jsonl.gz and evenly downsample to at most `limit` points."""
        target = self._safe_child(run_dir, "telemetry.jsonl.gz")
        if not target.is_file():
            return []
        rows: list[dict[str, Any]] = []
        cap = max(10, int(limit))
        try:
            with gzip.open(target, "rt", encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            rows.append(obj)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        if not rows:
            return []
        if len(rows) > cap:
            step = (len(rows) - 1) / (cap - 1)
            rows = [rows[int(round(i * step))] for i in range(cap)]
        t0 = rows[0].get("ts_ns")
        out: list[dict[str, Any]] = []
        for idx, r in enumerate(rows):
            elapsed = (
                round(max(0.0, (int(r["ts_ns"]) - int(t0)) / 1e9), 1)
                if t0 is not None and r.get("ts_ns") is not None
                else float(idx)
            )
            out.append(
                {
                    "elapsed_sec": elapsed,
                    "ts_ns": r.get("ts_ns"),
                    "hbm_peak_pct": r.get("hbm_peak_pct"),
                    "host_ram_pct": r.get("host_ram_pct"),
                    "host_cpu_pct": r.get("host_cpu_pct"),
                    "engine_cache_hit_rate": r.get("engine_cache_hit_rate"),
                    "engine_retracted_total": r.get("engine_retracted_total"),
                }
            )
        return out

    def write_raw_bytes(self, run_dir: Path, relative_name: str, data: bytes) -> Path:
        target = self._safe_child(run_dir, relative_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def list_run_files(self, run_dir: Path) -> list[Path]:
        if not run_dir.is_dir():
            return []
        return sorted(p for p in run_dir.rglob("*") if p.is_file())

    @staticmethod
    def _safe_child(run_dir: Path, relative_name: str) -> Path:
        base = run_dir.resolve()
        target = (base / relative_name).resolve()
        if not target.is_relative_to(base):
            raise ValueError(f"Path traversal blocked: {relative_name}")
        return target
