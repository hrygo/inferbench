"""Base adapter for external mature benchmark runners (evalscope, sglang, vllm)."""

from __future__ import annotations

import json
import math
import re
import shutil
import signal
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain, ToolAvailability
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, RequestTraceRecord, StageSpec
from inferbench.domain.policies import TTFT_HARD_TIMEOUT_MS
from inferbench.domain.steady_state import classify_sample_confidence
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.runner import CommandRunnerPort

_LOCAL_MODEL_PATH_PREFIXES: tuple[str, ...] = ("/", "~/", "./")
_MAX_OUT_DIR_ATTEMPTS = 1000
_TOKENIZER_MARKER_FILES: tuple[str, ...] = (
    "tokenizer_config.json",
    "tokenizer.json",
    "tokenizer.model",
    "vocab.json",
    "spiece.model",
    "sentencepiece.bpe.model",
)


def is_local_model_path(model: str) -> bool:
    """Return whether a model reference is a filesystem path instead of a repo id."""

    return str(model or "").strip().startswith(_LOCAL_MODEL_PATH_PREFIXES)


def local_model_tokenizer_dir(model: str) -> str:
    """Resolve a path-style model directory only when it visibly carries tokenizer files."""

    raw = str(model or "").strip()
    if not raw or not is_local_model_path(raw):
        return ""
    path = Path(raw).expanduser()
    if not path.is_dir():
        return ""
    if not any((path / name).is_file() for name in _TOKENIZER_MARKER_FILES):
        return ""
    return str(path.resolve())


class ExternalRunnerParseError(RuntimeError):
    """Raised when an external runner finishes but its output cannot be normalized."""


class ExternalRunnerUnavailableError(RuntimeError):
    """Raised when the pinned external benchmark tool cannot be started."""


def signal_name(returncode: int | None) -> str:
    """Return the POSIX signal name for a negative subprocess return code."""

    if returncode is None or returncode >= 0:
        return ""
    try:
        return signal.Signals(-returncode).name
    except ValueError:
        return f"SIG{-returncode}"


