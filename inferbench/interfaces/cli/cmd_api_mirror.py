"""`inferbench api` subcommands for unified /v1/mirrors/* management and offline metrics."""

from __future__ import annotations

import argparse
import urllib.parse
from typing import Any

MIRROR_API_ACTIONS = frozenset(
    {
        "mirrors",
        "mirror-import-commit",
        "mirror-stage-delete",
        "mirror-batches",
        "mirror-batch",
        "mirror-batch-activate",
        "mirror-batch-delete",
        "mirror-metrics-instances",
        "mirror-metrics-series",
    }
)


def register_mirror_api_subparsers(
    api_sub: argparse._SubParsersAction[argparse.ArgumentParser],
    cmd_api: Any,
) -> None:
    p_ls = api_sub.add_parser("mirrors", help="GET /v1/mirrors (list mirror exports and imports)")
    p_ls.add_argument("--kind", choices=["all", "export", "import"], default="all")
    p_ls.add_argument("--limit", type=int, default=50)
    p_ls.set_defaults(func=cmd_api)

    p_commit = api_sub.add_parser(
        "mirror-import-commit",
        help="POST /v1/mirrors/import/commit (commit a staged mirror archive)",
    )
    p_commit.add_argument("--staged-token", required=True)
    p_commit.add_argument("--conflict-policy", choices=["skip", "overwrite", "error"], default="skip")
    p_commit.add_argument("--no-cluster-state", action="store_true")
    p_commit.add_argument("--no-metrics", action="store_true")
    p_commit.add_argument("--no-auto-analyze", action="store_true")
    p_commit.set_defaults(func=cmd_api)

    p_stage_del = api_sub.add_parser(
        "mirror-stage-delete",
        help="DELETE /v1/mirrors/import/stage/{staged_token} (discard a staged upload)",
    )
    p_stage_del.add_argument("--staged-token", required=True)
    p_stage_del.set_defaults(func=cmd_api)

    p_batches = api_sub.add_parser("mirror-batches", help="GET /v1/mirrors/batches")
    p_batches.add_argument("--limit", type=int, default=50)
    p_batches.add_argument("--offset", type=int, default=0)
    p_batches.set_defaults(func=cmd_api)

    p_batch = api_sub.add_parser("mirror-batch", help="GET /v1/mirrors/batches/{batch_id}")
    p_batch.add_argument("--batch-id", required=True)
    p_batch.set_defaults(func=cmd_api)

    p_act = api_sub.add_parser(
        "mirror-batch-activate",
        help="POST /v1/mirrors/batches/{batch_id}/activate",
    )
    p_act.add_argument("--batch-id", required=True)
    p_act.set_defaults(func=cmd_api)

    p_del = api_sub.add_parser(
        "mirror-batch-delete",
        help="DELETE /v1/mirrors/batches/{batch_id}",
    )
    p_del.add_argument("--batch-id", required=True)
    p_del.set_defaults(func=cmd_api)

    p_inst = api_sub.add_parser(
        "mirror-metrics-instances",
        help="GET /v1/mirrors/batches/{batch_id}/metrics/instances",
    )
    p_inst.add_argument("--batch-id", required=True)
    p_inst.add_argument("--service-id", default="")
    p_inst.add_argument("--role", default="")
    p_inst.add_argument("--node-id", default="")
    p_inst.add_argument("--q", default="")
    p_inst.add_argument("--sort-by", default="output_tok_s_avg")
    p_inst.add_argument("--sort-dir", choices=["asc", "desc"], default="desc")
    p_inst.add_argument("--page", type=int, default=1)
    p_inst.add_argument("--page-size", type=int, default=50)
    p_inst.set_defaults(func=cmd_api)

    p_series = api_sub.add_parser(
        "mirror-metrics-series",
        help="GET /v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id}/series",
    )
    p_series.add_argument("--batch-id", required=True)
    p_series.add_argument("--instance-id", required=True)
    p_series.add_argument("--service-id", default="")
    p_series.add_argument("--node-id", default="")
    p_series.add_argument("--role", default="")
    p_series.add_argument("--from-ns", type=int, default=None)
    p_series.add_argument("--to-ns", type=int, default=None)
    p_series.add_argument("--max-points", type=int, default=300)
    p_series.set_defaults(func=cmd_api)


def dispatch_mirror_api(client: Any, args: argparse.Namespace) -> Any:
    """Dispatch one mirror API CLI invocation via ControlPlaneHttpClient."""

    action = str(args.api_action)
    if action == "mirrors":
        qs = urllib.parse.urlencode({"kind": str(args.kind), "limit": int(args.limit)})
        return client.request_json("GET", f"/v1/mirrors?{qs}")
    if action == "mirror-import-commit":
        return client.request_json(
            "POST",
            "/v1/mirrors/import/commit",
            body={
                "staged_token": str(args.staged_token),
                "conflict_policy": str(args.conflict_policy),
                "restore_cluster_state": not bool(args.no_cluster_state),
                "restore_metrics": not bool(args.no_metrics),
                "auto_analyze": not bool(args.no_auto_analyze),
            },
        )
    if action == "mirror-stage-delete":
        tok = urllib.parse.quote(str(args.staged_token), safe="")
        return client.request_json("DELETE", f"/v1/mirrors/import/stage/{tok}")
    if action == "mirror-batches":
        qs = urllib.parse.urlencode({"limit": int(args.limit), "offset": int(args.offset)})
        return client.request_json("GET", f"/v1/mirrors/batches?{qs}")
    if action == "mirror-batch":
        bid = urllib.parse.quote(str(args.batch_id), safe="")
        return client.request_json("GET", f"/v1/mirrors/batches/{bid}")
    if action == "mirror-batch-activate":
        bid = urllib.parse.quote(str(args.batch_id), safe="")
        return client.request_json("POST", f"/v1/mirrors/batches/{bid}/activate")
    if action == "mirror-batch-delete":
        bid = urllib.parse.quote(str(args.batch_id), safe="")
        return client.request_json("DELETE", f"/v1/mirrors/batches/{bid}")
    if action == "mirror-metrics-instances":
        bid = urllib.parse.quote(str(args.batch_id), safe="")
        params: dict[str, Any] = {
            "sort_by": str(args.sort_by),
            "sort_dir": str(args.sort_dir),
            "page": int(args.page),
            "page_size": int(args.page_size),
        }
        for key in ("service_id", "role", "node_id", "q"):
            val = str(getattr(args, key, "") or "").strip()
            if val:
                params[key] = val
        qs = urllib.parse.urlencode(params)
        return client.request_json("GET", f"/v1/mirrors/batches/{bid}/metrics/instances?{qs}")
    if action == "mirror-metrics-series":
        bid = urllib.parse.quote(str(args.batch_id), safe="")
        iid = urllib.parse.quote(str(args.instance_id), safe="")
        params = {"max_points": int(args.max_points)}
        for key in ("service_id", "node_id", "role"):
            val = str(getattr(args, key, "") or "").strip()
            if val:
                params[key] = val
        if args.from_ns is not None:
            params["from_ns"] = int(args.from_ns)
        if args.to_ns is not None:
            params["to_ns"] = int(args.to_ns)
        qs = urllib.parse.urlencode(params)
        return client.request_json(
            "GET",
            f"/v1/mirrors/batches/{bid}/metrics/instances/{iid}/series?{qs}",
        )
    raise ValueError(f"Unsupported mirror api action: {action}")


__all__ = ["MIRROR_API_ACTIONS", "dispatch_mirror_api", "register_mirror_api_subparsers"]
