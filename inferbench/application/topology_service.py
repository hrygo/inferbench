"""Control-plane mutable topology ingestion, diffing, and global PD/DP cluster synthesis.

Pure Application layer: depends only on ``inferbench.domain`` and ``inferbench.ports``.
Handles volatile K8s/container/service churn via deterministic canonical fingerprints,
bounded revision history, freshness tracking, and Union-Find multi-node cluster stitching.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.protocol import generate_id
from inferbench.domain.topology import (
    TOPOLOGY_SCHEMA_VERSION,
    DiscoveredEndpoint,
    GlobalTopologyGraph,
    InferenceClusterTopology,
    InferenceServiceInstance,
    NodeTopologySnapshot,
    ParallelismSpec,
    TopologyChangeEvent,
    TopologyEdge,
    canonical_topology_fingerprint,
)
from inferbench.ports.storage import ExperimentRepoPort

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", ""})


def _rewrite_loopback_url(url: str, replacement_host: str) -> str:
    if not url or not replacement_host:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS or not parsed.scheme:
            return url
        netloc = f"{replacement_host}:{parsed.port}" if parsed.port else replacement_host
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        return url


def _rewrite_loopback_target(raw: str, replacement_host: str) -> str:
    """Rewrite a tagged host:port, URL, or rendezvous address on loopback."""
    value = str(raw or "").strip()
    if not value or not replacement_host:
        return value
    tag, address = _strip_target_tag(value)
    main, hash_sep, boot = address.partition("#")
    if "://" in main:
        rewritten = _rewrite_loopback_url(main, replacement_host)
    else:
        host, port, _ = _parse_host_port(main)
        if not host or host not in _LOOPBACK_HOSTS:
            rewritten = main
        elif port is not None:
            rewritten = f"{replacement_host}:{port}"
        else:
            rewritten = replacement_host
    suffix = f"{hash_sep}{boot}" if hash_sep else ""
    rebuilt = f"{rewritten}{suffix}"
    return f"{tag}:{rebuilt}" if tag else rebuilt


def _normalize_snapshot_hosts(snap: NodeTopologySnapshot, node_host_ip: str) -> NodeTopologySnapshot:
    """Replace all loopback topology hosts with the registered node IP when known."""
    target_ip = str(node_host_ip or "").strip()
    if not target_ip or target_ip.lower() in _LOOPBACK_HOSTS:
        return snap
    eff_host_ip = target_ip if snap.host_ip.lower() in _LOOPBACK_HOSTS else snap.host_ip
    new_services: list[InferenceServiceInstance] = []
    for svc in snap.services:
        new_eps = tuple(
            DiscoveredEndpoint(
                **{
                    **ep.__dict__,
                    "host": target_ip if ep.host.lower() in _LOOPBACK_HOSTS else ep.host,
                    "url": _rewrite_loopback_url(ep.url, target_ip),
                }
            )
            for ep in svc.endpoints
        )
        par = svc.parallelism
        par_updates: dict[str, Any] = {}
        if par.bootstrap_host and par.bootstrap_host.lower() in _LOOPBACK_HOSTS:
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
        new_services.append(InferenceServiceInstance(**{**updated.__dict__, "fingerprint": canonical_topology_fingerprint(updated.to_dict())[:16]}))
    return NodeTopologySnapshot(**{**snap.__dict__, "host_ip": eff_host_ip, "services": tuple(new_services)})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        norm = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(norm)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _freshness_state(received_at: str, node_status: str) -> tuple[str, float | None]:
    if str(node_status or "").lower() != "online":
        dt = _parse_iso(received_at)
        age = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds()) if dt else None
        return "stale", round(age, 1) if age is not None else None
    dt = _parse_iso(received_at)
    if dt is None:
        return "stale", None
    age = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    if age <= 90.0:
        return "fresh", round(age, 1)
    if age <= 300.0:
        return "aging", round(age, 1)
    return "stale", round(age, 1)


def _strip_target_tag(raw: str) -> tuple[str, str]:
    s = str(raw or "").strip()
    for tag in ("prefill:", "decode:", "router:"):
        if s.lower().startswith(tag):
            return tag[:-1], s[len(tag) :].strip()
    return "", s


def _parse_host_port(target: str) -> tuple[str, int | None, int | None]:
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


class _UnionFind:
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


def _summarize_snapshot(snap: NodeTopologySnapshot) -> dict[str, Any]:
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


def _diff_snapshots(
    node_id: str,
    old_snap: NodeTopologySnapshot | None,
    new_snap: NodeTopologySnapshot,
    ts: str,
) -> list[TopologyChangeEvent]:
    events: list[TopologyChangeEvent] = []
    if old_snap is None:
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"),
                ts=ts,
                node_id=node_id,
                change_type="topology_discovered",
                entity_id=node_id,
                summary=f"首次发现节点拓扑：{len(new_snap.services)} 个服务，{len(new_snap.containers)} 个容器",
                detail=_summarize_snapshot(new_snap),
            )
        )
        return events

    old_svcs = {s.instance_id: s for s in old_snap.services}
    new_svcs = {s.instance_id: s for s in new_snap.services}
    for sid in sorted(set(new_svcs) - set(old_svcs)):
        s = new_svcs[sid]
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"),
                ts=ts,
                node_id=node_id,
                change_type="service_added",
                entity_id=sid,
                summary=f"新增服务 {s.engine}/{s.role} ({','.join(s.models) or '未识别模型'})",
                detail={"ports": list(s.listen_ports), "pod": s.k8s_pod_name},
            )
        )
    for sid in sorted(set(old_svcs) - set(new_svcs)):
        s = old_svcs[sid]
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"),
                ts=ts,
                node_id=node_id,
                change_type="service_removed",
                entity_id=sid,
                summary=f"移除服务 {s.engine}/{s.role} ({','.join(s.models) or '未识别模型'})",
                detail={"ports": list(s.listen_ports), "pod": s.k8s_pod_name},
            )
        )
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
            if not changed_fields:
                changed_fields.append("metadata")
            events.append(
                TopologyChangeEvent(
                    event_id=generate_id("tchg"),
                    ts=ts,
                    node_id=node_id,
                    change_type="service_changed",
                    entity_id=sid,
                    summary=f"服务变更 {b.engine}/{b.role}：{', '.join(changed_fields)}",
                    detail={"changed_fields": changed_fields},
                )
            )

    old_ctrs = {c.container_id: c for c in old_snap.containers}
    new_ctrs = {c.container_id: c for c in new_snap.containers}
    for cid in sorted(set(new_ctrs) - set(old_ctrs)):
        c = new_ctrs[cid]
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"),
                ts=ts,
                node_id=node_id,
                change_type="container_added",
                entity_id=cid,
                summary=f"新增容器 {c.k8s_pod_name or c.name} ({c.image})",
                detail={"namespace": c.k8s_namespace, "runtime": c.runtime},
            )
        )
    for cid in sorted(set(old_ctrs) - set(new_ctrs)):
        c = old_ctrs[cid]
        events.append(
            TopologyChangeEvent(
                event_id=generate_id("tchg"),
                ts=ts,
                node_id=node_id,
                change_type="container_removed",
                entity_id=cid,
                summary=f"移除容器 {c.k8s_pod_name or c.name}",
                detail={"namespace": c.k8s_namespace},
            )
        )
    for cid in sorted(set(old_ctrs) & set(new_ctrs)):
        oc, nc = old_ctrs[cid], new_ctrs[cid]
        if nc.restart_count > oc.restart_count:
            events.append(
                TopologyChangeEvent(
                    event_id=generate_id("tchg"),
                    ts=ts,
                    node_id=node_id,
                    change_type="container_restarted",
                    entity_id=cid,
                    summary=f"容器重启 {nc.k8s_pod_name or nc.name} ({oc.restart_count}→{nc.restart_count})",
                    detail={"old": oc.restart_count, "new": nc.restart_count},
                )
            )
    return events


def _classify_cluster_architecture(
    members: list[dict[str, Any]],
) -> str:
    roles = {m["role"] for m in members}
    has_pd = ("prefill" in roles and "decode" in roles) or any(
        (m.get("parallelism") or {}).get("disaggregation_mode") in ("prefill", "decode") for m in members
    )
    has_dp = any(int((m.get("parallelism") or {}).get("dp_size") or 1) > 1 for m in members)
    node_count = len({m["node_id"] for m in members})
    has_tp_pp = any(
        int((m.get("parallelism") or {}).get("nnodes") or 1) > 1
        or int((m.get("parallelism") or {}).get("pp_size") or 1) > 1
        for m in members
    )
    if has_pd and has_dp:
        return "pd_dp_disaggregated"
    if has_pd:
        return "pd_disaggregated"
    if has_dp and node_count > 1:
        return "multi_node_dp"
    if has_tp_pp and node_count > 1:
        return "multi_node_tp_pp"
    if ("router" in roles or "coordinator" in roles) and len(members) > 1:
        return "router_pool"
    return "standalone"


class TopologyService:
    """Ingests mutable node topology snapshots and synthesizes global inference topology graphs."""

    def __init__(self, repo: ExperimentRepoPort) -> None:
        self._repo = repo

    def ingest_snapshot(self, node_id: str, raw_snapshot: Mapping[str, Any]) -> dict[str, Any]:
        node = self._repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        received_at = _now_iso()
        snap = NodeTopologySnapshot.from_dict(
            raw_snapshot,
            defaults={
                "node_id": node_id,
                "hostname": node.hostname,
                "host_ip": node.host_ip,
                "collected_at": received_at,
            },
        )
        # Normalize loopback hosts (e.g. pull refresh when agent omitted --host-ip)
        snap = _normalize_snapshot_hosts(snap, node.host_ip)
        # Recompute canonical fingerprint deterministically
        fp = canonical_topology_fingerprint(snap.to_dict())[:24]
        snap = NodeTopologySnapshot(**{**snap.__dict__, "node_id": node_id, "fingerprint": fp})
        summary = _summarize_snapshot(snap)

        existing = self._repo.get_node_topology(node_id)
        if existing and existing.get("fingerprint") == fp:
            self._repo.upsert_node_topology(
                node_id,
                schema_version=snap.schema_version,
                revision_no=int(existing.get("revision_no", 1)),
                fingerprint=fp,
                collected_at=snap.collected_at or received_at,
                received_at=received_at,
                snapshot=snap.to_dict(),
                summary=summary,
            )
            return {
                "node_id": node_id,
                "revision_no": int(existing.get("revision_no", 1)),
                "changed": False,
                "fingerprint": fp,
                "changes": [],
                "summary": summary,
            }

        old_snap = NodeTopologySnapshot.from_dict(existing["snapshot"]) if existing and existing.get("snapshot") else None
        next_rev = int(existing.get("revision_no", 0)) + 1 if existing else 1
        changes = _diff_snapshots(node_id, old_snap, snap, received_at)
        diff_summary = {
            "change_count": len(changes),
            "types": sorted({c.change_type for c in changes}),
        }

        self._repo.upsert_node_topology(
            node_id,
            schema_version=snap.schema_version,
            revision_no=next_rev,
            fingerprint=fp,
            collected_at=snap.collected_at or received_at,
            received_at=received_at,
            snapshot=snap.to_dict(),
            summary=summary,
        )
        self._repo.append_topology_revision(
            generate_id("trev"),
            node_id,
            revision_no=next_rev,
            fingerprint=fp,
            collected_at=snap.collected_at or received_at,
            received_at=received_at,
            diff_summary=diff_summary,
            snapshot=snap.to_dict(),
        )
        if changes:
            self._repo.append_topology_change_events([c.to_dict() for c in changes])

        return {
            "node_id": node_id,
            "revision_no": next_rev,
            "changed": True,
            "fingerprint": fp,
            "changes": [c.to_dict() for c in changes],
            "summary": summary,
        }

    def get_node_topology(self, node_id: str) -> dict[str, Any]:
        node = self._repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        rec = self._repo.get_node_topology(node_id)
        if rec is None:
            return {
                "node_id": node_id,
                "status": node.status.value,
                "freshness": "missing",
                "age_sec": None,
                "revision_no": 0,
                "fingerprint": "",
                "snapshot": None,
                "revisions": [],
            }
        fresh, age = _freshness_state(rec.get("received_at", ""), node.status.value)
        revs = self._repo.list_topology_revisions(node_id, limit=20)
        return {
            "node_id": node_id,
            "status": node.status.value,
            "freshness": fresh,
            "age_sec": age,
            "revision_no": rec.get("revision_no", 1),
            "fingerprint": rec.get("fingerprint", ""),
            "collected_at": rec.get("collected_at", ""),
            "received_at": rec.get("received_at", ""),
            "summary": rec.get("summary", {}),
            "snapshot": rec.get("snapshot"),
            "revisions": revs,
        }

    def list_changes(self, *, node_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_topology_change_events(node_id=node_id, limit=limit)

    def needs_sync(self, node_id: str, reported_fingerprint: str | None) -> bool:
        rec = self._repo.get_node_topology(node_id)
        if rec is None:
            return True
        if not reported_fingerprint or rec.get("fingerprint") != reported_fingerprint:
            return True
        return False

    def build_global_topology(self) -> dict[str, Any]:
        nodes = self._repo.list_nodes()
        topo_by_node = {r["node_id"]: r for r in self._repo.list_node_topologies()}

        out_nodes: list[dict[str, Any]] = []
        all_instances: list[dict[str, Any]] = []
        all_containers: list[dict[str, Any]] = []
        exporters: list[dict[str, Any]] = []

        for node in nodes:
            rec = topo_by_node.get(node.node_id)
            if rec and rec.get("snapshot"):
                snap = NodeTopologySnapshot.from_dict(rec["snapshot"], defaults={"node_id": node.node_id})
                fresh, age = _freshness_state(rec.get("received_at", ""), node.status.value)
                lc = "active" if fresh in ("fresh", "aging") else "stale"
                hw_dict = snap.hardware.to_dict()
                k8s_dict = snap.k8s.to_dict()
                out_nodes.append(
                    {
                        "node_id": node.node_id,
                        "hostname": node.hostname,
                        "host_ip": node.host_ip,
                        "status": node.status.value,
                        "vendor": node.vendor.value,
                        "arch": node.arch.value,
                        "card_count": node.card_count,
                        "freshness": fresh,
                        "age_sec": age,
                        "revision_no": rec.get("revision_no", 1),
                        "fingerprint": rec.get("fingerprint", ""),
                        "collected_at": snap.collected_at,
                        "received_at": rec.get("received_at", ""),
                        "hardware": hw_dict,
                        "k8s": k8s_dict,
                        "container_count": len(snap.containers),
                        "service_count": len(snap.services),
                    }
                )
                for c in snap.containers:
                    cd = c.to_dict()
                    cd["node_id"] = node.node_id
                    cd["freshness"] = fresh
                    all_containers.append(cd)
                for s in snap.services:
                    sd = s.to_dict()
                    sd["host_ip"] = node.host_ip
                    sd["freshness"] = fresh
                    sd["lifecycle_state"] = lc
                    if s.role == "exporter":
                        exporters.append(sd)
                    else:
                        all_instances.append(sd)
            else:
                out_nodes.append(
                    {
                        "node_id": node.node_id,
                        "hostname": node.hostname,
                        "host_ip": node.host_ip,
                        "status": node.status.value,
                        "vendor": node.vendor.value,
                        "arch": node.arch.value,
                        "card_count": node.card_count,
                        "freshness": "missing",
                        "age_sec": None,
                        "revision_no": 0,
                        "fingerprint": "",
                        "collected_at": "",
                        "received_at": "",
                        "hardware": {},
                        "k8s": {"in_kubernetes": False, "runtime_name": "unknown"},
                        "container_count": 0,
                        "service_count": 0,
                    }
                )

        # Index instances for cross-node stitching
        inst_ids = [i["instance_id"] for i in all_instances]
        uf = _UnionFind(inst_ids)
        edges: list[TopologyEdge] = []
        edge_seen: set[tuple[str, str, str]] = set()

        def _add_edge(src: str, dst: str, kind: str, protocol: str = "", label: str = "", verified: bool = False, inferred: bool = False, meta: dict[str, Any] | None = None) -> None:
            if src == dst:
                return
            key = (src, dst, kind)
            if key in edge_seen:
                return
            edge_seen.add(key)
            edges.append(
                TopologyEdge(
                    edge_id=f"edge_{len(edges) + 1:03d}",
                    source_id=src,
                    target_id=dst,
                    kind=kind,
                    protocol=protocol,
                    label=label,
                    verified=verified,
                    inferred=inferred,
                    meta=meta or {},
                )
            )

        # Lookup maps: (host_ip, port), (pod_ip, port), (host_ip, bootstrap_port)
        by_endpoint: dict[tuple[str, int], str] = {}
        by_bootstrap: dict[tuple[str, int], str] = {}
        pod_ip_by_cid = {c["container_id"]: c.get("k8s_pod_ip", "") for c in all_containers if c.get("k8s_pod_ip")}
        for inst in all_instances:
            iid = inst["instance_id"]
            hip = (inst.get("host_ip") or "").lower()
            pip = (pod_ip_by_cid.get(inst.get("container_id", ""), "") or "").lower()
            for p in inst.get("listen_ports") or ():
                if hip:
                    by_endpoint[(hip, int(p))] = iid
                if pip:
                    by_endpoint[(pip, int(p))] = iid
            bp = (inst.get("parallelism") or {}).get("bootstrap_port")
            if bp:
                if hip:
                    by_bootstrap[(hip, int(bp))] = iid
                if pip:
                    by_bootstrap[(pip, int(bp))] = iid

        # Rule A: Router / Coordinator explicit upstream_targets
        for inst in all_instances:
            src_id = inst["instance_id"]
            for raw_t in inst.get("upstream_targets") or ():
                tag, target_str = _strip_target_tag(raw_t)
                host, port, boot_port = _parse_host_port(target_str)
                dst_id = None
                if port and (host, port) in by_endpoint:
                    dst_id = by_endpoint[(host, port)]
                elif boot_port and (host, boot_port) in by_bootstrap:
                    dst_id = by_bootstrap[(host, boot_port)]
                if dst_id and dst_id != src_id:
                    uf.union(src_id, dst_id)
                    ekind = "prefill_route" if tag == "prefill" else ("decode_route" if tag == "decode" else "routes_to")
                    _add_edge(src_id, dst_id, ekind, protocol="http", label=tag.upper() if tag else "HTTP", verified=True)

        # Rule B: Distributed Rendezvous (dist_init_addr / head_addr) for multi-node DP / TP / PP
        by_rendezvous: dict[str, list[dict[str, Any]]] = {}
        for inst in all_instances:
            par = inst.get("parallelism") or {}
            addr = (par.get("dist_init_addr") or par.get("head_addr") or "").strip().lower()
            if addr:
                by_rendezvous.setdefault(addr, []).append(inst)
        for addr, grp in by_rendezvous.items():
            if len(grp) < 2:
                continue
            grp_sorted = sorted(grp, key=lambda x: ((x.get("parallelism") or {}).get("dp_rank") or 0, (x.get("parallelism") or {}).get("node_rank") or 0, x["instance_id"]))
            for idx in range(len(grp_sorted) - 1):
                a, b = grp_sorted[idx], grp_sorted[idx + 1]
                uf.union(a["instance_id"], b["instance_id"])
                is_dp = int((a.get("parallelism") or {}).get("dp_size") or 1) > 1 or int((b.get("parallelism") or {}).get("dp_size") or 1) > 1
                _add_edge(
                    a["instance_id"],
                    b["instance_id"],
                    "dp_sync" if is_dp else "tp_pp_collective",
                    protocol="collective",
                    label=f"DP ({addr})" if is_dp else f"TP/PP ({addr})",
                    verified=True,
                )

        # Rule C: PD KV Transfer links (prefill -> decode) sharing namespace/cluster_hint/model/backend
        prefills = [i for i in all_instances if i["role"] == "prefill"]
        decodes = [i for i in all_instances if i["role"] == "decode"]
        for p in prefills:
            p_models = set(p.get("models") or ())
            p_par = p.get("parallelism") or {}
            p_backend = (p_par.get("disaggregation_transfer_backend") or "").lower()
            p_key = (p.get("k8s_namespace", ""), p.get("cluster_hint", ""))
            for d in decodes:
                d_models = set(d.get("models") or ())
                d_par = d.get("parallelism") or {}
                d_backend = (d_par.get("disaggregation_transfer_backend") or "").lower()
                d_key = (d.get("k8s_namespace", ""), d.get("cluster_hint", ""))
                same_group = bool(p_key[1] and p_key == d_key)
                same_model = bool(p_models and d_models and (p_models & d_models))
                conflict_hint = bool(p.get("cluster_hint") and d.get("cluster_hint") and p["cluster_hint"] != d["cluster_hint"])
                if not conflict_hint and (same_group or (same_model and (p_backend or d_backend))):
                    uf.union(p["instance_id"], d["instance_id"])
                    proto = p_backend or d_backend or "kv_transfer"
                    lbl = f"KV · {proto.upper()}"
                    _add_edge(p["instance_id"], d["instance_id"], "kv_transfer", protocol=proto, label=lbl, verified=bool(p_backend or d_backend), inferred=not bool(p_backend or d_backend))

        # Rule D: K8s namespace + cluster_hint / model fallback grouping
        by_hint: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for inst in all_instances:
            hint = inst.get("cluster_hint") or ""
            if hint:
                by_hint.setdefault((inst.get("k8s_namespace", ""), hint), []).append(inst)
        for _k, grp in by_hint.items():
            for idx in range(len(grp) - 1):
                uf.union(grp[idx]["instance_id"], grp[idx + 1]["instance_id"])

        # Build InferenceClusterTopology objects
        grouped: dict[str, list[dict[str, Any]]] = {}
        for inst in all_instances:
            root = uf.find(inst["instance_id"])
            grouped.setdefault(root, []).append(inst)

        clusters: list[InferenceClusterTopology] = []
        edge_dicts = [e.to_dict() for e in edges]
        for idx, (_root, members) in enumerate(sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))):
            member_ids = {m["instance_id"] for m in members}
            arch = _classify_cluster_architecture(members)
            models = tuple(sorted({m for x in members for m in (x.get("models") or ()) if m}))
            engines = [x["engine"] for x in members if x["engine"] != "unknown"]
            primary_engine = engines[0] if engines else "unknown"
            hint = next((x["cluster_hint"] for x in members if x.get("cluster_hint")), "")
            ns = next((x["k8s_namespace"] for x in members if x.get("k8s_namespace")), "")
            backend = next(
                (
                    (x.get("parallelism") or {}).get("disaggregation_transfer_backend", "")
                    for x in members
                    if (x.get("parallelism") or {}).get("disaggregation_transfer_backend")
                ),
                "",
            )
            cluster_id = f"cls_{idx + 1:02d}"
            name = hint or (models[0] if models else f"{primary_engine}-cluster-{idx + 1}")

            router_ids = tuple(x["instance_id"] for x in members if x["role"] in ("router", "coordinator"))
            prefill_ids = tuple(x["instance_id"] for x in members if x["role"] == "prefill")
            decode_ids = tuple(x["instance_id"] for x in members if x["role"] == "decode")
            unified_ids = tuple(x["instance_id"] for x in members if x["role"] not in ("router", "coordinator", "prefill", "decode"))
            node_ids = tuple(sorted({x["node_id"] for x in members}))

            dp_map: dict[tuple[str, int], list[str]] = {}
            for x in members:
                par = x.get("parallelism") or {}
                if int(par.get("dp_size") or 1) > 1 or par.get("dp_rank") is not None:
                    rank = int(par["dp_rank"]) if par.get("dp_rank") is not None else 0
                    dp_map.setdefault((x["role"], rank), []).append(x["instance_id"])
            dp_groups = tuple(
                {"role": r, "dp_rank": rk, "instance_ids": sorted(iids)}
                for (r, rk), iids in sorted(dp_map.items())
            )

            # Recommended LoadGen endpoints: prioritize router/coordinator -> unified -> prefill/decode (internal)
            rec_eps: list[dict[str, Any]] = []
            seen_urls: set[str] = set()
            role_prio = {"router": 0, "coordinator": 0, "unified": 1, "unknown": 2, "prefill": 3, "decode": 4}
            for x in sorted(members, key=lambda item: (role_prio.get(item["role"], 5), item["instance_id"])):
                for ep in x.get("endpoints") or ():
                    if ep.get("is_loadgen_target") and ep.get("url") and ep["url"] not in seen_urls:
                        seen_urls.add(ep["url"])
                        internal = x["role"] in ("prefill", "decode") and bool(router_ids)
                        rec_eps.append(
                            {
                                "url": ep["url"],
                                "instance_id": x["instance_id"],
                                "node_id": x["node_id"],
                                "role": x["role"],
                                "engine": x["engine"],
                                "models": list(x.get("models") or ()),
                                "internal_only": internal,
                                "recommended": not internal and (x["role"] in ("router", "coordinator") or not router_ids),
                            }
                        )

            met_eps: list[dict[str, Any]] = []
            for x in members:
                for ep in x.get("endpoints") or ():
                    if ep.get("is_metrics_target") and ep.get("url"):
                        met_eps.append(
                            {
                                "url": ep["url"],
                                "instance_id": x["instance_id"],
                                "node_id": x["node_id"],
                                "role": x["role"],
                                "metrics_format": ep.get("metrics_format", "prometheus"),
                                "sample_metrics": list(ep.get("sample_metrics") or ()),
                            }
                        )

            c_edge_ids = tuple(e["edge_id"] for e in edge_dicts if e["source_id"] in member_ids or e["target_id"] in member_ids)
            clusters.append(
                InferenceClusterTopology(
                    cluster_id=cluster_id,
                    name=name,
                    architecture=arch,
                    primary_engine=primary_engine,
                    models=models,
                    transfer_backend=backend,
                    k8s_namespace=ns,
                    node_ids=node_ids,
                    router_ids=router_ids,
                    prefill_ids=prefill_ids,
                    decode_ids=decode_ids,
                    unified_ids=unified_ids,
                    dp_groups=dp_groups,
                    recommended_loadgen_endpoints=tuple(rec_eps),
                    metrics_endpoints=tuple(met_eps),
                    edge_ids=c_edge_ids,
                )
            )

        # Include exporter metrics in global count
        global_metrics_count = sum(len(c.metrics_endpoints) for c in clusters) + sum(
            1 for ex in exporters for ep in (ex.get("endpoints") or ()) if ep.get("is_metrics_target")
        )
        recommended_count = sum(
            1 for c in clusters for ep in c.recommended_loadgen_endpoints if ep.get("recommended")
        )
        stale_nodes = sum(1 for n in out_nodes if n["freshness"] in ("stale", "missing"))
        summary = {
            "node_count": len(out_nodes),
            "cluster_count": len(clusters),
            "instance_count": len(all_instances),
            "exporter_count": len(exporters),
            "container_count": len(all_containers),
            "router_count": sum(1 for i in all_instances if i["role"] in ("router", "coordinator")),
            "prefill_count": sum(1 for i in all_instances if i["role"] == "prefill"),
            "decode_count": sum(1 for i in all_instances if i["role"] == "decode"),
            "unified_count": sum(1 for i in all_instances if i["role"] not in ("router", "coordinator", "prefill", "decode")),
            "recommended_loadgen_count": recommended_count,
            "metrics_endpoint_count": global_metrics_count,
            "stale_node_count": stale_nodes,
        }

        combined_instances = all_instances + exporters
        recent_changes = self._repo.list_topology_change_events(limit=40)
        graph = GlobalTopologyGraph(
            schema_version=TOPOLOGY_SCHEMA_VERSION,
            generated_at=_now_iso(),
            summary=summary,
            nodes=tuple(out_nodes),
            clusters=tuple(clusters),
            instances=tuple(combined_instances),
            containers=tuple(all_containers),
            edges=tuple(edges),
            recent_changes=tuple(recent_changes),
        )
        return graph.to_dict()
