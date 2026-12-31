from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.resilience import (
    SoakCheckpointStore,
    StreamingTraceWriter,
    capture_process_resource_snapshot,
)
from inferbench.domain.models import StageSpec


def should_enable_soak_mode(spec: StageSpec, *, resolved_profile: str | None = None) -> bool:
    """Return True only when 24h soak checkpoints/rolling drift should be active."""
    extra = spec.extra_params if isinstance(spec.extra_params, dict) else {}
    dur = max(0.0, float(extra.get("duration_sec", 0.0) or 0.0))
    if dur <= 0:
        return False
    raw_flag = extra.get("enable_soak_checkpoint")
    if raw_flag is not None:
        if isinstance(raw_flag, bool):
            return raw_flag
        return str(raw_flag).strip().lower() in ("1", "true", "yes", "on")
    prof = str(resolved_profile or spec.profile or "").strip()
    return prof in ("soak_endurance", "soak")


def prepare_soak_artifacts(
    spec: StageSpec,
    *,
    resolved_profile: str,
    work_dir: Path,
    job_id: str,
) -> tuple[StreamingTraceWriter | None, SoakCheckpointStore | None, dict[str, Any] | None, list[Path]]:
    """Initialize streaming trace writer, checkpoint store, and resource baseline for soak stages."""
    if not should_enable_soak_mode(spec, resolved_profile=resolved_profile):
        return None, None, None, []
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or spec.stage_name))[:48]
    writer = StreamingTraceWriter(work_dir / f"soak_traces_{safe}.jsonl.gz")
    cp_raw = str(spec.extra_params.get("checkpoint_path") or "").strip()
    work_root = work_dir.resolve()
    if cp_raw:
        candidate = Path(cp_raw)
        if not candidate.is_absolute():
            candidate = work_dir / candidate
        cp_path = candidate.resolve()
        if cp_path == work_root or work_root not in cp_path.parents:
            raise ValueError("checkpoint_path must stay inside work_dir")
    else:
        cp_path = (work_dir / f"soak_checkpoint_{safe}.json").resolve()
    checkpoint_store = SoakCheckpointStore(cp_path)
    cp_extra_dirs: list[Path] = []
    res_before = capture_process_resource_snapshot(work_dir, extra_dirs=cp_extra_dirs)
    return writer, checkpoint_store, res_before, cp_extra_dirs


