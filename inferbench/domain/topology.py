"""Pure immutable domain models for volatile node environment and global inference topology.

Zero I/O and zero external framework dependencies; safe for node agents
and control-plane persistence/serialization.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from typing import Any

TOPOLOGY_SCHEMA_VERSION = "2.0"

_VOLATILE_FINGERPRINT_KEYS = frozenset(
    {
        "collected_at",
        "probe_duration_ms",
        "latency_ms",
        "received_at",
        "started_at",
        "freshness",
        "age_sec",
        "fingerprint",
        "warnings",
        "revision_no",
    }
)


def _known_values(
    cls: type[Any],
    data: Mapping[str, Any],
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    raw = {**(defaults or {}), **data}
    return {f.name: raw[f.name] for f in fields(cls) if f.init and f.name in raw}


_SORT_IDENTITY_KEYS = ("instance_id", "container_id", "endpoint_id", "device_id")


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _strip_volatile(v)
            for k, v in value.items()
            if str(k) not in _VOLATILE_FINGERPRINT_KEYS
        }
    if isinstance(value, (list, tuple)):
        items = [_strip_volatile(v) for v in value]
        if items and all(isinstance(x, Mapping) for x in items):
            for key_name in _SORT_IDENTITY_KEYS:
                if all(key_name in x for x in items):
                    return sorted(items, key=lambda x: str(x.get(key_name, "")))
        return items
    return value


def canonical_topology_fingerprint(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint ignoring volatile timing metadata."""
    cleaned = _strip_volatile(payload)
    encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _str_tuple(val: Any) -> tuple[str, ...]:
    if not val:
        return ()
    return tuple(str(x) for x in val)


def _int_tuple(val: Any) -> tuple[int, ...]:
    if not val:
        return ()
    out: list[int] = []
    for x in val:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return tuple(out)


def _str_dict(val: Any) -> dict[str, str]:
    if not isinstance(val, Mapping):
        return {}
    return {str(k): str(v) for k, v in val.items()}


def _any_dict(val: Any) -> dict[str, Any]:
    if not isinstance(val, Mapping):
        return {}
    return {str(k): v for k, v in val.items()}


@dataclass(frozen=True)
class AcceleratorDevice:
    device_id: str
    vendor: str = ""
    model: str = ""
    bus_id: str = ""
    numa_node: int | None = None
    hbm_total_gib: float = 0.0
    health: str = "unknown"
    assigned_container_id: str = ""
    assigned_pids: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["assigned_pids"] = list(self.assigned_pids)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AcceleratorDevice:
        v = _known_values(cls, data)
        v["device_id"] = str(v.get("device_id", ""))
        v["vendor"] = str(v.get("vendor", ""))
        v["model"] = str(v.get("model", ""))
        v["bus_id"] = str(v.get("bus_id", ""))
        if v.get("numa_node") is not None:
            v["numa_node"] = int(v["numa_node"])
        v["hbm_total_gib"] = float(v.get("hbm_total_gib", 0.0) or 0.0)
        v["health"] = str(v.get("health", "unknown"))
        v["assigned_container_id"] = str(v.get("assigned_container_id", ""))
        v["assigned_pids"] = _int_tuple(v.get("assigned_pids"))
        return cls(**v)


