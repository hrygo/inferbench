"""Remote Agent bootstrap routes: manifest, skills, tool contract and bundle.

These endpoints let any HTTP-capable agent discover and use InferBench skills
with its own personal token, without installing the ``inferbench`` CLI or a
local ``dsh-client.env`` file.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__

_SKILL_PREFIX = "inferbench-"
_SKILL_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_DEFAULT_TOOL_CONTRACT_PATH = Path(__file__).resolve().parents[1] / "dsh_skills" / "tool_contract.json"
SKILLS_BUNDLE_SCHEMA = "inferbench.agent-skills-bundle.v1"


def _resolve_skills_root(explicit: Path | str | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_dir = str(os.environ.get("INFERBENCH_SKILLS_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    # Repo / offline-kit layout: <root>/.agents/skills
    candidates.append(Path(__file__).resolve().parents[3] / ".agents" / "skills")
    # Optional packaged copy (inferbench/interfaces/dsh_skills/skills)
    candidates.append(Path(__file__).resolve().parents[1] / "dsh_skills" / "skills")
    for candidate in candidates:
        try:
            if candidate.is_dir() and any(candidate.glob(f"{_SKILL_PREFIX}*/SKILL.md")):
                return candidate
        except OSError:
            continue
    return None


def _read_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, _, value = line.partition(":")
            data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def _skill_files(skill_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(skill_dir).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
            continue
        files.append(path)
    return files


def _skill_entry(skill_dir: Path) -> dict[str, Any]:
    skill_md = skill_dir / "SKILL.md"
    text = skill_md.read_text(encoding="utf-8")
    meta = _read_frontmatter(text)
    return {
        "name": meta.get("name") or skill_dir.name,
        "description": meta.get("description", ""),
        "path": f"/v1/agent/skills/{skill_dir.name}",
        "files": [path.relative_to(skill_dir).as_posix() for path in _skill_files(skill_dir)],
    }


def _list_skills(root: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for skill_dir in sorted(root.glob(f"{_SKILL_PREFIX}*")):
        if (skill_dir / "SKILL.md").is_file():
            entries.append(_skill_entry(skill_dir))
    return entries


def _safe_skill_dir(root: Path, name: str) -> Path | None:
    if not name.startswith(_SKILL_PREFIX) or any(ch not in _SKILL_NAME_CHARS for ch in name):
        return None
    if ".." in name:
        return None
    base = root.resolve()
    skill_dir = (root / name).resolve()
    if not skill_dir.is_relative_to(base) or not (skill_dir / "SKILL.md").is_file():
        return None
    return skill_dir


def _skill_payload(skill_dir: Path) -> dict[str, Any]:
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    meta = _read_frontmatter(skill_md)
    files = [
        {"path": path.relative_to(skill_dir).as_posix(), "content": path.read_text(encoding="utf-8")}
        for path in _skill_files(skill_dir)
    ]
    return {
        "name": meta.get("name") or skill_dir.name,
        "description": meta.get("description", ""),
        "files": files,
    }


def _resolve_agents_md(root: Path | None) -> Path | None:
    if root is None:
        return None
    candidates = [
        root / "AGENTS.md",
        root.parent / "AGENTS.md",
        Path(__file__).resolve().parents[3] / ".agents" / "AGENTS.md",
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_skills_bundle_bytes(
    root: Path,
    *,
    agents_md_path: Path | None = None,
    tool_contract_path: Path | None = None,
    version: str = __version__,
    protocol_version: str = PROTOCOL_VERSION,
) -> bytes:
    """Build a pure-text, HTTP-first Agent Skills zip with tool contract and manifest.

    Strictly decoupled from Python wheels: never embeds binaries or ``.whl`` files.
    Keeps ``AGENTS.md`` and ``inferbench-*/`` at the archive root so the existing
    ``unzip -qo inferbench-agent-skills.zip -d .agents/skills && mv -f .agents/skills/AGENTS.md ./AGENTS.md``
    command remains fully backward compatible.
    """
    files_sha256: dict[str, str] = {}
    skills = [item["name"] for item in _list_skills(root)]
    contract = tool_contract_path if tool_contract_path is not None else _DEFAULT_TOOL_CONTRACT_PATH

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        agents_md = agents_md_path if agents_md_path is not None else _resolve_agents_md(root)
        if agents_md is not None and agents_md.is_file():
            data = agents_md.read_bytes()
            archive.writestr("AGENTS.md", data)
            files_sha256["AGENTS.md"] = _sha256_hex(data)
        for skill_dir in sorted(root.glob(f"{_SKILL_PREFIX}*")):
            if not (skill_dir / "SKILL.md").is_file():
                continue
            for path in _skill_files(skill_dir):
                arcname = path.relative_to(root).as_posix()
                data = path.read_bytes()
                archive.writestr(arcname, data)
                files_sha256[arcname] = _sha256_hex(data)
        includes_tool_contract = False
        if contract is not None and contract.is_file():
            contract_bytes = contract.read_bytes()
            archive.writestr("tool_contract.json", contract_bytes)
            files_sha256["tool_contract.json"] = _sha256_hex(contract_bytes)
            includes_tool_contract = True
        manifest = {
            "schema": SKILLS_BUNDLE_SCHEMA,
            "version": version,
            "protocol_version": protocol_version,
            "transport": "http",
            "skills": skills,
            "includes_tool_contract": includes_tool_contract,
            "files_sha256": files_sha256,
        }
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return buffer.getvalue()


def _skill_bundle(root: Path) -> bytes:
    return build_skills_bundle_bytes(root)


def _manifest(root: Path | None) -> dict[str, Any]:
    skills = _list_skills(root) if root is not None else []
    return {
        "service": "inferbench-control-plane",
        "version": __version__,
        "protocol_version": PROTOCOL_VERSION,
        "transport": "http",
        "auth": {
            "header": "X-Cluster-Token",
            "bearer": True,
            "token_env": "INFERBENCH_TOKEN",
            "note": "Use your own personal token; the control plane resolves it to your display name for experiments, planning claims and leases.",
        },
        "actor_header": "X-Actor",
        "actor_values": ["human", "dsh_agent", "scheduler"],
        "skills_available": root is not None,
        "agents_md_available": _resolve_agents_md(root) is not None,
        "skills": skills,
        "endpoints": {
            "manifest": "/v1/agent/manifest",
            "agents_md": "/v1/agent/agents-md",
            "skill": "/v1/agent/skills/{name}",
            "tool_contract": "/v1/agent/tool-contract",
            "bundle": "/v1/agent/bundle",
            "openapi": "/openapi.json",
        },
        "usage": [
            "Send your personal token as X-Cluster-Token or Authorization: Bearer.",
            "Read /v1/agent/agents-md and skills[].path for AGENTS.md, SKILL.md and references, or download /v1/agent/bundle as zip.",
            "Call the Control Plane using /v1/agent/tool-contract or /openapi.json.",
        ],
    }


def build_agent_router(*, auth_dependencies: list[Any], skills_dir: Path | str | None = None) -> Any:
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import Response

    router = APIRouter(dependencies=auth_dependencies)

    @router.get("/v1/agent/manifest")
    def agent_manifest() -> dict[str, Any]:
        return _manifest(_resolve_skills_root(skills_dir))

    @router.get("/v1/agent/agents-md")
    def agent_agents_md() -> dict[str, Any]:
        root = _resolve_skills_root(skills_dir)
        agents_md = _resolve_agents_md(root)
        if agents_md is None:
            raise HTTPException(
                status_code=404,
                detail="AGENTS.md is not available on this Control Plane",
            )
        return {
            "available": True,
            "filename": "AGENTS.md",
            "content": agents_md.read_text(encoding="utf-8"),
        }

    @router.get("/v1/agent/skills/{name}")
    def agent_skill(name: str) -> dict[str, Any]:
        root = _resolve_skills_root(skills_dir)
        if root is None:
            raise HTTPException(
                status_code=404,
                detail="Agent skills directory is not available on this Control Plane; set INFERBENCH_SKILLS_DIR",
            )
        skill_dir = _safe_skill_dir(root, name)
        if skill_dir is None:
            raise HTTPException(status_code=404, detail=f"Skill not found: {name}")
        return _skill_payload(skill_dir)

    @router.get("/v1/agent/tool-contract")
    def agent_tool_contract() -> dict[str, Any]:
        path = Path(__file__).resolve().parents[1] / "dsh_skills" / "tool_contract.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=500, detail="tool_contract.json is unavailable") from exc

    @router.get("/v1/agent/bundle")
    def agent_bundle() -> Any:
        root = _resolve_skills_root(skills_dir)
        if root is None:
            raise HTTPException(
                status_code=404,
                detail="Agent skills directory is not available on this Control Plane; set INFERBENCH_SKILLS_DIR",
            )
        return Response(
            content=_skill_bundle(root),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="inferbench-agent-skills.zip"'},
        )

    return router
