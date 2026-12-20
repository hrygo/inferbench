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

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "") -> LoadGenExecutionResult:
        engine = self.resolve(spec)
        return engine.run(spec, work_dir=work_dir, job_id=job_id)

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