@dataclass(frozen=True)
class HardwareFabric:
    vendor: str = "hygon"
    arch: str = "x86_64"
    card_model: str = ""
    card_count: int = 0
    numa_nodes: tuple[int, ...] = ()
    interconnect: str = "unknown"
    rdma_interfaces: tuple[str, ...] = ()
    host_ips: tuple[str, ...] = ()
    devices: tuple[AcceleratorDevice, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "arch": self.arch,
            "card_model": self.card_model,
            "card_count": self.card_count,
            "numa_nodes": list(self.numa_nodes),
            "interconnect": self.interconnect,
            "rdma_interfaces": list(self.rdma_interfaces),
            "host_ips": list(self.host_ips),
            "devices": [dev.to_dict() for dev in self.devices],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareFabric:
        v = _known_values(cls, data)
        v["vendor"] = str(v.get("vendor", "hygon"))
        v["arch"] = str(v.get("arch", "x86_64"))
        v["card_model"] = str(v.get("card_model", ""))
        v["card_count"] = int(v.get("card_count", 0) or 0)
        v["numa_nodes"] = _int_tuple(v.get("numa_nodes"))
        v["interconnect"] = str(v.get("interconnect", "unknown"))
        v["rdma_interfaces"] = _str_tuple(v.get("rdma_interfaces"))
        v["host_ips"] = _str_tuple(v.get("host_ips"))
        v["devices"] = tuple(
            AcceleratorDevice.from_dict(x) for x in (v.get("devices") or ()) if isinstance(x, Mapping)
        )
        return cls(**v)


@dataclass(frozen=True)
class K8sContext:
    in_kubernetes: bool = False
    k8s_node_name: str = ""
    cluster_name: str = ""
    pod_cidr: str = ""
    kubelet_version: str = ""
    runtime_name: str = "baremetal"
    runtime_version: str = ""
    runtime_socket: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> K8sContext:
        v = _known_values(cls, data)
        v["in_kubernetes"] = bool(v.get("in_kubernetes", False))
        for k in (
            "k8s_node_name",
            "cluster_name",
            "pod_cidr",
            "kubelet_version",
            "runtime_name",
            "runtime_version",
            "runtime_socket",
        ):
            if k in v:
                v[k] = str(v[k] or "")
        return cls(**v)


@dataclass(frozen=True)
class ContainerWorkload:
    container_id: str
    runtime: str = "unknown"
    name: str = ""
    image: str = ""
    status: str = "running"
    k8s_namespace: str = ""
    k8s_pod_name: str = ""
    k8s_pod_uid: str = ""
    k8s_pod_ip: str = ""
    k8s_workload_kind: str = ""
    k8s_workload_name: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)
    host_network: bool = False
    pid: int | None = None
    allocated_devices: tuple[str, ...] = ()
    ports: tuple[dict[str, Any], ...] = ()
    started_at: str = ""
    restart_count: int = 0
    ext: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["labels"] = dict(self.labels)
        d["annotations"] = dict(self.annotations)
        d["allocated_devices"] = list(self.allocated_devices)
        d["ports"] = [dict(p) for p in self.ports]
        d["ext"] = dict(self.ext)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContainerWorkload:
        v = _known_values(cls, data)
        v["container_id"] = str(v.get("container_id", ""))
        for k in (
            "runtime",
            "name",
            "image",
            "status",
            "k8s_namespace",
            "k8s_pod_name",
            "k8s_pod_uid",
            "k8s_pod_ip",
            "k8s_workload_kind",
            "k8s_workload_name",
            "started_at",
        ):
            if k in v:
                v[k] = str(v[k] or "")
        v["labels"] = _str_dict(v.get("labels"))
        v["annotations"] = _str_dict(v.get("annotations"))
        v["host_network"] = bool(v.get("host_network", False))
        if v.get("pid") is not None:
            try:
                v["pid"] = int(v["pid"])
            except (TypeError, ValueError):
                v["pid"] = None
        v["allocated_devices"] = _str_tuple(v.get("allocated_devices"))
        v["ports"] = tuple(dict(p) for p in (v.get("ports") or ()) if isinstance(p, Mapping))
        v["restart_count"] = int(v.get("restart_count", 0) or 0)
        v["ext"] = _any_dict(v.get("ext"))
        return cls(**v)


