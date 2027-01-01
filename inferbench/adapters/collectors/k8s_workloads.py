"""Read-only Kubernetes API workload discovery for Node Agents.

Uses only the in-cluster ServiceAccount and stdlib HTTP/TLS. The collector
lists Pods, Services, and Endpoints in the agent namespace and emits only
sanitized inference workload candidates; arbitrary labels, annotations, and
environment variables never leave this module.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.env_topology import filter_safe_env
from inferbench.domain.topology import ContainerWorkload

K8sApiGetFn = Callable[[str, float], tuple[int, str]]

_INFERENCE_LABEL = "inferbench.io/inference"
_ENGINE_LABEL = "inferbench.io/engine"
_ROLE_LABEL = "inferbench.io/role"
_MODEL_LABEL = "inferbench.io/model"
_CLUSTER_LABEL = "inferbench.io/cluster"
_DISCOVERY_NODE_LABEL = "inferbench.io/discovery-node-id"

_INFERBENCH_LABEL_KEYS = frozenset(
    {_INFERENCE_LABEL, _ENGINE_LABEL, _ROLE_LABEL, _MODEL_LABEL, _CLUSTER_LABEL, _DISCOVERY_NODE_LABEL}
)
_SAFE_LABEL_KEYS = _INFERBENCH_LABEL_KEYS | frozenset(
    {
        "app", "app.kubernetes.io/name", "app.kubernetes.io/instance", "app.kubernetes.io/component",
        "leaderworkerset.sigs.k8s.io/name", "statefulset.kubernetes.io/pod-name", "job-name",
    }
)
_SAFE_ANNOTATION_KEYS = _INFERBENCH_LABEL_KEYS | frozenset(
    {
        "pod-ip", "cni.projectcalico.org/podIP", "cni.projectcalico.org/podIPs",
        "leaderworkerset.sigs.k8s.io/name", "statefulset.kubernetes.io/pod-name",
        "app.kubernetes.io/instance", "app", "job-name",
    }
)
_ALLOWED_ROLES = frozenset({"unified", "prefill", "decode", "router", "coordinator", "exporter"})
_ENGINE_RE = re.compile(r"^[a-z0-9_.-]{1,32}$")
_PORT_FLAG_RE = re.compile(r"(?:--port|--http-port|-p)(?:=|\s+)(\d{1,5})\b")
_INFERENCE_TOKENS = (
    "vllm", "sglang", "sgl-router", "sgl_router", "mindie", "trtllm",
    "tensorrt", "triton", "text-generation", "ollama", "envoy", "nginx", "exporter",
)
_SGL_ROUTER_TOKENS = ("sgl-router", "sgl_router", "sglang_router", "sglang-router", "launch_router")
_ACCELERATOR_TOKENS = ("gpu", "ascend", "npu", "dcu", "hcu", "mig")
_SERVICE_ACCOUNT_DIR = Path("var/run/secrets/kubernetes.io/serviceaccount")
_MAX_API_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class K8sInferenceWorkload:
    """A sanitized inference container discovered through the Kubernetes API."""

    container: ContainerWorkload
    primary_port: int
    extra_ports: tuple[int, ...] = ()
    process_name: str = ""
    cmdline: tuple[str, ...] = ()
    engine_hint: str = ""
    role_hint: str = ""
    model_hints: tuple[str, ...] = ()
    cluster_hint: str = ""

    def analyze_kwargs(self, *, node_id: str, host_ip: str) -> dict[str, Any]:
        ns, pod = self.container.k8s_namespace, self.container.k8s_pod_name
        pod_ref = f"{ns}/{pod}" if ns else pod
        instance_key = f"{node_id}:{pod_ref}:{self.container.name}:{self.primary_port}"
        return {
            "node_id": node_id, "host_ip": host_ip, "port": self.primary_port, "pid": None,
            "process_name": self.process_name, "raw_cmdline": self.cmdline, "container": self.container,
            "extra_ports": self.extra_ports, "instance_id_override": instance_key,
            "engine_hint": self.engine_hint, "role_hint": self.role_hint, "model_hints": self.model_hints,
            "cluster_hint_override": self.cluster_hint, "serving_port_hint": self.primary_port,
        }


@dataclass(frozen=True)
class K8sDiscoveryResult:
    """Bounded, sanitized output from one Kubernetes API discovery pass."""

    containers: tuple[ContainerWorkload, ...] = ()
    workloads: tuple[K8sInferenceWorkload, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _str_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def _safe_read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _sanitize_metadata(
    labels: Mapping[str, str],
    annotations: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    return (
        {k: v[:256] for k, v in labels.items() if k in _SAFE_LABEL_KEYS},
        {k: v[:256] for k, v in annotations.items() if k in _SAFE_ANNOTATION_KEYS},
    )


def _truthy(value: str) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _engine_hint(raw: str) -> str:
    value = str(raw or "").strip().lower()
    return value if _ENGINE_RE.match(value) else ""


def _role_hint(raw: str) -> str:
    value = str(raw or "").strip().lower()
    return value if value in _ALLOWED_ROLES else ""


def _model_hints(raw: str) -> tuple[str, ...]:
    out: list[str] = []
    for item in str(raw or "").split(","):
        name = item.strip()[:128]
        if name and name not in out:
            out.append(name)
        if len(out) >= 8:
            break
    return tuple(out)


def _cluster_hint(raw: str) -> str:
    return str(raw or "").strip()[:128]


def _container_ports(spec: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    out: list[dict[str, Any]] = []
    for item in _items(spec.get("ports")):
        port = _mapping(item)
        try:
            container_port = int(port.get("containerPort"))
        except (TypeError, ValueError):
            continue
        if not 1 <= container_port <= 65535:
            continue
        host_port = port.get("hostPort")
        try:
            parsed_host = int(host_port) if host_port is not None else None
        except (TypeError, ValueError):
            parsed_host = None
        if parsed_host is not None and not 1 <= parsed_host <= 65535:
            parsed_host = None
        entry: dict[str, Any] = {
            "container_port": container_port,
            "host_port": parsed_host,
            "protocol": str(port.get("protocol") or "tcp").lower(),
        }
        name = str(port.get("name") or "").strip()[:64]
        if name:
            entry["name"] = name
        out.append(entry)
    return tuple(out)


def _port_from_cmdline(cmdline: tuple[str, ...]) -> int:
    match = _PORT_FLAG_RE.search(" ".join(cmdline))
    if not match:
        return 0
    port = int(match.group(1))
    return port if 1 <= port <= 65535 else 0


def _looks_like_inference(container_name: str, image: str, cmdline: tuple[str, ...]) -> bool:
    haystack = " ".join((container_name, image, *cmdline)).lower()
    return any(token in haystack for token in _INFERENCE_TOKENS)


def _workload_identity(
    pod: Mapping[str, Any],
    labels: Mapping[str, str],
    annotations: Mapping[str, str],
) -> tuple[str, str]:
    for kind, key in (
        ("LeaderWorkerSet", "leaderworkerset.sigs.k8s.io/name"),
        ("StatefulSet", "statefulset.kubernetes.io/pod-name"),
        ("Deployment", "app.kubernetes.io/instance"),
        ("Deployment", "app"),
        ("Job", "job-name"),
    ):
        value = labels.get(key) or annotations.get(key)
        if value:
            return kind, value[:128]
    for owner in _items(_mapping(pod.get("metadata")).get("ownerReferences")):
        obj = _mapping(owner)
        kind = str(obj.get("kind") or "")
        name = str(obj.get("name") or "")
        if kind and name:
            return kind[:64], name[:128]
    return "", ""


def _accelerator_devices(spec: Mapping[str, Any]) -> tuple[str, ...]:
    resources = _mapping(spec.get("resources"))
    quantities: dict[str, Any] = {}
    quantities.update(_mapping(resources.get("requests")))
    quantities.update(_mapping(resources.get("limits")))
    devices: list[str] = []
    for resource_name, raw_qty in sorted(quantities.items()):
        key = str(resource_name)
        low = key.lower()
        if "/" not in key or not any(token in low for token in _ACCELERATOR_TOKENS):
            continue
        try:
            count = int(float(str(raw_qty).strip()))
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        for idx in range(min(count, 64)):
            devices.append(f"k8s:{key}:{idx}")
    return tuple(devices[:64])


def _owner_node_id(labels: Mapping[str, str], annotations: Mapping[str, str]) -> str:
    return labels.get(_DISCOVERY_NODE_LABEL) or annotations.get(_DISCOVERY_NODE_LABEL) or ""


def _resolve_namespace(explicit: str, env: Mapping[str, str], root: Path) -> str:
    for value in (explicit, env.get("POD_NAMESPACE"), env.get("INFERBENCH_K8S_NAMESPACE")):
        if str(value or "").strip():
            return str(value).strip()
    return _safe_read_text(root / _SERVICE_ACCOUNT_DIR / "namespace")


def _resolve_target_namespaces(explicit: str, env: Mapping[str, str], root: Path) -> tuple[list[str], str]:
    """Return (target_namespaces, own_namespace). ['*'] requests cluster-wide listing."""
    own = _resolve_namespace(explicit, env, root)
    if explicit:
        return [explicit.strip()], own
    raw_multi = str(env.get("INFERBENCH_K8S_NAMESPACES") or "").strip()
    if not raw_multi:
        return ([own] if own else []), own
    if raw_multi == "*":
        return ["*"], own
    parsed = [ns.strip() for ns in raw_multi.split(",") if ns.strip()]
    deduped = list(dict.fromkeys(parsed))
    return (deduped if deduped else ([own] if own else [])), own


def _in_cluster_getter(
    root: Path,
    env: Mapping[str, str],
    warnings: list[str],
) -> K8sApiGetFn | None:
    host = str(env.get("KUBERNETES_SERVICE_HOST") or "").strip()
    if not host:
        return None
    token = _safe_read_text(root / _SERVICE_ACCOUNT_DIR / "token")
    if not token:
        warnings.append("k8s_api_token_missing")
        return None
    port = str(
        env.get("KUBERNETES_SERVICE_PORT_HTTPS")
        or env.get("KUBERNETES_SERVICE_PORT")
        or "443"
    ).strip()
    ca_path = root / _SERVICE_ACCOUNT_DIR / "ca.crt"
    try:
        context = ssl.create_default_context(cafile=str(ca_path)) if ca_path.is_file() else ssl.create_default_context()
    except (OSError, ssl.SSLError) as exc:
        warnings.append(f"k8s_api_ssl_context_failed: {type(exc).__name__}")
        return None
    url_host = host if ":" not in host or host.startswith("[") else f"[{host}]"
    base_url = f"https://{url_host}:{port}"

    def _get(path: str, timeout_sec: float) -> tuple[int, str]:
        request = urllib.request.Request(
            f"{base_url}{path}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
        )
        with opener.open(request, timeout=max(0.5, min(timeout_sec, 3.0))) as resp:
            raw = resp.read(_MAX_API_BYTES)
            return int(resp.status), raw.decode("utf-8", errors="replace")

    return _get


def _list_resource_with_status(
    getter: K8sApiGetFn,
    namespace: str,
    resource: str,
    warnings: list[str],
    timeout_sec: float,
) -> tuple[list[Any], int]:
    if namespace == "*":
        path = f"/api/v1/{resource}"
    else:
        path = f"/api/v1/namespaces/{urllib.parse.quote(namespace, safe='')}/{resource}"
    try:
        status, body = getter(path, max(0.5, min(timeout_sec, 3.0)))
    except Exception as exc:  # noqa: BLE001 - network boundary; report type only
        warnings.append(f"k8s_{resource}_list_failed: {type(exc).__name__}")
        return [], 0
    code = int(status)
    if not 200 <= code < 300:
        warnings.append(f"k8s_{resource}_list_http_{code}")
        return [], code
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as exc:
        warnings.append(f"k8s_{resource}_list_parse_failed: {type(exc).__name__}")
        return [], code
    return _items(_mapping(payload).get("items")), code


def _service_records(
    services: list[Any],
    endpoints: list[Any],
    default_namespace: str,
) -> tuple[list[dict[str, Any]], int]:
    endpoint_map: dict[tuple[str, str], dict[str, Any]] = {}
    for item in endpoints:
        obj = _mapping(item)
        meta = _mapping(obj.get("metadata"))
        namespace = str(meta.get("namespace") or default_namespace)
        name = str(meta.get("name") or "")
        if not name:
            continue
        ready: set[str] = set()
        not_ready: set[str] = set()
        for subset in _items(obj.get("subsets")):
            sub = _mapping(subset)
            for addr in _items(sub.get("addresses")):
                ip = str(_mapping(addr).get("ip") or "").strip()
                if ip:
                    ready.add(ip)
            for addr in _items(sub.get("notReadyAddresses")):
                ip = str(_mapping(addr).get("ip") or "").strip()
                if ip:
                    not_ready.add(ip)
        endpoint_map[(namespace, name)] = {
            "ready_ips": ready,
            "not_ready_ips": not_ready,
            "has_endpoints": bool(ready or not_ready),
        }

    records: list[dict[str, Any]] = []
    for item in services:
        obj = _mapping(item)
        meta = _mapping(obj.get("metadata"))
        namespace = str(meta.get("namespace") or default_namespace)
        name = str(meta.get("name") or "")
        spec = _mapping(obj.get("spec"))
        selector = _str_map(spec.get("selector"))
        if not name or not selector:
            continue
        ports: list[dict[str, Any]] = []
        for raw_port in _items(spec.get("ports")):
            port_obj = _mapping(raw_port)
            try:
                port = int(port_obj.get("port"))
            except (TypeError, ValueError):
                continue
            target = port_obj.get("targetPort")
            target_port: int | str | None = None
            if isinstance(target, int) and 1 <= target <= 65535:
                target_port = target
            elif isinstance(target, str) and target.strip():
                stripped = target.strip()
                target_port = int(stripped) if stripped.isdigit() else stripped[:64]
            raw_node_port = port_obj.get("nodePort")
            try:
                node_port = int(raw_node_port) if raw_node_port is not None else None
            except (TypeError, ValueError):
                node_port = None
            if node_port is not None and not 1 <= node_port <= 65535:
                node_port = None
            ports.append(
                {
                    "name": str(port_obj.get("name") or "")[:64],
                    "port": port,
                    "target_port": target_port,
                    "node_port": node_port,
                    "protocol": str(port_obj.get("protocol") or "tcp").strip().lower(),
                }
            )
        ep = endpoint_map.get((namespace, name), {})
        records.append(
            {
                "name": name,
                "namespace": namespace,
                "selector": selector,
                "ports": ports,
                "ready_ips": set(ep.get("ready_ips") or set()),
                "not_ready_ips": set(ep.get("not_ready_ips") or set()),
                "has_endpoints": bool(ep.get("has_endpoints")),
            }
        )
    return records, len(endpoint_map)


def _matched_services(
    pod_labels: Mapping[str, str],
    pod_ip: str,
    records: list[dict[str, Any]],
) -> list[str]:
    matched: list[str] = []
    for record in records:
        selector = record["selector"]
        if not all(pod_labels.get(k) == v for k, v in selector.items()):
            continue
        if record["has_endpoints"] and pod_ip:
            if pod_ip not in record["ready_ips"] and pod_ip not in record["not_ready_ips"]:
                continue
        matched.append(record["name"])
    return sorted(set(matched))


def _resolve_target_container_port(
    container_ports: tuple[dict[str, Any], ...],
    *,
    target_port: int | str | None,
    service_port: int,
    protocol: str = "tcp",
) -> int | None:
    proto = str(protocol or "tcp").strip().lower()
    proto_ports = tuple(
        p for p in container_ports if str(p.get("protocol") or "tcp").strip().lower() == proto
    )
    declared = {int(p["container_port"]) for p in proto_ports}
    if isinstance(target_port, int):
        return target_port if target_port in declared else None
    if isinstance(target_port, str) and target_port.strip():
        text = target_port.strip()
        if text.isdigit():
            port_num = int(text)
            return port_num if port_num in declared else None
        for port_entry in proto_ports:
            if str(port_entry.get("name") or "") == text:
                return int(port_entry["container_port"])
        return None
    return service_port if service_port in declared else None


def _node_port_mappings(
    container_ports: tuple[dict[str, Any], ...],
    matched_services: list[str],
    service_records: list[dict[str, Any]],
    pod_ip: str,
) -> dict[str, int]:
    """Return an unambiguous ``container_port -> nodePort`` map for this pod.

    A Service NodePort is attributed to the pod only when the Service Endpoints
    contain exactly this pod's IP (otherwise the NodePort may route to another
    pod) and a TCP container port resolves to a single TCP NodePort. Conflicts
    are dropped so the preflight attribution fails closed to node-level totals.
    """
    by_name = {str(rec.get("name") or ""): rec for rec in service_records}
    candidates: dict[int, set[int]] = {}
    for svc_name in matched_services:
        rec = by_name.get(svc_name)
        if not rec:
            continue
        ep_ips = set(rec.get("ready_ips") or ()) | set(rec.get("not_ready_ips") or ())
        if not pod_ip or ep_ips != {pod_ip}:
            continue
        for port_entry in rec.get("ports") or ():
            if not isinstance(port_entry, Mapping):
                continue
            if str(port_entry.get("protocol") or "tcp").strip().lower() != "tcp":
                continue
            node_port = port_entry.get("node_port")
            if not isinstance(node_port, int):
                continue
            service_port = port_entry.get("port")
            container_port = _resolve_target_container_port(
                container_ports,
                target_port=port_entry.get("target_port"),
                service_port=service_port if isinstance(service_port, int) else 0,
                protocol="tcp",
            )
            if container_port is None:
                continue
            candidates.setdefault(container_port, set()).add(node_port)
    mapping: dict[str, int] = {}
    for container_port, node_ports in sorted(candidates.items()):
        if len(node_ports) == 1:
            mapping[str(container_port)] = next(iter(node_ports))
    return mapping


def _primary_and_extra_ports(
    ports: tuple[dict[str, Any], ...],
    cmdline: tuple[str, ...],
    watch_ports: tuple[int, ...],
    explicit: bool,
) -> tuple[int, tuple[int, ...]]:
    declared = [
        int(p["container_port"])
        for p in ports
        if str(p.get("protocol") or "tcp").strip().lower() == "tcp"
    ]
    cli_port = _port_from_cmdline(cmdline)
    watch_set = set(watch_ports)
    candidates: list[int] = []
    if cli_port:
        candidates.append(cli_port)
    candidates.extend(p for p in watch_ports if p in declared)
    candidates.extend(declared)
    if not candidates:
        return 0, ()
    primary = candidates[0]
    if not explicit and primary not in watch_set and not any(p in watch_set for p in declared):
        return 0, ()
    if not explicit and primary not in watch_set:
        primary = next(p for p in watch_ports if p in declared)
    extras = sorted({p for p in (*declared, cli_port) if p and p != primary})
    return primary, tuple(extras)


def _container_status(pod_status: Mapping[str, Any], container_name: str) -> dict[str, Any]:
    for item in _items(pod_status.get("containerStatuses")):
        obj = _mapping(item)
        if str(obj.get("name") or "") == container_name:
            return dict(obj)
    return {}


def _shm_size_limit(pod_spec: Mapping[str, Any], container_spec: Mapping[str, Any]) -> str:
    shm_names = {
        str(_mapping(vm).get("name") or "").strip()
        for vm in _items(container_spec.get("volumeMounts"))
        if str(_mapping(vm).get("mountPath") or "").rstrip("/") == "/dev/shm"
    } - {""}
    for raw_vol in _items(pod_spec.get("volumes")) if shm_names else ():
        vol = _mapping(raw_vol)
        empty_dir = _mapping(vol.get("emptyDir"))
        if str(vol.get("name") or "").strip() in shm_names and str(empty_dir.get("medium") or "").strip().lower() == "memory":
            return str(empty_dir.get("sizeLimit") or "").strip()[:32] or "unbounded"
    return ""


def _container_memory_audit(
    pod_spec: Mapping[str, Any],
    pod_status: Mapping[str, Any],
    container_spec: Mapping[str, Any],
    container_status: Mapping[str, Any],
) -> dict[str, Any]:
    res = _mapping(container_spec.get("resources"))
    audit: dict[str, Any] = {
        "memory_request": str(_mapping(res.get("requests")).get("memory") or "").strip()[:32],
        "memory_limit": str(_mapping(res.get("limits")).get("memory") or "").strip()[:32],
    }
    if qos := str(pod_status.get("qosClass") or "").strip()[:32]:
        audit["qos_class"] = qos
    if shm_limit := _shm_size_limit(pod_spec, container_spec):
        audit["shm_size_limit"] = shm_limit
    term = _mapping(_mapping(container_status.get("lastState")).get("terminated"))
    if reason := re.sub(r"[^A-Za-z0-9_.-]", "", str(term.get("reason") or "").strip())[:64]:
        audit["last_terminated_reason"] = reason
        if isinstance(term.get("exitCode"), int):
            audit["last_terminated_exit_code"] = term["exitCode"]
    return audit


def discover_k8s_inference_workloads(
    *,
    node_id: str,
    k8s_node_name: str = "",
    agent_pod_name: str = "",
    agent_pod_ip: str = "",
    namespace: str = "",
    watch_ports: tuple[int, ...] = (),
    api_get: K8sApiGetFn | None = None,
    fs_root: Path = Path("/"),
    env: Mapping[str, str] | None = None,
    timeout_sec: float = 3.0,
) -> K8sDiscoveryResult:
    """Discover sanitized inference workloads from the Kubernetes API.

    Ownership is explicit: a Pod must either carry ``inferbench.io/discovery-node-id``
    matching ``node_id`` (intended for multi-agent/simulated nodes) or run on the
    physical node named by ``NODE_NAME`` (the DaemonSet production path).
    """
    root = Path(fs_root)
    environ = env if env is not None else os.environ
    target_namespaces, own_namespace = _resolve_target_namespaces(namespace, environ, root)
    if not target_namespaces:
        return K8sDiscoveryResult(summary={"enabled": False, "reason": "namespace_unavailable"})
    eff_namespace = own_namespace or (target_namespaces[0] if target_namespaces[0] != "*" else "default")

    warnings: list[str] = []
    getter = api_get
    if getter is None:
        getter = _in_cluster_getter(root, environ, warnings)
    if getter is None:
        summary = {"enabled": False, "reason": "in_cluster_api_unavailable"}
        return K8sDiscoveryResult(summary=summary, warnings=tuple(warnings))

    pods: list[Any] = []
    services: list[Any] = []
    endpoints: list[Any] = []
    if target_namespaces == ["*"]:
        p_items, p_code = _list_resource_with_status(getter, "*", "pods", warnings, timeout_sec)
        if p_code == 403 and own_namespace:
            warnings.append(f"k8s_cluster_wide_403_fallback:{own_namespace}")
            target_namespaces = [own_namespace]
        else:
            pods.extend(p_items)
            s_items, _ = _list_resource_with_status(getter, "*", "services", warnings, timeout_sec)
            e_items, _ = _list_resource_with_status(getter, "*", "endpoints", warnings, timeout_sec)
            services.extend(s_items)
            endpoints.extend(e_items)
            target_namespaces = []
    for ns in target_namespaces:
        p_items, p_code = _list_resource_with_status(getter, ns, "pods", warnings, timeout_sec)
        if p_code == 403 and own_namespace and ns != own_namespace:
            warnings.append(f"k8s_namespace_403_skipped:{ns}")
            continue
        pods.extend(p_items)
        s_items, _ = _list_resource_with_status(getter, ns, "services", warnings, timeout_sec)
        e_items, _ = _list_resource_with_status(getter, ns, "endpoints", warnings, timeout_sec)
        services.extend(s_items)
        endpoints.extend(e_items)
    service_records, endpoint_count = _service_records(services, endpoints, eff_namespace)
    effective_node_name = k8s_node_name
    if not effective_node_name:
        for raw_pod in pods:
            pod = _mapping(raw_pod)
            metadata = _mapping(pod.get("metadata"))
            status = _mapping(pod.get("status"))
            pod_name = str(metadata.get("name") or "")
            pod_ip = str(status.get("podIP") or "")
            if (agent_pod_name and pod_name == agent_pod_name) or (agent_pod_ip and pod_ip == agent_pod_ip):
                effective_node_name = str(_mapping(pod.get("spec")).get("nodeName") or "")
                break

    containers: list[ContainerWorkload] = []
    workloads: list[K8sInferenceWorkload] = []
    pods_claimed = 0
    matched_service_names: set[str] = set()

    for raw_pod in pods:
        pod = _mapping(raw_pod)
        metadata = _mapping(pod.get("metadata"))
        spec = _mapping(pod.get("spec"))
        status = _mapping(pod.get("status"))
        pod_name = str(metadata.get("name") or "")
        pod_namespace = str(metadata.get("namespace") or eff_namespace)
        if not pod_name or str(status.get("phase") or "").lower() != "running":
            continue
        if metadata.get("deletionTimestamp"):
            continue
        labels = _str_map(metadata.get("labels"))
        annotations = _str_map(metadata.get("annotations"))
        owner_node = _owner_node_id(labels, annotations)
        if owner_node:
            if owner_node != node_id:
                continue
        elif not effective_node_name or str(spec.get("nodeName") or "") != effective_node_name:
            continue

        pods_claimed += 1
        pod_uid = str(metadata.get("uid") or f"{pod_namespace}/{pod_name}")
        pod_ip = str(status.get("podIP") or "").strip()
        if not pod_ip:
            pod_ips = _items(status.get("podIPs"))
            if pod_ips:
                pod_ip = str(_mapping(pod_ips[0]).get("ip") or "").strip()
        pod_labels = labels
        matched = _matched_services(pod_labels, pod_ip, service_records)
        for svc_name in matched:
            matched_service_names.add(svc_name)
        safe_labels, safe_annotations = _sanitize_metadata(labels, annotations)
        workload_kind, workload_name = _workload_identity(pod, labels, annotations)
        explicit_inference = _truthy(labels.get(_INFERENCE_LABEL) or annotations.get(_INFERENCE_LABEL))
        engine_override = _engine_hint(labels.get(_ENGINE_LABEL) or annotations.get(_ENGINE_LABEL))
        role_override = _role_hint(labels.get(_ROLE_LABEL) or annotations.get(_ROLE_LABEL))
        model_override = _model_hints(labels.get(_MODEL_LABEL) or annotations.get(_MODEL_LABEL))
        cluster_override = _cluster_hint(labels.get(_CLUSTER_LABEL) or annotations.get(_CLUSTER_LABEL))
        pod_host_network = bool(spec.get("hostNetwork", False))
        host_uid = re.sub(r"[^a-zA-Z0-9]", "", pod_uid)[:12] or re.sub(r"[^a-zA-Z0-9]", "", pod_name)[:12]

        for raw_container in _items(spec.get("containers")):
            container_spec = _mapping(raw_container)
            container_name = str(container_spec.get("name") or "").strip()
            image = str(container_spec.get("image") or "").strip()
            if not container_name:
                continue
            container_status = _container_status(status, container_name)
            state = _mapping(container_status.get("state"))
            if state and not _mapping(state.get("running")):
                if _mapping(state.get("waiting")) or _mapping(state.get("terminated")):
                    continue
            command = tuple(str(x) for x in _items(container_spec.get("command")))
            args = tuple(str(x) for x in _items(container_spec.get("args")))
            cmdline = command + args
            ports = _container_ports(container_spec)
            explicit = explicit_inference or bool(engine_override)
            if not explicit and not _looks_like_inference(container_name, image, cmdline):
                continue
            primary_port, extra_ports = _primary_and_extra_ports(ports, cmdline, watch_ports, explicit)
            if not primary_port:
                continue
            process_name = container_name
            engine_hint_value = engine_override
            role_hint_value = role_override
            if not engine_hint_value:
                haystack = " ".join((container_name, image, *cmdline)).lower()
                if any(tok in haystack for tok in _SGL_ROUTER_TOKENS):
                    engine_hint_value = "sglang_router"
                    role_hint_value = role_hint_value or "router"
            cluster_hint = (
                cluster_override
                or labels.get("leaderworkerset.sigs.k8s.io/name")
                or labels.get("app.kubernetes.io/instance")
                or ""
            )
            safe_env = filter_safe_env(container_spec.get("env"))
            k8s_meta: dict[str, Any] = {
                "node_name": str(spec.get("nodeName") or "")[:128],
                "services": matched,
                **_container_memory_audit(spec, status, container_spec, container_status),
            }
            node_ports = _node_port_mappings(ports, matched, service_records, pod_ip)
            if node_ports:
                k8s_meta["node_ports"] = node_ports
            safe_ext: dict[str, Any] = {"k8s": k8s_meta}
            if safe_env:
                safe_ext["env"] = safe_env
            cid = f"k8s-{host_uid}-{container_name}"[:80]
            container = ContainerWorkload(
                container_id=cid, runtime="kubernetes", name=container_name[:128], image=image[:256],
                status="running", k8s_namespace=pod_namespace[:128], k8s_pod_name=pod_name[:253],
                k8s_pod_uid=pod_uid[:128], k8s_pod_ip=pod_ip[:64], k8s_workload_kind=workload_kind[:64],
                k8s_workload_name=workload_name[:128], labels=safe_labels, annotations=safe_annotations,
                host_network=pod_host_network, pid=None, allocated_devices=_accelerator_devices(container_spec),
                ports=tuple(dict(port) for port in ports),
                started_at=str(container_status.get("startedAt") or status.get("startTime") or ""),
                restart_count=int(container_status.get("restartCount") or 0), ext=safe_ext,
            )
            containers.append(container)
            workloads.append(
                K8sInferenceWorkload(
                    container=container, primary_port=primary_port, extra_ports=extra_ports,
                    process_name=process_name, cmdline=cmdline, engine_hint=engine_hint_value,
                    role_hint=role_hint_value, model_hints=model_override, cluster_hint=cluster_hint,
                )
            )

    containers.sort(key=lambda c: c.container_id)
    workloads.sort(key=lambda w: (w.primary_port, w.container.container_id))
    summary = {
        "enabled": True, "pods_scanned": len(pods), "pods_claimed": pods_claimed,
        "containers_discovered": len(containers), "services_scanned": len(services),
        "endpoints_scanned": endpoint_count, "services_matched": len(matched_service_names),
    }
    return K8sDiscoveryResult(
        containers=tuple(containers), workloads=tuple(workloads),
        summary=summary, warnings=tuple(dict.fromkeys(warnings)),
    )
