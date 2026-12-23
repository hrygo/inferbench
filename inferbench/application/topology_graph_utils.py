"""Pure graph, host-normalization, diffing, and deterministic ID helpers for TopologyService."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import urllib.parse
from typing import Any

from inferbench.domain.protocol import generate_id
from inferbench.domain.topology import (
    DiscoveredEndpoint,
    InferenceServiceInstance,
    NodeTopologySnapshot,
    ParallelismSpec,
    TopologyChangeEvent,
    canonical_topology_fingerprint,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", "::", ""})


def strip_target_tag(raw: str) -> tuple[str, str]:
    s = str(raw or "").strip()
    for tag in ("prefill:", "decode:", "router:"):
        if s.lower().startswith(tag):
            return tag[:-1], s[len(tag) :].strip()
    return "", s


def parse_host_port(target: str) -> tuple[str, int | None, int | None]:
    """Return (host, port, bootstrap_port) from 'http://host:port#boot_port' or 'host:port'."""
    main_part, _, boot_part = target.partition("#")
    boot_port = int(boot_part) if boot_part.isdigit() else None
    host = ""
    port: int | None = None
    if "://" in main_part:
        p = urllib.parse.urlsplit(main_part)
        host = (p.hostname or "").lower()
        port = p.port
    elif ":" in main_part:
        h, _, pr = main_part.rpartition(":")
        host = h.strip("[]").lower()
        port = int(pr) if pr.isdigit() else None
    else:
        host = main_part.lower()
    return host, port, boot_port


def is_routable_host(raw: str) -> bool:
    """Return True only when host is non-empty, non-loopback, non-unspecified, and non-wildcard."""
    host = str(raw or "").strip().strip("[]").lower()
    if not host or host in LOOPBACK_HOSTS or host == "*":
        return False
    try:
        addr = ipaddress.ip_address(host)
        return not (addr.is_loopback or addr.is_unspecified)
    except ValueError:
        return True


def is_wildcard_host(raw: str) -> bool:
    """Return True for empty, wildcard '*', or any unspecified IPv4/IPv6 address (e.g. 0.0.0.0, ::, ::0)."""
    host = str(raw or "").strip().strip("[]").lower()
    if not host or host in ("0.0.0.0", "::", "*"):
        return True
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def is_routable_rendezvous_addr(raw: str) -> bool:
    """Return True only when rendezvous host is non-empty, non-loopback, and non-wildcard."""
    host, _port, _boot = parse_host_port(str(raw or "").strip())
    return is_routable_host(host)


def deterministic_cluster_id(
    *,
    ns: str,
    hint: str,
    router_ids: tuple[str, ...],
    members: list[dict[str, Any]],
) -> str:
    """Compute a stable cluster_id unaffected by unrelated cluster additions/removals."""
    if hint:
        identity: Any = ["hint", ns, hint]
    elif router_ids:
        identity = ["router", sorted(router_ids)]
    else:
        sig = sorted(
            (
                str(m.get("node_id") or ""),
                str(m.get("role") or ""),
                int((m.get("listen_ports") or [0])[0]) if (m.get("listen_ports") or ()) else 0,
                sorted(str(x) for x in (m.get("models") or ()) if x),
            )
            for m in members
        )
        identity = ["members", sig]
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "cls_" + hashlib.sha256(encoded).hexdigest()[:12]


def _rewrite_loopback_url(url: str, replacement_host: str) -> str:
    if not url or not replacement_host:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host not in LOOPBACK_HOSTS or not parsed.scheme:
            return url
        netloc = f"{replacement_host}:{parsed.port}" if parsed.port else replacement_host
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        return url


def _rewrite_loopback_target(raw: str, replacement_host: str) -> str:
    value = str(raw or "").strip()
    if not value or not replacement_host:
        return value
    tag, address = strip_target_tag(value)
    main, hash_sep, boot = address.partition("#")
    if "://" in main:
        rewritten = _rewrite_loopback_url(main, replacement_host)
    else:
        host, port, _ = parse_host_port(main)
        if not host or host not in LOOPBACK_HOSTS:
            rewritten = main
        elif port is not None:
            rewritten = f"{replacement_host}:{port}"
        else:
            rewritten = replacement_host
    suffix = f"{hash_sep}{boot}" if hash_sep else ""
    rebuilt = f"{rewritten}{suffix}"
    return f"{tag}:{rebuilt}" if tag else rebuilt


def normalize_snapshot_hosts(snap: NodeTopologySnapshot, node_host_ip: str) -> NodeTopologySnapshot:
    """Replace loopback topology hosts with the registered node IP when known."""
    target_ip = str(node_host_ip or "").strip()
    if not target_ip or target_ip.lower() in LOOPBACK_HOSTS:
        return snap
    eff_host_ip = target_ip if snap.host_ip.lower() in LOOPBACK_HOSTS else snap.host_ip
    new_services: list[InferenceServiceInstance] = []
    for svc in snap.services:
        new_eps = tuple(
            DiscoveredEndpoint(
                **{
                    **ep.__dict__,
                    "host": target_ip if ep.host.lower() in LOOPBACK_HOSTS else ep.host,
                    "url": _rewrite_loopback_url(ep.url, target_ip),
                }
            )
            for ep in svc.endpoints
        )
        par = svc.parallelism
        par_updates: dict[str, Any] = {}
        if par.bootstrap_host and par.bootstrap_host.lower() in LOOPBACK_HOSTS:
            par_updates["bootstrap_host"] = target_ip
        for field_name in ("dist_init_addr", "head_addr"):
            current = getattr(par, field_name)
            rewritten = _rewrite_loopback_target(current, target_ip)
            if rewritten != current:
                par_updates[field_name] = rewritten
        if par_updates:
            par = ParallelismSpec(**{**par.__dict__, **par_updates})
        upstream = tuple(_rewrite_loopback_target(item, target_ip) for item in svc.upstream_targets)
        updated = InferenceServiceInstance(
            **{
                **svc.__dict__,
                "endpoints": new_eps,
                "parallelism": par,
                "upstream_targets": upstream,
                "fingerprint": "",
            }
        )
        new_services.append(
            InferenceServiceInstance(
                **{**updated.__dict__, "fingerprint": canonical_topology_fingerprint(updated.to_dict())[:16]}
            )
        )
    return NodeTopologySnapshot(**{**snap.__dict__, "host_ip": eff_host_ip, "services": tuple(new_services)})


class UnionFind:
    def __init__(self, items: list[str]) -> None:
        self.parent = {x: x for x in items}

    def find(self, x: str) -> str:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def summarize_snapshot(snap: NodeTopologySnapshot) -> dict[str, Any]:
    svc_roles: dict[str, int] = {}
    for svc in snap.services:
        svc_roles[svc.role] = svc_roles.get(svc.role, 0) + 1
    return {
        "in_kubernetes": snap.k8s.in_kubernetes,
        "runtime_name": snap.k8s.runtime_name,
        "container_count": len(snap.containers),
        "service_count": len(snap.services),
        "exporter_count": sum(1 for s in snap.services if s.role == "exporter"),
        "roles": svc_roles,
        "engines": sorted({s.engine for s in snap.services if s.role != "exporter" and s.engine != "unknown"}),
        "models": sorted({m for s in snap.services for m in s.models if m}),
    }


def diff_snapshots(
    node_id: str,
    old_snap: NodeTopologySnapshot | None,
    new_snap: NodeTopologySnapshot,
    ts: str,
) -> list[TopologyChangeEvent]:
    events: list[TopologyChangeEvent] = []
    if old_snap is None:
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="topology_discovered",
                entity_id=node_id,
                summary=f"首次发现节点拓扑：{len(new_snap.services)} 个服务，{len(new_snap.containers)} 个容器",
                detail=summarize_snapshot(new_snap),
            )
        )
        return events

    old_svcs = {s.instance_id: s for s in old_snap.services}
    new_svcs = {s.instance_id: s for s in new_snap.services}
    for sid in sorted(set(new_svcs) - set(old_svcs)):
        s = new_svcs[sid]
        events.append(TopologyChangeEvent(
            event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="service_added", entity_id=sid,
            summary=f"新增服务 {s.engine}/{s.role} ({','.join(s.models) or '未识别模型'})",
            detail={"ports": list(s.listen_ports), "pod": s.k8s_pod_name},
        ))
    for sid in sorted(set(old_svcs) - set(new_svcs)):
        s = old_svcs[sid]
        events.append(TopologyChangeEvent(
            event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="service_removed", entity_id=sid,
            summary=f"移除服务 {s.engine}/{s.role} ({','.join(s.models) or '未识别模型'})",
            detail={"ports": list(s.listen_ports), "pod": s.k8s_pod_name},
        ))
    for sid in sorted(set(old_svcs) & set(new_svcs)):
        a, b = old_svcs[sid], new_svcs[sid]
        if a.fingerprint != b.fingerprint:
            changed_fields: list[str] = []
            if a.role != b.role:
                changed_fields.append(f"role:{a.role}→{b.role}")
            if a.models != b.models:
                changed_fields.append("models")
            if a.listen_ports != b.listen_ports:
                changed_fields.append("ports")
            if a.parallelism.to_dict() != b.parallelism.to_dict():
                changed_fields.append("parallelism")
            if a.health_status != b.health_status:
                changed_fields.append(f"health:{a.health_status}→{b.health_status}")
            if a.upstream_targets != b.upstream_targets:
                changed_fields.append("upstreams")
            if a.k8s_pod_name != b.k8s_pod_name:
                changed_fields.append(f"pod:{a.k8s_pod_name}→{b.k8s_pod_name}")
            if a.physical_device_indices != b.physical_device_indices:
                changed_fields.append("devices")
            if a.runtime_config != b.runtime_config:
                changed_fields.append("runtime_config")
            if not changed_fields:
                changed_fields.append("metadata")
            events.append(TopologyChangeEvent(
                event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="service_changed", entity_id=sid,
                summary=f"服务变更 {b.engine}/{b.role}：{', '.join(changed_fields)}",
                detail={"changed_fields": changed_fields},
            ))

    old_ctrs = {c.container_id: c for c in old_snap.containers}
    new_ctrs = {c.container_id: c for c in new_snap.containers}
    for cid in sorted(set(new_ctrs) - set(old_ctrs)):
        c = new_ctrs[cid]
        events.append(TopologyChangeEvent(
            event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="container_added", entity_id=cid,
            summary=f"新增容器 {c.k8s_pod_name or c.name} ({c.image})",
            detail={"namespace": c.k8s_namespace, "runtime": c.runtime},
        ))
    for cid in sorted(set(old_ctrs) - set(new_ctrs)):
        c = old_ctrs[cid]
        events.append(TopologyChangeEvent(
            event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="container_removed", entity_id=cid,
            summary=f"移除容器 {c.k8s_pod_name or c.name}",
            detail={"namespace": c.k8s_namespace},
        ))
    for cid in sorted(set(old_ctrs) & set(new_ctrs)):
        oc, nc = old_ctrs[cid], new_ctrs[cid]
        if nc.restart_count > oc.restart_count:
            events.append(TopologyChangeEvent(
                event_id=generate_id("tchg"), ts=ts, node_id=node_id, change_type="container_restarted", entity_id=cid,
                summary=f"容器重启 {nc.k8s_pod_name or nc.name} ({oc.restart_count}→{nc.restart_count})",
                detail={"old": oc.restart_count, "new": nc.restart_count},
            ))
    return events