@dataclass(frozen=True)
class DiscoveredEndpoint:
    endpoint_id: str
    kind: str
    url: str
    host: str = ""
    port: int = 0
    path: str = ""
    protocol: str = "http"
    reachable: bool = False
    status_code: int | None = None
    latency_ms: float | None = None
    is_loadgen_target: bool = False
    is_metrics_target: bool = False
    metrics_format: str = ""
    sample_metrics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["sample_metrics"] = list(self.sample_metrics)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiscoveredEndpoint:
        v = _known_values(cls, data)
        v["endpoint_id"] = str(v.get("endpoint_id", ""))
        v["kind"] = str(v.get("kind", "openai_api"))
        v["url"] = str(v.get("url", ""))
        v["host"] = str(v.get("host", ""))
        v["port"] = int(v.get("port", 0) or 0)
        v["path"] = str(v.get("path", ""))
        v["protocol"] = str(v.get("protocol", "http"))
        v["reachable"] = bool(v.get("reachable", False))
        if v.get("status_code") is not None:
            v["status_code"] = int(v["status_code"])
        if v.get("latency_ms") is not None:
            v["latency_ms"] = float(v["latency_ms"])
        v["is_loadgen_target"] = bool(v.get("is_loadgen_target", False))
        v["is_metrics_target"] = bool(v.get("is_metrics_target", False))
        v["metrics_format"] = str(v.get("metrics_format", ""))
        v["sample_metrics"] = _str_tuple(v.get("sample_metrics"))
        return cls(**v)


@dataclass(frozen=True)
class EffectiveDPResolution:
    """Outcome of the one authoritative effective-DP-width derivation."""

    effective_dp_size: int = 1
    attn_dp_size: int = 1
    conflict: bool = False
    warnings: tuple[str, ...] = ()


def compute_effective_dp_size(
    dp_size: int | None = 1,
    attn_dp_size: int | None = 1,
    *,
    legacy: bool = False,
) -> EffectiveDPResolution:
    """Derive effective DP width without ever multiplying dp_size by attn_dp_size.

    Priority (topology-aware-atomic-routing-design section 2.2):
    1. modern /server_info separated fields (dp_size + attn_dp_size);
    2. legacy /get_server_info aggregate dp_size (legacy=True);
    3. CLI flags are already collapsed into the same two fields by discovery.
    Conflicts between two >1 observations conservatively fall back to 1.
    """
    try:
        dp = max(1, int(dp_size or 1))
    except (TypeError, ValueError):
        dp = 1
    try:
        attn = max(1, int(attn_dp_size or 1))
    except (TypeError, ValueError):
        attn = 1
    if legacy:
        # /get_server_info dp_size is already the aggregate effective width.
        return EffectiveDPResolution(effective_dp_size=dp, attn_dp_size=attn, conflict=False, warnings=())
    if dp > 1 and attn > 1 and dp != attn:
        warning = (
            f"topology dp conflict: dp_size={dp} and attn_dp_size={attn} are both >1 and unequal; "
            "effective_dp_size conservatively falls back to 1 (verify startup flags or override manually)"
        )
        return EffectiveDPResolution(
            effective_dp_size=1, attn_dp_size=attn, conflict=True, warnings=(warning,)
        )
    effective = dp if dp > 1 else (attn if attn > 1 else 1)
    return EffectiveDPResolution(
        effective_dp_size=effective, attn_dp_size=attn, conflict=False, warnings=()
    )


@dataclass(frozen=True)
class ParallelismSpec:
    tp_size: int = 1
    pp_size: int = 1
    dp_size: int = 1
    attn_dp_size: int = 1
    ep_size: int = 1
    dp_rank: int | None = None
    dp_local_size: int | None = None
    node_rank: int = 0
    nnodes: int = 1
    dist_init_addr: str = ""
    head_addr: str = ""
    disaggregation_mode: str = "unified"
    disaggregation_transfer_backend: str = ""
    bootstrap_host: str = ""
    bootstrap_port: int | None = None
    kv_role: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParallelismSpec:
        v = _known_values(cls, data)
        for ik in ("tp_size", "pp_size", "dp_size", "attn_dp_size", "ep_size", "nnodes"):
            if ik in v and v[ik] is not None:
                v[ik] = max(1, int(v[ik]))
        if "node_rank" in v and v["node_rank"] is not None:
            v["node_rank"] = max(0, int(v["node_rank"]))
        for ok in ("dp_rank", "dp_local_size", "bootstrap_port"):
            if v.get(ok) is not None:
                try:
                    v[ok] = int(v[ok])
                except (TypeError, ValueError):
                    v[ok] = None
        for sk in ("dist_init_addr", "head_addr", "disaggregation_mode", "disaggregation_transfer_backend", "bootstrap_host", "kv_role"):
            if sk in v:
                v[sk] = str(v[sk] or "")
        return cls(**v)


