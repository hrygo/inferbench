"""Authoritative physical GPU/NPU device attribution and PCIe/NUMA topology probing.

Attribution precedence (strict):
  1. smi          - hy-smi / nvidia-smi / npu-smi compute-app PIDs rolled up via process tree
  2. device_mount - container /dev/nvidiaN, /dev/davinciN, /dev/dri/renderDN mounts
  3. env          - safe-filtered /proc/<pid>/environ or container *_VISIBLE_DEVICES
  4. k8s_limit_count / unknown - fail-closed fallback (cannot prove physical slots)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from inferbench.adapters.collectors.smi_resolver import (
    resolve_hy_smi_bin,
    resolve_npu_smi_bin,
    resolve_nvidia_smi_bin,
)
from inferbench.domain.topology import ContainerWorkload
from inferbench.ports.runner import CommandRunnerPort

_VISIBLE_ENV_KEYS = (
    "CUDA_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
    "ROCR_VISIBLE_DEVICES",
    "ASCEND_RT_VISIBLE_DEVICES",
)
_DEV_MOUNT_RE = re.compile(r"^/dev/(?:nvidia|davinci)(\d+)$")
_DRI_RENDER_RE = re.compile(r"^/dev/dri/renderD(\d+)$")
_PROC_STAT_PPID_RE = re.compile(r"\)\s+\S+\s+(\d+)")
_HY_PID_LINE_RE = re.compile(r"^\s*(\d+)\s+\S+\s+(\d+)\b")
_HY_PID_GPU_RE = re.compile(r"(?:gpu|dcu|card)\s*\[?(\d+)\]?", re.IGNORECASE)
_NPU_PID_RE = re.compile(r"^\|\s*(\d+)\s+\d+\s+\|\s*(\d+)\s+\|")
_TOPO_NUMA_RE = re.compile(r"^(?:GPU|NPU|DCU)(\d+)\b.*?\b(\d+(?:-\d+)?)\s*$", re.IGNORECASE)


def _safe_read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def read_proc_safe_env(pid: int | None, *, fs_root: Path = Path("/")) -> dict[str, str]:
    """Read /proc/<pid>/environ and return only *_VISIBLE_DEVICES and topology keys."""
    if not pid or pid <= 0:
        return {}
    raw = _safe_read_bytes(Path(fs_root) / "proc" / str(pid) / "environ")
    if not raw:
        return {}
    out: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        k_b, _, v_b = entry.partition(b"=")
        k = k_b.decode("utf-8", errors="ignore").strip()
        if k in _VISIBLE_ENV_KEYS or k in ("WORLD_SIZE", "LOCAL_WORLD_SIZE", "RANK", "LOCAL_RANK", "MASTER_ADDR", "MASTER_PORT", "LWS_GROUP_SIZE", "MINDIE_ROLE"):
            out[k] = v_b.decode("utf-8", errors="ignore").strip()[:256]
    return out


def collect_process_tree_pids(root_pid: int | None, *, fs_root: Path = Path("/")) -> set[int]:
    """Collect root_pid and all descendant PIDs from /proc/<pid>/stat."""
    if not root_pid or root_pid <= 0:
        return set()
    proc_dir = Path(fs_root) / "proc"
    children_by_ppid: dict[int, list[int]] = {}
    if proc_dir.is_dir():
        try:
            for child in proc_dir.iterdir():
                if not child.name.isdigit():
                    continue
                cpid = int(child.name)
                try:
                    stat_txt = (child / "stat").read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                m = _PROC_STAT_PPID_RE.search(stat_txt)
                if m:
                    children_by_ppid.setdefault(int(m.group(1)), []).append(cpid)
        except OSError:
            pass
    result: set[int] = {int(root_pid)}
    queue = [int(root_pid)]
    while queue:
        cur = queue.pop()
        for nxt in children_by_ppid.get(cur, ()):
            if nxt not in result:
                result.add(nxt)
                queue.append(nxt)
    return result


def collect_smi_pid_device_map(
    *,
    vendor: str,
    runner: CommandRunnerPort | None,
) -> dict[int, tuple[int, ...]]:
    """Query vendor SMI once to map compute PID -> physical device indices."""
    if runner is None:
        return {}
    low = vendor.lower()
    pid_to_devs: dict[int, set[int]] = {}

    if low == "nvidia":
        nvidia_smi = resolve_nvidia_smi_bin()
        uuid_to_idx: dict[str, int] = {}
        gpu_res = runner.run(
            [nvidia_smi, "--query-gpu=index,uuid", "--format=csv,noheader,nounits"],
            timeout_sec=3.0,
        )
        if gpu_res.ok and gpu_res.stdout:
            for line in gpu_res.stdout.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2 and parts[0].isdigit():
                    uuid_to_idx[parts[1]] = int(parts[0])
        apps_res = runner.run(
            [nvidia_smi, "--query-compute-apps=pid,gpu_uuid", "--format=csv,noheader,nounits"],
            timeout_sec=3.0,
        )
        if apps_res.ok and apps_res.stdout:
            for line in apps_res.stdout.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2 and parts[0].isdigit() and parts[1] in uuid_to_idx:
                    pid_to_devs.setdefault(int(parts[0]), set()).add(uuid_to_idx[parts[1]])
    elif low == "hygon":
        res = runner.run([resolve_hy_smi_bin(), "--showpids"], timeout_sec=3.0)
        if res.ok and res.stdout:
            for line in res.stdout.splitlines():
                s = line.strip()
                if not s or s.startswith("=") or "PID" in s.upper():
                    continue
                m_line = _HY_PID_LINE_RE.match(s)
                if m_line:
                    pid = int(m_line.group(1))
                    # Support both "PID PROCESS_NAME GPU_IDX ..." and "PID ... GPU[0,1]"
                    gpu_matches = _HY_PID_GPU_RE.findall(s)
                    if gpu_matches:
                        for g in gpu_matches:
                            pid_to_devs.setdefault(pid, set()).add(int(g))
                    else:
                        pid_to_devs.setdefault(pid, set()).add(int(m_line.group(2)))
    elif low == "ascend":
        res = runner.run([resolve_npu_smi_bin(), "info"], timeout_sec=3.0)
        if res.ok and res.stdout:
            in_proc_table = False
            for line in res.stdout.splitlines():
                if "Process id" in line or "Process name" in line:
                    in_proc_table = True
                    continue
                if not in_proc_table:
                    continue
                m = _NPU_PID_RE.match(line.strip())
                if m:
                    npu_idx, pid = int(m.group(1)), int(m.group(2))
                    pid_to_devs.setdefault(pid, set()).add(npu_idx)

    return {pid: tuple(sorted(devs)) for pid, devs in pid_to_devs.items() if devs}


def _parse_device_mounts(allocated_devices: tuple[str, ...]) -> tuple[int, ...]:
    indices: set[int] = set()
    render_nodes: list[int] = []
    for raw in allocated_devices:
        path = str(raw or "").strip()
        m = _DEV_MOUNT_RE.match(path)
        if m:
            indices.add(int(m.group(1)))
            continue
        mr = _DRI_RENDER_RE.match(path)
        if mr:
            render_num = int(mr.group(1))
            if render_num >= 128:
                render_nodes.append(render_num - 128)
    if indices:
        return tuple(sorted(indices))
    if render_nodes:
        return tuple(sorted(set(render_nodes)))
    return ()


def _parse_visible_devices_env(env_map: Mapping[str, str]) -> tuple[int, ...]:
    for key in _VISIBLE_ENV_KEYS:
        raw = str(env_map.get(key) or "").strip()
        if not raw or raw.lower() in ("all", "none", "void", "-1"):
            continue
        indices: list[int] = []
        valid = True
        for tok in raw.split(","):
            item = tok.strip()
            if not item:
                continue
            if item.isdigit():
                indices.append(int(item))
            else:
                valid = False
                break
        if valid and indices:
            return tuple(sorted(set(indices)))
    return ()


def attribute_instance_devices(
    *,
    pid: int | None,
    container: ContainerWorkload | None = None,
    env_vars: Mapping[str, str] | None = None,
    smi_pid_map: Mapping[int, tuple[int, ...]] | None = None,
    fs_root: Path = Path("/"),
) -> tuple[tuple[int, ...], str]:
    """Return ``(physical_device_indices, device_attribution_source)`` using 4-tier precedence."""
    # Tier 1: SMI live compute PIDs (including child worker process tree)
    if pid and smi_pid_map:
        tree_pids = collect_process_tree_pids(pid, fs_root=fs_root)
        smi_devs: set[int] = set()
        for tpid in tree_pids:
            smi_devs.update(smi_pid_map.get(tpid, ()))
        if smi_devs:
            return tuple(sorted(smi_devs)), "smi"

    # Tier 2: Container explicit device node mounts (/dev/nvidiaN, /dev/davinciN, /dev/dri/renderDN)
    if container is not None and container.allocated_devices:
        mount_devs = _parse_device_mounts(container.allocated_devices)
        if mount_devs:
            return mount_devs, "device_mount"

    # Tier 3: Safe-filtered visible device environment variables
    merged_env: dict[str, str] = {}
    if container is not None and isinstance(container.ext.get("env"), Mapping):
        merged_env.update({str(k): str(v) for k, v in container.ext["env"].items()})
    if env_vars:
        merged_env.update({str(k): str(v) for k, v in env_vars.items()})
    if pid and not any(k in merged_env for k in _VISIBLE_ENV_KEYS):
        merged_env.update(read_proc_safe_env(pid, fs_root=fs_root))
    env_devs = _parse_visible_devices_env(merged_env)
    if env_devs:
        return env_devs, "env"

    # Tier 4: Fail-closed fallback (synthetic K8s limits or unknown)
    if container is not None and any(str(d).startswith("k8s:") for d in container.allocated_devices):
        return (), "k8s_limit_count"
    return (), "unknown"


def probe_device_numa_nodes(
    *,
    vendor: str,
    card_count: int,
    runner: CommandRunnerPort | None = None,
    fs_root: Path = Path("/"),
    pci_bus_ids: Mapping[int, str] | None = None,
) -> dict[int, int | None]:
    """Probe physical device -> NUMA node mapping from sysfs PCIe or SMI topo; never modulo-guess."""
    result: dict[int, int | None] = {idx: None for idx in range(max(0, min(int(card_count), 64)))}
    if not result:
        return result

    root = Path(fs_root)
    if pci_bus_ids:
        for idx, bdf in pci_bus_ids.items():
            if idx not in result or not bdf:
                continue
            numa_path = root / "sys/bus/pci/devices" / bdf.lower() / "numa_node"
            try:
                val = int(numa_path.read_text(encoding="utf-8", errors="ignore").strip())
                if val >= 0:
                    result[idx] = val
            except (OSError, ValueError):
                pass
        if any(v is not None for v in result.values()):
            return result

    if runner is None:
        return result

    low = vendor.lower()
    if low == "nvidia":
        res = runner.run([resolve_nvidia_smi_bin(), "topo", "-m"], timeout_sec=3.0)
        if res.ok and res.stdout:
            for line in res.stdout.splitlines():
                m = _TOPO_NUMA_RE.match(line.strip())
                if m:
                    idx = int(m.group(1))
                    numa_tok = m.group(2).split("-")[0]
                    if idx in result and numa_tok.isdigit():
                        result[idx] = int(numa_tok)
    elif low == "hygon":
        res = runner.run([resolve_hy_smi_bin(), "--showtoponuma"], timeout_sec=3.0)
        if res.ok and res.stdout:
            for line in res.stdout.splitlines():
                m = re.search(r"(?:GPU|DCU)\[(\d+)\].*?NUMA.*?(\d+)", line, re.IGNORECASE)
                if m:
                    idx = int(m.group(1))
                    if idx in result:
                        result[idx] = int(m.group(2))
    elif low == "ascend":
        res = runner.run([resolve_npu_smi_bin(), "info", "-t", "topo"], timeout_sec=3.0)
        if res.ok and res.stdout:
            for line in res.stdout.splitlines():
                m = re.search(r"NPU\s*(\d+).*?NUMA(?:\s*Node)?\s*[:=]?\s*(\d+)", line, re.IGNORECASE)
                if m:
                    idx = int(m.group(1))
                    if idx in result:
                        result[idx] = int(m.group(2))
    return result
