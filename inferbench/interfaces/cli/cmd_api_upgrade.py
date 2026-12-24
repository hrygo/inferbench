"""`inferbench api` subcommands for Agent OTA and Control Plane platform upgrades."""

from __future__ import annotations

import argparse
import secrets
from pathlib import Path
from typing import Any

UPGRADE_API_ACTIONS = frozenset(
    {
        "upgrade-plan",
        "upgrade-agents",
        "list-upgrade-rollouts",
        "get-upgrade-rollout",
        "upgrade-rollout-action",
        "upgrade-readiness",
        "installer-packages",
        "upload-installer-package",
        "platform-upgrade",
        "platform-upgrade-status",
    }
)

_ROLLOUT_SUCCESS_STATES = frozenset({"running", "paused", "completed"})


def register_upgrade_api_subparsers(
    api_sub: argparse._SubParsersAction[argparse.ArgumentParser],
    cmd_api: Any,
) -> None:
    p_plan = api_sub.add_parser(
        "upgrade-plan",
        help="GET /v1/nodes/upgrade-plan (version drift scan and OTA eligibility)",
    )
    p_plan.add_argument("--target-version", default="")
    p_plan.add_argument("--allow-downgrade", action="store_true")
    p_plan.set_defaults(func=cmd_api)

    p_agents = api_sub.add_parser(
        "upgrade-agents",
        help="POST /v1/nodes/upgrade-rollouts (no-SSH canary batch OTA)",
    )
    p_agents.add_argument("--node-id", action="append", default=[])
    p_agents.add_argument("--all-outdated", action="store_true")
    p_agents.add_argument("--target-version", default="")
    p_agents.add_argument(
        "--canary-first",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Upgrade one canary node before opening controlled concurrency (default: enabled)",
    )
    p_agents.add_argument("--max-concurrency", type=int, default=2)
    p_agents.add_argument("--busy-policy", choices=["skip", "drain_wait"], default="skip")
    p_agents.add_argument("--drain-timeout-sec", type=int, default=1800)
    p_agents.add_argument("--failure-threshold", type=int, default=1)
    p_agents.add_argument("--allow-downgrade", action="store_true")
    p_agents.add_argument("--idempotency-key", default="")
    p_agents.add_argument("--wait", action="store_true")
    p_agents.add_argument("--max-wait", type=float, default=90.0)
    p_agents.set_defaults(func=cmd_api)

    p_list = api_sub.add_parser(
        "list-upgrade-rollouts",
        help="GET /v1/nodes/upgrade-rollouts",
    )
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--offset", type=int, default=0)
    p_list.set_defaults(func=cmd_api)

    p_get = api_sub.add_parser(
        "get-upgrade-rollout",
        help="GET /v1/nodes/upgrade-rollouts/{rollout_id} (single wait <=95s)",
    )
    p_get.add_argument("--rollout-id", required=True)
    p_get.add_argument("--wait", action="store_true")
    p_get.add_argument("--max-wait", type=float, default=90.0)
    p_get.set_defaults(func=cmd_api)

    p_action = api_sub.add_parser(
        "upgrade-rollout-action",
        help="POST /v1/nodes/upgrade-rollouts/{rollout_id}/{action}",
    )
    p_action.add_argument("--rollout-id", required=True)
    p_action.add_argument(
        "--action",
        required=True,
        choices=["pause", "resume", "cancel", "retry-failed"],
    )
    p_action.set_defaults(func=cmd_api)

    api_sub.add_parser(
        "upgrade-readiness",
        help="GET /v1/system/upgrade-readiness (admin preflight gate before Control Plane upgrade)",
    ).set_defaults(func=cmd_api)

    api_sub.add_parser(
        "installer-packages",
        help="GET /v1/system/installer-packages (list All-in-One installer packages)",
    ).set_defaults(func=cmd_api)

    p_inst_up = api_sub.add_parser(
        "upload-installer-package",
        help="POST /v1/system/installer-packages/upload (stream All-in-One installer tarball)",
    )
    p_inst_up.add_argument("--file", required=True)
    p_inst_up.add_argument("--filename", default="")
    p_inst_up.set_defaults(func=cmd_api)

    p_plat = api_sub.add_parser(
        "platform-upgrade",
        help="POST /v1/system/platform-upgrade (trigger Control Plane in-place upgrade)",
    )
    p_plat.add_argument("--package-filename", required=True)
    p_plat.add_argument("--allow-downgrade", action="store_true")
    p_plat.add_argument("--force-restart-running", action="store_true")
    p_plat.add_argument(
        "--auto-upgrade-agents",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Chain Agent OTA after Control Plane upgrade succeeds (default: disabled)",
    )
    p_plat.set_defaults(func=cmd_api)

    api_sub.add_parser(
        "platform-upgrade-status",
        help="GET /v1/system/platform-upgrade/status (poll Control Plane upgrade state)",
    ).set_defaults(func=cmd_api)


