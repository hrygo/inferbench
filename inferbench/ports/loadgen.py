"""LoadGenPort: dual-track load generator interface (built-in httpx + external runners)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from inferbench.domain.models import (
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)

ProgressCallback = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class LoadGenExecutionResult:
    """Output returned by a LoadGenPort implementation."""

    normalized: NormalizedBenchResult
    traces: tuple[RequestTraceRecord, ...] = ()
    raw_output_files: tuple[Path, ...] = ()
    extra_metadata: dict[str, Any] = field(default_factory=dict)


class LoadGenPort(Protocol):
    """Narrow interface shared by HttpxAsyncLoadGen and external runner adapters."""

    @property
    def engine_name(self) -> LoadGenEngine: ...

    def supports(self, profile: str) -> bool: ...

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: ProgressCallback | None = None,
    ) -> LoadGenExecutionResult: ...

    def stop(self, job_id: str) -> bool: ...


class LoadGenRouterPort(Protocol):
    """Narrow routing contract used by application use cases to run/stop loadgen stages."""

    def run(
        self,
        spec: StageSpec,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: ProgressCallback | None = None,
    ) -> LoadGenExecutionResult: ...

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool: ...
