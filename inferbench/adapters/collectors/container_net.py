"""Read-only /proc and network-namespace helpers for containerized inference discovery.

Host-installed Node Agents see Kubernetes Pod processes through the host PID
namespace, but their serving sockets live inside the container network
namespace. These helpers read per-process /proc entries and run a bounded HTTP
GET inside a container netns so engine APIs and /metrics stay discoverable
without published host ports or in-cluster Kubernetes API credentials.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
from pathlib import Path

_FIB_LOCAL_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s*\n\s*/32 host LOCAL")

_CLONE_NEWNET = 0x40000000

_NETNS_HTTP_SOURCE = r"""
import ctypes, os, sys, urllib.error, urllib.request

fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.setns.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.setns.restype = ctypes.c_int
    if libc.setns(fd, 0x40000000) != 0:
        raise OSError(ctypes.get_errno(), "setns failed")
finally:
    os.close(fd)
request = urllib.request.Request(
    sys.argv[2],
    headers={"Accept": "application/json, text/plain, */*"},
    method="GET",
)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    response = opener.open(request, timeout=float(sys.argv[3]))
except urllib.error.HTTPError as exc:
    response = exc
max_bytes = max(1, int(sys.argv[4])) if len(sys.argv) > 4 else 262144
body = response.read(max_bytes).decode("utf-8", errors="replace")
status = getattr(response, "status", None) or getattr(response, "code", 0)
sys.stdout.write(str(int(status)) + "\n" + body)
"""


def read_proc_cmdline(fs_root: Path, pid: int) -> tuple[str, ...]:
    """Return argv for ``pid`` from procfs (empty when unreadable)."""
    try:
        raw = (Path(fs_root) / "proc" / str(int(pid)) / "cmdline").read_bytes()
    except (OSError, ValueError):
        return ()
    return tuple(part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part)


def read_proc_listen_ports(fs_root: Path, pid: int) -> tuple[int, ...]:
    """Return TCP ports in LISTEN state inside the process network namespace."""
    net_dir = Path(fs_root) / "proc" / str(int(pid)) / "net"
    ports: set[int] = set()
    for name in ("tcp", "tcp6"):
        try:
            text = (net_dir / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines()[1:]:
            cols = line.split()
            if len(cols) < 4 or cols[3] != "0A":
                continue
            _, _, port_hex = cols[1].rpartition(":")
            try:
                port = int(port_hex, 16)
            except ValueError:
                continue
            if 1 <= port <= 65535:
                ports.add(port)
    return tuple(sorted(ports))


def read_proc_descendant_pids(fs_root: Path, pid: int, *, max_depth: int = 4, limit: int = 64) -> tuple[int, ...]:
    """Return host PIDs of descendant processes below ``pid`` (best-effort)."""
    root = int(pid)
    if root <= 0:
        return ()
    seen: set[int] = {root}
    found: list[int] = []
    frontier = [root]
    for _ in range(max_depth):
        nxt: list[int] = []
        for parent in frontier:
            task_dir = Path(fs_root) / "proc" / str(parent) / "task"
            try:
                children_files = sorted(p / "children" for p in task_dir.iterdir() if p.name.isdigit())
            except OSError:
                continue
            for path in children_files:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for raw in text.split():
                    if not raw.isdigit():
                        continue
                    child = int(raw)
                    if child in seen:
                        continue
                    seen.add(child)
                    found.append(child)
                    nxt.append(child)
                    if len(found) >= limit:
                        return tuple(found)
        if not nxt:
            break
        frontier = nxt
    return tuple(found)


def read_proc_local_ip(fs_root: Path, pid: int) -> str:
    """Best-effort non-loopback IPv4 address for a process network namespace (pod IP)."""
    net_dir = Path(fs_root) / "proc" / str(int(pid)) / "net"
    try:
        text = (net_dir / "fib_trie").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    candidates: list[str] = []
    for match in _FIB_LOCAL_RE.finditer(text):
        raw = match.group(1)
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        if raw not in candidates:
            candidates.append(raw)
    return candidates[0] if candidates else ""


def netns_http_get(
    pid: int,
    url: str,
    timeout_sec: float,
    *,
    max_bytes: int = 262144,
) -> tuple[int, str]:
    """Perform one HTTP GET inside ``pid`` network namespace and return (status, body)."""
    if not sys.platform.startswith("linux"):
        raise OSError("network namespace probing requires Linux")
    timeout = max(0.2, float(timeout_sec))
    limit = max(1, int(max_bytes))
    proc = subprocess.run(
        [sys.executable, "-c", _NETNS_HTTP_SOURCE, f"/proc/{int(pid)}/ns/net", url, f"{timeout:.3f}", str(limit)],
        capture_output=True,
        text=True,
        timeout=timeout + 2.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise OSError(detail[-1][:200] if detail else f"netns probe exit {proc.returncode}")
    status_line, _, body = proc.stdout.partition("\n")
    try:
        return int(status_line.strip()), body
    except ValueError as exc:
        raise OSError("netns probe returned malformed status") from exc