class BaseExternalRunnerAdapter(ABC):
    """Abstract base implementing LoadGenPort for external CLI benchmark tools."""

    SUPPORTED_PROFILES: frozenset[str] = frozenset(
        {
            "throughput_sweep",
            "sla_autotune",
            "multiturn_trace",
            "standard_bench",
            "smoke",
            "ab",
            "long_context",
            "prefix_ratio_matrix",
            "spec_decode_code_edit",
            "heavy_tail_replay",
            "poisson_burst_arrival",
            "rag_shared_knowledge_qa",
            "soak",
            "soak_endurance",
        }
    )

    def __init__(
        self,
        runner: CommandRunnerPort,
        *,
        toolchain: ExternalToolchain | None = None,
        default_timeout_sec: float = 3600.0,
    ) -> None:
        self._runner = runner
        self._toolchain = toolchain or ExternalToolchain.default()
        self._default_timeout = default_timeout_sec
        self._stop_lock = threading.Lock()
        self._stop_requested_jobs: set[str] = set()

    @property
    @abstractmethod
    def engine_name(self) -> LoadGenEngine: ...

    def supports(self, profile: str) -> bool:
        return profile in self.SUPPORTED_PROFILES

    def stop(self, job_id: str) -> bool:
        stop_fn = getattr(self._runner, "stop", None)
        if callable(stop_fn):
            stopped = bool(stop_fn(job_id))
            if stopped and job_id:
                with self._stop_lock:
                    self._stop_requested_jobs.add(job_id)
            return stopped
        return False

    def _was_stop_requested(self, job_id: str) -> bool:
        if not job_id:
            return False
        with self._stop_lock:
            return job_id in self._stop_requested_jobs

    def _clear_stop_requested(self, job_id: str) -> None:
        if not job_id:
            return
        with self._stop_lock:
            self._stop_requested_jobs.discard(job_id)

    def availability(self) -> ToolAvailability:
        return self._toolchain.availability(self.engine_name, self._runner)

    @abstractmethod
    def build_command(self, spec: StageSpec, *, out_dir: Path) -> list[str]: ...

    def extra_env(self, spec: StageSpec) -> dict[str, str]:
        """Adapter-specific environment applied on top of the toolchain env."""

        return {}

    @abstractmethod
    def parse_output(
        self,
        spec: StageSpec,
        *,
        stdout: str,
        out_dir: Path,
        wall_sec: float,
    ) -> NormalizedBenchResult: ...

    def parse_traces(
        self,
        spec: StageSpec,
        *,
        out_dir: Path,
    ) -> tuple[tuple[RequestTraceRecord, ...], str]:
        """Extract normalized per-request traces from upstream artifacts when available."""
        return (), ""

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        availability = self.availability()
        if not availability.available:
            raise ExternalRunnerUnavailableError(
                f"{availability.engine.value} is unavailable ({availability.source}): "
                f"{availability.detail or 'probe failed'}. "
                "Install the self-contained inferbench kit or select engine='httpx'."
            )
        invocation = self._toolchain.invocation(self.engine_name)
        out_dir = self._allocate_out_dir(work_dir, spec)
        try:
            argv = [*invocation.argv_prefix, *self.build_command(spec, out_dir=out_dir)]
        except BaseException:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise
        dur_sec = float(spec.extra_params.get("duration_sec", 0.0) or 0.0)
        dyn_timeout = max(
            self._default_timeout,
            dur_sec * 1.35 + 600.0 if dur_sec > 0 else 0.0,
            float(spec.estimated_duration_sec) * 3.0 + 300.0,
        )
        timeout = float(spec.extra_params.get("timeout_sec", dyn_timeout))
        env = dict(invocation.env)
        env.update(self.extra_env(spec))
        api_key = str(spec.extra_params.get("api_key") or "").strip()
        if api_key:
            env.setdefault("OPENAI_API_KEY", api_key)
        t0 = time.monotonic()
        hb_stop = threading.Event()
        hb_thread: threading.Thread | None = None
        if progress_cb is not None:
            est_total = dur_sec if dur_sec > 0 else float(spec.estimated_duration_sec or 0.0)

            def _heartbeat() -> None:
                while not hb_stop.wait(timeout=2.0):
                    elapsed = round(max(0.0, time.monotonic() - t0), 1)
                    eta = round(max(0.0, est_total - elapsed), 1) if est_total > 0 else None
                    try:
                        progress_cb(
                            {
                                "phase": "running",
                                "engine": self.engine_name.value,
                                "elapsed_sec": elapsed,
                                "duration_sec": dur_sec if dur_sec > 0 else None,
                                "eta_sec": eta,
                            }
                        )
                    except Exception:
                        pass

            hb_thread = threading.Thread(target=_heartbeat, daemon=True, name=f"ext-hb-{job_id[:8]}")
            hb_thread.start()
        try:
            res = self._run_command(
                argv,
                job_id=job_id,
                timeout_sec=timeout,
                cwd=str(out_dir),
                env=env,
            )
        except BaseException:
            self._clear_stop_requested(job_id)
            raise
        finally:
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
        wall_sec = max(0.001, time.monotonic() - t0)
        platform_stopped = self._was_stop_requested(job_id)
        self._clear_stop_requested(job_id)

        stdout_file = out_dir / "stdout.log"
        stdout_file.write_text(res.stdout or "", encoding="utf-8")
        stderr_file = out_dir / "stderr.log"
        stderr_file.write_text(res.stderr or "", encoding="utf-8")

        if not res.ok:
            stderr_tail = (res.stderr or "").strip()[-600:]
            detail = res.error or stderr_tail
            sig = signal_name(res.returncode)
            if sig and not res.timed_out:
                origin = "platform stop requested" if platform_stopped else "no platform stop requested"
                detail = f"{detail} [terminated by {sig}; {origin}]"
            raise RuntimeError(
                f"{self.engine_name.value} failed (rc={res.returncode}, timed_out={res.timed_out}): {detail}"
            )

        normalized = self.parse_output(spec, stdout=res.stdout, out_dir=out_dir, wall_sec=wall_sec)
        traces, trace_source = self.parse_traces(spec, out_dir=out_dir)
        normalized = _apply_external_evidence_lineage(
            normalized,
            spec=spec,
            traces=traces,
            trace_source=trace_source,
        )
        raw_files = tuple(sorted(p for p in out_dir.rglob("*") if p.is_file()))
        return LoadGenExecutionResult(
            normalized=normalized,
            traces=traces,
            raw_output_files=raw_files,
            extra_metadata={
                "external_argv": argv,
                "external_out_dir": out_dir.relative_to(work_dir.resolve()).as_posix(),
                "job_id": job_id,
                "tool_source": invocation.source,
                "tool_version": availability.version,
                "telemetry_level": normalized.extra.get("telemetry_level"),
                "trace_source": trace_source or "none",
                "trace_count": len(traces),
            },
        )

    def _allocate_out_dir(self, work_dir: Path, spec: StageSpec) -> Path:
        engine_root = (work_dir / "external_raw" / self.engine_name.value).resolve()
        engine_root.mkdir(parents=True, exist_ok=True)
        safe_stage = _sanitize_stage_slug(spec.stage_name)
        seq = max(0, int(spec.seq_no))
        base_name = f"stage_{seq:02d}_{safe_stage}"
        for attempt in range(1, _MAX_OUT_DIR_ATTEMPTS + 1):
            name = base_name if attempt == 1 else f"{base_name}_attempt_{attempt}"
            candidate = (engine_root / name).resolve()
            if not candidate.is_relative_to(engine_root) or candidate == engine_root:
                raise ValueError(f"Invalid external output directory: {name!r}")
            try:
                candidate.mkdir(parents=False, exist_ok=False)
                return candidate
            except FileExistsError:
                continue
        raise RuntimeError(
            f"Exhausted {_MAX_OUT_DIR_ATTEMPTS} external output directory attempts for {base_name!r}"
        )

    def _run_command(
        self,
        argv: list[str],
        *,
        job_id: str,
        timeout_sec: float,
        cwd: str,
        env: Mapping[str, str],
    ) -> Any:
        run_job = getattr(self._runner, "run_job", None)
        if job_id and callable(run_job):
            return run_job(
                argv,
                job_id=job_id,
                timeout_sec=timeout_sec,
                cwd=cwd,
                env=env,
            )
        return self._runner.run(
            argv,
            timeout_sec=timeout_sec,
            cwd=cwd,
            env=env,
        )


