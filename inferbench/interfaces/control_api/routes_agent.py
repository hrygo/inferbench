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
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__

_SKILL_PREFIX = "inferbench-"
_SKILL_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_DEFAULT_TOOL_CONTRACT_PATH = Path(__file__).resolve().parents[1] / "dsh_skills" / "tool_contract.json"
SKILLS_BUNDLE_SCHEMA = "inferbench.agent-skills-bundle.v1"
SYNC_SCRIPT_RELPATH = "inferbench-onboarding/scripts/sync_skills.py"
VERSION_HEADER_NAMES = (
    "X-InferBench-Version",
    "X-InferBench-Protocol-Version",
    "X-InferBench-Skills-Digest",
)


@dataclass(frozen=True)
class _SkillsSnapshot:
    version: str
    protocol_version: str
    skills: tuple[dict[str, Any], ...]
    files_sha256: dict[str, str]
    content_sha256: str
    bundle_digest: str
    etag: str
    agents_md_sha256: str | None
    tool_contract_sha256: str | None
    includes_tool_contract: bool
    skills_available: bool
    agents_md_available: bool
    bundle_bytes: bytes | None = None


_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_CACHE: dict[tuple[Any, ...], _SkillsSnapshot] = {}
_HEADERS_TTL_SEC = 2.0
_VERSION_HEADERS_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, str]]] = {}
_SKILLS_DIR_ALIAS: dict[tuple[str, str, str], str] = {}


def invalidate_skills_snapshot_cache() -> None:
    """Clear cached skills snapshots and TTL version-header entries."""
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE.clear()
        _VERSION_HEADERS_CACHE.clear()
        _SKILLS_DIR_ALIAS.clear()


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


def _canonical_json_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return _sha256_hex(encoded)


def compute_skills_content_sha256(files_sha256: dict[str, str]) -> str:
    """Compute a deterministic SHA-256 fingerprint across all bundle file hashes."""
    normalized = {str(key): str(files_sha256[key]) for key in sorted(files_sha256)}
    return _canonical_json_sha256(normalized)


def compute_skills_bundle_digest(*, version: str, protocol_version: str, content_sha256: str) -> str:
    """Compute a deterministic bundle digest combining version, protocol, and content."""
    return _canonical_json_sha256(
        {
            "version": str(version),
            "protocol_version": str(protocol_version),
            "content_sha256": str(content_sha256),
        }
    )


def format_skills_etag(bundle_digest: str) -> str:
    """Format a strong HTTP ETag from the bundle digest."""
    return f'"{bundle_digest[:24]}"'


def _etag_matches(if_none_match: str | None, current_etag: str, *alt_digests: str) -> bool:
    """Check whether an HTTP If-None-Match header matches the current ETag or digests."""
    raw = str(if_none_match or "").strip()
    if not raw or not current_etag:
        return False
    accepted_unquoted = {current_etag.strip('"')}
    for digest in alt_digests:
        cleaned = str(digest or "").strip().strip('"')
        if cleaned:
            accepted_unquoted.add(cleaned)
    for token in raw.split(","):
        candidate = token.strip()
        if not candidate:
            continue
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == current_etag or candidate.strip('"') in accepted_unquoted:
            return True
    return False


