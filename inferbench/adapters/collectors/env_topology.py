"""Hardware fabric, Kubernetes context, and container runtime discovery for Node Agents.

All subprocess, filesystem, and environment interactions are injectable for
deterministic GPU-less testing. Sensitive environment variables are never captured.
"""

from __future__ import annotations

import json
import os
import re
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.container_net import read_proc_cmdline, read_proc_local_ip
from inferbench.adapters.collectors.device_attribution import probe_device_numa_nodes
from inferbench.adapters.collectors.host_psutil import redact_cmdline
from inferbench.adapters.collectors.smi_resolver import (
    resolve_hy_smi_bin,
    resolve_npu_smi_bin,
    resolve_nvidia_smi_bin,
)
from inferbench.domain.topology import AcceleratorDevice, ContainerWorkload, HardwareFabric, K8sContext
from inferbench.ports.runner import CommandRunnerPort

_SECRET_ENV_RE = re.compile(r"(TOKEN|SECRET|KEY|PASS|AUTH|CRED|COOKIE)", re.IGNORECASE)
_ENV_ALLOW_EXACT = frozenset(
    {
        "CUDA_VISIBLE_DEVICES",
        "HIP_VISIBLE_DEVICES",
        "ROCR_VISIBLE_DEVICES",
        "ASCEND_RT_VISIBLE_DEVICES",
        "MASTER_ADDR",
        "MASTER_PORT",
        "RANK",
        "WORLD_SIZE",
        "LOCAL_WORLD_SIZE",
        "LOCAL_RANK",
        "POD_IP",
        "NODE_NAME",
        "HOST_IP",
    }
)
_ENV_ALLOW_PREFIXES = ("VLLM_DP_", "SGLANG_", "MINDIE_", "HCCL_", "LWS_")

_CRI_SOCKETS: tuple[tuple[str, str], ...] = (
    ("containerd", "/run/containerd/containerd.sock"),
    ("cri-o", "/run/crio/crio.sock"),
    ("docker", "/var/run/docker.sock"),
)

_CGROUP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("containerd", re.compile(r"cri-containerd-([0-9a-f]{12,64})\.scope", re.IGNORECASE)),
    ("docker", re.compile(r"docker-([0-9a-f]{12,64})\.scope", re.IGNORECASE)),
    ("podman", re.compile(r"libpod-([0-9a-f]{12,64})\.scope", re.IGNORECASE)),
    ("containerd", re.compile(r"/kubepods[^/]*(?:/[^/]+)*/([0-9a-f]{64})(?:$|\s)", re.IGNORECASE)),
    ("docker", re.compile(r"/docker/([0-9a-f]{64})(?:$|\s)", re.IGNORECASE)),
)

_DEVICE_PREFIXES = ("/dev/davinci", "/dev/nvidia", "/dev/kfd", "/dev/dri/renderD")