class SoakSessionState:
    """Thread-safe checkpoint loader/validator, watermark tracker, and throttled saver.

    Eliminates duplicate soak resume/checkpoint/watermark state machines between
    ``HttpxAsyncLoadGen._execute_httpx`` and ``HttpxAsyncLoadGen._execute_urllib``.
    """

    def __init__(
        self,
        *,
        spec: StageSpec,
        duration_sec: float,
        checkpoint_store: SoakCheckpointStore | None,
    ) -> None:
        extra = spec.extra_params
        self.spec = spec
        self.duration_sec = max(0.0, float(duration_sec))
        self.checkpoint_store = checkpoint_store
        self.resume_mode = str(extra.get("resume_mode", "fresh") or "fresh").strip().lower()
        self.checkpoint_every_requests = max(1, int(extra.get("checkpoint_every_requests", 25) or 25))
        self.checkpoint_every_sec = max(0.5, float(extra.get("checkpoint_every_sec", 15.0) or 15.0))

        self.start_seq = 0
        self.prior_elapsed_sec = 0.0
        self.prior_last_req_id = ""
        self.resumed_from_checkpoint = False
        self.checkpoint_mismatch = ""

        if self.duration_sec > 0 and checkpoint_store is not None:
            if self.resume_mode == "resume":
                prior_cp = checkpoint_store.load()
                if prior_cp is not None:
                    self._apply_prior_checkpoint(prior_cp)
            else:
                checkpoint_store.clear()

        self.already_completed = (
            self.resumed_from_checkpoint
            and self.duration_sec > 0
            and self.prior_elapsed_sec >= self.duration_sec
        )
        self.remaining_duration_sec = (
            max(0.0, self.duration_sec - self.prior_elapsed_sec)
            if self.resumed_from_checkpoint
            else self.duration_sec
        )

        self._watermark_lock = threading.Lock()
        self._completed_seqs: set[int] = set()
        self._next_seq = self.start_seq

        self._cp_lock = threading.Lock()
        self._saves = 0
        self._last_save_t = time.monotonic()
        self._last_save_count = 0
        self._last_req_id = self.prior_last_req_id

    def _apply_prior_checkpoint(self, prior_cp: dict[str, Any]) -> None:
        spec = self.spec
        extra = spec.extra_params
        cp_stage = str(prior_cp.get("stage_name") or "").strip()
        cp_profile = str(prior_cp.get("profile") or "").strip()
        if (cp_stage and cp_stage != spec.stage_name) or (cp_profile and cp_profile != spec.profile):
            self.checkpoint_mismatch = (
                f"checkpoint stage/profile ({cp_stage}/{cp_profile}) "
                f"does not match ({spec.stage_name}/{spec.profile})"
            )
            return
        expected_fields: dict[str, Any] = {
            "model": spec.model,
            "concurrency": int(spec.concurrency),
            "prompt_tokens": int(spec.prompt_tokens),
            "max_tokens": int(spec.max_tokens),
            "target_urls": sorted(str(u) for u in spec.target_urls),
            "duration_sec": round(self.duration_sec, 3),
            "request_rate": float(extra.get("request_rate", 0.0) or 0.0),
        }
        mismatched = [
            key
            for key, expected in expected_fields.items()
            if key in prior_cp and prior_cp[key] != expected
        ]
        if mismatched:
            self.checkpoint_mismatch = "checkpoint workload mismatch: " + ", ".join(sorted(mismatched))
            return
        self.start_seq = max(0, int(prior_cp.get("next_seq", 0) or 0))
        self.prior_elapsed_sec = max(0.0, float(prior_cp.get("elapsed_sec", 0.0) or 0.0))
        self.prior_last_req_id = str(prior_cp.get("last_req_id") or "")
        self.resumed_from_checkpoint = True

    def mark_seq_done(self, seq_no: int) -> None:
        """Advance the contiguous completion watermark as out-of-order requests finish."""
        with self._watermark_lock:
            self._completed_seqs.add(int(seq_no))
            while self._next_seq in self._completed_seqs:
                self._completed_seqs.discard(self._next_seq)
                self._next_seq += 1

    @property
    def next_seq(self) -> int:
        with self._watermark_lock:
            return self._next_seq

    def prepare_checkpoint_payload(
        self,
        *,
        acc: Any,
        force: bool = False,
        last_req_id: str = "",
    ) -> dict[str, Any] | None:
        """Return a checkpoint payload if due (or forced), otherwise None."""
        if self.duration_sec <= 0 or self.checkpoint_store is None or acc is None:
            return None
        now_cp = time.monotonic()
        with self._cp_lock:
            if last_req_id:
                self._last_req_id = last_req_id
            if not force:
                due_count = acc.count > 0 and (
                    acc.count - self._last_save_count
                ) >= self.checkpoint_every_requests
                due_time = (now_cp - self._last_save_t) >= self.checkpoint_every_sec
                if not (due_count or due_time):
                    return None
            elapsed_total = round(self.prior_elapsed_sec + max(0.0, now_cp - acc.t0), 2)
            payload = {
                "stage_name": self.spec.stage_name,
                "profile": self.spec.profile,
                "resume_mode": self.resume_mode,
                "next_seq": self.next_seq,
                "model": self.spec.model,
                "concurrency": int(self.spec.concurrency),
                "prompt_tokens": int(self.spec.prompt_tokens),
                "max_tokens": int(self.spec.max_tokens),
                "target_urls": sorted(str(u) for u in self.spec.target_urls),
                "duration_sec": round(self.duration_sec, 3),
                "request_rate": float(self.spec.extra_params.get("request_rate", 0.0) or 0.0),
                "elapsed_sec": elapsed_total,
                "completed_count": acc.count,
                "ok_count": acc.ok_count,
                "error_count": acc.error_count,
                "total_out_tokens": acc.total_out_tokens,
                "last_req_id": self._last_req_id,
            }
            self._saves += 1
            self._last_save_t = now_cp
            self._last_save_count = acc.count
            return payload

    def save_sync(self, *, acc: Any, force: bool = False, last_req_id: str = "") -> bool:
        """Synchronously save a checkpoint if due or forced."""
        payload = self.prepare_checkpoint_payload(acc=acc, force=force, last_req_id=last_req_id)
        if payload is None or self.checkpoint_store is None:
            return False
        self.checkpoint_store.save(payload)
        return True

    def build_meta(self) -> dict[str, Any] | None:
        """Build the standardized ``soak_checkpoint`` metadata dict."""
        if self.duration_sec <= 0 or self.checkpoint_store is None:
            return None
        out: dict[str, Any] = {
            "path": str(self.checkpoint_store.path),
            "resume_mode": self.resume_mode,
            "resumed": self.resumed_from_checkpoint,
            "already_completed": self.already_completed,
            "start_seq": self.start_seq,
            "next_seq": self.next_seq,
            "prior_elapsed_sec": round(self.prior_elapsed_sec, 2),
            "evidence_scope": "post_resume_segment" if self.resumed_from_checkpoint else "full",
            "saved_count": self._saves,
        }
        if self.checkpoint_mismatch:
            out["checkpoint_mismatch"] = self.checkpoint_mismatch
        return out
