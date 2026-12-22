#!/usr/bin/env python3
"""Fail-closed TCP listener ownership guard for installer upgrades."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _listener_inodes(port: int) -> set[str]:
    inodes: set[str] = set()
    for path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            lines = path.read_text(encoding="ascii", errors="ignore").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":
                continue
            try:
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port == port and fields[9].isdigit():
                inodes.add(fields[9])
    return inodes


def _pid_owns_socket(pid: int, inodes: set[str]) -> bool:
    try:
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for entry in entries:
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    return True
    except OSError:
        return False
    return False


def _parse_proc_env(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        values[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return values


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _verify_managed_pid(pid: int, *, port: int, service: str, install_root: str, inodes: set[str]) -> bool:
    if pid <= 0 or not _pid_owns_socket(pid, inodes):
        return False
    argv = _cmdline(pid)
    if "inferbench.interfaces.cli.main" not in argv or service not in argv:
        return False
    env = _parse_proc_env(pid)
    entries = [Path(item).expanduser() for item in env.get("PYTHONPATH", "").split(os.pathsep) if item]
    expected = (Path(install_root) / "current").resolve()
    if not any(entry.resolve() == expected for entry in entries):
        return False
    configured_port = env.get("INFERBENCH_CONTROL_PORT" if service == "control" else "INFERBENCH_AGENT_PORT")
    if configured_port and str(configured_port).strip().isdigit() and int(configured_port) != port:
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--service", choices=("control", "agent"), required=True)
    parser.add_argument("--install-root", required=True)
    parser.add_argument("--pid-file")
    parser.add_argument("--pid", type=int, action="append", default=[])
    parser.add_argument("--require-owner", action="store_true")
    args = parser.parse_args(argv)

    inodes = _listener_inodes(args.port)
    if not inodes:
        if args.require_owner:
            print(f"ERROR: port {args.port} has no active TCP listener", file=sys.stderr)
            return 1
        return 0

    candidates = list(args.pid)
    if args.pid_file:
        try:
            value = Path(args.pid_file).read_text(encoding="utf-8").strip()
            if value.isdigit():
                candidates.append(int(value))
        except OSError:
            pass
    for pid in candidates:
        if _verify_managed_pid(
            pid,
            port=args.port,
            service=args.service,
            install_root=args.install_root,
            inodes=inodes,
        ):
            return 0
    print(
        f"ERROR: port {args.port} is owned by an unverified process; "
        f"expected this installation's managed {args.service} service",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
