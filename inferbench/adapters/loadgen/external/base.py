"""Base adapter for external mature benchmark runners (evalscope, sglang, vllm)."""

from __future__ import annotations

import json
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain, ToolAvailability
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, StageSpec
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.runner import CommandRunnerPort


class ExternalRunnerParseError(RuntimeError):
    """Raised when an external runner finishes but its output cannot be normalized."""


class ExternalRunnerUnavailableError(RuntimeError):
    """Raised when the pinned external benchmark tool cannot be started."""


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

    @property
    @abstractmethod
    def engine_name(self) -> LoadGenEngine: ...

    def supports(self, profile: str) -> bool:
        return profile in self.SUPPORTED_PROFILES

    def stop(self, job_id: str) -> bool:
        stop_fn = getattr(self._runner, "stop", None)
        if callable(stop_fn):
            return bool(stop_fn(job_id))
        return False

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
        out_dir = work_dir / "external_raw" / self.engine_name.value
        out_dir.mkdir(parents=True, exist_ok=True)
        invocation = self._toolchain.invocation(self.engine_name)
        argv = [*invocation.argv_prefix, *self.build_command(spec, out_dir=out_dir)]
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
        finally:
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
        wall_sec = max(0.001, time.monotonic() - t0)

        stdout_file = out_dir / "stdout.log"
        stdout_file.write_text(res.stdout or "", encoding="utf-8")
        stderr_file = out_dir / "stderr.log"
        stderr_file.write_text(res.stderr or "", encoding="utf-8")

        if not res.ok:
            stderr_tail = (res.stderr or "").strip()[-600:]
            raise RuntimeError(
                f"{self.engine_name.value} failed (rc={res.returncode}, timed_out={res.timed_out}): {res.error or stderr_tail}"
            )

        normalized = self.parse_output(spec, stdout=res.stdout, out_dir=out_dir, wall_sec=wall_sec)
        raw_files = tuple(sorted(p for p in out_dir.rglob("*") if p.is_file()))
        return LoadGenExecutionResult(
            normalized=normalized,
            traces=(),
            raw_output_files=raw_files,
            extra_metadata={
                "external_argv": argv,
                "job_id": job_id,
                "tool_source": invocation.source,
                "tool_version": availability.version,
            },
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


def pick_float(obj: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        val = obj.get(k)
        if val is None or isinstance(val, bool):
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if f == f:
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
        return ""
    path = Path(value).expanduser()
    if path.is_dir():
        return str(path.resolve())
    if as_bool(spec.extra_params.get("allow_tokenizer_download")):
        return value
    raise ValueError(
        f"tokenizer path {value!r} is not an existing local directory; pass a node-local tokenizer "
        "directory or set extra_params.allow_tokenizer_download=true"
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