def _safe_read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def expand_numa_ranges(spec: str) -> tuple[int, ...]:
    """Expand Linux sysfs cpulist/node range string (e.g. '0-1,4') into sorted ints."""
    out: set[int] = set()
    for part in str(spec or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            lo_s, _, hi_s = tok.partition("-")
            if lo_s.isdigit() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                if 0 <= lo <= hi <= 1024:
                    out.update(range(lo, hi + 1))
        elif tok.isdigit():
            out.add(int(tok))
    return tuple(sorted(out))


def parse_cgroup_container_id(cgroup_text: str) -> tuple[str, str]:
    """Extract (runtime, short_container_id) from cgroup v1 or v2 text."""
    if not cgroup_text:
        return "", ""
    for line in cgroup_text.splitlines():
        for runtime, pattern in _CGROUP_PATTERNS:
            m = pattern.search(line)
            if m:
                return runtime, m.group(1).lower()[:12]
    return "", ""


def filter_safe_env(raw_env: Any) -> dict[str, str]:
    """Keep only whitelisted non-secret topology environment variables."""
    pairs: list[tuple[str, str]] = []
    if isinstance(raw_env, Mapping):
        pairs = [(str(k), str(v)) for k, v in raw_env.items()]
    elif isinstance(raw_env, (list, tuple)):
        for item in raw_env:
            if isinstance(item, Mapping):
                if "key" in item:
                    pairs.append((str(item.get("key", "")), str(item.get("value", ""))))
                elif "name" in item and "value" in item and item.get("value") is not None:
                    pairs.append((str(item.get("name", "")), str(item.get("value", ""))))
            elif isinstance(item, str) and "=" in item:
                k, _, v = item.partition("=")
                pairs.append((k.strip(), v))
    out: dict[str, str] = {}
    for k, v in pairs:
        if not k or _SECRET_ENV_RE.search(k):
            continue
        if k in _ENV_ALLOW_EXACT or any(k.startswith(p) for p in _ENV_ALLOW_PREFIXES):
            out[k] = v[:256]
    return out


def _detect_local_ips() -> tuple[str, ...]:
    ips: set[str] = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and not ip.startswith("0."):
                ips.add(ip)
    except OSError:
        pass
    return tuple(sorted(ips))


def _infer_interconnect(vendor: str, runner: CommandRunnerPort | None, warnings: list[str]) -> str:
    low_vendor = vendor.lower()
    if runner is not None:
        if low_vendor == "ascend":
            res = runner.run([resolve_npu_smi_bin(), "info", "-t", "topo"], timeout_sec=3.0)
            if res.ok and res.stdout:
                txt = res.stdout.upper()
                return "hccs" if "HCCS" in txt else ("roce" if "ROCE" in txt else "pcie")
        elif low_vendor == "hygon":
            res = runner.run([resolve_hy_smi_bin(), "--showtopo"], timeout_sec=3.0)
            if res.ok and res.stdout:
                txt = res.stdout.upper()
                if "XGMI" in txt or "HSL" in txt:
                    return "xgmi"
                return "pcie"
        elif low_vendor == "nvidia":
            res = runner.run([resolve_nvidia_smi_bin(), "topo", "-m"], timeout_sec=3.0)
            if res.ok and res.stdout:
                txt = res.stdout.upper()
                return "nvlink" if "NV" in txt else "pcie"
    if low_vendor == "ascend":
        return "hccs"
    if low_vendor == "hygon":
        return "xgmi"
    return "unknown"


def _build_default_devices(
    *,
    vendor: str,
    card_model: str,
    card_count: int,
    hbm_per_card_gib: float,
    device_numa_map: Mapping[int, int | None] | None = None,
) -> tuple[AcceleratorDevice, ...]:
    count = max(0, min(int(card_count), 64))
    numa_map = device_numa_map or {}
    devices: list[AcceleratorDevice] = []
    for idx in range(count):
        devices.append(
            AcceleratorDevice(
                device_id=f"{vendor}:{idx}",
                vendor=vendor,
                model=card_model,
                numa_node=numa_map.get(idx),
                hbm_total_gib=float(hbm_per_card_gib or 0.0),
                health="ok",
            )
        )
    return tuple(devices)


def probe_hardware_fabric(
    *,
    vendor: str,
    arch: str,
    card_model: str = "",
    card_count: int = 0,
    hbm_per_card_gib: float = 0.0,
    host_ip: str = "",
    runner: CommandRunnerPort | None = None,
    fs_root: Path = Path("/"),
) -> tuple[HardwareFabric, list[str]]:
    """Collect NUMA layout, RDMA/RoCE NICs, interconnect hints, and local IPv4s."""
    warnings: list[str] = []
    root = Path(fs_root)
    numa_text = _safe_read_text(root / "sys/devices/system/node/online")
    numa_nodes = expand_numa_ranges(numa_text)

    rdma_dir = root / "sys/class/infiniband"
    rdma_ifaces: list[str] = []
    if rdma_dir.is_dir():
        try:
            rdma_ifaces = sorted(p.name for p in rdma_dir.iterdir() if p.name)
        except OSError as exc:
            warnings.append(f"rdma_scan_failed: {exc}")

    ips = set(_detect_local_ips())
    if host_ip and host_ip not in ("0.0.0.0", "127.0.0.1", "::1"):
        ips.add(host_ip)

    interconnect = _infer_interconnect(vendor, runner, warnings)
    device_numa_map = probe_device_numa_nodes(
        vendor=vendor,
        card_count=card_count,
        runner=runner,
        fs_root=root,
    )
    devices = _build_default_devices(
        vendor=vendor,
        card_model=card_model,
        card_count=card_count,
        hbm_per_card_gib=hbm_per_card_gib,
        device_numa_map=device_numa_map,
    )
    fabric = HardwareFabric(
        vendor=vendor,
        arch=arch,
        card_model=card_model,
        card_count=card_count,
        numa_nodes=numa_nodes,
        interconnect=interconnect,
        rdma_interfaces=tuple(rdma_ifaces),
        host_ips=tuple(sorted(ips)),
        devices=devices,
    )
    return fabric, warnings


def _extract_k8s_workload(labels: Mapping[str, str], annotations: Mapping[str, str]) -> tuple[str, str]:
    lws = labels.get("leaderworkerset.sigs.k8s.io/name") or annotations.get("leaderworkerset.sigs.k8s.io/name")
    if lws:
        return "LeaderWorkerSet", lws
    for kind, key in (
        ("StatefulSet", "statefulset.kubernetes.io/pod-name"),
        ("Deployment", "app.kubernetes.io/instance"),
        ("Deployment", "app"),
        ("Job", "job-name"),
    ):
        val = labels.get(key) or annotations.get(key)
        if val:
            return kind, val
    return "", ""


_INFERBENCH_HINT_KEYS = frozenset(
    {
        "inferbench.io/inference",
        "inferbench.io/engine",
        "inferbench.io/role",
        "inferbench.io/model",
        "inferbench.io/cluster",
        "inferbench.io/discovery-node-id",
    }
)
_K8S_SAFE_LABEL_KEYS = _INFERBENCH_HINT_KEYS | frozenset(
    {
        "io.kubernetes.pod.namespace",
        "io.kubernetes.pod.name",
        "io.kubernetes.pod.uid",
        "io.kubernetes.container.name",
        "leaderworkerset.sigs.k8s.io/name",
        "statefulset.kubernetes.io/pod-name",
        "app.kubernetes.io/instance",
        "app",
        "job-name",
    }
)
_K8S_SAFE_ANNOTATION_KEYS = _INFERBENCH_HINT_KEYS | frozenset(
    {
        "pod-ip",
        "cni.projectcalico.org/podIP",
        "cni.projectcalico.org/podIPs",
        "leaderworkerset.sigs.k8s.io/name",
        "statefulset.kubernetes.io/pod-name",
        "app.kubernetes.io/instance",
        "app",
        "job-name",
    }
)


def _sanitize_container_metadata(
    labels: Mapping[str, str],
    annotations: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Keep only topology/discovery metadata, dropping arbitrary runtime payloads."""
    return (
        {str(k): str(v) for k, v in labels.items() if str(k) in _K8S_SAFE_LABEL_KEYS},
        {str(k): str(v) for k, v in annotations.items() if str(k) in _K8S_SAFE_ANNOTATION_KEYS},
    )


def _parse_port_mapping_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if isinstance(raw, Mapping):
        nested = raw.get("portMappings") or raw.get("port_mappings") or raw.get("ports")
        if nested is not None:
            return _parse_port_mapping_items(nested)
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        container_port = item.get("container_port", item.get("containerPort"))
        host_port = item.get("host_port", item.get("hostPort"))
        try:
            cp = int(container_port)
        except (TypeError, ValueError):
            continue
        if not 1 <= cp <= 65535:
            continue
        try:
            hp = int(host_port) if host_port is not None else None
        except (TypeError, ValueError):
            hp = None
        if hp is not None and not 1 <= hp <= 65535:
            hp = None
        out.append(
            {
                "container_port": cp,
                "host_port": hp,
                "protocol": str(item.get("protocol") or "tcp").lower(),
            }
        )
    return out


def _extract_cri_port_mappings(*sources: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Best-effort extraction of CRI/CNI port mappings from persisted runtime metadata."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[int, int | None, str]] = set()
    for source in sources:
        candidates: list[Any] = [source]
        for key in (
            "io.kubernetes.cri.sandbox-port-mappings",
            "io.kubernetes.cri.port-mappings",
            "io.kubernetes.container.ports",
        ):
            if key in source:
                candidates.append(source[key])
        for candidate in candidates:
            for parsed in _parse_port_mapping_items(candidate):
                key = (int(parsed["container_port"]), parsed.get("host_port"), str(parsed.get("protocol")))
                if key not in seen:
                    seen.add(key)
                    found.append(parsed)
    return found


def _parse_crictl_containers(
    runner: CommandRunnerPort,
    warnings: list[str],
    fs_root: Path = Path("/"),
) -> list[ContainerWorkload]:
    ps_res = runner.run(["crictl", "ps", "-o", "json"], timeout_sec=4.0)
    if not ps_res.ok or not ps_res.stdout.strip():
        return []
    try:
        ps_data = json.loads(ps_res.stdout)
    except json.JSONDecodeError as exc:
        warnings.append(f"crictl_ps_parse_failed: {exc}")
        return []
    raw_items = ps_data.get("containers") if isinstance(ps_data, Mapping) else ps_data
    if not isinstance(raw_items, list):
        return []

    out: list[ContainerWorkload] = []
    for item in raw_items[:64]:
        if not isinstance(item, Mapping):
            continue
        full_id = str(item.get("id") or "")
        short_id = full_id[:12]
        if not full_id:
            continue
        labels = {str(k): str(v) for k, v in (item.get("labels") or {}).items()} if isinstance(item.get("labels"), Mapping) else {}
        annotations = {str(k): str(v) for k, v in (item.get("annotations") or {}).items()} if isinstance(item.get("annotations"), Mapping) else {}
        port_sources: list[Mapping[str, Any]] = [labels, annotations]
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        img_obj = item.get("image") if isinstance(item.get("image"), Mapping) else {}
        state_str = str(item.get("state") or "running").replace("CONTAINER_", "").lower()

        pid: int | None = None
        pod_ip = ""
        host_net = False
        devices: list[str] = []
        ports: list[dict[str, Any]] = []
        safe_env: dict[str, str] = {}
        cmdline: tuple[str, ...] = ()
        restart_count = int(meta.get("attempt", 0) or 0)
        started_at = ""

        insp = runner.run(["crictl", "inspect", full_id], timeout_sec=3.0)
        if insp.ok and insp.stdout.strip():
            try:
                insp_json = json.loads(insp.stdout)
                info = insp_json.get("info") if isinstance(insp_json, Mapping) else {}
                status = insp_json.get("status") if isinstance(insp_json, Mapping) else {}
                if isinstance(info, Mapping):
                    raw_pid = info.get("pid")
                    if isinstance(raw_pid, int) and raw_pid > 0:
                        pid = raw_pid
                    rspec = info.get("runtimeSpec") if isinstance(info.get("runtimeSpec"), Mapping) else {}
                    proc = rspec.get("process") if isinstance(rspec.get("process"), Mapping) else {}
                    safe_env = filter_safe_env(proc.get("env"))
                    raw_args = proc.get("args")
                    if isinstance(raw_args, list) and raw_args:
                        cmdline = redact_cmdline([str(arg) for arg in raw_args])
                    elif proc.get("command"):
                        cmdline = redact_cmdline([str(proc["command"])])
                    rspec_annotations = rspec.get("annotations")
                    if isinstance(rspec_annotations, Mapping):
                        port_sources.append(rspec_annotations)
                    linux = rspec.get("linux") if isinstance(rspec.get("linux"), Mapping) else {}
                    for dev in linux.get("devices") or ():
                        if isinstance(dev, Mapping) and dev.get("path"):
                            p = str(dev["path"])
                            if any(p.startswith(pref) for pref in _DEVICE_PREFIXES):
                                devices.append(p)
                    for ns in linux.get("namespaces") or ():
                        if isinstance(ns, Mapping) and ns.get("type") == "network" and not ns.get("path"):
                            host_net = True
                    if not host_net and not any(
                        isinstance(ns, Mapping) and ns.get("type") == "network" for ns in (linux.get("namespaces") or ())
                    ):
                        host_net = True
                if isinstance(status, Mapping):
                    port_sources.append(status)
                    started_at = str(status.get("startedAt") or "")
                    if isinstance(status.get("labels"), Mapping):
                        labels.update({str(k): str(v) for k, v in status["labels"].items()})
                    if isinstance(status.get("annotations"), Mapping):
                        annotations.update({str(k): str(v) for k, v in status["annotations"].items()})
                    pod_ip = str(annotations.get("pod-ip") or annotations.get("cni.projectcalico.org/podIP") or "").split("/")[0]
                    for mnt in status.get("mounts") or ():
                        if isinstance(mnt, Mapping) and mnt.get("containerPath"):
                            cp = str(mnt["containerPath"])
                            if any(cp.startswith(pref) for pref in _DEVICE_PREFIXES) and cp not in devices:
                                devices.append(cp)
            except json.JSONDecodeError as exc:
                warnings.append(f"crictl_inspect_{short_id}_failed: {exc}")

        if pid and not cmdline:
            cmdline = redact_cmdline(read_proc_cmdline(fs_root, pid))
        if pid and not pod_ip:
            pod_ip = read_proc_local_ip(fs_root, pid)

        ports = _extract_cri_port_mappings(*port_sources)
        ns_name = labels.get("io.kubernetes.pod.namespace", "")
        pod_name = labels.get("io.kubernetes.pod.name", "")
        pod_uid = labels.get("io.kubernetes.pod.uid", "")
        wk_kind, wk_name = _extract_k8s_workload(labels, annotations)
        safe_labels, safe_annotations = _sanitize_container_metadata(labels, annotations)
        ext_data: dict[str, Any] = {}
        if safe_env:
            ext_data["env"] = safe_env
        if cmdline:
            ext_data["cmdline"] = list(cmdline)

        out.append(
            ContainerWorkload(
                container_id=short_id,
                runtime="containerd",
                name=str(meta.get("name") or labels.get("io.kubernetes.container.name") or short_id),
                image=str(img_obj.get("image") or item.get("imageRef") or ""),
                status=state_str or "running",
                k8s_namespace=ns_name,
                k8s_pod_name=pod_name,
                k8s_pod_uid=pod_uid,
                k8s_pod_ip=pod_ip,
                k8s_workload_kind=wk_kind,
                k8s_workload_name=wk_name,
                labels=safe_labels,
                annotations=safe_annotations,
                host_network=host_net,
                pid=pid,
                allocated_devices=tuple(sorted(set(devices))),
                ports=tuple(ports),
                started_at=started_at,
                restart_count=restart_count,
                ext=ext_data,
            )
        )
    return out


def _parse_docker_containers(
    runner: CommandRunnerPort,
    cli: str,
    warnings: list[str],
    fs_root: Path = Path("/"),
) -> list[ContainerWorkload]:
    ps_res = runner.run([cli, "ps", "--no-trunc", "--format", "{{json .}}"], timeout_sec=4.0)
    if not ps_res.ok or not ps_res.stdout.strip():
        return []
    ids: list[str] = []
    for line in ps_res.stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
            if isinstance(row, Mapping) and row.get("ID"):
                ids.append(str(row["ID"]))
        except json.JSONDecodeError:
            continue
    if not ids:
        return []

    out: list[ContainerWorkload] = []
    for full_id in ids[:64]:
        insp = runner.run([cli, "inspect", full_id], timeout_sec=3.0)
        if not insp.ok or not insp.stdout.strip():
            continue
        try:
            arr = json.loads(insp.stdout)
            info = arr[0] if isinstance(arr, list) and arr else (arr if isinstance(arr, Mapping) else {})
        except json.JSONDecodeError as exc:
            warnings.append(f"{cli}_inspect_{full_id[:12]}_failed: {exc}")
            continue
        if not isinstance(info, Mapping):
            continue
        cfg = info.get("Config") if isinstance(info.get("Config"), Mapping) else {}
        state = info.get("State") if isinstance(info.get("State"), Mapping) else {}
        host_cfg = info.get("HostConfig") if isinstance(info.get("HostConfig"), Mapping) else {}
        net_set = info.get("NetworkSettings") if isinstance(info.get("NetworkSettings"), Mapping) else {}
        labels = {str(k): str(v) for k, v in (cfg.get("Labels") or {}).items()} if isinstance(cfg.get("Labels"), Mapping) else {}
        safe_env = filter_safe_env(cfg.get("Env"))
        raw_argv: list[str] = []
        for key in ("Entrypoint", "Cmd"):
            value = cfg.get(key)
            if isinstance(value, (list, tuple)):
                raw_argv.extend(str(v) for v in value if str(v))
            elif isinstance(value, str) and value.strip():
                raw_argv.append(value.strip())
        cmdline = redact_cmdline(raw_argv) if raw_argv else ()
        devices: list[str] = []
        for dev in host_cfg.get("Devices") or ():
            if isinstance(dev, Mapping):
                p = str(dev.get("PathInContainer") or dev.get("PathOnHost") or "")
                if any(p.startswith(pref) for pref in _DEVICE_PREFIXES):
                    devices.append(p)
        ports: list[dict[str, Any]] = []
        raw_ports = net_set.get("Ports") if isinstance(net_set.get("Ports"), Mapping) else {}
        for k, bindings in raw_ports.items():
            p_num_s, _, proto = str(k).partition("/")
            if not p_num_s.isdigit():
                continue
            host_port = None
            if isinstance(bindings, list) and bindings and isinstance(bindings[0], Mapping):
                hp = bindings[0].get("HostPort")
                host_port = int(hp) if str(hp).isdigit() else None
            ports.append({"container_port": int(p_num_s), "host_port": host_port, "protocol": proto or "tcp"})
        pod_ip = str(net_set.get("IPAddress") or "")
        net_mode = str(host_cfg.get("NetworkMode") or "")
        host_net = net_mode == "host"
        raw_pid = state.get("Pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and raw_pid > 0 else None
        if pid and not cmdline:
            cmdline = redact_cmdline(read_proc_cmdline(fs_root, pid))
        if pid and not pod_ip:
            pod_ip = read_proc_local_ip(fs_root, pid)
        ns_name = labels.get("io.kubernetes.pod.namespace", "")
        pod_name = labels.get("io.kubernetes.pod.name", "")
        pod_uid = labels.get("io.kubernetes.pod.uid", "")
        wk_kind, wk_name = _extract_k8s_workload(labels, {})
        safe_labels, safe_annotations = _sanitize_container_metadata(labels, {})
        ext_data: dict[str, Any] = {}
        if safe_env:
            ext_data["env"] = safe_env
        if cmdline:
            ext_data["cmdline"] = list(cmdline)
        out.append(
            ContainerWorkload(
                container_id=full_id[:12],
                runtime=cli,
                name=str(info.get("Name") or full_id[:12]).lstrip("/"),
                image=str(cfg.get("Image") or ""),
                status=str(state.get("Status") or "running").lower(),
                k8s_namespace=ns_name,
                k8s_pod_name=pod_name,
                k8s_pod_uid=pod_uid,
                k8s_pod_ip=pod_ip,
                k8s_workload_kind=wk_kind,
                k8s_workload_name=wk_name,
                labels=safe_labels,
                annotations=safe_annotations,
                host_network=host_net,
                pid=pid,
                allocated_devices=tuple(sorted(set(devices))),
                ports=tuple(ports),
                started_at=str(state.get("StartedAt") or ""),
                restart_count=int(info.get("RestartCount", 0) or 0),
                ext=ext_data,
            )
        )
    return out


def probe_k8s_and_containers(
    *,
    runner: CommandRunnerPort | None = None,
    fs_root: Path = Path("/"),
    env: Mapping[str, str] | None = None,
) -> tuple[K8sContext, tuple[ContainerWorkload, ...], list[str]]:
    """Detect Kubernetes node context and discover running containers via CRI/Docker/Podman."""
    warnings: list[str] = []
    root = Path(fs_root)
    environ = env if env is not None else os.environ

    runtime_name = "baremetal"
    runtime_socket = ""
    for name, sock in _CRI_SOCKETS:
        if (root / sock.lstrip("/")).exists():
            runtime_name = name
            runtime_socket = sock
            break

    sa_dir = root / "var/run/secrets/kubernetes.io/serviceaccount"
    kubelet_cfg = root / "var/lib/kubelet/config.yaml"
    in_k8s = bool(
        environ.get("KUBERNETES_SERVICE_HOST")
        or sa_dir.is_dir()
        or kubelet_cfg.is_file()
    )
    k8s_node_name = str(environ.get("NODE_NAME") or environ.get("KUBE_NODE_NAME") or "")
    cluster_name = str(environ.get("K8S_CLUSTER_NAME") or environ.get("CLUSTER_NAME") or "")
    pod_cidr = str(environ.get("POD_CIDR") or "")
    kubelet_version = ""

    containers: list[ContainerWorkload] = []
    if runner is not None:
        containers = _parse_crictl_containers(runner, warnings, fs_root=root)
        if containers:
            runtime_name = "containerd" if runtime_name == "baremetal" else runtime_name
        else:
            for cli in ("docker", "nerdctl", "podman"):
                found = _parse_docker_containers(runner, cli, warnings, fs_root=root)
                if found:
                    containers = found
                    runtime_name = cli
                    break

    if not in_k8s and any(c.k8s_pod_name or c.k8s_namespace for c in containers):
        in_k8s = True

    k8s_ctx = K8sContext(
        in_kubernetes=in_k8s,
        k8s_node_name=k8s_node_name,
        cluster_name=cluster_name,
        pod_cidr=pod_cidr,
        kubelet_version=kubelet_version,
        runtime_name=runtime_name,
        runtime_version="",
        runtime_socket=runtime_socket,
    )
    return k8s_ctx, tuple(containers), warnings
