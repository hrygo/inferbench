"""CLI subcommands for Agent Skills version status and atomic sync (`inferbench skills`)."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from typing import Any

from inferbench.interfaces.cli.client_env import ControlApiError, MinimalControlClient
from inferbench.interfaces.cli.skills_sync import (
    compare_skills_versions,
    inspect_local_skills,
    resolve_skills_dir,
    sync_remote_skills_bundle,
)


def _print_json(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _build_client(args: argparse.Namespace) -> MinimalControlClient:
    return MinimalControlClient(
        base_url=getattr(args, "control_url", None) or None,
        env_file=getattr(args, "env_file", None) or None,
        actor="human",
        timeout_sec=float(getattr(args, "timeout", 15.0) or 15.0),
    )


def cmd_skills_status(args: argparse.Namespace) -> int:
    try:
        skills_dir = resolve_skills_dir(args.skills_dir or None, env_file=args.env_file or None)
        local_info = inspect_local_skills(skills_dir, agents_md_path=args.agents_md_path or None)
        if args.offline:
            _print_json({"mode": "offline", "local": local_info})
            return 0

        client = _build_client(args)
        if_none_match = (
            local_info.get("etag")
            if (local_info["installed"] and not local_info["local_modified"] and local_info.get("etag"))
            else None
        )
        status_code, headers, remote_manifest = client.fetch_agent_manifest(if_none_match=if_none_match)
        if status_code == 304:
            payload = {
                "mode": "online",
                "status": "up_to_date",
                "up_to_date": True,
                "action_hint": "up_to_date",
                "http_status": 304,
                "local": local_info,
                "etag": headers.get("etag") or local_info.get("etag"),
            }
            _print_json(payload)
            return 0
        comparison = compare_skills_versions(local_info, remote_manifest or {})
        payload = {
            "mode": "online",
            "http_status": status_code,
            "local": local_info,
            "remote": {
                "version": (remote_manifest or {}).get("version"),
                "protocol_version": (remote_manifest or {}).get("protocol_version"),
                "content_sha256": (remote_manifest or {}).get("content_sha256"),
                "bundle_digest": (remote_manifest or {}).get("bundle_digest"),
                "etag": (remote_manifest or {}).get("etag") or headers.get("etag"),
                "skills_count": (remote_manifest or {}).get("skills_count"),
            },
            **comparison,
        }
        _print_json(payload)
        if args.exit_code and not comparison["up_to_date"]:
            return 3
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ControlApiError as exc:
        print(f"Skills status check failed: {exc}", file=sys.stderr)
        return 1


def cmd_skills_sync(args: argparse.Namespace) -> int:
    best_effort = bool(getattr(args, "best_effort", False))
    try:
        skills_dir = resolve_skills_dir(args.skills_dir or None, env_file=args.env_file or None)
        client = _build_client(args)
        result = sync_remote_skills_bundle(
            client,
            skills_dir,
            force=bool(args.force),
            check_only=bool(args.check_only),
            dry_run=bool(args.dry_run),
            allow_downgrade=not bool(args.no_downgrade),
            allow_source_repo=bool(args.allow_source_repo),
            agents_md_path=args.agents_md_path or None,
        )
        _print_json(result)
        if result.get("blocked"):
            return 2
        return 0
    except ValueError as exc:
        msg = str(exc)
        if best_effort and "INFERBENCH_CONTROL_URL" in msg:
            _print_json(
                {
                    "synced": False,
                    "skipped": True,
                    "up_to_date": False,
                    "status": "offline_or_unreachable",
                    "action_hint": "continue_offline",
                    "reason": msg,
                }
            )
            return 0
        print(msg, file=sys.stderr)
        return 2
    except ControlApiError as exc:
        if best_effort and exc.status_code == 0:
            _print_json(
                {
                    "synced": False,
                    "skipped": True,
                    "up_to_date": False,
                    "status": "offline_or_unreachable",
                    "action_hint": "continue_offline",
                    "reason": str(exc),
                }
            )
            return 0
        if exc.status_code in (401, 403):
            print(f"Skills sync authentication failed ({exc.status_code}, fix_token): {exc.detail}", file=sys.stderr)
        else:
            print(f"Skills sync failed: {exc}", file=sys.stderr)
        return 1
    except (zipfile.BadZipFile, OSError, TimeoutError) as exc:
        print(f"Skills sync failed: {exc}", file=sys.stderr)
        return 1


def register_skills_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_skills = sub.add_parser("skills", help="Inspect version drift and sync Agent Skills from Control Plane")
    skills_sub = p_skills.add_subparsers(dest="skills_command", required=True)

    p_status = skills_sub.add_parser("status", help="Compare local Agent Skills against Control Plane manifest")
    p_status.add_argument("--skills-dir", default="")
    p_status.add_argument("--agents-md-path", default="")
    p_status.add_argument("--control-url", default="")
    p_status.add_argument("--env-file", default="")
    p_status.add_argument("--timeout", type=float, default=15.0)
    p_status.add_argument("--offline", action="store_true", help="Inspect local skills without contacting Control Plane")
    p_status.add_argument("--exit-code", action="store_true", help="Exit 3 when local skills do not match remote")
    p_status.set_defaults(func=cmd_skills_status)

    p_sync = skills_sub.add_parser("sync", help="Atomically sync Agent Skills bundle when version or digest differs")
    p_sync.add_argument("--skills-dir", default="")
    p_sync.add_argument("--agents-md-path", default="")
    p_sync.add_argument("--control-url", default="")
    p_sync.add_argument("--env-file", default="")
    p_sync.add_argument("--timeout", type=float, default=15.0)
    p_sync.add_argument("--check-only", action="store_true", help="Report drift without downloading or modifying files")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview planned sync without modifying files")
    p_sync.add_argument("--force", action="store_true", help="Bypass ETag/up-to-date checks and reinstall bundle")
    p_sync.add_argument("--no-downgrade", action="store_true", help="Refuse switching to an older remote version")
    p_sync.add_argument("--allow-source-repo", action="store_true", help="Allow writing inside an InferBench source repo")
    p_sync.add_argument(
        "--best-effort",
        action="store_true",
        help="Return 0 with offline_or_unreachable when control URL is missing or unreachable (never suppresses 401/403 or integrity errors)",
    )
    p_sync.set_defaults(func=cmd_skills_sync)


__all__ = ["cmd_skills_status", "cmd_skills_sync", "register_skills_subparsers"]
