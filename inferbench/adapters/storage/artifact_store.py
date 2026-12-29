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

    def read_telemetry(self, run_dir: Path) -> list[TelemetrySample]:
        target = self._safe_child(run_dir, "telemetry.jsonl.gz")
        if not target.is_file():
            return []
        samples: list[TelemetrySample] = []
        with gzip.open(target, "rt", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    samples.append(TelemetrySample.from_dict(payload))
        return samples

    def read_sampled_request_traces(
        self, run_dir: Path, *, max_per_stage: int = 2000, max_bytes: int = 131072
    ) -> dict[str, list[dict[str, float]]]:
        """Read bounded per-request latency samples grouped by stage for offline CI fallback."""
        target = self._safe_child(run_dir, "requests.jsonl.gz")
        if not target.is_file():
            return {}
        out: dict[str, list[dict[str, float]]] = {}
        bytes_read = 0
        try:
            with gzip.open(target, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    bytes_read += len(line)
                    if bytes_read > max_bytes:
                        break
                    raw = line.strip()
                    if not raw:
                        continue
                    row = json.loads(raw)
                    if not isinstance(row, dict) or row.get("error_code"):
                        continue
                    stage = str(row.get("stage_name") or row.get("stage") or "default")
                    bucket = out.setdefault(stage, [])
                    if len(bucket) >= max_per_stage:
                        continue
                    sample: dict[str, float] = {}
                    for k in ("ttft_ms", "tpot_ms", "output_tokens", "completion_tokens"):
                        val = row.get(k)
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            sample[k] = float(val)
                    if sample:
                        bucket.append(sample)
        except Exception:
            return out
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
