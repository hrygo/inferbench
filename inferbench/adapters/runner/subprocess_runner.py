"""SubprocessCommandRunner: CommandRunnerPort implementation with bounded I/O and process-group timeouts."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import IO, Mapping, Sequence

from inferbench.ports.runner import CommandResult

_PIPE_CHUNK_SIZE = 16_384


def _drain_bounded(pipe: IO[bytes] | None, max_bytes: int, sink: list[bytes]) -> None:
    """Drain a subprocess pipe without unbounded RAM growth while preventing child pipe deadlocks."""
    if pipe is None:
        return
    kept = 0
    cap = max(0, int(max_bytes))
    try:
        while True:
            chunk = pipe.read(_PIPE_CHUNK_SIZE)
            if not chunk:
                break
            if kept < cap:
                take = chunk[: cap - kept]
                sink.append(take)
                kept += len(take)
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


class SubprocessCommandRunner:
    """Runs external commands in isolated process groups with hard timeouts and bounded memory.

    ``run_job`` additionally registers the process group by ``job_id`` so a
    Node Agent lease watchdog can terminate an external benchmark immediately
    instead of waiting for its own timeout.
    """

    def __init__(self, *, kill_grace_sec: float = 2.0) -> None:
        self._active_lock = threading.RLock()
        self._active: dict[str, subprocess.Popen[bytes]] = {}
        self._kill_grace_sec = max(0.1, float(kill_grace_sec))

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
        self._kill_process_group(proc, grace_sec=self._kill_grace_sec)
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

        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        t_out = threading.Thread(
            target=_drain_bounded,
            args=(proc.stdout, max_output_bytes, out_chunks),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain_bounded,
            args=(proc.stderr, max_output_bytes, err_chunks),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        try:
            proc.wait(timeout=timeout_sec)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            dur = (time.monotonic() - t0) * 1000.0
            return CommandResult(
                argv=cmd,
                returncode=proc.returncode,
                stdout=b"".join(out_chunks).decode("utf-8", errors="replace"),
                stderr=b"".join(err_chunks).decode("utf-8", errors="replace"),
                timed_out=False,
                duration_ms=round(dur, 2),
            )
        except subprocess.TimeoutExpired:
            self._kill_process_group(proc, grace_sec=self._kill_grace_sec)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            dur = (time.monotonic() - t0) * 1000.0
            return CommandResult(
                argv=cmd,
                returncode=None,
                stdout=b"".join(out_chunks).decode("utf-8", errors="replace"),
                stderr=b"".join(err_chunks).decode("utf-8", errors="replace"),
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
    def _kill_process_group(proc: subprocess.Popen[bytes], *, grace_sec: float = 2.0) -> None:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            deadline = time.monotonic() + max(0.1, grace_sec)
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            if proc.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
