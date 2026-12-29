"""CLI subcommands for unified offline mirror export, inspect, import, and batch listing."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from inferbench.domain.models import ActorKind
from inferbench.interfaces.cli.runtime_paths import default_state_dir
from inferbench.interfaces.control_api.service import ControlPlaneService


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _new_cli_service(state_dir: str | Path, *, runtime_mode: str = "online") -> ControlPlaneService:
    return ControlPlaneService(
        state_dir=Path(state_dir),
        runtime_mode=runtime_mode,
        auto_start_upgrade_workers=False,
    )


def _cmd_mirror_export(args: argparse.Namespace) -> int:
    svc = _new_cli_service(args.state_dir, runtime_mode="online")
    try:
        payload: dict[str, Any] = {
            "mode": args.mode,
            "profile": args.profile,
            "bundle_label": args.bundle_label or "",
            "experiment_ids": args.experiment_id or [],
            "study_ids": args.study_id or [],
            "node_ids": args.node_id or [],
            "recent_days": args.recent_days,
            "metrics_window": args.metrics_window,
            "include_cluster_state": not args.no_cluster_state,
            "include_metrics": not args.no_metrics,
            "include_experiments": not args.no_experiments,
            "include_preflight": not args.no_preflight,
            "auto_redact": not args.no_auto_redact,
        }
        if args.dry_run:
            res = svc.preview_mirror_export(payload)
            _print_json(res)
            return 0
        res = svc.create_mirror_export(payload, actor=ActorKind(args.actor))
        if args.output:
            src = Path(str(res["archive_path"]))
            dst = Path(args.output)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.resolve() != dst.resolve():
                import shutil

                shutil.copy2(src, dst)
                res["copied_to"] = str(dst)
        _print_json(res)
        return 0
    finally:
        svc.shutdown()


def _cmd_mirror_inspect(args: argparse.Namespace) -> int:
    archive = Path(args.archive)
    if not archive.is_file():
        print(f"Mirror archive not found: {archive}", file=sys.stderr)
        return 2
    svc = _new_cli_service(args.state_dir, runtime_mode="offline")
    try:
        res = svc.mirror_importer.inspect_archive(archive)
        _print_json(res.to_dict())
        return 0
    finally:
        svc.shutdown()


def _cmd_mirror_import(args: argparse.Namespace) -> int:
    archive = Path(args.archive)
    if not archive.is_file():
        print(f"Mirror archive not found: {archive}", file=sys.stderr)
        return 2
    svc = _new_cli_service(args.state_dir, runtime_mode="offline")
    try:
        staged = svc.mirror_importer.stage_file(archive, filename=archive.name, consume_source=False)
        if staged.status == "duplicate" and not staged.staged_token:
            _print_json(staged.to_dict())
            return 0
        assert staged.staged_token is not None
        result = svc.commit_mirror_staged(
            staged.staged_token,
            conflict_policy=args.conflict_policy,
            actor=ActorKind(args.actor),
        )
        _print_json(result)
        return 0
    finally:
        svc.shutdown()


def _cmd_mirror_list(args: argparse.Namespace) -> int:
    svc = _new_cli_service(args.state_dir, runtime_mode="offline")
    try:
        res = svc.list_mirror_batches(limit=args.limit, offset=args.offset)
        _print_json(res)
        return 0
    finally:
        svc.shutdown()


def register_mirror_subparsers(sub: Any) -> None:
    p_mirror = sub.add_parser("mirror", help="Export, inspect, import, and manage inferbench.mirror.v2 packages")
    m_sub = p_mirror.add_subparsers(dest="mirror_command", required=True)

    p_exp = m_sub.add_parser("export", help="Create a sanitized inferbench.mirror.v2 tar.gz package")
    p_exp.add_argument("--state-dir", default=default_state_dir())
    p_exp.add_argument(
        "--mode",
        choices=["recent_or_all", "studies", "experiments", "cluster_metrics_only"],
        default="recent_or_all",
    )
    p_exp.add_argument("--profile", choices=["standard", "lightweight"], default="standard")
    p_exp.add_argument("--bundle-label", default="")
    p_exp.add_argument("--experiment-id", action="append")
    p_exp.add_argument("--study-id", action="append")
    p_exp.add_argument("--node-id", action="append")
    p_exp.add_argument("--recent-days", type=int, default=7)
    p_exp.add_argument("--metrics-window", default="24h")
    p_exp.add_argument("--no-cluster-state", action="store_true")
    p_exp.add_argument("--no-metrics", action="store_true")
    p_exp.add_argument("--no-experiments", action="store_true")
    p_exp.add_argument("--no-preflight", action="store_true")
    p_exp.add_argument("--no-auto-redact", action="store_true")
    p_exp.add_argument("--dry-run", action="store_true")
    p_exp.add_argument("--output", "-o", default="", help="Optional path to copy the exported archive")
    p_exp.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="human")
    p_exp.set_defaults(func=_cmd_mirror_export)

    p_ins = m_sub.add_parser("inspect", help="Inspect header and domain counts of a mirror tar.gz without importing")
    p_ins.add_argument("archive", help="Path to mirror .tar.gz archive")
    p_ins.add_argument("--state-dir", default=default_state_dir())
    p_ins.set_defaults(func=_cmd_mirror_inspect)

    p_imp = m_sub.add_parser("import", help="Stage and commit a mirror .tar.gz archive into local state")
    p_imp.add_argument("archive", help="Path to mirror .tar.gz archive")
    p_imp.add_argument("--state-dir", default=default_state_dir())
    p_imp.add_argument("--conflict-policy", choices=["skip", "overwrite", "error"], default="skip")
    p_imp.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="human")
    p_imp.set_defaults(func=_cmd_mirror_import)

    p_lst = m_sub.add_parser("list", help="List imported mirror batches")
    p_lst.add_argument("--state-dir", default=default_state_dir())
    p_lst.add_argument("--limit", type=int, default=50)
    p_lst.add_argument("--offset", type=int, default=0)
    p_lst.set_defaults(func=_cmd_mirror_list)