def _file_stat_tuple(path: Path | None, label: str) -> tuple[str, int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return (label, int(st.st_mtime_ns), int(st.st_size))


def _resolve_contract_path(tool_contract_path: Path | None = None) -> Path | None:
    contract = tool_contract_path if tool_contract_path is not None else _DEFAULT_TOOL_CONTRACT_PATH
    try:
        if contract is not None and contract.is_file():
            return contract
    except OSError:
        return None
    return None


def _build_stat_key(
    root: Path | None,
    agents_md: Path | None,
    contract: Path | None,
    *,
    version: str,
    protocol_version: str,
) -> tuple[Any, ...]:
    entries: list[tuple[str, int, int]] = []
    if agents_md is not None:
        st_item = _file_stat_tuple(agents_md, "AGENTS.md")
        if st_item is not None:
            entries.append(st_item)
    if root is not None:
        for skill_dir in sorted(root.glob(f"{_SKILL_PREFIX}*")):
            if not (skill_dir / "SKILL.md").is_file():
                continue
            for path in _skill_files(skill_dir):
                st_item = _file_stat_tuple(path, path.relative_to(root).as_posix())
                if st_item is not None:
                    entries.append(st_item)
    if contract is not None:
        st_item = _file_stat_tuple(contract, "tool_contract.json")
        if st_item is not None:
            entries.append(st_item)
    resolved_root = str(root.resolve()) if root is not None else ""
    resolved_agents = str(agents_md.resolve()) if agents_md is not None else ""
    resolved_contract = str(contract.resolve()) if contract is not None else ""
    return (resolved_root, resolved_agents, resolved_contract, str(version), str(protocol_version), tuple(entries))


def _compute_snapshot(
    root: Path | None,
    *,
    agents_md_path: Path | None = None,
    tool_contract_path: Path | None = None,
    version: str = __version__,
    protocol_version: str = PROTOCOL_VERSION,
    include_bundle: bool = False,
) -> _SkillsSnapshot:
    agents_md = agents_md_path if agents_md_path is not None else _resolve_agents_md(root)
    contract = tool_contract_path if tool_contract_path is not None else _resolve_contract_path()
    stat_key = _build_stat_key(root, agents_md, contract, version=version, protocol_version=protocol_version)

    with _SNAPSHOT_LOCK:
        cached = _SNAPSHOT_CACHE.get(stat_key)
        if cached is not None and (not include_bundle or cached.bundle_bytes is not None):
            return cached

    files_sha256: dict[str, str] = {}
    skills_list: list[dict[str, Any]] = []
    file_payloads: list[tuple[str, bytes]] = []

    if agents_md is not None and agents_md.is_file():
        agents_bytes = agents_md.read_bytes()
        files_sha256["AGENTS.md"] = _sha256_hex(agents_bytes)
        if include_bundle:
            file_payloads.append(("AGENTS.md", agents_bytes))

    if root is not None:
        for skill_dir in sorted(root.glob(f"{_SKILL_PREFIX}*")):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            skill_meta = _read_frontmatter(skill_md.read_text(encoding="utf-8"))
            skill_rel_files: list[str] = []
            skill_hashes: dict[str, str] = {}
            for path in _skill_files(skill_dir):
                rel_in_skill = path.relative_to(skill_dir).as_posix()
                arcname = path.relative_to(root).as_posix()
                data = path.read_bytes()
                digest = _sha256_hex(data)
                files_sha256[arcname] = digest
                skill_rel_files.append(rel_in_skill)
                skill_hashes[rel_in_skill] = digest
                if include_bundle:
                    file_payloads.append((arcname, data))
            skills_list.append(
                {
                    "name": skill_meta.get("name") or skill_dir.name,
                    "description": skill_meta.get("description", ""),
                    "path": f"/v1/agent/skills/{skill_dir.name}",
                    "files": skill_rel_files,
                    "sha256": compute_skills_content_sha256(skill_hashes),
                }
            )

    includes_tool_contract = False
    if contract is not None and contract.is_file():
        contract_bytes = contract.read_bytes()
        files_sha256["tool_contract.json"] = _sha256_hex(contract_bytes)
        includes_tool_contract = True
        if include_bundle:
            file_payloads.append(("tool_contract.json", contract_bytes))

    content_sha256 = compute_skills_content_sha256(files_sha256)
    bundle_digest = compute_skills_bundle_digest(
        version=version,
        protocol_version=protocol_version,
        content_sha256=content_sha256,
    )
    etag = format_skills_etag(bundle_digest)

    bundle_bytes: bytes | None = None
    if include_bundle:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for arcname, data in file_payloads:
                archive.writestr(arcname, data)
            manifest = {
                "schema": SKILLS_BUNDLE_SCHEMA,
                "version": version,
                "protocol_version": protocol_version,
                "transport": "http",
                "skills": [item["name"] for item in skills_list],
                "skills_count": len(skills_list),
                "includes_tool_contract": includes_tool_contract,
                "content_sha256": content_sha256,
                "bundle_digest": bundle_digest,
                "agents_md_sha256": files_sha256.get("AGENTS.md"),
                "tool_contract_sha256": files_sha256.get("tool_contract.json"),
                "files_sha256": {key: files_sha256[key] for key in sorted(files_sha256)},
            }
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        bundle_bytes = buffer.getvalue()

    snapshot = _SkillsSnapshot(
        version=version,
        protocol_version=protocol_version,
        skills=tuple(skills_list),
        files_sha256=dict(sorted(files_sha256.items())),
        content_sha256=content_sha256,
        bundle_digest=bundle_digest,
        etag=etag,
        agents_md_sha256=files_sha256.get("AGENTS.md"),
        tool_contract_sha256=files_sha256.get("tool_contract.json"),
        includes_tool_contract=includes_tool_contract,
        skills_available=root is not None,
        agents_md_available=agents_md is not None,
        bundle_bytes=bundle_bytes,
    )
    with _SNAPSHOT_LOCK:
        if len(_SNAPSHOT_CACHE) >= 32:
            _SNAPSHOT_CACHE.clear()
        _SNAPSHOT_CACHE[stat_key] = snapshot
        if agents_md_path is None and tool_contract_path is None and root is not None:
            hdrs = {
                "X-InferBench-Version": snapshot.version,
                "X-InferBench-Protocol-Version": snapshot.protocol_version,
            }
            if snapshot.content_sha256:
                hdrs["X-InferBench-Skills-Digest"] = snapshot.content_sha256
                hdrs["X-InferBench-Bundle-Digest"] = snapshot.bundle_digest
            hdr_key = (str(root.resolve()), snapshot.version, snapshot.protocol_version)
            if len(_VERSION_HEADERS_CACHE) >= 32:
                _VERSION_HEADERS_CACHE.clear()
            _VERSION_HEADERS_CACHE[hdr_key] = (time.monotonic(), hdrs)
    return snapshot


def get_skills_version_headers(skills_dir: Path | str | None = None) -> dict[str, str]:
    """Return lightweight Control Plane & Skills version headers with a 2s TTL cache."""
    base_headers = {
        "X-InferBench-Version": __version__,
        "X-InferBench-Protocol-Version": PROTOCOL_VERSION,
    }
    try:
        raw_key = (str(skills_dir or ""), __version__, PROTOCOL_VERSION)
        now = time.monotonic()
        with _SNAPSHOT_LOCK:
            aliased_root = _SKILLS_DIR_ALIAS.get(raw_key)
            if aliased_root is not None:
                cached = _VERSION_HEADERS_CACHE.get((aliased_root, __version__, PROTOCOL_VERSION))
                if cached is not None and (now - cached[0]) < _HEADERS_TTL_SEC:
                    return dict(cached[1])
        root = _resolve_skills_root(skills_dir)
        headers = dict(base_headers)
        if root is not None:
            resolved_dir = str(root.resolve())
            resolved_key = (resolved_dir, __version__, PROTOCOL_VERSION)
            with _SNAPSHOT_LOCK:
                _SKILLS_DIR_ALIAS[raw_key] = resolved_dir
                cached = _VERSION_HEADERS_CACHE.get(resolved_key)
                if cached is not None and (now - cached[0]) < _HEADERS_TTL_SEC:
                    return dict(cached[1])
            snapshot = _compute_snapshot(root, include_bundle=False)
            if snapshot.content_sha256:
                headers["X-InferBench-Skills-Digest"] = snapshot.content_sha256
                headers["X-InferBench-Bundle-Digest"] = snapshot.bundle_digest
        else:
            resolved_dir = ""
            resolved_key = ("", __version__, PROTOCOL_VERSION)
            with _SNAPSHOT_LOCK:
                _SKILLS_DIR_ALIAS[raw_key] = ""
                if len(_VERSION_HEADERS_CACHE) >= 32:
                    _VERSION_HEADERS_CACHE.clear()
                _VERSION_HEADERS_CACHE[resolved_key] = (now, dict(headers))
        return headers
    except Exception:
        return base_headers


def _snapshot_headers(snapshot: _SkillsSnapshot, *, include_etag: bool = True) -> dict[str, str]:
    headers = {
        "Cache-Control": "no-cache",
        "X-InferBench-Version": snapshot.version,
        "X-InferBench-Protocol-Version": snapshot.protocol_version,
    }
    if snapshot.content_sha256:
        headers["X-InferBench-Skills-Digest"] = snapshot.content_sha256
        headers["X-InferBench-Bundle-Digest"] = snapshot.bundle_digest
    if include_etag and snapshot.etag:
        headers["ETag"] = snapshot.etag
    return headers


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
    snapshot = _compute_snapshot(
        root,
        agents_md_path=agents_md_path,
        tool_contract_path=tool_contract_path,
        version=version,
        protocol_version=protocol_version,
        include_bundle=True,
    )
    assert snapshot.bundle_bytes is not None
    return snapshot.bundle_bytes


def _skill_bundle(root: Path) -> bytes:
    return build_skills_bundle_bytes(root)


def _manifest_from_snapshot(snapshot: _SkillsSnapshot) -> dict[str, Any]:
    skills = [dict(item) for item in snapshot.skills]
    return {
        "service": "inferbench-control-plane",
        "version": snapshot.version,
        "protocol_version": snapshot.protocol_version,
        "transport": "http",
        "auth": {
            "header": "X-Cluster-Token",
            "bearer": True,
            "token_env": "INFERBENCH_TOKEN",
            "note": "Use your own personal token; the control plane resolves it to your display name for experiments, planning claims and leases.",
        },
        "actor_header": "X-Actor",
        "actor_values": ["human", "dsh_agent", "scheduler"],
        "skills_available": snapshot.skills_available,
        "agents_md_available": snapshot.agents_md_available,
        "skills_count": len(skills),
        "content_sha256": snapshot.content_sha256,
        "bundle_digest": snapshot.bundle_digest,
        "etag": snapshot.etag,
        "agents_md_sha256": snapshot.agents_md_sha256,
        "tool_contract_sha256": snapshot.tool_contract_sha256,
        "files_sha256": dict(snapshot.files_sha256),
        "skills": skills,
        "sync": {
            "bundle_endpoint": "/v1/agent/bundle",
            "conditional_header": "If-None-Match",
            "etag_header": "ETag",
            "version_headers": list(VERSION_HEADER_NAMES),
            "sync_script_relpath": SYNC_SCRIPT_RELPATH,
        },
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
            "Compare local manifest.json (version/protocol_version/content_sha256) against X-InferBench-* headers or /v1/agent/manifest.",
            "When mismatched, run inferbench skills sync or python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync.",
            "Call the Control Plane using /v1/agent/tool-contract or /openapi.json.",
        ],
    }