@dataclass(frozen=True)
class InferenceServiceInstance:
    instance_id: str
    node_id: str
    engine: str = "unknown"
    engine_version: str = ""
    role: str = "unknown"
    deployment_pattern: str = "standalone"
    models: tuple[str, ...] = ()
    served_model_names: tuple[str, ...] = ()
    pid: int | None = None
    process_name: str = ""
    container_id: str = ""
    k8s_namespace: str = ""
    k8s_pod_name: str = ""
    bind_host: str = ""
    listen_ports: tuple[int, ...] = ()
    allocated_devices: tuple[str, ...] = ()
    physical_device_indices: tuple[int, ...] = ()
    device_attribution_source: str = "unknown"
    parallelism: ParallelismSpec = field(default_factory=ParallelismSpec)
    endpoints: tuple[DiscoveredEndpoint, ...] = ()
    upstream_targets: tuple[str, ...] = ()
    cluster_hint: str = ""
    key_flags: dict[str, str] = field(default_factory=dict)
    runtime_config: dict[str, Any] = field(default_factory=dict)
    health_status: str = "unknown"
    lifecycle_state: str = "active"
    fingerprint: str = ""
    ext: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "instance_id": self.instance_id,
            "node_id": self.node_id,
            "engine": self.engine,
            "engine_version": self.engine_version,
            "role": self.role,
            "deployment_pattern": self.deployment_pattern,
            "models": list(self.models),
            "served_model_names": list(self.served_model_names),
            "pid": self.pid,
            "process_name": self.process_name,
            "container_id": self.container_id,
            "k8s_namespace": self.k8s_namespace,
            "k8s_pod_name": self.k8s_pod_name,
            "bind_host": self.bind_host,
            "listen_ports": list(self.listen_ports),
            "allocated_devices": list(self.allocated_devices),
            "physical_device_indices": list(self.physical_device_indices),
            "device_attribution_source": self.device_attribution_source,
            "parallelism": self.parallelism.to_dict(),
            "endpoints": [ep.to_dict() for ep in self.endpoints],
            "upstream_targets": list(self.upstream_targets),
            "cluster_hint": self.cluster_hint,
            "key_flags": dict(self.key_flags),
            "runtime_config": dict(self.runtime_config),
            "health_status": self.health_status,
            "lifecycle_state": self.lifecycle_state,
            "fingerprint": self.fingerprint,
            "ext": dict(self.ext),
        }
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, defaults: Mapping[str, Any] | None = None) -> InferenceServiceInstance:
        v = _known_values(cls, data, defaults)
        v["instance_id"] = str(v.get("instance_id", ""))
        v["node_id"] = str(v.get("node_id", ""))
        for sk in (
            "engine",
            "engine_version",
            "role",
            "deployment_pattern",
            "process_name",
            "container_id",
            "k8s_namespace",
            "k8s_pod_name",
            "bind_host",
            "device_attribution_source",
            "cluster_hint",
            "health_status",
            "lifecycle_state",
            "fingerprint",
        ):
            if sk in v:
                v[sk] = str(v[sk] or "")
        if not v.get("device_attribution_source"):
            v["device_attribution_source"] = "unknown"
        v["models"] = _str_tuple(v.get("models"))
        v["served_model_names"] = _str_tuple(v.get("served_model_names"))
        if v.get("pid") is not None:
            try:
                v["pid"] = int(v["pid"])
            except (TypeError, ValueError):
                v["pid"] = None
        v["listen_ports"] = tuple(sorted(set(_int_tuple(v.get("listen_ports")))))
        v["allocated_devices"] = _str_tuple(v.get("allocated_devices"))
        v["physical_device_indices"] = tuple(sorted(set(_int_tuple(v.get("physical_device_indices")))))
        p_raw = v.get("parallelism")
        v["parallelism"] = ParallelismSpec.from_dict(p_raw) if isinstance(p_raw, Mapping) else ParallelismSpec()
        v["endpoints"] = tuple(
            sorted(
                (DiscoveredEndpoint.from_dict(x) for x in (v.get("endpoints") or ()) if isinstance(x, Mapping)),
                key=lambda ep: ep.endpoint_id,
            )
        )
        v["upstream_targets"] = _str_tuple(v.get("upstream_targets"))
        v["key_flags"] = _str_dict(v.get("key_flags"))
        v["runtime_config"] = _any_dict(v.get("runtime_config"))
        v["ext"] = _any_dict(v.get("ext"))
        inst = cls(**v)
        if not inst.fingerprint:
            fp = canonical_topology_fingerprint(inst.to_dict())
            inst = InferenceServiceInstance(**{**inst.__dict__, "fingerprint": fp[:16]})
        return inst


