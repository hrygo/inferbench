"""CLI subcommands for local control-plane storage lifecycle inspection & garbage collection (`inferbench storage`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from inferbench.domain.retention_policy import StorageRetentionPolicy
from inferbench.interfaces.cli.runtime_paths import default_state_dir
from inferbench.interfaces.control_api.service import ControlPlaneService


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _new_storage_service(state_dir: str | Path) -> ControlPlaneService:
    return ControlPlaneService(
        state_dir=Path(state_dir),
        runtime_mode="offline",
        auto_start_fleet_observer=False,
        auto_start_study_gate_watcher=False,
        auto_start_upgrade_workers=False,
    )


def _cmd_storage_status(args: argparse.Namespace) -> int:
    svc = _new_storage_service(args.state_dir)
    _print_json(svc.get_storage_lifecycle_status())
    return 0


def _cmd_storage_gc(args: argparse.Namespace) -> int:
    svc = _new_storage_service(args.state_dir)
    overrides: dict[str, Any] = {}
    mapping = {
        "preflight_keep_per_node": args.preflight_keep_per_node,
        "preflight_ttl_sec": args.preflight_ttl_sec,
        "preflight_max_bytes": args.preflight_max_bytes,
        "export_ttl_sec": args.export_ttl_sec,
        "export_max_count": args.export_max_count,
        "export_max_bytes": args.export_max_bytes,
        "artifact_cold_stream_ttl_sec": args.artifact_cold_stream_ttl_sec,
        "artifact_cold_stream_max_runs": args.artifact_cold_stream_max_runs,
        "artifact_max_bytes": args.artifact_max_bytes,
        "installer_keep_per_arch": args.installer_keep_per_arch,
        "offline_snapshot_max_count": args.offline_snapshot_max_count,
        "offline_snapshot_max_bytes": args.offline_snapshot_max_bytes,
    }
    for key, val in mapping.items():
        if val is not None:
            overrides[key] = int(val)
    policy_override: StorageRetentionPolicy | None = None
    if overrides:
        overrides["enabled"] = True
        policy_override = svc.storage_retention_policy.with_overrides(**overrides)
    res = svc.run_storage_gc(
        dry_run=bool(args.dry_run),
        force=True,
        policy_override=policy_override,
    )
    _print_json(res)
    return 0


def register_storage_subparsers(sub: Any) -> None:
    p_st = sub.add_parser(
        "storage",
        help="Inspect or reclaim local control-plane file artifacts (exports/, artifacts/, _preflight/, .staging/)",
    )
    st_sub = p_st.add_subparsers(dest="storage_command", required=True)

    p_status = st_sub.add_parser("status", help="Inspect current storage footprint, retention policy & protected runs")
    p_status.add_argument("--state-dir", default=str(default_state_dir()))
    p_status.set_defaults(func=_cmd_storage_status)

    p_gc = st_sub.add_parser(
        "gc",
        help=(
            "Run storage lifecycle garbage collection with 4-way reference protection "
            "(protects persisted control_exports/studies/leases/runs; stop live unpersisted tasks first)"
        ),
    )
    p_gc.add_argument("--state-dir", default=str(default_state_dir()))
    p_gc.add_argument("--dry-run", action="store_true", help="Compute reclaimable files & bytes without mutating disk or DB")
    p_gc.add_argument("--preflight-keep-per-node", type=int, default=None)
    p_gc.add_argument("--preflight-ttl-sec", type=int, default=None)
    p_gc.add_argument("--preflight-max-bytes", type=int, default=None)
    p_gc.add_argument("--export-ttl-sec", type=int, default=None)
    p_gc.add_argument("--export-max-count", type=int, default=None)
    p_gc.add_argument("--export-max-bytes", type=int, default=None)
    p_gc.add_argument("--artifact-cold-stream-ttl-sec", type=int, default=None)
    p_gc.add_argument("--artifact-cold-stream-max-runs", type=int, default=None)
    p_gc.add_argument(
        "--artifact-max-bytes",
        "--artifact-cold-stream-max-bytes",
        dest="artifact_max_bytes",
        type=int,
        default=None,
    )
    p_gc.add_argument("--installer-keep-per-arch", type=int, default=None)
    p_gc.add_argument("--offline-snapshot-max-count", type=int, default=None)
    p_gc.add_argument("--offline-snapshot-max-bytes", type=int, default=None)
    p_gc.set_defaults(func=_cmd_storage_gc)