def _manifest(root: Path | None) -> dict[str, Any]:
    snapshot = _compute_snapshot(root, include_bundle=False)
    return _manifest_from_snapshot(snapshot)


def build_agent_router(*, auth_dependencies: list[Any], skills_dir: Path | str | None = None) -> Any:
    from fastapi import APIRouter, Header, HTTPException
    from fastapi.responses import JSONResponse, Response

    router = APIRouter(dependencies=auth_dependencies)

    @router.get("/v1/agent/manifest")
    def agent_manifest(
        if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    ) -> Any:
        root = _resolve_skills_root(skills_dir)
        snapshot = _compute_snapshot(root, include_bundle=False)
        headers = _snapshot_headers(snapshot)
        if _etag_matches(if_none_match, snapshot.etag, snapshot.bundle_digest, snapshot.content_sha256):
            return Response(status_code=304, headers=headers)
        return JSONResponse(content=_manifest_from_snapshot(snapshot), headers=headers)

    @router.get("/v1/agent/agents-md")
    def agent_agents_md() -> Any:
        root = _resolve_skills_root(skills_dir)
        agents_md = _resolve_agents_md(root)
        if agents_md is None:
            raise HTTPException(
                status_code=404,
                detail="AGENTS.md is not available on this Control Plane",
            )
        snapshot = _compute_snapshot(root, include_bundle=False)
        content = agents_md.read_text(encoding="utf-8")
        headers = _snapshot_headers(snapshot, include_etag=False)
        if snapshot.agents_md_sha256:
            headers["ETag"] = f'"{snapshot.agents_md_sha256[:24]}"'
        return JSONResponse(
            content={"available": True, "filename": "AGENTS.md", "content": content},
            headers=headers,
        )

    @router.get("/v1/agent/skills/{name}")
    def agent_skill(name: str) -> Any:
        root = _resolve_skills_root(skills_dir)
        if root is None:
            raise HTTPException(
                status_code=404,
                detail="Agent skills directory is not available on this Control Plane; set INFERBENCH_SKILLS_DIR",
            )
        skill_dir = _safe_skill_dir(root, name)
        if skill_dir is None:
            raise HTTPException(status_code=404, detail=f"Skill not found: {name}")
        snapshot = _compute_snapshot(root, include_bundle=False)
        headers = _snapshot_headers(snapshot, include_etag=False)
        skill_entry = next((item for item in snapshot.skills if item["name"] == name), None)
        if skill_entry and skill_entry.get("sha256"):
            headers["ETag"] = f'"{skill_entry["sha256"][:24]}"'
        return JSONResponse(content=_skill_payload(skill_dir), headers=headers)

    @router.get("/v1/agent/tool-contract")
    def agent_tool_contract() -> Any:
        path = Path(__file__).resolve().parents[1] / "dsh_skills" / "tool_contract.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=500, detail="tool_contract.json is unavailable") from exc
        root = _resolve_skills_root(skills_dir)
        snapshot = _compute_snapshot(root, include_bundle=False)
        headers = _snapshot_headers(snapshot, include_etag=False)
        if snapshot.tool_contract_sha256:
            headers["ETag"] = f'"{snapshot.tool_contract_sha256[:24]}"'
        return JSONResponse(content=payload, headers=headers)

    @router.get("/v1/agent/bundle")
    def agent_bundle(
        if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    ) -> Any:
        root = _resolve_skills_root(skills_dir)
        if root is None:
            raise HTTPException(
                status_code=404,
                detail="Agent skills directory is not available on this Control Plane; set INFERBENCH_SKILLS_DIR",
            )
        snapshot = _compute_snapshot(root, include_bundle=True)
        headers = _snapshot_headers(snapshot)
        if _etag_matches(if_none_match, snapshot.etag, snapshot.bundle_digest, snapshot.content_sha256):
            return Response(status_code=304, headers=headers)
        headers["Content-Disposition"] = f'attachment; filename="inferbench-agent-skills-{snapshot.version}.zip"'
        assert snapshot.bundle_bytes is not None
        return Response(
            content=snapshot.bundle_bytes,
            media_type="application/zip",
            headers=headers,
        )

    return router
