"""CLI subparsers and dispatcher for filtered fleet exports and isolated offline snapshots."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

OFFLINE_API_ACTIONS = frozenset(
    {
        "fleet-export-preview",
        "fleet-export-create",
        "fleet-export-status",
        "fleet-export-download",
        "offline-import",
        "offline-snapshot-import",
        "offline-snapshots",
        "offline-snapshot",
        "offline-snapshot-update",
        "offline-snapshot-delete",
        "offline-snapshot-compare",
        "offline-overview",
        "offline-nodes",
        "offline-node-observability",
        "offline-node-telemetry",
        "offline-services",
        "offline-service",
        "offline-service-telemetry",
        "offline-topology-global",
        "offline-node-topology",
        "offline-topology-changes",
        "offline-events",
        "offline-linked-experiments",
    }
)


def _add_scope_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--source-cluster", default="production")
    p.add_argument("--display-name", default="")
    p.add_argument("--node-ids", default="")
    p.add_argument("--vendors", default="")
    p.add_argument("--include-offline-nodes", action="store_true")
    p.add_argument("--service-ids", default="")
    p.add_argument("--models", default="")
    p.add_argument("--include-stale-services", action="store_true")
    p.add_argument("--window", default="30d")
    p.add_argument("--since", default="")
    p.add_argument("--until", default="")
    p.add_argument("--telemetry-preset", choices=["high_value", "long_term_summary", "full_window"], default="high_value")
    p.add_argument("--focus-1m-days", type=int, default=7)
    p.add_argument("--sensitivity-mode", choices=["internal_raw", "redacted"], default="internal_raw")
    p.add_argument("--hbm-threshold", type=float, default=85.0, help="HBM peak %% highlight threshold (default: 85.0)")
    p.add_argument("--kv-threshold", type=float, default=80.0, help="KV cache %% highlight threshold (default: 80.0)")
    p.add_argument(
        "--no-linked-experiments",
        action="store_true",
        help="Exclude linked local experiment summaries from the exported fleet snapshot",
    )
    p.add_argument(
        "--embed-linked-experiments",
        action="store_true",
        help="Embed linked local experiments bundle into the fleet archive for one-click unified import",
    )


def _scope_payload(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "source_cluster": args.source_cluster,
        "display_name": args.display_name,
        "node_ids": [x.strip() for x in args.node_ids.split(",") if x.strip()],
        "vendors": [x.strip() for x in args.vendors.split(",") if x.strip()],
        "include_offline_nodes": bool(args.include_offline_nodes),
        "service_ids": [x.strip() for x in args.service_ids.split(",") if x.strip()],
        "models": [x.strip() for x in args.models.split(",") if x.strip()],
        "include_stale_services": bool(args.include_stale_services),
        "window": args.window,
        "since": args.since or None,
        "until": args.until or None,
        "telemetry_preset": args.telemetry_preset,
        "focus_1m_days": int(args.focus_1m_days),
        "sensitivity_mode": args.sensitivity_mode,
        "include_linked_experiments": not bool(getattr(args, "no_linked_experiments", False)),
        "embed_linked_experiments_bundle": bool(getattr(args, "embed_linked_experiments", False)),
        "thresholds": {
            "hbm_peak_pct": float(getattr(args, "hbm_threshold", 85.0)),
            "kv_cache_pct": float(getattr(args, "kv_threshold", 80.0)),
        },
    }


def register_offline_api_subparsers(api_sub: Any, cmd_api: Any) -> None:
    p_prev = api_sub.add_parser("fleet-export-preview", help="POST /v1/fleet-exports/preview")
    _add_scope_args(p_prev)
    p_prev.set_defaults(func=cmd_api)

    p_exp = api_sub.add_parser("fleet-export-create", help="POST /v1/fleet-exports")
    _add_scope_args(p_exp)
    p_exp.add_argument("--sync", action="store_true", help="Run export synchronously instead of background job")
    p_exp.set_defaults(func=cmd_api)

    p_est = api_sub.add_parser("fleet-export-status", help="GET /v1/fleet-exports/{export_id}")
    p_est.add_argument("--export-id", required=True)
    p_est.set_defaults(func=cmd_api)

    p_edl = api_sub.add_parser("fleet-export-download", help="GET /v1/fleet-exports/{export_id}/download")
    p_edl.add_argument("--export-id", required=True)
    p_edl.add_argument("--output", required=True)
    p_edl.set_defaults(func=cmd_api)

    p_auto = api_sub.add_parser("offline-import", help="POST /v1/offline/import")
    p_auto.add_argument("--file", required=True)
    p_auto.add_argument("--conflict-policy", choices=["skip", "error", "allow_duplicate"], default="skip")
    p_auto.add_argument("--display-name", default="")
    p_auto.add_argument("--source-cluster", default="")
    p_auto.add_argument("--notes", default="")
    p_auto.set_defaults(func=cmd_api)

    p_imp = api_sub.add_parser("offline-snapshot-import", help="POST /v1/offline-snapshots/import")
    p_imp.add_argument("--file", required=True)
    p_imp.add_argument("--conflict-policy", choices=["skip", "error", "allow_duplicate"], default="skip")
    p_imp.add_argument("--display-name", default="")
    p_imp.add_argument("--source-cluster", default="")
    p_imp.add_argument("--notes", default="")
    p_imp.set_defaults(func=cmd_api)

    api_sub.add_parser("offline-snapshots", help="GET /v1/offline-snapshots").set_defaults(func=cmd_api)

    p_get = api_sub.add_parser("offline-snapshot", help="GET /v1/offline-snapshots/{snapshot_id}")
    p_get.add_argument("--snapshot-id", required=True)
    p_get.set_defaults(func=cmd_api)

    p_upd = api_sub.add_parser("offline-snapshot-update", help="PATCH /v1/offline-snapshots/{snapshot_id}")
    p_upd.add_argument("--snapshot-id", required=True)
    p_upd.add_argument("--display-name", default=None)
    p_upd.add_argument("--notes", default=None)
    p_upd.set_defaults(func=cmd_api)

    p_del = api_sub.add_parser("offline-snapshot-delete", help="DELETE /v1/offline-snapshots/{snapshot_id}")
    p_del.add_argument("--snapshot-id", required=True)
    p_del.set_defaults(func=cmd_api)

    p_cmp = api_sub.add_parser("offline-snapshot-compare", help="GET /v1/offline-snapshots/compare")
    p_cmp.add_argument("--left", required=True)
    p_cmp.add_argument("--right", required=True)
    p_cmp.set_defaults(func=cmd_api)

    for cmd_name, path_desc in (
        ("offline-overview", "/overview"),
        ("offline-nodes", "/nodes"),
        ("offline-services", "/services"),
        ("offline-topology-global", "/topology/global"),
    ):
        p = api_sub.add_parser(cmd_name, help=f"GET /v1/offline-snapshots/{{snapshot_id}}{path_desc}")
        p.add_argument("--snapshot-id", required=True)
        p.set_defaults(func=cmd_api)

    p_le = api_sub.add_parser("offline-linked-experiments", help="GET /v1/offline-snapshots/{snapshot_id}/linked-experiments")
    p_le.add_argument("--snapshot-id", required=True)
    p_le.add_argument("--service-id", default="")
    p_le.set_defaults(func=cmd_api)

    p_no = api_sub.add_parser("offline-node-observability", help="GET /v1/offline-snapshots/{sid}/nodes/{nid}/observability")
    p_no.add_argument("--snapshot-id", required=True)
    p_no.add_argument("--node-id", required=True)
    p_no.set_defaults(func=cmd_api)

    p_nt = api_sub.add_parser("offline-node-telemetry", help="GET /v1/offline-snapshots/{sid}/nodes/{nid}/telemetry")
    p_nt.add_argument("--snapshot-id", required=True)
    p_nt.add_argument("--node-id", required=True)
    p_nt.add_argument("--window", default="all")
    p_nt.add_argument("--granularity", default="auto")
    p_nt.add_argument("--limit", type=int, default=360)
    p_nt.set_defaults(func=cmd_api)

    p_ntop = api_sub.add_parser("offline-node-topology", help="GET /v1/offline-snapshots/{sid}/nodes/{nid}/topology")
    p_ntop.add_argument("--snapshot-id", required=True)
    p_ntop.add_argument("--node-id", required=True)
    p_ntop.set_defaults(func=cmd_api)

    p_svc = api_sub.add_parser("offline-service", help="GET /v1/offline-snapshots/{sid}/services/{service_id}")
    p_svc.add_argument("--snapshot-id", required=True)
    p_svc.add_argument("--service-id", required=True)
    p_svc.set_defaults(func=cmd_api)

    p_st = api_sub.add_parser("offline-service-telemetry", help="GET /v1/offline-snapshots/{sid}/services/{service_id}/telemetry")
    p_st.add_argument("--snapshot-id", required=True)
    p_st.add_argument("--service-id", required=True)
    p_st.add_argument("--window", default="all")
    p_st.add_argument("--granularity", default="auto")
    p_st.add_argument("--limit", type=int, default=360)
    p_st.set_defaults(func=cmd_api)

    p_tc = api_sub.add_parser("offline-topology-changes", help="GET /v1/offline-snapshots/{sid}/topology/changes")
    p_tc.add_argument("--snapshot-id", required=True)
    p_tc.add_argument("--node-id", default="")
    p_tc.add_argument("--limit", type=int, default=100)
    p_tc.set_defaults(func=cmd_api)

    p_ev = api_sub.add_parser("offline-events", help="GET /v1/offline-snapshots/{sid}/events")
    p_ev.add_argument("--snapshot-id", required=True)
    p_ev.add_argument("--node-id", default="")
    p_ev.add_argument("--severity", default="")
    p_ev.add_argument("--limit", type=int, default=200)
    p_ev.set_defaults(func=cmd_api)


def dispatch_offline_api(client: Any, args: argparse.Namespace) -> tuple[Any, int]:
    action = str(args.api_action)
    if action == "fleet-export-preview":
        return client.preview_fleet_export(_scope_payload(args)), 0
    if action == "fleet-export-create":
        return client.create_fleet_export(_scope_payload(args), async_mode=not bool(args.sync)), 0
    if action == "fleet-export-status":
        return client.get_fleet_export(args.export_id), 0
    if action == "fleet-export-download":
        out = client.download_fleet_export(args.export_id, Path(args.output))
        return {"export_id": args.export_id, "output": str(out), "size_bytes": out.stat().st_size}, 0
    if action == "offline-import":
        return (
            client.offline_import_auto(
                Path(args.file),
                conflict_policy=args.conflict_policy,
                display_name=args.display_name,
                source_cluster=args.source_cluster,
                notes=args.notes,
            ),
            0,
        )
    if action == "offline-snapshot-import":
        return (
            client.import_offline_snapshot(
                Path(args.file),
                conflict_policy=args.conflict_policy,
                display_name=args.display_name,
                source_cluster=args.source_cluster,
                notes=args.notes,
            ),
            0,
        )
    if action == "offline-snapshots":
        return client.list_offline_snapshots(), 0
    if action == "offline-snapshot":
        return client.get_offline_snapshot(args.snapshot_id), 0
    if action == "offline-snapshot-update":
        body: dict[str, Any] = {}
        if args.display_name is not None:
            body["display_name"] = args.display_name
        if args.notes is not None:
            body["notes"] = args.notes
        return client.update_offline_snapshot(args.snapshot_id, body), 0
    if action == "offline-snapshot-delete":
        return client.delete_offline_snapshot(args.snapshot_id), 0
    if action == "offline-snapshot-compare":
        return client.compare_offline_snapshots(args.left, args.right), 0
    if action == "offline-overview":
        return client.get_offline_overview(args.snapshot_id), 0
    if action == "offline-nodes":
        return client.list_offline_nodes(args.snapshot_id), 0
    if action == "offline-node-observability":
        return client.get_offline_node_observability(args.snapshot_id, args.node_id), 0
    if action == "offline-node-telemetry":
        return client.get_offline_node_telemetry(args.snapshot_id, args.node_id, window=args.window, granularity=args.granularity, limit=args.limit), 0
    if action == "offline-services":
        return client.list_offline_services(args.snapshot_id), 0
    if action == "offline-service":
        return client.get_offline_service(args.snapshot_id, args.service_id), 0
    if action == "offline-service-telemetry":
        return client.get_offline_service_telemetry(args.snapshot_id, args.service_id, window=args.window, granularity=args.granularity, limit=args.limit), 0
    if action == "offline-topology-global":
        return client.get_offline_global_topology(args.snapshot_id), 0
    if action == "offline-node-topology":
        return client.get_offline_node_topology(args.snapshot_id, args.node_id), 0
    if action == "offline-topology-changes":
        return client.list_offline_topology_changes(args.snapshot_id, node_id=args.node_id, limit=args.limit), 0
    if action == "offline-events":
        return client.list_offline_events(args.snapshot_id, node_id=args.node_id, severity=args.severity, limit=args.limit), 0
    if action == "offline-linked-experiments":
        return client.list_offline_linked_experiments(args.snapshot_id, service_id=args.service_id), 0
    raise ValueError(f"Unsupported offline api action: {action}")
