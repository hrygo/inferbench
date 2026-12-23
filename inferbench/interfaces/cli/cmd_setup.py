"""Interactive / non-interactive client setup command (`inferbench setup`)."""

from __future__ import annotations

import argparse
import getpass
import io
import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from typing import Any

from inferbench.interfaces.cli.control_client import (
    DEFAULT_USER_CLIENT_ENV_PATH,
    ControlApiError,
    ControlPlaneHttpClient,
    load_client_env,
)


def _default_user_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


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


def _clear_symlink_chain(skills_root: Path, rel: Path) -> None:
    """Unlink pre-existing symlinks inside ``skills_root`` (e.g. from install-control.sh)."""
    cur = skills_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            cur.unlink()


def sync_remote_skills_bundle(client: ControlPlaneHttpClient, skills_dir: Path) -> dict[str, Any]:
    """Download `/v1/agent/bundle` and safely extract `AGENTS.md` + `inferbench-*` skills."""
    raw = client.fetch_agent_bundle_bytes()
    skills_root = skills_dir.expanduser().resolve()
    skills_root.mkdir(parents=True, exist_ok=True)
    agents_md_target: Path | None = None
    synced_skills: set[str] = set()

    with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Unsafe symlink in remote skills bundle: {info.filename}")
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe path in remote skills bundle: {info.filename}")
            if rel.as_posix() == "AGENTS.md":
                # Mirror the documented `unzip -d .agents/skills` layout: the user then
                # moves AGENTS.md to the working-directory root (PR #42 onboarding flow).
                _clear_symlink_chain(skills_root, Path("AGENTS.md"))
                dest = (skills_root / "AGENTS.md").resolve()
                if not dest.is_relative_to(skills_root):
                    raise ValueError(f"Unsafe AGENTS.md target: {info.filename}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(info))
                agents_md_target = dest
                continue
            if not rel.parts or not rel.parts[0].startswith("inferbench-"):
                continue
            _clear_symlink_chain(skills_root, rel)
            dest = (skills_root / rel).resolve()
            if not dest.is_relative_to(skills_root):
                raise ValueError(f"Unsafe skill path in bundle: {info.filename}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(info))
            synced_skills.add(rel.parts[0])

    return {
        "synced": True,
        "skills_dir": str(skills_root),
        "agents_md": str(agents_md_target) if agents_md_target else None,
        "skill_count": len(synced_skills),
        "skills": sorted(synced_skills),
    }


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
        explicit_skills_dir = str(args.skills_dir or "").strip() or existing.get("INFERBENCH_SKILLS_DIR", "").strip()
        sync_enabled = not bool(getattr(args, "no_sync_skills", False))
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

        skills_sync: dict[str, Any] = {"synced": False, "skipped": not sync_enabled}
        effective_skills_dir = explicit_skills_dir
        if sync_enabled:
            sync_target = Path(explicit_skills_dir).expanduser() if explicit_skills_dir else _default_user_skills_dir()
            try:
                skills_sync = sync_remote_skills_bundle(client, sync_target)
                effective_skills_dir = skills_sync["skills_dir"]
            except (ControlApiError, zipfile.BadZipFile, OSError, ValueError) as exc:
                skills_sync = {"synced": False, "reason": str(exc)}

        _write_user_env_file(target, control_url, token, effective_skills_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "env_file": str(target),
                    "control_url": control_url,
                    "health": health.get("status") or ("ok" if health.get("ok") else "unknown"),
                    "me": me,
                    "node_count": len(nodes) if isinstance(nodes, list) else 0,
                    "skills_sync": skills_sync,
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
        help="Configure ~/.config/inferbench/client.env (0600), verify connectivity, and sync remote Agent Skills",
    )
    p_setup.add_argument("--control-url", default="")
    p_setup.add_argument("--token-file", default="")
    p_setup.add_argument("--token-stdin", action="store_true")
    p_setup.add_argument("--skills-dir", default="", help="Target directory for synced Agent Skills (default: ~/.agents/skills)")
    p_setup.add_argument("--no-sync-skills", action="store_true", help="Skip downloading remote Agent Skills from /v1/agent/bundle")
    p_setup.add_argument("--output", default="", help="Override user env file path")
    p_setup.set_defaults(func=cmd_setup)
