"""Interactive / non-interactive client setup command (`inferbench setup`)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
from pathlib import Path

from inferbench.interfaces.cli.control_client import (
    DEFAULT_USER_CLIENT_ENV_PATH,
    ControlApiError,
    ControlPlaneHttpClient,
    load_client_env,
)


def _read_setup_token(args: argparse.Namespace) -> str:
    token_file = str(getattr(args, "token_file", "") or "").strip()
    token_stdin = bool(getattr(args, "token_stdin", False))
    if token_file and token_stdin:
        raise ValueError("--token-file and --token-stdin are mutually exclusive")
    if token_file:
        token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"Token file is empty: {token_file}")
        return token
    if token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise ValueError("No token received on stdin")
        return token
    env_tok = os.environ.get("INFERBENCH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if sys.stdin.isatty():
        token = getpass.getpass("InferBench personal token: ").strip()
        if not token:
            raise ValueError("Token cannot be empty")
        return token
    raise ValueError("Provide a token via --token-file, --token-stdin, or INFERBENCH_TOKEN")


def _write_user_env_file(target: Path, control_url: str, token: str, skills_dir: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"INFERBENCH_CONTROL_URL={control_url}",
        f"INFERBENCH_TOKEN={token}",
    ]
    if skills_dir:
        lines.append(f"INFERBENCH_SKILLS_DIR={skills_dir}")
    content = "\n".join(lines) + "\n"
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, target)


def cmd_setup(args: argparse.Namespace) -> int:
    try:
        existing = load_client_env()
        control_url = (
            str(args.control_url or "").strip()
            or os.environ.get("INFERBENCH_CONTROL_URL", "").strip()
            or existing.get("INFERBENCH_CONTROL_URL", "").strip()
        ).rstrip("/")
        if not control_url:
            raise ValueError("--control-url (or INFERBENCH_CONTROL_URL) is required")
        token = _read_setup_token(args)
        skills_dir = str(args.skills_dir or "").strip() or existing.get("INFERBENCH_SKILLS_DIR", "").strip()
        target = Path(args.output).expanduser() if args.output else DEFAULT_USER_CLIENT_ENV_PATH

        client = ControlPlaneHttpClient(
            base_url=control_url,
            cluster_token=token,
            actor="human",
            timeout_sec=10.0,
        )
        health = client.health()
        me = client.get_me()
        nodes = client.list_nodes()

        _write_user_env_file(target, control_url, token, skills_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "env_file": str(target),
                    "control_url": control_url,
                    "health": health.get("status") or ("ok" if health.get("ok") else "unknown"),
                    "me": me,
                    "node_count": len(nodes) if isinstance(nodes, list) else 0,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ControlApiError as exc:
        print(f"Setup verification failed: {exc}", file=sys.stderr)
        return 1


def register_setup_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_setup = sub.add_parser(
        "setup",
        help="Configure ~/.config/inferbench/client.env (0600) and verify connectivity",
    )
    p_setup.add_argument("--control-url", default="")
    p_setup.add_argument("--token-file", default="")
    p_setup.add_argument("--token-stdin", action="store_true")
    p_setup.add_argument("--skills-dir", default="")
    p_setup.add_argument("--output", default="", help="Override user env file path")
    p_setup.set_defaults(func=cmd_setup)
