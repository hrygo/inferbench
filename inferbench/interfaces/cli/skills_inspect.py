"""Read-only inspection and version comparison for InferBench Agent Skills."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from inferbench.domain.versioning import compare_versions
from inferbench.interfaces.cli.client_env import load_client_env
from inferbench.interfaces.control_api.routes_agent import (
    compute_skills_bundle_digest,
    compute_skills_content_sha256,
    format_skills_etag,
)

SYNC_STATE_FILENAME = ".inferbench-skills-state.json"
DEFAULT_MANAGED_TOP_FILES = ("AGENTS.md", "tool_contract.json", "manifest.json")
_SKILL_PREFIX = "inferbench-"
_MANAGED_AGENTS_MARKERS = ("InferBench 运行时 Agent 指南", "/v1/agent/manifest")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def safe_read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def is_inferbench_source_repo(path: Path) -> bool:
    """Return True if ``path`` resides inside an InferBench source repository checkout."""
    cur = path.expanduser().resolve()
    for root in (cur, *cur.parents[:3]):
        if (
            (root / "pyproject.toml").is_file()
            and (root / "inferbench" / "__init__.py").is_file()
            and (root / ".agents" / "AGENTS.md").is_file()
        ):
            return True
    return False


def resolve_skills_dir(
    explicit: Path | str | None = None,
    *,
    env_file: Path | str | None = None,
) -> Path:
    """Resolve the active Agent Skills directory with deterministic precedence."""
    if explicit and str(explicit).strip():
        return Path(str(explicit).strip()).expanduser()
    env_val = str(os.environ.get("INFERBENCH_SKILLS_DIR") or "").strip()
    if env_val:
        return Path(env_val).expanduser()
    file_env = load_client_env(env_file)
    file_val = str(file_env.get("INFERBENCH_SKILLS_DIR") or "").strip()
    if file_val:
        return Path(file_val).expanduser()
    local_ws = Path.cwd() / ".agents" / "skills"
    if local_ws.is_dir() and not is_inferbench_source_repo(Path.cwd()):
        return local_ws
    return Path.home() / ".agents" / "skills"


def is_inferbench_managed_agents_md(
    path: Path,
    *,
    state: dict[str, Any] | None,
    manifest: dict[str, Any] | None,
) -> bool:
    if not path.is_file():
        return False
    managed_list = state.get("managed_agents_md_paths") if isinstance(state, dict) else None
    if isinstance(managed_list, list):
        resolved = str(path.resolve())
        if any(str(Path(item).expanduser().resolve()) == resolved for item in managed_list if item):
            return True
    manifest_files = manifest.get("files_sha256") if isinstance(manifest, dict) else None
    expected_hash = manifest_files.get("AGENTS.md") if isinstance(manifest_files, dict) else None
    if isinstance(expected_hash, str) and expected_hash:
        try:
            if sha256_file(path) == expected_hash:
                return True
        except OSError:
            pass
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return False
    return all(marker in head for marker in _MANAGED_AGENTS_MARKERS)


def workspace_agents_candidate(skills_root: Path) -> Path | None:
    if skills_root.name == "skills" and skills_root.parent.name == ".agents":
        ws_root = skills_root.parent.parent
        if not is_inferbench_source_repo(ws_root):
            return ws_root / "AGENTS.md"
    return None


def _iter_skill_files(skill_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(skill_dir).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
            continue
        files.append(path)
    return files


def _collect_managed_extra_agents_paths(
    skills_root: Path,
    *,
    agents_md_path: Path | str | None,
    state: dict[str, Any] | None,
    manifest: dict[str, Any] | None,
) -> list[Path]:
    seen: set[str] = {str((skills_root / "AGENTS.md").resolve())}
    extras: list[Path] = []

    def _add(candidate: Path) -> None:
        key = str(candidate.expanduser().resolve())
        if key not in seen:
            seen.add(key)
            extras.append(candidate.expanduser().resolve())

    managed_list = state.get("managed_agents_md_paths") if isinstance(state, dict) else None
    if isinstance(managed_list, list):
        for item in managed_list:
            if item:
                cand = Path(str(item))
                if not is_inferbench_source_repo(cand):
                    _add(cand)
    if agents_md_path is not None and str(agents_md_path).strip():
        cand = Path(str(agents_md_path).strip())
        if not is_inferbench_source_repo(cand):
            _add(cand)
    ws_cand = workspace_agents_candidate(skills_root)
    if ws_cand is not None and ws_cand.exists():
        if is_inferbench_managed_agents_md(ws_cand, state=state, manifest=manifest):
            _add(ws_cand)
    return extras


def inspect_local_skills(
    skills_dir: Path,
    *,
    agents_md_path: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect local InferBench skills directory, manifest, state, and on-disk hashes."""
    skills_root = skills_dir.expanduser().resolve()
    source_repo = is_inferbench_source_repo(skills_root)
    manifest = safe_read_json(skills_root / "manifest.json")
    state = safe_read_json(skills_root / SYNC_STATE_FILENAME)

    skill_names: list[str] = []
    has_symlink = False
    disk_files_sha256: dict[str, str] = {}
    drifted_agents_paths: list[str] = []

    if skills_root.is_dir():
        for top in DEFAULT_MANAGED_TOP_FILES:
            if (skills_root / top).is_symlink():
                has_symlink = True
        for entry in sorted(skills_root.glob(f"{_SKILL_PREFIX}*")):
            if entry.is_symlink():
                has_symlink = True
            if entry.is_dir() and (entry / "SKILL.md").is_file():
                skill_names.append(entry.name)
                for fpath in _iter_skill_files(entry):
                    disk_files_sha256[fpath.relative_to(skills_root).as_posix()] = sha256_file(fpath)

        contract_path = skills_root / "tool_contract.json"
        if contract_path.is_file():
            disk_files_sha256["tool_contract.json"] = sha256_file(contract_path)

        local_agents = skills_root / "AGENTS.md"
        if local_agents.is_file():
            disk_files_sha256["AGENTS.md"] = sha256_file(local_agents)
        else:
            fallback_candidates = [Path(agents_md_path).expanduser()] if agents_md_path else []
            ws_candidate = workspace_agents_candidate(skills_root)
            if ws_candidate is not None:
                fallback_candidates.append(ws_candidate)
            for candidate in fallback_candidates:
                if is_inferbench_managed_agents_md(candidate, state=state, manifest=manifest):
                    disk_files_sha256["AGENTS.md"] = sha256_file(candidate)
                    break

    disk_content_sha256 = compute_skills_content_sha256(disk_files_sha256) if disk_files_sha256 else ""
    installed = bool(skill_names)
    manifest_files_dict = (
        manifest["files_sha256"] if isinstance(manifest, dict) and isinstance(manifest.get("files_sha256"), dict) else {}
    )
    manifest_content = str(manifest.get("content_sha256") or "") if isinstance(manifest, dict) else ""
    if not manifest_content and manifest_files_dict:
        manifest_content = compute_skills_content_sha256(manifest_files_dict)

    missing_files: list[str] = []
    modified_files: list[str] = []
    if manifest_files_dict:
        for rel, expected in sorted(manifest_files_dict.items()):
            actual = disk_files_sha256.get(rel)
            if actual is None:
                missing_files.append(rel)
            elif actual != expected:
                modified_files.append(rel)
        expected_agents = manifest_files_dict.get("AGENTS.md")
        if isinstance(expected_agents, str) and expected_agents:
            for extra in _collect_managed_extra_agents_paths(
                skills_root, agents_md_path=agents_md_path, state=state, manifest=manifest
            ):
                try:
                    if not extra.is_file() or sha256_file(extra) != expected_agents:
                        drifted_agents_paths.append(str(extra))
                except OSError:
                    drifted_agents_paths.append(str(extra))

    local_modified = bool(missing_files or modified_files or drifted_agents_paths)
    version = str(manifest.get("version") or "") if isinstance(manifest, dict) else ""
    protocol_version = str(manifest.get("protocol_version") or "") if isinstance(manifest, dict) else ""
    bundle_digest = str(manifest.get("bundle_digest") or "") if isinstance(manifest, dict) else ""
    if not bundle_digest and version and protocol_version and manifest_content:
        bundle_digest = compute_skills_bundle_digest(
            version=version, protocol_version=protocol_version, content_sha256=manifest_content
        )
    etag = (
        str(state["etag"])
        if (isinstance(state, dict) and state.get("etag"))
        else (format_skills_etag(bundle_digest) if bundle_digest else "")
    )
    managed_mode = (
        "source_repo"
        if source_repo
        else ("symlinked_install" if has_symlink else ("managed" if installed else "not_installed"))
    )
    return {
        "skills_dir": str(skills_root),
        "installed": installed,
        "managed_mode": managed_mode,
        "is_source_repo": source_repo,
        "manifest_present": manifest is not None,
        "version": version or None,
        "protocol_version": protocol_version or None,
        "content_sha256": manifest_content or disk_content_sha256 or None,
        "disk_content_sha256": disk_content_sha256 or None,
        "bundle_digest": bundle_digest or None,
        "etag": etag or None,
        "skills": skill_names,
        "skill_count": len(skill_names),
        "local_modified": local_modified,
        "missing_files": missing_files,
        "modified_files": modified_files,
        "drifted_agents_md_paths": drifted_agents_paths,
        "files_sha256": dict(sorted(disk_files_sha256.items())),
        "state": state,
    }