@dataclass(frozen=True)
class NodeTopologySnapshot:
    schema_version: str = TOPOLOGY_SCHEMA_VERSION
    node_id: str = ""
    hostname: str = ""
    host_ip: str = ""
    collected_at: str = ""
    probe_duration_ms: float = 0.0
    fingerprint: str = ""
    hardware: HardwareFabric = field(default_factory=HardwareFabric)
    k8s: K8sContext = field(default_factory=K8sContext)
    containers: tuple[ContainerWorkload, ...] = ()
    services: tuple[InferenceServiceInstance, ...] = ()
    warnings: tuple[str, ...] = ()
    ext: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "node_id": self.node_id,
            "hostname": self.hostname,
            "host_ip": self.host_ip,
            "collected_at": self.collected_at,
            "probe_duration_ms": self.probe_duration_ms,
            "fingerprint": self.fingerprint,
            "hardware": self.hardware.to_dict(),
            "k8s": self.k8s.to_dict(),
            "containers": [c.to_dict() for c in self.containers],
            "services": [s.to_dict() for s in self.services],
            "warnings": list(self.warnings),
            "ext": dict(self.ext),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, defaults: Mapping[str, Any] | None = None) -> NodeTopologySnapshot:
        v = _known_values(cls, data, defaults)
        v["schema_version"] = str(v.get("schema_version") or TOPOLOGY_SCHEMA_VERSION)
        v["node_id"] = str(v.get("node_id", ""))
        v["hostname"] = str(v.get("hostname", ""))
        v["host_ip"] = str(v.get("host_ip", ""))
        v["collected_at"] = str(v.get("collected_at", ""))
        v["probe_duration_ms"] = float(v.get("probe_duration_ms", 0.0) or 0.0)
        v["fingerprint"] = str(v.get("fingerprint", ""))
        hw = v.get("hardware")
        v["hardware"] = HardwareFabric.from_dict(hw) if isinstance(hw, Mapping) else HardwareFabric()
        k8s = v.get("k8s")
        v["k8s"] = K8sContext.from_dict(k8s) if isinstance(k8s, Mapping) else K8sContext()
        v["containers"] = tuple(
            sorted(
                (ContainerWorkload.from_dict(x) for x in (v.get("containers") or ()) if isinstance(x, Mapping)),
                key=lambda c: c.container_id,
            )
        )
        v["services"] = tuple(
            sorted(
                (
                    InferenceServiceInstance.from_dict(x, defaults={"node_id": v["node_id"]})
                    for x in (v.get("services") or ())
                    if isinstance(x, Mapping)
                ),
                key=lambda s: s.instance_id,
            )
        )
        v["warnings"] = _str_tuple(v.get("warnings"))
        v["ext"] = _any_dict(v.get("ext"))
        snap = cls(**v)
        if not snap.fingerprint:
            fp = canonical_topology_fingerprint(snap.to_dict())
            snap = NodeTopologySnapshot(**{**snap.__dict__, "fingerprint": fp[:24]})
        return snap


