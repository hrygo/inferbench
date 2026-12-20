"""SubprocessCommandRunner: CommandRunnerPort implementation with process-group hard timeouts."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Mapping, Sequence

from inferbench.ports.runner import CommandResult


class SubprocessCommandRunner:
    """Runs external commands in isolated process groups with hard timeouts.

    ``run_job`` additionally registers the process group by ``job_id`` so a
    Node Agent lease watchdog can terminate an external benchmark immediately
    instead of waiting for its own timeout.
    """

    def __init__(self) -> None:
        self._active_lock = threading.RLock()
        self._active: dict[str, subprocess.Popen[bytes]] = {}

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        return self._run(
            argv,
            timeout_sec=timeout_sec,
            cwd=cwd,
            env=env,
            max_output_bytes=max_output_bytes,
            job_id="",
        )

    def run_job(
        self,
        argv: Sequence[str],
        *,
        job_id: str,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        if not job_id:
            raise ValueError("job_id is required for cancellable command execution")
        return self._run(
            argv,
            timeout_sec=timeout_sec,
            cwd=cwd,
            env=env,
            max_output_bytes=max_output_bytes,
            job_id=job_id,
        )

    def stop(self, job_id: str) -> bool:
        with self._active_lock:
            proc = self._active.get(job_id)
        if proc is None or proc.poll() is not None:
            return False
        self._kill_process_group(proc)
        return True

    def _run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float,
        cwd: str | None,
        env: Mapping[str, str] | None,
        max_output_bytes: int,
        job_id: str,
    ) -> CommandResult:
        cmd = tuple(str(a) for a in argv)
        t0 = time.monotonic()
        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=run_env,
                start_new_session=True,
            )
        except OSError as exc:
            return CommandResult(
                argv=cmd,
                returncode=None,
                stdout="",
                stderr="",
                timed_out=False,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                error=str(exc),
            )

        if job_id:
            with self._active_lock:
                self._active[job_id] = proc

        try:
            out_b, err_b = proc.communicate(timeout=timeout_sec)
            dur = (time.monotonic() - t0) * 1000.0
            return CommandResult(
                argv=cmd,
                returncode=proc.returncode,
                stdout=out_b[:max_output_bytes].decode("utf-8", errors="replace"),
                stderr=err_b[:max_output_bytes].decode("utf-8", errors="replace"),
                timed_out=False,
                duration_ms=round(dur, 2),
            )
        except subprocess.TimeoutExpired:
            self._kill_process_group(proc)
            try:
                out_b, err_b = proc.communicate(timeout=1.0)
            except Exception:
                out_b, err_b = b"", b""
            dur = (time.monotonic() - t0) * 1000.0
            return CommandResult(
                argv=cmd,
                returncode=None,
                stdout=out_b[:max_output_bytes].decode("utf-8", errors="replace"),
                stderr=err_b[:max_output_bytes].decode("utf-8", errors="replace"),
                timed_out=True,
                duration_ms=round(dur, 2),
                error=f"command timed out after {timeout_sec}s",
            )
        finally:
            if job_id:
                with self._active_lock:
                    if self._active.get(job_id) is proc:
                        self._active.pop(job_id, None)

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            time.sleep(0.1)
            if proc.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
