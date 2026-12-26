"""Filtered fleet, service, topology, and long-term telemetry snapshot exporter."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.fleet_snapshot import (
    FLEET_SNAPSHOT_SCHEMA_VERSION,
    MAX_FULL_WINDOW_RAW_DAYS,
    DeterministicAnonymizer,
    FleetExportPreview,
    FleetExportScope,
    FleetSnapshotFileEntry,
    FleetSnapshotManifest,
    aggregate_service_rollup_bucket,
    is_empty_rollup_row,
    merge_highlight_windows,
    ns_to_iso,
    parse_iso_to_ns,
    resolve_export_window_ns,
    slice_cards_for_scope,
    strip_credentials_from_value,
)
from inferbench.domain.topology import is_conforming_topology_instance

_NS_PER_SEC = 1_000_000_000
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_INFERENCE_RUNTIME_HINT_RE = re.compile(r"(?i)(?:sglang|vllm|mindie|trtllm|tensorrt|lmdeploy|ollama|router|dcgm|exporter|hygon|ascend|npu|dcu|gpu|cuda|rocm|llm|infer|model)")


def _slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(raw or "cluster").strip()).strip("-").lower()
    return cleaned[:32] or "cluster"


def _is_inference_container(container: Mapping[str, Any], bound_container_ids: set[str]) -> bool:
    cid = str(container.get("container_id") or "")
    if cid and cid in bound_container_ids:
        return True
    name = str(container.get("name") or "")
    image = str(container.get("image") or "")
    return bool(_INFERENCE_RUNTIME_HINT_RE.search(f"{name} {image}"))


def _encode_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _encode_jsonl_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    if not rows:
        return b""
    buf = io.BytesIO()
    for row in rows:
        buf.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        buf.write(b"\n")
    return buf.getvalue()


def _encode_jsonl_gz_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return gzip.compress(_encode_jsonl_bytes(rows), compresslevel=6)


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> FleetSnapshotFileEntry:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))
    return FleetSnapshotFileEntry(path=arcname, size=len(data), sha256=hashlib.sha256(data).hexdigest())


def _add_file_stream(tar: tarfile.TarFile, arcname: str, file_path: Path) -> FleetSnapshotFileEntry:
    """Stream a file into a tar archive while computing SHA-256 without loading it into memory."""
    size = file_path.stat().st_size
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    info = tarfile.TarInfo(name=arcname)
    info.size = size
    with file_path.open("rb") as fh:
        tar.addfile(info, fh)
    return FleetSnapshotFileEntry(path=arcname, size=size, sha256=h.hexdigest())


def _is_row_highlighted(row: Mapping[str, Any], thresholds: Any) -> str | None:
    if thresholds.include_errors and int(row.get("error_samples") or 0) > 0:
        return "collector_error"
    if thresholds.include_retracted and int(row.get("engine_retracted_delta") or 0) > 0:
        return "retracted_delta"
    hbm = row.get("hbm_peak_pct_max")
    if isinstance(hbm, (int, float)) and float(hbm) >= float(thresholds.hbm_peak_pct):
        return "hbm_peak"
    kv = row.get("engine_kv_cache_usage_pct_max")
    if isinstance(kv, (int, float)) and float(kv) >= float(thresholds.kv_cache_pct):
        return "kv_cache_pressure"
    imb = row.get("card_util_imbalance_pct_max")
    if isinstance(imb, (int, float)) and float(imb) >= float(thresholds.card_imbalance_pct):
        return "card_imbalance"
    q = row.get("engine_queue_depth_max")
    if thresholds.include_queue_depth and isinstance(q, (int, float)) and int(q) > 0:
        return "queue_backlog"
    return None


class FleetSnapshotExporter:
    """Exports filtered production fleet/services/topology/long-term telemetry into a verified .tar.gz."""

    def __init__(self, repo: Any, telemetry_store: Any) -> None:
        self._repo = repo
        self._telemetry = telemetry_store

    def _select_entities(
        self,
        scope: FleetExportScope,
        *,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
        start_ns: int,
        end_ns: int,
    ) -> dict[str, Any]:
        all_nodes = self._repo.list_nodes()
        node_map = {n.node_id: n for n in all_nodes}
        active_tel_nodes = self._telemetry.list_active_node_ids_in_window(start_ns, end_ns)

        # 1. Select valid logical services first (defaults exclude stale/archived).
        wanted_svc_ids = set(scope.service_ids)
        wanted_models = {m.lower() for m in scope.models}
        selected_services: list[dict[str, Any]] = []
        pruned_services = 0
        service_node_ids: set[str] = set()
        for raw_svc in services:
            svc = dict(raw_svc)
            sid = str(svc.get("service_id") or "")
            status = str(svc.get("status") or "active").lower()
            if wanted_svc_ids and sid not in wanted_svc_ids:
                pruned_services += 1
                continue
            if not scope.include_stale_services and not wanted_svc_ids and status in ("stale", "archived"):
                pruned_services += 1
                continue
            svc_models = {str(m).lower() for m in (svc.get("models") or ())}
            if wanted_models and not (svc_models & wanted_models):
                pruned_services += 1
                continue
            selected_services.append(svc)
            for m in svc.get("members") or ():
                if isinstance(m, Mapping) and m.get("node_id"):
                    service_node_ids.add(str(m["node_id"]))

        # 2. Select valid nodes (preserve referential integrity for selected service members).
        wanted_nids = set(scope.node_ids)
        wanted_vendors = {v.lower() for v in scope.vendors}
        selected_nodes: list[dict[str, Any]] = []
        pruned_nodes = 0
        for node in all_nodes:
            in_service_ref = node.node_id in service_node_ids and bool(wanted_svc_ids or wanted_models)
            if wanted_nids and node.node_id not in wanted_nids and not in_service_ref:
                pruned_nodes += 1
                continue
            if wanted_vendors and node.vendor.value.lower() not in wanted_vendors and not in_service_ref:
                pruned_nodes += 1
                continue
            is_online = node.status.value.lower() == "online"
            is_active = node.node_id in active_tel_nodes
            is_svc_member = node.node_id in service_node_ids
            if not scope.include_offline_nodes and not wanted_nids and not (is_online or is_active or is_svc_member):
                pruned_nodes += 1
                continue
            selected_nodes.append(node.to_dict())

        selected_nids = {str(n["node_id"]) for n in selected_nodes}
        # Re-prune services whose members are completely outside selected nodes (when explicit node filter set).
        if wanted_nids:
            kept_services: list[dict[str, Any]] = []
            for svc in selected_services:
                mem_nodes = {str(m.get("node_id") or "") for m in (svc.get("members") or ()) if isinstance(m, Mapping)}
                if not mem_nodes or (mem_nodes & selected_nids):
                    kept_services.append(svc)
                else:
                    pruned_services += 1
            selected_services = kept_services

        # 3. Anchor topology to TopologyService.build_global_topology() and prune noise containers/instances.
        raw_instances = list(global_topology.get("instances") or global_topology.get("services") or ())
        filtered_instances: list[dict[str, Any]] = []
        bound_container_ids: set[str] = set()
        pruned_instances = int(global_topology.get("filtered_instance_count") or 0)
        kept_inst_ids: set[str] = set()
        for inst in raw_instances:
            if not isinstance(inst, Mapping):
                continue
            if not is_conforming_topology_instance(inst):
                pruned_instances += 1
                continue
            nid = str(inst.get("node_id") or "")
            if nid and nid not in selected_nids:
                continue
            inst_dict = dict(inst)
            filtered_instances.append(inst_dict)
            if inst_dict.get("instance_id"):
                kept_inst_ids.add(str(inst_dict["instance_id"]))
            if inst_dict.get("container_id"):
                bound_container_ids.add(str(inst_dict["container_id"]))

        raw_edges = list(global_topology.get("edges") or ())
        filtered_edges = [
            dict(e)
            for e in raw_edges
            if isinstance(e, Mapping)
            and str(e.get("source_id") or "") in kept_inst_ids
            and str(e.get("target_id") or "") in kept_inst_ids
        ]
        raw_clusters = list(global_topology.get("clusters") or ())
        filtered_clusters: list[dict[str, Any]] = []
        for cl in raw_clusters:
            if not isinstance(cl, Mapping):
                continue
            mids = [str(x) for x in (cl.get("member_instance_ids") or ()) if str(x) in kept_inst_ids]
            if not mids:
                continue
            cld = dict(cl)
            cld["member_instance_ids"] = mids
            filtered_clusters.append(cld)

        raw_containers = list(global_topology.get("containers") or ())
        kept_containers: list[dict[str, Any]] = []
        pruned_containers = 0
        for ctr in raw_containers:
            if not isinstance(ctr, Mapping):
                continue
            nid = str(ctr.get("node_id") or "")
            if nid and nid not in selected_nids:
                continue
            if _is_inference_container(ctr, bound_container_ids):
                kept_containers.append(dict(ctr))
            else:
                pruned_containers += 1

        frozen_global_topo = {
            "generated_at": str(global_topology.get("generated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
            "nodes": [dict(n) for n in (global_topology.get("nodes") or ()) if isinstance(n, Mapping) and str(n.get("node_id") or "") in selected_nids],
            "instances": filtered_instances,
            "containers": kept_containers,
            "edges": filtered_edges,
            "clusters": filtered_clusters,
            "exporters": [dict(e) for e in (global_topology.get("exporters") or ()) if isinstance(e, Mapping) and str(e.get("node_id") or "") in selected_nids],
            "filtered_instance_count": pruned_instances,
            "pruned_noise_container_count": pruned_containers,
        }

        # Per-node topology snapshots (anchored on conforming services + inference containers only).
        node_topologies: list[dict[str, Any]] = []
        topo_revisions: list[dict[str, Any]] = []
        topo_changes: list[dict[str, Any]] = []
        for nid in sorted(selected_nids):
            trec = self._repo.get_node_topology(nid) if hasattr(self._repo, "get_node_topology") else None
            if trec and isinstance(trec.get("snapshot"), Mapping):
                snap = dict(trec["snapshot"])
                raw_svcs = snap.get("services") if isinstance(snap.get("services"), list) else []
                conf_svcs = [dict(s) for s in raw_svcs if isinstance(s, Mapping) and is_conforming_topology_instance(s)]
                raw_ctrs = snap.get("containers") if isinstance(snap.get("containers"), list) else []
                conf_ctrs = [dict(c) for c in raw_ctrs if isinstance(c, Mapping) and _is_inference_container(c, bound_container_ids)]
                snap["services"] = conf_svcs
                snap["containers"] = conf_ctrs
                node_topologies.append({**trec, "node_id": nid, "snapshot": snap})
            if hasattr(self._repo, "list_node_topology_revisions"):
                for rev in self._repo.list_node_topology_revisions(nid, limit=50):
                    ts_ns = parse_iso_to_ns(str(rev.get("collected_at") or rev.get("received_at") or ""))
                    if ts_ns is None or (start_ns <= ts_ns <= end_ns):
                        topo_revisions.append(dict(rev))
            if hasattr(self._repo, "list_topology_changes"):
                for chg in self._repo.list_topology_changes(node_id=nid, limit=200):
                    ts_ns = parse_iso_to_ns(str(chg.get("ts") or ""))
                    if ts_ns is None or (start_ns <= ts_ns <= end_ns):
                        topo_changes.append(dict(chg))

        # Linked LOCAL experiments & runs overlapping window and selected nodes (never leak imported experiments).
        linked_experiments: list[dict[str, Any]] = []
        if scope.include_linked_experiments and hasattr(self._repo, "list_runs"):
            since_iso = ns_to_iso(start_ns)
            until_iso = ns_to_iso(end_ns)
            local_exp_map: dict[str, Any] = {}
            if hasattr(self._repo, "list_experiments"):
                try:
                    all_local = self._repo.list_experiments(origin="local")
                except TypeError:
                    all_local = [e for e in self._repo.list_experiments() if str(getattr(e, "origin", "local") or "local") != "imported"]
                local_exp_map = {e.experiment_id: e for e in all_local}
            runs = self._repo.list_runs(since=since_iso, until=until_iso)
            if local_exp_map:
                runs = [r for r in runs if r.experiment_id in local_exp_map]
            run_nodes_map: dict[str, list[str]] | None = None
            if runs and hasattr(self._repo, "list_run_node_ids"):
                run_nodes_map = self._repo.list_run_node_ids(tuple(r.run_id for r in runs))
            for run in runs:
                exp = local_exp_map.get(run.experiment_id) if local_exp_map else self._repo.get_experiment(run.experiment_id)
                if exp is not None and str(getattr(exp, "origin", "local") or "local") == "imported":
                    continue
                if run_nodes_map is not None:
                    stage_nodes = list(run_nodes_map.get(run.run_id) or ())
                else:
                    stages = self._repo.list_run_stages(run.run_id)
                    stage_nodes = sorted({s.node_id for s in stages if s.node_id})
                if selected_nids and stage_nodes and not (set(stage_nodes) & selected_nids):
                    continue
                linked_experiments.append(
                    {
                        "experiment_id": run.experiment_id,
                        "experiment_name": exp.name if exp else run.experiment_id,
                        "experiment_status": exp.status.value if exp else run.status.value,
                        "run_id": run.run_id,
                        "engine": run.engine.value,
                        "load_mode": run.load_mode.value,
                        "status": run.status.value,
                        "started_at": run.started_at,
                        "ended_at": run.ended_at or "",
                        "node_ids": stage_nodes,
                        "summary": dict(run.summary or {}),
                    }
                )

        # Runtime snapshots for selected nodes.
        all_snaps = self._telemetry.list_node_snapshots()
        runtime_snapshots = [dict(s) for s in all_snaps if str(s.get("node_id") or "") in selected_nids]

        filter_stats = {
            "total_nodes_seen": len(node_map),
            "selected_nodes": len(selected_nodes),
            "pruned_nodes": pruned_nodes,
            "total_services_seen": len(services),
            "selected_services": len(selected_services),
            "pruned_services": pruned_services,
            "pruned_false_instances": pruned_instances,
            "pruned_noise_containers": pruned_containers,
        }
        return {
            "nodes": selected_nodes,
            "selected_nids": selected_nids,
            "node_card_counts": {str(n["node_id"]): int(n.get("card_count") or 0) for n in selected_nodes},
            "services": selected_services,
            "global_topology": frozen_global_topo,
            "node_topologies": node_topologies,
            "topology_revisions": topo_revisions,
            "topology_changes": topo_changes,
            "runtime_snapshots": runtime_snapshots,
            "linked_experiments": linked_experiments,
            "filter_stats": filter_stats,
        }

    def _collect_telemetry_bundle(
        self,
        scope: FleetExportScope,
        selected: dict[str, Any],
        *,
        start_ns: int,
        end_ns: int,
    ) -> dict[str, Any]:
        nids = sorted(selected["selected_nids"])
        warnings: list[str] = []
        r15_all = self._telemetry.query_rollup_rows_for_export(
            granularity="15m", node_ids=nids, since_ts_ns=start_ns, until_ts_ns=end_ns
        )
        pruned_empty = sum(1 for r in r15_all if is_empty_rollup_row(r))
        r15 = [r for r in r15_all if not is_empty_rollup_row(r)]

        r1: list[dict[str, Any]] = []
        if scope.telemetry_preset in ("high_value", "full_window"):
            r1_start = start_ns if scope.telemetry_preset == "full_window" else max(start_ns, end_ns - scope.focus_1m_days * 86400 * _NS_PER_SEC)
            r1_all = self._telemetry.query_rollup_rows_for_export(
                granularity="1m", node_ids=nids, since_ts_ns=r1_start, until_ts_ns=end_ns
            )
            pruned_empty += sum(1 for r in r1_all if is_empty_rollup_row(r))
            r1 = [r for r in r1_all if not is_empty_rollup_row(r)]

        events = self._telemetry.query_events_for_export(node_ids=nids, since_ts_ns=start_ns, until_ts_ns=end_ns)

        # Build highlight windows.
        intervals: list[tuple[int, int, str]] = []
        pad_ns = scope.thresholds.pad_sec * _NS_PER_SEC
        if scope.telemetry_preset == "full_window":
            capped_start = max(start_ns, end_ns - MAX_FULL_WINDOW_RAW_DAYS * 86400 * _NS_PER_SEC)
            if capped_start > start_ns:
                warnings.append(f"full_window raw telemetry capped to last {MAX_FULL_WINDOW_RAW_DAYS} days")
            intervals.append((capped_start, end_ns, "full_window"))
        elif scope.telemetry_preset == "high_value":
            for row in (r1 if r1 else r15):
                reason = _is_row_highlighted(row, scope.thresholds)
                if reason:
                    ts = int(row.get("bucket_ts_ns") or 0)
                    if ts > 0:
                        intervals.append((ts - pad_ns, ts + pad_ns, reason))
            if scope.thresholds.include_events:
                for ev in events:
                    sev = str(ev.get("severity") or "").lower()
                    if sev in ("warn", "warning", "critical", "error"):
                        ts = int(ev.get("ts_ns") or 0)
                        if ts > 0:
                            intervals.append((ts - pad_ns, ts + pad_ns, f"event_{sev}"))
            for chg in selected["topology_changes"]:
                ts = parse_iso_to_ns(str(chg.get("ts") or ""))
                if ts:
                    intervals.append((ts - pad_ns, ts + pad_ns, "topology_change"))
            if scope.thresholds.include_linked_runs:
                for lexp in selected["linked_experiments"]:
                    rs = parse_iso_to_ns(str(lexp.get("started_at") or ""))
                    re_ns = parse_iso_to_ns(str(lexp.get("ended_at") or "")) or rs
                    if rs and re_ns:
                        intervals.append((rs - 60 * _NS_PER_SEC, re_ns + 60 * _NS_PER_SEC, "linked_run"))

        highlight_windows = merge_highlight_windows(intervals, min_ts_ns=start_ns, max_ts_ns=end_ns)
        raw_rows: list[dict[str, Any]] = []
        if scope.telemetry_preset in ("high_value", "full_window") and highlight_windows:
            raw_rows = self._telemetry.query_raw_rows_in_windows(
                node_ids=nids,
                windows=[(w["start_ts_ns"], w["end_ts_ns"]) for w in highlight_windows],
                max_rows=scope.max_raw_rows,
            )
            if len(raw_rows) >= scope.max_raw_rows:
                warnings.append(f"raw_highlights capped at max_raw_rows={scope.max_raw_rows}")

        # Derive InferenceService-level long-term rollups & latest snapshots.
        svc_rollups = self._derive_service_rollups(selected["services"], selected["node_card_counts"], r15, r1)
        svc_snapshots = self._derive_service_snapshots(selected["services"], selected["runtime_snapshots"])

        all_ts: list[int] = []
        for r in r15:
            all_ts.append(int(r["bucket_ts_ns"]))
        for r in r1:
            all_ts.append(int(r["bucket_ts_ns"]))
        for r in raw_rows:
            all_ts.append(int(r["ts_ns"]))
        data_min = min(all_ts) if all_ts else start_ns
        data_max = max(all_ts) if all_ts else end_ns

        return {
            "rollup_15m": r15,
            "rollup_1m": r1,
            "raw_highlights": raw_rows,
            "service_rollups": svc_rollups,
            "service_snapshots": svc_snapshots,
            "highlight_windows": highlight_windows,
            "events": events,
            "pruned_empty_rollups": pruned_empty,
            "data_min_ts_ns": data_min,
            "data_max_ts_ns": data_max,
            "warnings": warnings,
        }

    @staticmethod
    def _derive_service_rollups(
        services: Sequence[Mapping[str, Any]],
        node_card_counts: Mapping[str, int],
        r15: Sequence[Mapping[str, Any]],
        r1: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for gran, rows in (("15m", r15), ("1m", r1)):
            if not rows or not services:
                continue
            by_node: dict[str, dict[int, Mapping[str, Any]]] = defaultdict(dict)
            for row in rows:
                nid = str(row.get("node_id") or "")
                b_ts = int(row.get("bucket_ts_ns") or 0)
                if nid and b_ts:
                    by_node[nid][b_ts] = row
            for svc in services:
                sid = str(svc.get("service_id") or "")
                members = [m for m in (svc.get("members") or ()) if isinstance(m, Mapping) and m.get("node_id")]
                if not sid or not members:
                    continue
                has_explicit = any(bool(m.get("physical_device_indices")) for m in members)
                buckets: dict[int, list[tuple[str, str, int, Mapping[str, Any]]]] = defaultdict(list)
                for m in members:
                    nid = str(m["node_id"])
                    role = str(m.get("role") or "unified")
                    devs = m.get("physical_device_indices") or ()
                    cards = len(set(devs)) if devs else int(node_card_counts.get(nid) or 0)
                    for b_ts, r in by_node.get(nid, {}).items():
                        buckets[b_ts].append((nid, role, cards, r))
                for b_ts in sorted(buckets):
                    out.append(
                        aggregate_service_rollup_bucket(
                            service_id=sid,
                            granularity=gran,
                            bucket_ts_ns=b_ts,
                            member_rows=buckets[b_ts],
                            has_explicit_devices=has_explicit,
                        )
                    )
        return out

    @staticmethod
    def _derive_service_snapshots(
        services: Sequence[Mapping[str, Any]],
        runtime_snapshots: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        rt_by_node = {str(r.get("node_id") or ""): r for r in runtime_snapshots if r.get("node_id")}
        out: list[dict[str, Any]] = []
        for svc in services:
            sid = str(svc.get("service_id") or "")
            if not sid:
                continue
            member_views: list[dict[str, Any]] = []
            hbm_peaks: list[float] = []
            utils: list[float] = []
            kvs: list[float] = []
            hits: list[float] = []
            retracted_sum = 0
            has_retracted = False
            by_role: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for m in svc.get("members") or ():
                if not isinstance(m, Mapping) or not m.get("node_id"):
                    continue
                nid = str(m["node_id"])
                role = str(m.get("role") or "unified")
                devs = [int(x) for x in (m.get("physical_device_indices") or ()) if str(x).isdigit()]
                rt = rt_by_node.get(nid) or {}
                sample = rt.get("sample") if isinstance(rt.get("sample"), Mapping) else {}
                cards = sample.get("cards") if isinstance(sample.get("cards"), list) else []
                s_hbm, s_util, audit_cards = slice_cards_for_scope(cards, devs)
                if s_hbm is None and not devs and isinstance(sample.get("hbm_peak_pct"), (int, float)):
                    s_hbm = float(sample["hbm_peak_pct"])
                if s_util is None and not devs and isinstance(sample.get("card_util_avg_pct"), (int, float)):
                    s_util = float(sample["card_util_avg_pct"])
                mv = {
                    "node_id": nid,
                    "role": role,
                    "scoped_device_indices": devs,
                    "scoped_hbm_peak_pct": s_hbm,
                    "scoped_card_util_avg_pct": s_util,
                    "engine_kv_cache_usage_pct": sample.get("engine_kv_cache_usage_pct"),
                    "engine_cache_hit_rate": sample.get("engine_cache_hit_rate"),
                    "engine_running_requests": sample.get("engine_running_requests"),
                    "engine_queue_depth": sample.get("engine_queue_depth"),
                    "engine_retracted_total": sample.get("engine_retracted_total"),
                    "audit_cards": audit_cards,
                }
                member_views.append(mv)
                by_role[role].append(mv)
                if s_hbm is not None:
                    hbm_peaks.append(s_hbm)
                if s_util is not None:
                    utils.append(s_util)
                if isinstance(sample.get("engine_kv_cache_usage_pct"), (int, float)):
                    kvs.append(float(sample["engine_kv_cache_usage_pct"]))
                if isinstance(sample.get("engine_cache_hit_rate"), (int, float)):
                    hits.append(float(sample["engine_cache_hit_rate"]))
                if isinstance(sample.get("engine_retracted_total"), (int, float)):
                    retracted_sum += int(sample["engine_retracted_total"])
                    has_retracted = True
            role_breakdown = {
                role: {
                    "hbm_peak_pct": round(max(x["scoped_hbm_peak_pct"] for x in items if x["scoped_hbm_peak_pct"] is not None), 2)
                    if any(x["scoped_hbm_peak_pct"] is not None for x in items)
                    else None,
                    "card_util_avg_pct": round(
                        sum(x["scoped_card_util_avg_pct"] for x in items if x["scoped_card_util_avg_pct"] is not None)
                        / sum(1 for x in items if x["scoped_card_util_avg_pct"] is not None),
                        2,
                    )
                    if any(x["scoped_card_util_avg_pct"] is not None for x in items)
                    else None,
                }
                for role, items in sorted(by_role.items())
            }
            out.append(
                {
                    "service_id": sid,
                    "hbm_peak_pct": round(max(hbm_peaks), 2) if hbm_peaks else None,
                    "card_util_avg_pct": round(sum(utils) / len(utils), 2) if utils else None,
                    "engine_kv_cache_usage_pct": round(sum(kvs) / len(kvs), 2) if kvs else None,
                    "engine_cache_hit_rate": round(sum(hits) / len(hits), 4) if hits else None,
                    "engine_retracted_total": retracted_sum if has_retracted else None,
                    "role_breakdown": role_breakdown,
                    "members": member_views,
                }
            )
        return out

    @staticmethod
    def _build_analysis_summary(selected: Mapping[str, Any], tel: Mapping[str, Any]) -> dict[str, Any]:
        nodes = selected["nodes"]
        total_cards = sum(int(n.get("card_count") or 0) for n in nodes)
        online_nodes = sum(1 for n in nodes if str(n.get("status") or "").lower() == "online")
        total_hbm_gib = 0.0
        for n in nodes:
            caps = n.get("capabilities") if isinstance(n.get("capabilities"), Mapping) else {}
            hbm_each = float(caps.get("hbm_per_card_gib") or 0.0)
            total_hbm_gib += int(n.get("card_count") or 0) * hbm_each
        r15 = tel["rollup_15m"]
        hbm_vals = [float(r["hbm_peak_pct_avg"]) for r in r15 if isinstance(r.get("hbm_peak_pct_avg"), (int, float))]
        util_vals = [float(r["card_util_avg_pct_avg"]) for r in r15 if isinstance(r.get("card_util_avg_pct_avg"), (int, float))]
        kv_vals = [float(r["engine_kv_cache_usage_pct_avg"]) for r in r15 if isinstance(r.get("engine_kv_cache_usage_pct_avg"), (int, float))]
        models = sorted({str(m) for s in selected["services"] for m in (s.get("models") or ()) if m})
        return {
            "pool_scope": "filtered_fleet_snapshot",
            "node_count": len(nodes),
            "online_nodes": online_nodes,
            "total_cards": total_cards,
            "total_hbm_gib": round(total_hbm_gib, 2) if total_hbm_gib > 0 else None,
            "service_count": len(selected["services"]),
            "models": models,
            "avg_hbm_peak_pct": round(sum(hbm_vals) / len(hbm_vals), 2) if hbm_vals else None,
            "avg_card_util_pct": round(sum(util_vals) / len(util_vals), 2) if util_vals else None,
            "avg_kv_cache_pct": round(sum(kv_vals) / len(kv_vals), 2) if kv_vals else None,
            "retracted_delta_total": sum(int(r.get("engine_retracted_delta") or 0) for r in r15),
            "highlight_window_count": len(tel["highlight_windows"]),
            "event_count": len(tel["events"]),
            "filter_stats": {**selected["filter_stats"], "pruned_empty_rollups": tel["pruned_empty_rollups"]},
        }

    def _sanitize_for_mode(self, value: Any, *, scope: FleetExportScope, anonymizer: DeterministicAnonymizer | None) -> Any:
        stripped = strip_credentials_from_value(value)
        if anonymizer is not None and scope.sensitivity_mode == "redacted":
            return anonymizer.apply(stripped)
        return stripped

    @staticmethod
    def _count_service_rollup_rows(
        services: Sequence[Mapping[str, Any]],
        r15: Sequence[Mapping[str, Any]],
        r1: Sequence[Mapping[str, Any]],
    ) -> int:
        total = 0
        for rows in (r15, r1):
            if not rows or not services:
                continue
            node_buckets: dict[str, set[int]] = defaultdict(set)
            for row in rows:
                nid = str(row.get("node_id") or "")
                b_ts = int(row.get("bucket_ts_ns") or 0)
                if nid and b_ts:
                    node_buckets[nid].add(b_ts)
            for svc in services:
                sid = str(svc.get("service_id") or "")
                members = [m for m in (svc.get("members") or ()) if isinstance(m, Mapping) and m.get("node_id")]
                if not sid or not members:
                    continue
                svc_buckets: set[int] = set()
                for m in members:
                    svc_buckets.update(node_buckets.get(str(m["node_id"]), ()))
                total += len(svc_buckets)
        return total

    def _collect_telemetry_preview_counts(
        self,
        scope: FleetExportScope,
        selected: dict[str, Any],
        *,
        start_ns: int,
        end_ns: int,
    ) -> dict[str, Any]:
        """Lightweight preview path: avoids fetching raw rows, decoding cards_json/detail_json, or building service dicts."""
        nids = sorted(selected["selected_nids"])
        warnings: list[str] = []
        r15_all = self._telemetry.query_rollup_rows_for_export(
            granularity="15m", node_ids=nids, since_ts_ns=start_ns, until_ts_ns=end_ns
        )
        pruned_empty = sum(1 for r in r15_all if is_empty_rollup_row(r))
        r15 = [r for r in r15_all if not is_empty_rollup_row(r)]

        r1: list[dict[str, Any]] = []
        if scope.telemetry_preset in ("high_value", "full_window"):
            r1_start = (
                start_ns
                if scope.telemetry_preset == "full_window"
                else max(start_ns, end_ns - scope.focus_1m_days * 86400 * _NS_PER_SEC)
            )
            r1_all = self._telemetry.query_rollup_rows_for_export(
                granularity="1m", node_ids=nids, since_ts_ns=r1_start, until_ts_ns=end_ns
            )
            pruned_empty += sum(1 for r in r1_all if is_empty_rollup_row(r))
            r1 = [r for r in r1_all if not is_empty_rollup_row(r)]

        if hasattr(self._telemetry, "query_event_timestamps_for_export"):
            event_count, high_sev_events = self._telemetry.query_event_timestamps_for_export(
                node_ids=nids, since_ts_ns=start_ns, until_ts_ns=end_ns
            )
        else:
            events = self._telemetry.query_events_for_export(node_ids=nids, since_ts_ns=start_ns, until_ts_ns=end_ns)
            event_count = len(events)
            high_sev_events = [
                (int(ev.get("ts_ns") or 0), str(ev.get("severity") or "").lower())
                for ev in events
                if str(ev.get("severity") or "").lower() in ("warn", "warning", "critical", "error")
                and int(ev.get("ts_ns") or 0) > 0
            ]

        intervals: list[tuple[int, int, str]] = []
        pad_ns = scope.thresholds.pad_sec * _NS_PER_SEC
        if scope.telemetry_preset == "full_window":
            capped_start = max(start_ns, end_ns - MAX_FULL_WINDOW_RAW_DAYS * 86400 * _NS_PER_SEC)
            if capped_start > start_ns:
                warnings.append(f"full_window raw telemetry capped to last {MAX_FULL_WINDOW_RAW_DAYS} days")
            intervals.append((capped_start, end_ns, "full_window"))
        elif scope.telemetry_preset == "high_value":
            for row in (r1 if r1 else r15):
                reason = _is_row_highlighted(row, scope.thresholds)
                if reason:
                    ts = int(row.get("bucket_ts_ns") or 0)
                    if ts > 0:
                        intervals.append((ts - pad_ns, ts + pad_ns, reason))
            if scope.thresholds.include_events:
                for ts, sev in high_sev_events:
                    if ts > 0:
                        intervals.append((ts - pad_ns, ts + pad_ns, f"event_{sev}"))
            for chg in selected["topology_changes"]:
                ts = parse_iso_to_ns(str(chg.get("ts") or ""))
                if ts:
                    intervals.append((ts - pad_ns, ts + pad_ns, "topology_change"))
            if scope.thresholds.include_linked_runs:
                for lexp in selected["linked_experiments"]:
                    rs = parse_iso_to_ns(str(lexp.get("started_at") or ""))
                    re_ns = parse_iso_to_ns(str(lexp.get("ended_at") or "")) or rs
                    if rs and re_ns:
                        intervals.append((rs - 60 * _NS_PER_SEC, re_ns + 60 * _NS_PER_SEC, "linked_run"))

        highlight_windows = merge_highlight_windows(intervals, min_ts_ns=start_ns, max_ts_ns=end_ns)
        raw_count = 0
        if scope.telemetry_preset in ("high_value", "full_window") and highlight_windows:
            win_tuples = [(w["start_ts_ns"], w["end_ts_ns"]) for w in highlight_windows]
            if hasattr(self._telemetry, "count_raw_rows_in_windows"):
                raw_count = self._telemetry.count_raw_rows_in_windows(
                    node_ids=nids,
                    windows=win_tuples,
                    max_rows=scope.max_raw_rows,
                )
            else:
                raw_count = len(
                    self._telemetry.query_raw_rows_in_windows(
                        node_ids=nids,
                        windows=win_tuples,
                        max_rows=scope.max_raw_rows,
                    )
                )
            if raw_count >= scope.max_raw_rows:
                warnings.append(f"raw_highlights capped at max_raw_rows={scope.max_raw_rows}")

        svc_rollup_count = self._count_service_rollup_rows(selected["services"], r15, r1)
        return {
            "rollup_15m_rows": len(r15),
            "rollup_1m_rows": len(r1),
            "raw_highlight_rows": raw_count,
            "service_rollup_rows": svc_rollup_count,
            "highlight_windows": len(highlight_windows),
            "events": event_count,
            "pruned_empty_rollups": pruned_empty,
            "warnings": warnings,
        }

    def preview(
        self,
        scope: FleetExportScope,
        *,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
    ) -> FleetExportPreview:
        start_ns, end_ns = resolve_export_window_ns(window=scope.window, since=scope.since, until=scope.until)
        selected = self._select_entities(scope, global_topology=global_topology, services=services, start_ns=start_ns, end_ns=end_ns)
        tel_counts = self._collect_telemetry_preview_counts(scope, selected, start_ns=start_ns, end_ns=end_ns)
        counts = {
            "nodes": len(selected["nodes"]),
            "services": len(selected["services"]),
            "topology_instances": len(selected["global_topology"]["instances"]),
            "topology_revisions": len(selected["topology_revisions"]),
            "topology_changes": len(selected["topology_changes"]),
            "rollup_15m_rows": tel_counts["rollup_15m_rows"],
            "rollup_1m_rows": tel_counts["rollup_1m_rows"],
            "raw_highlight_rows": tel_counts["raw_highlight_rows"],
            "service_rollup_rows": tel_counts["service_rollup_rows"],
            "highlight_windows": tel_counts["highlight_windows"],
            "events": tel_counts["events"],
            "linked_experiments": len(selected["linked_experiments"]),
        }
        est_bytes = (
            counts["nodes"] * 600
            + counts["services"] * 900
            + counts["topology_instances"] * 1200
            + counts["topology_revisions"] * 2000
            + (counts["rollup_15m_rows"] + counts["rollup_1m_rows"] + counts["service_rollup_rows"]) * 120
            + counts["raw_highlight_rows"] * 260
            + counts["events"] * 180
            + 8192
        )
        filter_stats = {**selected["filter_stats"], "pruned_empty_rollups": tel_counts["pruned_empty_rollups"]}
        return FleetExportPreview(
            source_cluster=scope.source_cluster,
            sensitivity_mode=scope.sensitivity_mode,
            contains_real_ips=(scope.sensitivity_mode == "internal_raw"),
            telemetry_preset=scope.telemetry_preset,
            window_start_ns=start_ns,
            window_end_ns=end_ns,
            counts=counts,
            filter_stats=filter_stats,
            estimated_archive_bytes=est_bytes,
            node_ids=tuple(sorted(selected["selected_nids"])),
            service_ids=tuple(sorted(str(s.get("service_id") or "") for s in selected["services"] if s.get("service_id"))),
            warnings=tuple(tel_counts["warnings"]),
        )

    def select_entities_for_scope(
        self,
        scope: FleetExportScope,
        *,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
    ) -> tuple[int, int, dict[str, Any]]:
        start_ns, end_ns = resolve_export_window_ns(window=scope.window, since=scope.since, until=scope.until)
        selected = self._select_entities(scope, global_topology=global_topology, services=services, start_ns=start_ns, end_ns=end_ns)
        return start_ns, end_ns, selected

    def export_to_tar(
        self,
        scope: FleetExportScope,
        output_dir: Path,
        *,
        export_id: str,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
        embedded_experiments_tar: Path | None = None,
        precomputed: tuple[int, int, dict[str, Any]] | None = None,
    ) -> tuple[Path, FleetSnapshotManifest]:
        output_dir.mkdir(parents=True, exist_ok=True)
        if precomputed is not None:
            start_ns, end_ns, selected = precomputed
        else:
            start_ns, end_ns = resolve_export_window_ns(window=scope.window, since=scope.since, until=scope.until)
            selected = self._select_entities(scope, global_topology=global_topology, services=services, start_ns=start_ns, end_ns=end_ns)
        tel = self._collect_telemetry_bundle(scope, selected, start_ns=start_ns, end_ns=end_ns)
        analysis_summary = self._build_analysis_summary(selected, tel)

        anonymizer: DeterministicAnonymizer | None = None
        if scope.sensitivity_mode == "redacted":
            anonymizer = DeterministicAnonymizer(
                node_ids=[str(n.get("node_id") or "") for n in selected["nodes"]],
                ips=[str(n.get("host_ip") or "") for n in selected["nodes"]],
            )

        def _clean(obj: Any) -> Any:
            return self._sanitize_for_mode(obj, scope=scope, anonymizer=anonymizer)

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        mode_tag = "INTERNAL" if scope.sensitivity_mode == "internal_raw" else "REDACTED"
        archive_path = output_dir / f"inferbench_fleet_mirror_{mode_tag}_{_slug(scope.source_cluster)}_{ts_slug}_{export_id[-8:]}.tar.gz"
        entries: list[FleetSnapshotFileEntry] = []

        with tarfile.open(archive_path, "w:gz") as tar:
            entries.append(_add_bytes(tar, "nodes/nodes.json", _encode_json_bytes(_clean(selected["nodes"]))))
            entries.append(_add_bytes(tar, "nodes/runtime_snapshots.json", _encode_json_bytes(_clean(selected["runtime_snapshots"]))))
            entries.append(_add_bytes(tar, "services/services.json", _encode_json_bytes(_clean(selected["services"]))))
            entries.append(_add_bytes(tar, "services/service_telemetry_snapshots.json", _encode_json_bytes(_clean(tel["service_snapshots"]))))
            entries.append(_add_bytes(tar, "topology/node_topologies.json", _encode_json_bytes(_clean(selected["node_topologies"]))))
            entries.append(_add_bytes(tar, "topology/topology_revisions.jsonl", _encode_jsonl_bytes(_clean(selected["topology_revisions"]))))
            entries.append(_add_bytes(tar, "topology/topology_changes.jsonl", _encode_jsonl_bytes(_clean(selected["topology_changes"]))))
            entries.append(_add_bytes(tar, "topology/global_topology.json", _encode_json_bytes(_clean(selected["global_topology"]))))
            entries.append(_add_bytes(tar, "telemetry/rollup_15m.jsonl.gz", _encode_jsonl_gz_bytes(_clean(tel["rollup_15m"]))))
            entries.append(_add_bytes(tar, "telemetry/rollup_1m.jsonl.gz", _encode_jsonl_gz_bytes(_clean(tel["rollup_1m"]))))
            entries.append(_add_bytes(tar, "telemetry/raw_highlights.jsonl.gz", _encode_jsonl_gz_bytes(_clean(tel["raw_highlights"]))))
            svc_r15 = [r for r in tel["service_rollups"] if r.get("granularity") == "15m"]
            svc_r1 = [r for r in tel["service_rollups"] if r.get("granularity") == "1m"]
            entries.append(_add_bytes(tar, "telemetry/service_rollup_15m.jsonl.gz", _encode_jsonl_gz_bytes(_clean(svc_r15))))
            entries.append(_add_bytes(tar, "telemetry/service_rollup_1m.jsonl.gz", _encode_jsonl_gz_bytes(_clean(svc_r1))))
            entries.append(_add_bytes(tar, "telemetry/highlight_windows.json", _encode_json_bytes(_clean(tel["highlight_windows"]))))
            entries.append(_add_bytes(tar, "telemetry/events.jsonl.gz", _encode_jsonl_gz_bytes(_clean(tel["events"]))))
            entries.append(_add_bytes(tar, "linked_experiments.json", _encode_json_bytes(_clean(selected["linked_experiments"]))))
            entries.append(_add_bytes(tar, "analysis_summary.json", _encode_json_bytes(_clean(analysis_summary))))
            has_embedded_exp = False
            if embedded_experiments_tar is not None and Path(embedded_experiments_tar).is_file():
                entries.append(
                    _add_file_stream(tar, "embedded_experiments.tar.gz", Path(embedded_experiments_tar))
                )
                has_embedded_exp = True

            counts = {
                "nodes": len(selected["nodes"]),
                "services": len(selected["services"]),
                "topology_instances": len(selected["global_topology"]["instances"]),
                "topology_revisions": len(selected["topology_revisions"]),
                "topology_changes": len(selected["topology_changes"]),
                "rollup_15m_rows": len(tel["rollup_15m"]),
                "rollup_1m_rows": len(tel["rollup_1m"]),
                "raw_highlight_rows": len(tel["raw_highlights"]),
                "service_rollup_rows": len(tel["service_rollups"]),
                "highlight_windows": len(tel["highlight_windows"]),
                "events": len(tel["events"]),
                "linked_experiments": len(selected["linked_experiments"]),
                "embedded_experiment_archive": 1 if has_embedded_exp else 0,
            }
            manifest = FleetSnapshotManifest(
                schema_version=FLEET_SNAPSHOT_SCHEMA_VERSION,
                export_id=export_id,
                generated_at=now_iso,
                source_cluster=scope.source_cluster,
                display_name=scope.display_name or f"{scope.source_cluster} · {now_iso[:10]}",
                sensitivity_mode=scope.sensitivity_mode,
                contains_real_ips=(scope.sensitivity_mode == "internal_raw"),
                window_start_ns=start_ns,
                window_end_ns=end_ns,
                data_min_ts_ns=int(tel["data_min_ts_ns"]),
                data_max_ts_ns=int(tel["data_max_ts_ns"]),
                scope=strip_credentials_from_value(scope.to_dict()),
                filter_stats={**selected["filter_stats"], "pruned_empty_rollups": tel["pruned_empty_rollups"]},
                counts=counts,
                files=tuple(entries),
            )
            _add_bytes(tar, "manifest.json", _encode_json_bytes(manifest.to_dict()))
        return archive_path, manifest