@dataclass(frozen=True)
class TopologyChangeEvent:
    event_id: str
    ts: str
    node_id: str
    change_type: str
    entity_id: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "ts": self.ts,
            "node_id": self.node_id,
            "change_type": self.change_type,
            "entity_id": self.entity_id,
            "summary": self.summary,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class TopologyEdge:
    edge_id: str
    source_id: str
    target_id: str
    kind: str
    protocol: str = ""
    label: str = ""
    verified: bool = False
    inferred: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "source_id": self.source_id,
            "target_id": self.target_id,
            "kind": self.kind,
            "protocol": self.protocol,
            "label": self.label,
            "verified": self.verified,
            "inferred": self.inferred,
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class InferenceClusterTopology:
    cluster_id: str
    name: str
    architecture: str
    primary_engine: str
    models: tuple[str, ...] = ()
    transfer_backend: str = ""
    k8s_namespace: str = ""
    node_ids: tuple[str, ...] = ()
    router_ids: tuple[str, ...] = ()
    prefill_ids: tuple[str, ...] = ()
    decode_ids: tuple[str, ...] = ()
    unified_ids: tuple[str, ...] = ()
    dp_groups: tuple[dict[str, Any], ...] = ()
    recommended_loadgen_endpoints: tuple[dict[str, Any], ...] = ()
    metrics_endpoints: tuple[dict[str, Any], ...] = ()
    edge_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "name": self.name,
            "architecture": self.architecture,
            "primary_engine": self.primary_engine,
            "models": list(self.models),
            "transfer_backend": self.transfer_backend,
            "k8s_namespace": self.k8s_namespace,
            "node_ids": list(self.node_ids),
            "router_ids": list(self.router_ids),
            "prefill_ids": list(self.prefill_ids),
            "decode_ids": list(self.decode_ids),
            "unified_ids": list(self.unified_ids),
            "dp_groups": [dict(g) for g in self.dp_groups],
            "recommended_loadgen_endpoints": [dict(e) for e in self.recommended_loadgen_endpoints],
            "metrics_endpoints": [dict(e) for e in self.metrics_endpoints],
            "edge_ids": list(self.edge_ids),
        }


@dataclass(frozen=True)
class GlobalTopologyGraph:
    schema_version: str
    generated_at: str
    summary: dict[str, Any]
    nodes: tuple[dict[str, Any], ...]
    clusters: tuple[InferenceClusterTopology, ...]
    instances: tuple[dict[str, Any], ...]
    containers: tuple[dict[str, Any], ...]
    edges: tuple[TopologyEdge, ...]
    recent_changes: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "summary": dict(self.summary),
            "nodes": [dict(n) for n in self.nodes],
            "clusters": [c.to_dict() for c in self.clusters],
            "instances": [dict(i) for i in self.instances],
            "containers": [dict(c) for c in self.containers],
            "edges": [e.to_dict() for e in self.edges],
            "recent_changes": [dict(ch) for ch in self.recent_changes],
        }


_INFERENCE_METRICS_FORMATS = frozenset({"sglang", "vllm", "mindie", "trtllm", "router", "dcgm"})
_GENERIC_PROXY_ENGINES = frozenset({"envoy_gateway", "nginx_gateway"})
_CONFORMING_EXPLICIT_ROLES = frozenset({"router", "coordinator", "prefill", "decode"})