def _sanitize_stage_slug(stage_name: str, *, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(stage_name or "").strip())
    cleaned = cleaned.strip("_-")[:max_len].strip("_-")
    return cleaned or "stage"


def pick_float(obj: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        val = obj.get(k)
        if val is None or isinstance(val, bool):
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            return f
    return None


def pick_int(obj: dict[str, Any], *keys: str) -> int | None:
    v = pick_float(obj, *keys)
    return int(round(v)) if v is not None else None


def load_first_json(
    out_dir: Path,
    stdout: str,
    *,
    preferred_names: Sequence[str] = (),
) -> dict[str, Any]:
    candidates: list[Path] = [out_dir / name for name in preferred_names]
    seen = {p.resolve() for p in candidates}
    for path in sorted(out_dir.rglob("*.json")):
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(path)
    for jf in candidates:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            continue
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                data = json.loads(s)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                continue
    raise ExternalRunnerParseError("No JSON summary found in external runner output")


def parse_positive_request_rate(extra: Mapping[str, Any]) -> float:
    """Safely parse ``extra_params.request_rate`` treating None/blank as 0.0."""
    raw = extra.get("request_rate")
    if raw is None or isinstance(raw, bool):
        return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    val = float(s)
    return val if math.isfinite(val) and val > 0 else 0.0


def is_open_loop_unbounded(extra: Mapping[str, Any]) -> bool:
    """Return True only when ``open_loop_unbounded`` is truthy and ``request_rate > 0``."""
    return as_bool(extra.get("open_loop_unbounded")) and parse_positive_request_rate(extra) > 0


def as_bool(value: Any) -> bool:
    """Parse boolean stage parameters without treating the string ``"false"`` as true."""

    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def resolve_tokenizer_path(spec: StageSpec) -> str:
    """Return a local tokenizer path or an explicitly network-enabled model ID."""

    raw = spec.extra_params.get("tokenizer_path") or spec.extra_params.get("tokenizer")
    value = str(raw or "").strip()
    if not value:
        return local_model_tokenizer_dir(spec.model)
    path = Path(value).expanduser()
    if path.is_dir():
        return str(path.resolve())
    if as_bool(spec.extra_params.get("allow_tokenizer_download")):
        return value
    raise ValueError(
        f"tokenizer path {value!r} is not an existing local directory; pass a node-local tokenizer "
        "directory or set extra_params.allow_tokenizer_download=true"
    )


def require_bench_tokenizer(spec: StageSpec, *, tokenizer_path: str, engine_name: str) -> None:
    """Fail before launching external sglang/vLLM benchmarks without tokenizer access."""

    if tokenizer_path or as_bool(spec.extra_params.get("allow_tokenizer_download")):
        return
    if is_local_model_path(spec.model):
        raise ValueError(
            f"{engine_name!r} requires a tokenizer: local model path {str(spec.model).strip()!r} is not a "
            "visible directory with tokenizer files on this node; set extra_params.tokenizer_path to the "
            "node-local tokenizer directory, set extra_params.allow_tokenizer_download=true for an "
            "explicitly approved download, or use engine='httpx'"
        )
    raise ValueError(
        f"{engine_name!r} requires a tokenizer: set extra_params.tokenizer_path to the "
        "node-local tokenizer directory, set extra_params.allow_tokenizer_download=true for an "
        "explicitly approved download, or use engine='httpx'"
    )


def normalize_base_url(url: str, *, include_chat_path: bool = False) -> str:
    """Normalize target URL to either server root or OpenAI /v1/chat/completions."""
    u = str(url or "").strip().rstrip("/")
    if not u:
        return ""
    for suffix in ("/v1/chat/completions", "/v1/completions"):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
            break
    if u.endswith("/v1") and not include_chat_path:
        u = u[:-3]
    if include_chat_path:
        return f"{u}/chat/completions" if u.endswith("/v1") else f"{u}/v1/chat/completions"
    return u


def offline_model_env(spec: StageSpec, *, allow_dataset: bool = False) -> dict[str, str]:
    """Fail-closed Hugging Face/Transformers environment for air-gapped stages."""

    allow_network = as_bool(spec.extra_params.get("allow_tokenizer_download"))
    if allow_dataset:
        allow_network = allow_network or as_bool(spec.extra_params.get("allow_dataset_download"))
    if allow_network:
        return {}
    return {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
    }


AGGREGATE_ONLY_UNSUPPORTED_METRICS: tuple[str, ...] = (
    "ttft_gt_120s_count",
    "template_breakdown",
    "tool_call_valid_rate",
    "schema_valid_rate",
    "reasoning_tokens_ratio",
    "cold_vs_warm_speedup",
    "empty_content_count",
    "tag_leak_count",
)


def _safe_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    try:
        f = float(str(val).strip())
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _safe_nonneg_int(val: Any) -> int:
    f = _safe_finite_float(val)
    return max(0, int(round(f))) if f is not None else 0


def _apply_external_evidence_lineage(
    normalized: NormalizedBenchResult,
    *,
    spec: StageSpec,
    traces: tuple[RequestTraceRecord, ...],
    trace_source: str,
) -> NormalizedBenchResult:
    """Attach unambiguous telemetry_level, semantic_scope, and unsupported_metrics lineage (Issue #22)."""

    extra = dict(normalized.extra or {})
    agg_tps_includes_input = bool(extra.pop("agg_tps_includes_input", False))
    if traces:
        pos_tpots = [
            t.tpot_ms
            for t in traces
            if not t.error_code and 200 <= t.http_status < 300 and t.tpot_ms is not None and t.tpot_ms > 0
        ]
        if normalized.ok_count <= 0:
            eff_single_stream_tps: float | None = None
        elif pos_tpots:
            eff_single_stream_tps = round(sum(1000.0 / x for x in pos_tpots) / len(pos_tpots), 2)
        elif normalized.single_stream_tps is not None:
            eff_single_stream_tps = normalized.single_stream_tps
        elif normalized.tpot_p50_ms is not None and normalized.tpot_p50_ms > 0:
            eff_single_stream_tps = round(1000.0 / normalized.tpot_p50_ms, 2)
        elif (
            int(spec.concurrency or 0) == 1
            and normalized.agg_output_tps is not None
            and not agg_tps_includes_input
        ):
            eff_single_stream_tps = round(float(normalized.agg_output_tps), 2)
        else:
            eff_single_stream_tps = None

        if int(spec.concurrency or 0) == 1 and normalized.ok_count > 0:
            extra["single_stream_summary"] = {
                "concurrency": 1,
                "decode_tps": eff_single_stream_tps,
                "e2e_output_tps": (
                    round(float(normalized.agg_output_tps), 2)
                    if normalized.agg_output_tps is not None and not agg_tps_includes_input
                    else None
                ),
                "ttft_p50_ms": normalized.ttft_p50_ms,
                "tpot_p50_ms": normalized.tpot_p50_ms,
            }

        ok_traces = [t for t in traces if not t.error_code and 200 <= t.http_status < 300]
        has_ttft = any(t.ttft_ms is not None for t in ok_traces)
        ttft_gt_120s = (
            sum(1 for t in ok_traces if t.ttft_ms is not None and t.ttft_ms > TTFT_HARD_TIMEOUT_MS)
            if has_ttft
            else None
        )
        unobs_reason = f"{normalized.engine.value} per-request traces do not observe this metric"
        per_req_keys = set(AGGREGATE_ONLY_UNSUPPORTED_METRICS) | {"retracted_delta", "finish_length_count"}
        if has_ttft:
            per_req_keys.discard("ttft_gt_120s_count")
        per_req_unsup: dict[str, dict[str, str]] = {
            k: {"status": "unsupported", "reason": unobs_reason}
            for k in sorted(per_req_keys)
        }
        extra["telemetry_level"] = "per_request"
        extra["sample_confidence"] = classify_sample_confidence(normalized.ok_count)
        extra["trace_source"] = trace_source or f"{normalized.engine.value}_detailed"
        extra["semantic_scope"] = str(spec.extra_params.get("semantic_scope") or "full")
        extra["unsupported_metrics"] = per_req_unsup
        extra["evidence_lineage"] = {
            "telemetry_level": "per_request",
            "trace_source": extra["trace_source"],
            "trace_count": len(traces),
            "unsupported_metrics": per_req_unsup,
        }
        return replace(
            normalized,
            single_stream_tps=eff_single_stream_tps,
            retracted_delta=None,
            ttft_gt_120s_count=ttft_gt_120s,
            finish_length_count=None,
            empty_content_count=None,
            tag_leak_count=None,
            extra=extra,
        )

    if normalized.ok_count <= 0:
        eff_single_stream_tps = None
    elif normalized.single_stream_tps is not None:
        eff_single_stream_tps = normalized.single_stream_tps
    elif normalized.tpot_p50_ms is not None and normalized.tpot_p50_ms > 0:
        eff_single_stream_tps = round(1000.0 / normalized.tpot_p50_ms, 2)
    elif (
        int(spec.concurrency or 0) == 1
        and normalized.agg_output_tps is not None
        and not agg_tps_includes_input
    ):
        eff_single_stream_tps = round(float(normalized.agg_output_tps), 2)
    else:
        eff_single_stream_tps = None

    if int(spec.concurrency or 0) == 1 and normalized.ok_count > 0:
        extra["single_stream_summary"] = {
            "concurrency": 1,
            "decode_tps": eff_single_stream_tps,
            "e2e_output_tps": (
                round(float(normalized.agg_output_tps), 2)
                if normalized.agg_output_tps is not None and not agg_tps_includes_input
                else None
            ),
            "ttft_p50_ms": normalized.ttft_p50_ms,
            "tpot_p50_ms": normalized.tpot_p50_ms,
        }

    reason = (
        f"{normalized.engine.value} returned aggregate summary only without per-request traces; "
        "per-request derived metrics are unsupported rather than 0"
    )
    unsupported = {k: {"status": "unsupported", "reason": reason} for k in AGGREGATE_ONLY_UNSUPPORTED_METRICS}
    extra["telemetry_level"] = "aggregate"
    extra["sample_confidence"] = classify_sample_confidence(normalized.ok_count)
    extra["trace_source"] = "none"
    extra["semantic_scope"] = "generic"
    extra["unsupported_metrics"] = unsupported
    extra["evidence_lineage"] = {
        "telemetry_level": "aggregate",
        "trace_source": "none",
        "trace_count": 0,
        "unsupported_metrics": unsupported,
    }
    return replace(
        normalized,
        single_stream_tps=eff_single_stream_tps,
        retracted_delta=None,
        ttft_gt_120s_count=None,
        finish_length_count=None,
        empty_content_count=None,
        tag_leak_count=None,
        extra=extra,
    )


def build_traces_from_detailed_arrays(
    raw: Mapping[str, Any],
    *,
    engine_label: str,
    profile: str,
    worker_url: str,
    trace_source: str,
) -> tuple[RequestTraceRecord, ...]:
    """Normalize per-request array fields (ttfts/itls/input_lens/output_lens/errors) into RequestTraceRecord."""

    if not isinstance(raw, Mapping):
        return ()

    ttfts = raw.get("ttfts") if isinstance(raw.get("ttfts"), list) else []
    input_lens = raw.get("input_lens") if isinstance(raw.get("input_lens"), list) else []
    output_lens = raw.get("output_lens") if isinstance(raw.get("output_lens"), list) else []
    itls = raw.get("itls") if isinstance(raw.get("itls"), list) else []
    e2els = raw.get("e2els") if isinstance(raw.get("e2els"), list) else (
        raw.get("e2e_latencies") if isinstance(raw.get("e2e_latencies"), list) else []
    )
    errors = raw.get("errors") if isinstance(raw.get("errors"), list) else []

    n = max(len(ttfts), len(output_lens), len(e2els), len(errors))
    if n <= 0:
        return ()

    now_ns = time.time_ns()
    records: list[RequestTraceRecord] = []
    for idx in range(n):
        ttft_s = _safe_finite_float(ttfts[idx]) if idx < len(ttfts) else None
        e2e_s = _safe_finite_float(e2els[idx]) if idx < len(e2els) else None
        p_tok = _safe_nonneg_int(input_lens[idx]) if idx < len(input_lens) else 0
        c_tok = _safe_nonneg_int(output_lens[idx]) if idx < len(output_lens) else 0
        err_msg = str(errors[idx] or "").strip() if idx < len(errors) else ""
        ttft_ms = round(ttft_s * 1000.0, 2) if ttft_s is not None else None
        e2e_ms = round(e2e_s * 1000.0, 2) if e2e_s is not None else None
        itl_entry = itls[idx] if idx < len(itls) else None
        itl_ms: float | None = None
        tpot_ms: float | None = None
        if isinstance(itl_entry, list) and itl_entry:
            vals = [f * 1000.0 for x in itl_entry if (f := _safe_finite_float(x)) is not None]
            if vals:
                itl_ms = round(max(vals), 2)
                tpot_ms = round(sum(vals) / len(vals), 2)
        else:
            itl_val = _safe_finite_float(itl_entry)
            if itl_val is not None:
                itl_ms = round(itl_val * 1000.0, 2)
        if tpot_ms is None and e2e_ms is not None and ttft_ms is not None and c_tok >= 2:
            tpot_ms = round(max(0.0, e2e_ms - ttft_ms) / (c_tok - 1), 2)
        e2e_ns = int(max(0.0, e2e_ms or 0.0) * 1_000_000)
        records.append(
            RequestTraceRecord(
                req_id=f"{engine_label}_req_{idx:05d}",
                ts_start_ns=now_ns,
                ts_end_ns=now_ns + e2e_ns,
                template_id=profile or engine_label,
                prompt_sha256="",
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                ttft_ms=ttft_ms,
                tpot_ms=tpot_ms,
                itl_ms=itl_ms,
                e2e_ms=e2e_ms,
                http_status=500 if err_msg else 200,
                error_code=err_msg[:64],
                worker_url=worker_url,
                token_count_source=trace_source,
                tpot_basis=trace_source if tpot_ms is not None else "",
                itl_basis=trace_source if itl_ms is not None else "",
            )
        )
    return tuple(records)
