"""Dual-track LoadGenRouter dispatching to built-in httpx or external runner adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from inferbench.domain.models import LoadGenEngine, StageSpec
from inferbench.ports.loadgen import LoadGenExecutionResult, LoadGenPort


class LoadGenRouter:
    """Routes StageSpec to the matching LoadGenPort implementation."""

    def __init__(self, engines: dict[LoadGenEngine, LoadGenPort]) -> None:
        self._engines = dict(engines)

    def resolve(self, spec: StageSpec) -> LoadGenPort:
        engine = self._engines.get(spec.engine)
        if engine is None:
            raise ValueError(f"LoadGen engine not registered: {spec.engine.value}")
        if not engine.supports(spec.profile):
            raise ValueError(
                f"LoadGen engine {spec.engine.value!r} does not support profile {spec.profile!r}"
            )
        return engine

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        allow_fallback = bool(spec.extra_params.get("allow_fallback_httpx", False))
        try:
            engine = self.resolve(spec)
        except ValueError:
            if allow_fallback and spec.engine != LoadGenEngine.HTTPX:
                return self._run_httpx_fallback(spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
            raise
        try:
            return self._invoke_engine(engine, spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
        except Exception as exc:
            if (
                allow_fallback
                and spec.engine != LoadGenEngine.HTTPX
                and type(exc).__name__ == "ExternalRunnerUnavailableError"
            ):
                return self._run_httpx_fallback(spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
            raise

    def _invoke_engine(
        self,
        engine: LoadGenPort,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str,
        progress_cb: Any,
    ) -> LoadGenExecutionResult:
        if progress_cb is not None:
            import inspect

            sig = inspect.signature(engine.run)
            if "progress_cb" in sig.parameters:
                return engine.run(spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
        return engine.run(spec, work_dir=work_dir, job_id=job_id)

    def _run_httpx_fallback(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str,
        progress_cb: Any,
    ) -> LoadGenExecutionResult:
        httpx_eng = self._engines.get(LoadGenEngine.HTTPX)
        if httpx_eng is None or not httpx_eng.supports(spec.profile):
            raise ValueError(f"No httpx fallback available for profile {spec.profile!r}")
        res = self._invoke_engine(httpx_eng, spec, work_dir=work_dir, job_id=job_id, progress_cb=progress_cb)
        meta = dict(res.extra_metadata)
        meta["fallback_from_engine"] = spec.engine.value
        return LoadGenExecutionResult(
            normalized=res.normalized,
            traces=res.traces,
            raw_output_files=res.raw_output_files,
            extra_metadata=meta,
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        engine = self._engines.get(engine_type)
        return engine.stop(job_id) if engine else False

    def availability(self, engine_type: LoadGenEngine) -> Any | None:
        """Return adapter-specific availability when the engine exposes a probe."""

        engine = self._engines.get(engine_type)
        if engine is None:
            return None
        probe = getattr(engine, "availability", None)
        return probe() if callable(probe) else None
