"""CommandRunnerPort: isolates all subprocess invocations for deterministic GPU-less testing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_ms: float = 0.0
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.returncode == 0 and not self.error


class CommandRunnerPort(Protocol):
    """Port for executing external OS commands with hard timeout and process-group isolation."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult: ...


class CancellableCommandRunnerPort(CommandRunnerPort, Protocol):
    """Command runner that registers and cancels a child by stable job ID."""

    def run_job(
        self,
        argv: Sequence[str],
        *,
        job_id: str,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult: ...

    def stop(self, job_id: str) -> bool: ...