def _safe_version_cmp(left: str, right: str) -> int:
    try:
        return compare_versions(left, right)
    except ValueError:
        return 0 if left == right else (-1 if left < right else 1)


def _skill_name_from_path(rel_path: str) -> str | None:
    return rel_path.split("/", 1)[0] if rel_path.startswith(_SKILL_PREFIX) else None


def _diff_file_maps(local_files: dict[str, str], remote_files: dict[str, str]) -> dict[str, Any]:
    added = sorted(k for k in remote_files if k not in local_files)
    removed = sorted(k for k in local_files if k not in remote_files)
    modified = sorted(k for k in remote_files if k in local_files and remote_files[k] != local_files[k])
    local_skills = {name for name in (_skill_name_from_path(p) for p in local_files) if name}
    remote_skills = {name for name in (_skill_name_from_path(p) for p in remote_files) if name}
    updated_skills = sorted(
        {
            name
            for name in (_skill_name_from_path(p) for p in (*added, *modified, *removed))
            if name and name in local_skills and name in remote_skills
        }
    )
    return {
        "added_files": added,
        "modified_files": modified,
        "removed_files": removed,
        "added_skills": sorted(remote_skills - local_skills),
        "updated_skills": updated_skills,
        "removed_skills": sorted(local_skills - remote_skills),
        "agents_md_changed": "AGENTS.md" in (*added, *modified, *removed),
        "tool_contract_changed": "tool_contract.json" in (*added, *modified, *removed),
    }


