"""Detached Agent upgrader script generation and process launch."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

__all__ = ["launch_detached_upgrader", "write_run_upgrade_script"]


def write_run_upgrade_script(
    *,
    upgrade_dir: Path,
    lock_path: Path,
    state_path: Path,
    upgrade_id: str,
    target_version: str,
    package_path: Path,
    bootstrap_path: Path,
    install_root: Path,
    env_dir: Path,
    work_root: Path,
    service_manager: str,
    allow_non_root: bool,
) -> Path:
    script_path = upgrade_dir / "run-upgrade.sh"
    package_path = package_path.resolve()
    script_text = f'''#!/usr/bin/env bash
set -euo pipefail
# Python owns the lifetime lock so the descriptor is O_CLOEXEC and cannot leak
# into a restarted Node Agent in process mode.
exec {shlex.quote(sys.executable)} - <<'PY'
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
from datetime import datetime, timezone

LOCK_PATH = pathlib.Path({str(lock_path)!r})
STATE_PATH = pathlib.Path({str(state_path)!r})
UPGRADE_ID = {upgrade_id!r}
TARGET_VERSION = {str(target_version)!r}
PACKAGE_PATH = pathlib.Path({str(package_path)!r})
BOOTSTRAP_PATH = pathlib.Path({str(bootstrap_path)!r})
INSTALL_ROOT = {str(install_root)!r}
ENV_DIR = {str(env_dir)!r}
WORK_ROOT = {str(work_root)!r}
SERVICE_MANAGER = {service_manager!r}
ALLOW_NON_ROOT = {bool(allow_non_root)!r}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sanitize(value):
    text = str(value or "")
    text = re.sub(
        r"-----BEGIN [^-\\n]*PRIVATE KEY-----.*?-----END [^-\\n]*PRIVATE KEY-----",
        "[redacted private key]", text, flags=re.IGNORECASE | re.DOTALL,
    )
    lines = []
    for line in text.splitlines():
        low = line.lower()
        if any(m in low for m in (
            "inferbench_cluster_token", "x-cluster-token", "authorization:",
            "-----begin private key-----", "-----begin rsa private key-----",
            "-----begin openssh private key-----",
        )):
            lines.append("[redacted sensitive line]")
        else:
            lines.append(line)
    return "\\n".join(lines).encode("utf-8", errors="ignore")[-4096:].decode("utf-8", errors="ignore")


def write_state(status, error_code, rolled_back, output_tail):
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {{}}
    except Exception:
        state = {{}}
    state.update({{
        "upgrade_id": UPGRADE_ID,
        "target_version": TARGET_VERSION,
        "status": status,
        "error_code": error_code,
        "rolled_back": bool(rolled_back),
        "finished_at": now(),
        "output_tail": sanitize(output_tail),
    }})
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(f".{{STATE_PATH.name}}.{{os.getpid()}}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_PATH)


fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    command = [
        "/bin/bash", str(BOOTSTRAP_PATH),
        "--kit-tar", str(PACKAGE_PATH),
        "--upgrade",
        "--expected-version", TARGET_VERSION,
        "--install-root", INSTALL_ROOT,
        "--env-dir", ENV_DIR,
        "--work-dir", WORK_ROOT,
        "--service-manager", SERVICE_MANAGER,
    ]
    if ALLOW_NON_ROOT:
        command.append("--allow-non-root")
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            close_fds=True,
        )
        output = proc.stdout or ""
        if proc.returncode == 0:
            write_state("succeeded", "", False, output)
        else:
            write_state("rolled_back", "INSTALL_FAILED", True, output)
        sys.exit(proc.returncode)
    except Exception as exc:
        write_state("failed", "INSTALL_FAILED", False, str(exc))
        sys.exit(1)
finally:
    try:
        PACKAGE_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    os.close(fd)
PY
'''
    script_path.write_text(script_text, encoding="utf-8")
    os.chmod(script_path, 0o700)
    return script_path

def launch_detached_upgrader(
    *,
    manager: str,
    upgrade_id: str,
    script_path: Path,
) -> None:
    if manager == "systemd":
        subprocess.run(
            ["systemctl", "reset-failed", "inferbench-agent-upgrade-*.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            check=False,
        )
        proc = subprocess.run(
            [
                "systemd-run",
                f"--unit=inferbench-agent-upgrade-{upgrade_id}",
                f"--description=InferBench Agent Self-Upgrade {upgrade_id}",
                "--no-block",
                "/bin/bash",
                str(script_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            close_fds=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stdout.strip() or "systemd-run failed")
        return
    log_path = script_path.with_name("upgrade.log")
    with log_path.open("ab") as log_fh:
        subprocess.Popen(
            ["/bin/bash", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