def dispatch_upgrade_api(client: Any, args: argparse.Namespace) -> tuple[Any, int]:
    """Dispatch one upgrade API invocation and return ``(json_payload, exit_code)``."""

    action = str(args.api_action)
    if action == "upgrade-plan":
        return (
            client.upgrade_plan(
                target_version=str(args.target_version or "") or None,
                allow_downgrade=bool(args.allow_downgrade),
            ),
            0,
        )
    if action == "upgrade-agents":
        node_ids = [str(node_id).strip() for node_id in (args.node_id or []) if str(node_id).strip()]
        if not node_ids and not bool(args.all_outdated):
            raise ValueError("upgrade-agents requires --node-id or --all-outdated")
        payload: dict[str, Any] = {
            "node_ids": node_ids,
            "all_outdated": bool(args.all_outdated),
            "canary_first": bool(args.canary_first),
            "max_concurrency": int(args.max_concurrency),
            "busy_policy": str(args.busy_policy),
            "drain_timeout_sec": int(args.drain_timeout_sec),
            "failure_threshold": int(args.failure_threshold),
            "allow_downgrade": bool(args.allow_downgrade),
        }
        if args.target_version:
            payload["target_version"] = str(args.target_version)
        key = str(args.idempotency_key or "").strip() or f"upg-cli-{secrets.token_hex(16)}"
        result = client.create_upgrade_rollout(payload, idempotency_key=key)
        if bool(args.wait) and isinstance(result, dict) and result.get("rollout_id"):
            result = client.wait_upgrade_rollout(
                str(result["rollout_id"]),
                max_wait=float(args.max_wait),
            )
        return result, _rollout_exit_code(result)
    if action == "list-upgrade-rollouts":
        return (
            client.list_upgrade_rollouts(limit=int(args.limit), offset=int(args.offset)),
            0,
        )
    if action == "get-upgrade-rollout":
        if bool(args.wait):
            result = client.wait_upgrade_rollout(
                str(args.rollout_id),
                max_wait=float(args.max_wait),
            )
        else:
            result = client.get_upgrade_rollout(str(args.rollout_id))
        return result, _rollout_exit_code(result)
    if action == "upgrade-rollout-action":
        return (
            client.upgrade_rollout_action(str(args.rollout_id), str(args.action)),
            0,
        )
    if action == "upgrade-readiness":
        return client.get_upgrade_readiness(), 0
    if action == "installer-packages":
        return client.list_installer_packages(), 0
    if action == "upload-installer-package":
        return (
            client.upload_installer_package(
                Path(args.file),
                filename=str(args.filename or "") or None,
            ),
            0,
        )
    if action == "platform-upgrade":
        payload = {
            "package_filename": str(args.package_filename),
            "allow_downgrade": bool(args.allow_downgrade),
            "force_restart_running": bool(args.force_restart_running),
            "auto_upgrade_agents": bool(args.auto_upgrade_agents),
        }
        return client.start_platform_upgrade(payload), 0
    if action == "platform-upgrade-status":
        return client.get_platform_upgrade_status(), 0
    raise ValueError(f"Unsupported upgrade api action: {action}")


def _rollout_exit_code(result: Any) -> int:
    if not isinstance(result, dict):
        return 0
    status = str(result.get("status") or "").strip().lower()
    if not status or status in _ROLLOUT_SUCCESS_STATES:
        return 0
    return 1


__all__ = ["UPGRADE_API_ACTIONS", "dispatch_upgrade_api", "register_upgrade_api_subparsers"]