def is_conforming_topology_instance(instance: InferenceServiceInstance | Mapping[str, Any]) -> bool:
    """Return whether a discovered instance meets cluster-topology conformance rules.

    Unlike logical ``InferenceService`` registration (which requires at least one
    model name), cluster topology preserves legitimate inference components that
    may not directly expose a model name (routers, coordinators, PD workers,
    dedicated inference engines, and GPU/NPU exporters), while filtering out
    non-conforming background listeners (e.g. Fluent Bit, generic proxies, or
    unverified ``unknown`` processes on watched ports).
    """
    if isinstance(instance, InferenceServiceInstance):
        engine = str(instance.engine or "").strip().lower()
        role = str(instance.role or "").strip().lower()
        models = tuple(str(m).strip() for m in instance.models if str(m).strip())
        upstreams = tuple(str(u).strip() for u in instance.upstream_targets if str(u).strip())
        cluster_hint = str(instance.cluster_hint or "").strip()
        endpoints: tuple[Any, ...] = tuple(instance.endpoints)
        ext: Mapping[str, Any] = instance.ext if isinstance(instance.ext, Mapping) else {}
    elif isinstance(instance, Mapping):
        engine = str(instance.get("engine") or "").strip().lower()
        role = str(instance.get("role") or "").strip().lower()
        models = tuple(str(m).strip() for m in (instance.get("models") or ()) if str(m).strip())
        upstreams = tuple(str(u).strip() for u in (instance.get("upstream_targets") or ()) if str(u).strip())
        cluster_hint = str(instance.get("cluster_hint") or "").strip()
        endpoints = tuple(instance.get("endpoints") or ())
        raw_ext = instance.get("ext")
        ext = raw_ext if isinstance(raw_ext, Mapping) else {}
    else:
        return False

    def _ep_field(ep: Any, name: str, default: Any = None) -> Any:
        if isinstance(ep, Mapping):
            return ep.get(name, default)
        return getattr(ep, name, default)

    has_reachable_metrics = any(
        bool(_ep_field(ep, "is_metrics_target", False)) and bool(_ep_field(ep, "reachable", True))
        for ep in endpoints
    )
    has_inference_metrics = any(
        bool(_ep_field(ep, "is_metrics_target", False))
        and bool(_ep_field(ep, "reachable", True))
        and str(_ep_field(ep, "metrics_format", "") or "").strip().lower() in _INFERENCE_METRICS_FORMATS
        for ep in endpoints
    )
    has_router_admin = any(
        str(_ep_field(ep, "kind", "") or "").strip().lower() == "router_admin"
        and bool(_ep_field(ep, "reachable", True))
        for ep in endpoints
    )

    if role == "exporter":
        return engine not in ("", "unknown") or has_reachable_metrics

    if engine in _GENERIC_PROXY_ENGINES:
        return bool(models or upstreams or cluster_hint or has_router_admin or has_inference_metrics)

    if engine not in ("", "unknown"):
        return True

    if models:
        return True
    if role in _CONFORMING_EXPLICIT_ROLES:
        return True
    if upstreams:
        return True
    dp_source = str(ext.get("dp_detection_source") or "").strip().lower()
    if dp_source in ("server_info", "get_server_info"):
        return True
    if has_router_admin or has_inference_metrics:
        return True
    return False


def parse_openai_models_payload(payload: Any) -> tuple[bool, tuple[str, ...]]:
    """Validate an OpenAI-compatible ``/v1/models`` JSON payload.

    Accepts either a decoded mapping or raw JSON text/bytes. Rejects non-JSON
    responses (HTML catch-alls, plain text) and unrelated JSON objects
    (e.g. Fluent Bit on port 2020) that lack a valid ``data`` list of model
    objects or ``object == "list"``.
    """
    data: Any = payload
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8", errors="replace")
        except Exception:
            return False, ()
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, TypeError, ValueError):
            return False, ()
    if not isinstance(data, Mapping):
        return False, ()
    raw_items = data.get("data")
    if not isinstance(raw_items, list):
        return False, ()
    extracted: list[str] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        mid = str(item.get("id") or "").strip()
        if mid and mid not in extracted:
            extracted.append(mid)
    obj_type = str(data.get("object") or "").strip().lower()
    if extracted or obj_type == "list":
        return True, tuple(extracted)
    return False, ()
