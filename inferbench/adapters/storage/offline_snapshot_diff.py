"""Pure comparison helpers for two read-only offline fleet snapshots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _delta(left: float | None, right: float | None, *, digits: int = 2) -> float | None:
    if left is None or right is None:
        return None
    return round(float(right) - float(left), digits)


def _node_key(node: Mapping[str, Any]) -> str:
    return str(node.get("node_id") or "")


def _service_key(svc: Mapping[str, Any]) -> str:
    return str(svc.get("service_id") or "")


def compute_snapshot_diff(
    *,
    left_meta: Mapping[str, Any],
    right_meta: Mapping[str, Any],
    left_nodes: Sequence[Mapping[str, Any]],
    right_nodes: Sequence[Mapping[str, Any]],
    left_services: Sequence[Mapping[str, Any]],
    right_services: Sequence[Mapping[str, Any]],
    left_topo: Mapping[str, Any],
    right_topo: Mapping[str, Any],
    left_node_stats: Mapping[str, Mapping[str, Any]],
    right_node_stats: Mapping[str, Mapping[str, Any]],
    left_svc_stats: Mapping[str, Mapping[str, Any]],
    right_svc_stats: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Build structured delta report across nodes, services, topology, and long-term telemetry."""
    l_nodes = {_node_key(n): n for n in left_nodes if _node_key(n)}
    r_nodes = {_node_key(n): n for n in right_nodes if _node_key(n)}
    added_nodes = sorted(set(r_nodes) - set(l_nodes))
    removed_nodes = sorted(set(l_nodes) - set(r_nodes))
    changed_nodes: list[dict[str, Any]] = []
    node_metric_diffs: list[dict[str, Any]] = []
    for nid in sorted(set(l_nodes) & set(r_nodes)):
        ln, rn = l_nodes[nid], r_nodes[nid]
        changes: dict[str, dict[str, Any]] = {}
        for field in ("status", "card_count", "agent_version", "vendor", "arch", "host_ip"):
            lv, rv = ln.get(field), rn.get(field)
            if lv != rv:
                changes[field] = {"left": lv, "right": rv}
        if changes:
            changed_nodes.append({"node_id": nid, "changes": changes})
        ls = left_node_stats.get(nid, {})
        rs = right_node_stats.get(nid, {})
        node_metric_diffs.append(
            {
                "node_id": nid,
                "granularity_left": ls.get("granularity"),
                "granularity_right": rs.get("granularity"),
                "hbm_peak_avg_left": ls.get("hbm_peak_avg"),
                "hbm_peak_avg_right": rs.get("hbm_peak_avg"),
                "hbm_peak_avg_delta": _delta(ls.get("hbm_peak_avg"), rs.get("hbm_peak_avg")),
                "hbm_peak_max_left": ls.get("hbm_peak_max"),
                "hbm_peak_max_right": rs.get("hbm_peak_max"),
                "hbm_peak_max_delta": _delta(ls.get("hbm_peak_max"), rs.get("hbm_peak_max")),
                "card_util_avg_left": ls.get("card_util_avg"),
                "card_util_avg_right": rs.get("card_util_avg"),
                "card_util_avg_delta": _delta(ls.get("card_util_avg"), rs.get("card_util_avg")),
                "kv_cache_avg_left": ls.get("kv_cache_avg"),
                "kv_cache_avg_right": rs.get("kv_cache_avg"),
                "kv_cache_avg_delta": _delta(ls.get("kv_cache_avg"), rs.get("kv_cache_avg")),
                "retracted_delta_left": int(ls["retracted_sum"]) if ls.get("retracted_sum") is not None else None,
                "retracted_delta_right": int(rs["retracted_sum"]) if rs.get("retracted_sum") is not None else None,
                "retracted_diff": (
                    int(rs["retracted_sum"]) - int(ls["retracted_sum"])
                    if (ls.get("retracted_sum") is not None and rs.get("retracted_sum") is not None)
                    else None
                ),
            }
        )

    l_svcs = {_service_key(s): s for s in left_services if _service_key(s)}
    r_svcs = {_service_key(s): s for s in right_services if _service_key(s)}
    added_services = sorted(set(r_svcs) - set(l_svcs))
    removed_services = sorted(set(l_svcs) - set(r_svcs))
    changed_services: list[dict[str, Any]] = []
    service_metric_diffs: list[dict[str, Any]] = []
    for sid in sorted(set(l_svcs) & set(r_svcs)):
        ls_obj, rs_obj = l_svcs[sid], r_svcs[sid]
        changes = {}
        for field in (
            "display_name",
            "status",
            "architecture",
            "effective_dp_size",
            "attn_dp_size",
            "models",
            "topology_fingerprint",
        ):
            lv, rv = ls_obj.get(field), rs_obj.get(field)
            if lv != rv:
                changes[field] = {"left": lv, "right": rv}
        l_mem = len(ls_obj.get("members") or ())
        r_mem = len(rs_obj.get("members") or ())
        if l_mem != r_mem:
            changes["member_count"] = {"left": l_mem, "right": r_mem}
        if changes:
            changed_services.append({"service_id": sid, "changes": changes})
        ls = left_svc_stats.get(sid, {})
        rs = right_svc_stats.get(sid, {})
        service_metric_diffs.append(
            {
                "service_id": sid,
                "display_name": str(rs_obj.get("display_name") or ls_obj.get("display_name") or sid),
                "granularity_left": ls.get("granularity"),
                "granularity_right": rs.get("granularity"),
                "hbm_peak_avg_left": ls.get("hbm_peak_avg"),
                "hbm_peak_avg_right": rs.get("hbm_peak_avg"),
                "hbm_peak_avg_delta": _delta(ls.get("hbm_peak_avg"), rs.get("hbm_peak_avg")),
                "kv_cache_avg_left": ls.get("kv_cache_avg"),
                "kv_cache_avg_right": rs.get("kv_cache_avg"),
                "kv_cache_avg_delta": _delta(ls.get("kv_cache_avg"), rs.get("kv_cache_avg")),
                "cache_hit_avg_left": ls.get("cache_hit_avg"),
                "cache_hit_avg_right": rs.get("cache_hit_avg"),
                "cache_hit_avg_delta": _delta(ls.get("cache_hit_avg"), rs.get("cache_hit_avg"), digits=4),
                "running_req_avg_left": ls.get("running_req_avg"),
                "running_req_avg_right": rs.get("running_req_avg"),
                "running_req_avg_delta": _delta(ls.get("running_req_avg"), rs.get("running_req_avg")),
                "queue_depth_max_left": ls.get("queue_depth_max"),
                "queue_depth_max_right": rs.get("queue_depth_max"),
                "queue_depth_max_delta": _delta(ls.get("queue_depth_max"), rs.get("queue_depth_max"), digits=0),
                "retracted_delta_left": int(ls["retracted_sum"]) if ls.get("retracted_sum") is not None else None,
                "retracted_delta_right": int(rs["retracted_sum"]) if rs.get("retracted_sum") is not None else None,
                "retracted_diff": (
                    int(rs["retracted_sum"]) - int(ls["retracted_sum"])
                    if (ls.get("retracted_sum") is not None and rs.get("retracted_sum") is not None)
                    else None
                ),
            }
        )

    l_clusters = len(left_topo.get("clusters") or ())
    r_clusters = len(right_topo.get("clusters") or ())
    l_edges = len(left_topo.get("edges") or ())
    r_edges = len(right_topo.get("edges") or ())
    l_inst = len(left_topo.get("instances") or left_topo.get("services") or ())
    r_inst = len(right_topo.get("instances") or right_topo.get("services") or ())

    return {
        "data_scope": "offline_snapshot_diff",
        "readonly": True,
        "left": {
            "snapshot_id": left_meta.get("snapshot_id"),
            "display_name": left_meta.get("display_name"),
            "source_cluster": left_meta.get("source_cluster"),
            "data_min_ts_ns": left_meta.get("data_min_ts_ns"),
            "data_max_ts_ns": left_meta.get("data_max_ts_ns"),
        },
        "right": {
            "snapshot_id": right_meta.get("snapshot_id"),
            "display_name": right_meta.get("display_name"),
            "source_cluster": right_meta.get("source_cluster"),
            "data_min_ts_ns": right_meta.get("data_min_ts_ns"),
            "data_max_ts_ns": right_meta.get("data_max_ts_ns"),
        },
        "nodes": {
            "added": added_nodes,
            "removed": removed_nodes,
            "changed": changed_nodes,
            "metrics": node_metric_diffs,
        },
        "services": {
            "added": added_services,
            "removed": removed_services,
            "changed": changed_services,
            "metrics": service_metric_diffs,
        },
        "topology": {
            "clusters_left": l_clusters,
            "clusters_right": r_clusters,
            "clusters_delta": r_clusters - l_clusters,
            "edges_left": l_edges,
            "edges_right": r_edges,
            "edges_delta": r_edges - l_edges,
            "instances_left": l_inst,
            "instances_right": r_inst,
            "instances_delta": r_inst - l_inst,
        },
    }