def compare_skills_versions(local_info: dict[str, Any], remote_manifest: dict[str, Any]) -> dict[str, Any]:
    """Compare local skills inspection snapshot against remote `/v1/agent/manifest`."""
    local_ver = str(local_info.get("version") or "")
    remote_ver = str(remote_manifest.get("version") or "")
    local_proto = str(local_info.get("protocol_version") or "")
    remote_proto = str(remote_manifest.get("protocol_version") or "")
    local_content = str(local_info.get("content_sha256") or "")
    remote_content = str(remote_manifest.get("content_sha256") or "")
    remote_files_raw = remote_manifest.get("files_sha256")
    remote_files = remote_files_raw if isinstance(remote_files_raw, dict) else {}
    legacy_remote = not remote_content and not remote_files
    if not remote_content and remote_files:
        remote_content = compute_skills_content_sha256(remote_files)
    local_files = local_info.get("files_sha256") if isinstance(local_info.get("files_sha256"), dict) else {}
    diff = _diff_file_maps(local_files, remote_files) if remote_files else _diff_file_maps({}, {})
    proto_major_l = local_proto.split(".", 1)[0] if local_proto else ""
    proto_major_r = remote_proto.split(".", 1)[0] if remote_proto else ""
    protocol_breaking = bool(proto_major_l and proto_major_r and proto_major_l != proto_major_r)
    local_modified = bool(local_info.get("local_modified"))

    if not local_info.get("installed"):
        status, direction = "not_installed", "install"
    elif not local_ver:
        if remote_content and local_info.get("disk_content_sha256") == remote_content and not local_modified:
            status, direction = "up_to_date", "none"
        else:
            status, direction = "version_unknown", "sync"
    else:
        cmp_val = _safe_version_cmp(local_ver, remote_ver) if remote_ver else 0
        if cmp_val < 0:
            status, direction = "upgrade_available", "upgrade"
        elif cmp_val > 0:
            status, direction = "downgrade_required", "downgrade"
        elif local_proto and remote_proto and local_proto != remote_proto:
            status, direction = "protocol_mismatch", "sync"
        elif (remote_content and local_content != remote_content) or local_modified:
            status, direction = "content_drift", "sync"
        else:
            status, direction = "up_to_date", "none"

    return {
        "status": status,
        "direction": direction,
        "up_to_date": status == "up_to_date",
        "action_hint": "up_to_date" if status == "up_to_date" else "run_sync",
        "previous_version": local_ver or None,
        "version": remote_ver or None,
        "local_protocol_version": local_proto or None,
        "protocol_version": remote_proto or None,
        "protocol_breaking": protocol_breaking,
        "previous_content_sha256": local_content or None,
        "content_sha256": remote_content or None,
        "bundle_digest": remote_manifest.get("bundle_digest"),
        "etag": remote_manifest.get("etag"),
        "remote_legacy_manifest": legacy_remote,
        "local_modified": local_modified,
        "drifted_agents_md_paths": list(local_info.get("drifted_agents_md_paths") or []),
        **diff,
    }


__all__ = [
    "DEFAULT_MANAGED_TOP_FILES",
    "SYNC_STATE_FILENAME",
    "compare_skills_versions",
    "inspect_local_skills",
    "is_inferbench_managed_agents_md",
    "is_inferbench_source_repo",
    "resolve_skills_dir",
    "safe_read_json",
    "sha256_bytes",
    "sha256_file",
    "workspace_agents_candidate",
]
