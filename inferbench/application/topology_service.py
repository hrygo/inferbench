"""Control-plane mutable topology ingestion, diffing, and global PD/DP cluster synthesis.

Pure Application layer: depends only on ``inferbench.domain`` and ``inferbench.ports``.
Handles volatile K8s/container/service churn via deterministic canonical fingerprints,
bounded revision history, freshness tracking, and Union-Find multi-node cluster stitching.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from inferbench.application.topology_graph_utils import UnionFind as _UnionFind
from inferbench.application.topology_graph_utils import (
    canonicalize_snapshot_services as _canonicalize_snapshot_services,
)
from inferbench.application.topology_graph_utils import (
    carry_relevant_container_continuity as _carry_relevant_container_continuity,
)
from inferbench.application.topology_graph_utils import (
    deterministic_cluster_id as _deterministic_cluster_id,
)
from inferbench.application.topology_graph_utils import diff_snapshots as _diff_snapshots
from inferbench.application.topology_graph_utils import is_routable_host as _is_routable_host
from inferbench.application.topology_graph_utils import (
    is_routable_rendezvous_addr as _is_routable_rendezvous_addr,
)
from inferbench.application.topology_graph_utils import is_wildcard_host as _is_wildcard_host
from inferbench.application.topology_graph_utils import (
    normalize_snapshot_hosts as _normalize_snapshot_hosts,
)
from inferbench.application.topology_graph_utils import parse_host_port as _parse_host_port
from inferbench.application.topology_graph_utils import strip_target_tag as _strip_target_tag
from inferbench.application.topology_graph_utils import summarize_snapshot as _summarize_snapshot
from inferbench.domain.protocol import generate_id
from inferbench.domain.topology import (
    TOPOLOGY_SCHEMA_VERSION,
    GlobalTopologyGraph,
    InferenceClusterTopology,
    NodeTopologySnapshot,
    TopologyEdge,
    compute_effective_dp_size,
    inference_topology_fingerprint,
    is_conforming_topology_instance,
)
from inferbench.ports.storage import ExperimentRepoPort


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


_ROUTING_SOURCE_PRIORITY = {
    "server_info": 4,
    "get_server_info": 3,
    "cli_flags": 2,
    "manual": 1,
    "unknown": 0,
}


def derive_cluster_routing_metadata(
    members: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    architecture: str,
) -> dict[str, Any]:
    """Derive the orthogonal DP ownership / wire protocol metadata for one cluster."""
    effective_dp_size = 1
    attn_dp_size = 1
    warnings: list[str] = []
    sources: set[str] = set()
    engines: set[str] = set()
    has_router = False
    has_pd = architecture in ("pd_disaggregated", "pd_dp_disaggregated")
    has_dp_conflict = False
    has_external_lb_hint = False
    for m in members:
        par = m.get("parallelism") or {}
        res = compute_effective_dp_size(par.get("dp_size") or 1, par.get("attn_dp_size") or 1)
        effective_dp_size = max(effective_dp_size, res.effective_dp_size)
        try:
            attn_dp_size = max(attn_dp_size, int(par.get("attn_dp_size") or 1))
        except (TypeError, ValueError):
            pass
        warnings.extend(res.warnings)
        ext = m.get("ext") or {}
        if res.conflict:
            has_dp_conflict = True
        if ext.get("dp_topology_conflict"):
            has_dp_conflict = True
            for w in ext.get("dp_warnings") or ():
                warnings.append(str(w))
        src = str(ext.get("dp_detection_source") or "unknown").strip().lower()
        sources.add(src if src in _ROUTING_SOURCE_PRIORITY else "unknown")
        eng = str(m.get("engine") or "").strip().lower()
        if eng:
            engines.add(eng)
        role = str(m.get("role") or "").strip().lower()
        key_flags = m.get("key_flags") or {}
        if bool(ext.get("external_lb_cli_hint")) or (
            eng == "vllm"
            and role not in ("router", "coordinator")
            and (
                key_flags.get("--data-parallel-size-local")
                or key_flags.get("--data-parallel-start-rank")
            )
        ):
            has_external_lb_hint = True
        if role in ("router", "coordinator"):
            has_router = True
        if str(par.get("disaggregation_mode") or "unified").lower() in ("prefill", "decode"):
            has_pd = True
    detection_source = max(
        sources or {"unknown"}, key=lambda s: _ROUTING_SOURCE_PRIORITY.get(s, 0)
    )
    discovered_at = ""
    for m in members:
        ts = str(m.get("discovered_at") or "").strip()
        if ts and ts > discovered_at:
            discovered_at = ts
    if not discovered_at:
        for m in members:
            ts = str((m.get("ext") or {}).get("discovered_at") or "").strip()
            if ts and ts > discovered_at:
                discovered_at = ts
    known_engines = {e for e in engines if e != "unknown"}
    if has_dp_conflict:
        # Conservative fallback required by design section 2.2: a conflict never
        # guesses a wider width, even when discovery already collapsed the fields.
        effective_dp_size = 1
        owner, wire = "unknown", "none"
    elif has_router or has_pd:
        owner, wire = "external_router", "session_header"
    elif effective_dp_size <= 1:
        owner, wire = ("none", "none") if known_engines else ("unknown", "none")
    elif known_engines and all(e.startswith("vllm") for e in known_engines):
        owner, wire = "service_internal", "session_header"
    elif known_engines and all(e.startswith("sglang") for e in known_engines):
        owner, wire = "client_routed", "json_body"
    else:
        owner, wire = "unknown", "none"
    if (
        has_external_lb_hint
        and not has_router
        and not has_pd
        and not has_dp_conflict
        and effective_dp_size > 1
        and known_engines
        and all(e.startswith("vllm") for e in known_engines)
    ):
        warnings.append(
            "vLLM sharded CLI flags suggest an external load balancer entry; default "
            "service_internal/session_header retained; if an External LB fronts this endpoint, "
            "confirm with dp_routing_owner=client_routed and routing_wire_protocol=json_body"
        )
    return {
        "dp_routing_owner": owner,
        "effective_dp_size": max(1, effective_dp_size),
        "attn_dp_size": max(1, attn_dp_size),
        "routing_wire_protocol": wire,
        "dp_detection_source": detection_source,
        "discovered_at": discovered_at or None,
        "routing_warnings": list(dict.fromkeys(warnings)),
    }


class TopologyService:
    """Ingests mutable node topology snapshots and synthesizes global inference topology graphs."""

    def __init__(self, repo: ExperimentRepoPort) -> None:
        self._repo = repo

    def ingest_snapshot(self, node_id: str, raw_snapshot: Mapping[str, Any]) -> dict[str, Any]:
        node = self._repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        received_at = _now_iso()
        raw_fp_hint = str(raw_snapshot.get("fingerprint") or "").strip() or NodeTopologySnapshot.from_dict(
            raw_snapshot, defaults={"node_id": node_id}
        ).fingerprint
        snap = NodeTopologySnapshot.from_dict(
            raw_snapshot,
            defaults={
                "node_id": node_id,
                "hostname": node.hostname,
                "host_ip": node.host_ip,
                "collected_at": received_at,
            },
        )
        existing = self._repo.get_node_topology(node_id)
        old_snap: NodeTopologySnapshot | None = None
        if existing and existing.get("snapshot"):
            old_raw = NodeTopologySnapshot.from_dict(existing["snapshot"], defaults={"node_id": node_id})
            old_snap, _ = _canonicalize_snapshot_services(_normalize_snapshot_hosts(old_raw, node.host_ip), node_id=node_id)

        raw_canon, _ = _carry_relevant_container_continuity(
            old_snap, _canonicalize_snapshot_services(snap, node_id=node_id)[0]
        )
        agent_raw_fp = inference_topology_fingerprint(raw_canon)
        snap = _normalize_snapshot_hosts(snap, node.host_ip)
        snap, filtered_count = _canonicalize_snapshot_services(snap, node_id=node_id)
        snap, carried_rel = _carry_relevant_container_continuity(old_snap, snap)
        raw_fps = [agent_raw_fp] if carried_rel else [x for x in dict.fromkeys((raw_fp_hint, agent_raw_fp)) if x]
        fp = inference_topology_fingerprint(snap)
        snap = NodeTopologySnapshot(**{**snap.__dict__, "node_id": node_id, "fingerprint": fp})
        summary = _summarize_snapshot(snap)
        summary["filtered_instance_count"] = filtered_count
        summary["agent_raw_fingerprint"] = raw_fps[0] if raw_fps else ""
        summary["agent_raw_fingerprints"] = raw_fps
        is_unchanged = bool(
            existing
            and (
                existing.get("fingerprint") == fp
                or (old_snap is not None and inference_topology_fingerprint(old_snap) == fp)
            )
        )
        if is_unchanged and existing is not None:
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
        snapshot = rec.get("snapshot")
        summary = dict(rec.get("summary") or {})
        if isinstance(snapshot, Mapping) and isinstance(snapshot.get("services"), list):
            raw_services = snapshot["services"]
            clean_services = [s for s in raw_services if is_conforming_topology_instance(s)]
            if len(clean_services) != len(raw_services):
                snapshot = {**snapshot, "services": clean_services}
                summary["service_count"] = len(clean_services)
                summary["filtered_instance_count"] = int(summary.get("filtered_instance_count") or 0) + (
                    len(raw_services) - len(clean_services)
                )
        return {
            "node_id": node_id,
            "status": node.status.value,
            "freshness": fresh,
            "age_sec": age,
            "revision_no": rec.get("revision_no", 1),
            "fingerprint": rec.get("fingerprint", ""),
            "collected_at": rec.get("collected_at", ""),
            "received_at": rec.get("received_at", ""),
            "summary": summary,
            "snapshot": snapshot,
            "revisions": revs,
        }

    def list_changes(self, *, node_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo.list_topology_change_events(node_id=node_id, limit=limit)

    def needs_sync(self, node_id: str, reported_fingerprint: str | None) -> bool:
        rec = self._repo.get_node_topology(node_id)
        if rec is None or not reported_fingerprint:
            return True
        summary = rec.get("summary") or {}
        known = {rec.get("fingerprint"), summary.get("agent_raw_fingerprint"), *(summary.get("agent_raw_fingerprints") or ())}
        return reported_fingerprint not in known

    def build_global_topology(self) -> dict[str, Any]:
        nodes = self._repo.list_nodes()
        topo_by_node = {r["node_id"]: r for r in self._repo.list_node_topologies()}

        out_nodes: list[dict[str, Any]] = []
        all_instances: list[dict[str, Any]] = []
        all_containers: list[dict[str, Any]] = []
        exporters: list[dict[str, Any]] = []
        filtered_instance_count = 0

        for node in nodes:
            rec = topo_by_node.get(node.node_id)
            if rec and rec.get("snapshot"):
                snap = NodeTopologySnapshot.from_dict(rec["snapshot"], defaults={"node_id": node.node_id})
                fresh, age = _freshness_state(rec.get("received_at", ""), node.status.value)
                lc = "active" if fresh in ("fresh", "aging") else "stale"
                hw_dict = snap.hardware.to_dict()
                k8s_dict = snap.k8s.to_dict()
                persisted_filtered = int((rec.get("summary") or {}).get("filtered_instance_count") or 0)
                conforming_services = []
                runtime_filtered = 0
                for s in snap.services:
                    if is_conforming_topology_instance(s):
                        conforming_services.append(s)
                    else:
                        runtime_filtered += 1
                filtered_instance_count += persisted_filtered + runtime_filtered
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
                        "service_count": len(conforming_services),
                    }
                )
                for c in snap.containers:
                    cd = c.to_dict()
                    cd["node_id"] = node.node_id
                    cd["freshness"] = fresh
                    all_containers.append(cd)
                for s in conforming_services:
                    sd = s.to_dict()
                    sd["host_ip"] = node.host_ip
                    sd["freshness"] = fresh
                    sd["lifecycle_state"] = lc
                    sd["discovered_at"] = snap.collected_at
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

        def _safe_port(raw_val: Any) -> int | None:
            if isinstance(raw_val, bool):
                return None
            try:
                val = int(raw_val)
            except (TypeError, ValueError):
                return None
            return val if 1 <= val <= 65535 else None

        # Lookup maps: (host_ip, port), (pod_ip, port), published endpoints, Docker host_port, bootstrap_port
        by_endpoint: dict[tuple[str, int], str] = {}
        by_bootstrap: dict[tuple[str, int], str] = {}
        containers_by_cid = {c["container_id"]: c for c in all_containers if c.get("container_id")}
        for inst in all_instances:
            iid = inst["instance_id"]
            hip = (inst.get("host_ip") or "").strip().strip("[]").lower()
            ctr = containers_by_cid.get(inst.get("container_id", ""))
            pip = ((ctr.get("k8s_pod_ip", "") if ctr else "") or "").strip().strip("[]").lower()
            hip_routable = _is_routable_host(hip)
            pip_routable = _is_routable_host(pip)
            listen_ports = {
                p for raw_p in (inst.get("listen_ports") or ()) if (p := _safe_port(raw_p)) is not None
            }
            for p in listen_ports:
                if hip_routable:
                    by_endpoint[(hip, p)] = iid
                if pip_routable:
                    by_endpoint[(pip, p)] = iid
            # Index published loadgen endpoint URLs (e.g. dual-NIC / secondary bind IP), filtering non-routable hosts
            routable_ep_hosts: set[str] = set()
            for ep in inst.get("endpoints") or ():
                if not isinstance(ep, Mapping) or not ep.get("is_loadgen_target"):
                    continue
                ep_host, ep_port, _ = _parse_host_port(str(ep.get("url") or ""))
                if ep_host and ep_port and _is_routable_host(ep_host):
                    norm_ep_host = ep_host.strip().strip("[]").lower()
                    by_endpoint.setdefault((norm_ep_host, int(ep_port)), iid)
                    routable_ep_hosts.add(norm_ep_host)
            bp = _safe_port((inst.get("parallelism") or {}).get("bootstrap_port"))
            if bp is not None:
                if hip_routable:
                    by_bootstrap[(hip, bp)] = iid
                if pip_routable:
                    by_bootstrap[(pip, bp)] = iid
                for ep_h in routable_ep_hosts:
                    by_bootstrap.setdefault((ep_h, bp), iid)
            # Index Docker/containerd bridge host_port mappings (TCP only, excluding loopback-only binds)
            if ctr and isinstance(ctr.get("ports"), list):
                for pm in ctr["ports"]:
                    if not isinstance(pm, Mapping):
                        continue
                    proto = str(pm.get("protocol") or "tcp").strip().lower()
                    if proto and proto != "tcp":
                        continue
                    cport = _safe_port(pm.get("container_port"))
                    hport = _safe_port(pm.get("host_port"))
                    if hport is None:
                        continue
                    pm_hip = str(pm.get("host_ip") or "").strip().strip("[]").lower()
                    is_wildcard_bind = _is_wildcard_host(pm_hip)
                    if not is_wildcard_bind and not _is_routable_host(pm_hip):
                        continue
                    if not listen_ports or (cport is not None and cport in listen_ports):
                        if not is_wildcard_bind:
                            by_endpoint.setdefault((pm_hip, hport), iid)
                        elif hip_routable:
                            by_endpoint.setdefault((hip, hport), iid)
                    if bp is not None and cport == bp:
                        if not is_wildcard_bind:
                            by_bootstrap.setdefault((pm_hip, hport), iid)
                        elif hip_routable:
                            by_bootstrap.setdefault((hip, hport), iid)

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
            if addr and _is_routable_rendezvous_addr(addr):
                by_rendezvous.setdefault(addr, []).append(inst)
        for addr, grp in by_rendezvous.items():
            if len(grp) < 2:
                continue
            grp_sorted = sorted(grp, key=lambda x: ((x.get("parallelism") or {}).get("dp_rank") or 0, (x.get("parallelism") or {}).get("node_rank") or 0, x["instance_id"]))
            for idx in range(len(grp_sorted) - 1):
                a, b = grp_sorted[idx], grp_sorted[idx + 1]
                pa, pb = a.get("parallelism") or {}, b.get("parallelism") or {}
                if a["node_id"] == b["node_id"] and int(pa.get("nnodes") or 1) <= 1 and int(pb.get("nnodes") or 1) <= 1 and pa.get("dp_rank") is None and pb.get("dp_rank") is None:
                    continue
                uf.union(a["instance_id"], b["instance_id"])
                is_dp = int(pa.get("dp_size") or 1) > 1 or int(pb.get("dp_size") or 1) > 1
                _add_edge(
                    a["instance_id"],
                    b["instance_id"],
                    "dp_sync" if is_dp else "tp_pp_collective",
                    protocol="collective",
                    label=f"DP ({addr})" if is_dp else f"TP/PP ({addr})",
                    verified=True,
                )

        # Rule C: PD KV Transfer links (prefill -> decode) — evaluated BEFORE Rule D to avoid transitive hint pollution
        prefills = [i for i in all_instances if i["role"] == "prefill"]
        decodes = [i for i in all_instances if i["role"] == "decode"]
        for p in prefills:
            p_models = set(p.get("models") or ())
            p_par = p.get("parallelism") or {}
            p_backend = (p_par.get("disaggregation_transfer_backend") or "").lower()
            p_ns = (p.get("k8s_namespace") or "").strip()
            p_hint = (p.get("cluster_hint") or "").strip()
            p_key = (p_ns, p_hint)
            for d in decodes:
                d_models = set(d.get("models") or ())
                d_par = d.get("parallelism") or {}
                d_backend = (d_par.get("disaggregation_transfer_backend") or "").lower()
                d_ns = (d.get("k8s_namespace") or "").strip()
                d_hint = (d.get("cluster_hint") or "").strip()
                d_key = (d_ns, d_hint)
                same_group = bool(p_key[1] and p_key == d_key)
                router_linked = uf.find(p["instance_id"]) == uf.find(d["instance_id"])
                same_model = bool(p_models and d_models and (p_models & d_models))
                conflict_hint = bool(p_hint and d_hint and p_hint != d_hint)
                if conflict_hint:
                    continue
                if same_group or router_linked:
                    uf.union(p["instance_id"], d["instance_id"])
                    proto = p_backend or d_backend or "kv_transfer"
                    _add_edge(p["instance_id"], d["instance_id"], "kv_transfer", protocol=proto, label=f"KV · {proto.upper()}", verified=bool(p_backend or d_backend), inferred=not bool(p_backend or d_backend))
                elif same_model and (p_backend or d_backend):
                    proto = p_backend or d_backend
                    _add_edge(p["instance_id"], d["instance_id"], "kv_transfer", protocol=proto, label=f"KV · {proto.upper()}", verified=False, inferred=True)

        # Rule D: High-confidence K8s namespace + cluster_hint grouping
        by_hint: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for inst in all_instances:
            hint = (inst.get("cluster_hint") or "").strip()
            if hint:
                ns = (inst.get("k8s_namespace") or "").strip()
                by_hint.setdefault((ns, hint), []).append(inst)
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
            backend = next(((x.get("parallelism") or {}).get("disaggregation_transfer_backend", "") for x in members if (x.get("parallelism") or {}).get("disaggregation_transfer_backend")), "")
            router_ids = tuple(x["instance_id"] for x in members if x["role"] in ("router", "coordinator"))
            cluster_id = _deterministic_cluster_id(ns=ns, hint=hint, router_ids=router_ids, members=members)
            name = hint or (models[0] if models else f"{primary_engine}-cluster-{idx + 1}")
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
        aging_nodes = sum(1 for n in out_nodes if n["freshness"] == "aging")
        fresh_nodes = sum(1 for n in out_nodes if n["freshness"] == "fresh")
        for n in out_nodes:
            st, fr = str(n.get("status") or "").lower(), str(n.get("freshness") or "missing")
            n["health"] = "offline" if st != "online" else ("degraded" if fr in ("stale", "missing") else ("warn" if fr == "aging" else "healthy"))
        nh_map = {n["node_id"]: n["health"] for n in out_nodes}
        for inst in all_instances:
            ih = nh_map.get(inst.get("node_id", ""))
            inst["health"] = "degraded" if ih in ("offline", "degraded") else ("warn" if ih == "warn" else "healthy")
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
            "aging_node_count": aging_nodes,
            "fresh_node_count": fresh_nodes,
            "filtered_instance_count": filtered_instance_count,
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
