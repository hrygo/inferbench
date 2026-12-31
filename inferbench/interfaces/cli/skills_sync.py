"""Atomic synchronization engine for InferBench Agent Skills bundles."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import time
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.interfaces.cli.skills_inspect import (
    DEFAULT_MANAGED_TOP_FILES,
    SYNC_STATE_FILENAME,
    compare_skills_versions,
    inspect_local_skills,
    is_inferbench_managed_agents_md,
    is_inferbench_source_repo,
    resolve_skills_dir,
    safe_read_json,
    workspace_agents_candidate,
)
from inferbench.interfaces.control_api.routes_agent import (
    compute_skills_bundle_digest,
    compute_skills_content_sha256,
    format_skills_etag,
)

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

_SKILL_PREFIX = "inferbench-"
MAX_BUNDLE_FILES = 512
MAX_BUNDLE_FILE_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_TOTAL_BYTES = 32 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_SERVER_VERSION_HEADER_KEYS = (
    "x-inferbench-version",
    "x-inferbench-protocol-version",
    "x-inferbench-skills-digest",
    "x-inferbench-bundle-digest",
)


@contextlib.contextmanager
def _skills_sync_lock(skills_root: Path, timeout_sec: float = 30.0) -> Iterator[None]:
    """Acquire an exclusive cross-process lock adjacent to ``skills_root`` on POSIX."""
    if fcntl is None:
        yield
        return
    skills_root.parent.mkdir(parents=True, exist_ok=True)
    lock_path = skills_root.parent / f".{skills_root.name}.sync.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.1, timeout_sec)
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for Agent Skills sync lock: {lock_path}") from None
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _read_zip_member_bounded(archive: zipfile.ZipFile, info: zipfile.ZipInfo, total_so_far: int) -> bytes:
    """Stream-read a zip entry enforcing per-file and total uncompressed byte quotas."""
    chunks: list[bytes] = []
    entry_bytes = 0
    with archive.open(info, "r") as stream:
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            entry_bytes += len(chunk)
            if entry_bytes > MAX_BUNDLE_FILE_BYTES:
                raise ValueError(
                    f"Bundle exceeds safety limit: {info.filename} exceeds {MAX_BUNDLE_FILE_BYTES} bytes"
                )
            if total_so_far + entry_bytes > MAX_BUNDLE_TOTAL_BYTES:
                raise ValueError(
                    f"Bundle exceeds safety limit: total uncompressed size exceeds {MAX_BUNDLE_TOTAL_BYTES} bytes"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_and_verify_bundle(
    raw: bytes,
    staging_root: Path,
    *,
    expected_content_sha256: str | None = None,
) -> dict[str, Any]:
    """Safely extract zip into ``staging_root`` enforcing quotas and SHA-256 integrity."""
    extracted_hashes: dict[str, str] = {}
    synced_skills: set[str] = set()
    staged_top: list[str] = []
    manifest_data: dict[str, Any] | None = None
    staging_resolved = staging_root.resolve()
    file_count = 0
    total_bytes = 0

    with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Unsafe symlink in remote skills bundle: {info.filename}")
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe path in remote skills bundle: {info.filename}")
            file_count += 1
            if file_count > MAX_BUNDLE_FILES:
                raise ValueError(f"Bundle exceeds safety limit: more than {MAX_BUNDLE_FILES} files")
            posix = rel.as_posix()
            is_top = posix in DEFAULT_MANAGED_TOP_FILES
            if not is_top and (not rel.parts or not rel.parts[0].startswith(_SKILL_PREFIX)):
                continue
            dest = (staging_root / rel).resolve()
            if not dest.is_relative_to(staging_resolved):
                raise ValueError(f"Unsafe bundle target: {info.filename}")
            data = _read_zip_member_bounded(archive, info, total_bytes)
            total_bytes += len(data)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            if posix == "manifest.json":
                parsed = json.loads(data.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("Invalid manifest.json in remote skills bundle")
                manifest_data = parsed
                staged_top.append(posix)
            else:
                extracted_hashes[posix] = hashlib.sha256(data).hexdigest()
                if is_top:
                    staged_top.append(posix)
                else:
                    synced_skills.add(rel.parts[0])

    if manifest_data is not None:
        declared_files = manifest_data.get("files_sha256")
        if isinstance(declared_files, dict):
            for rel_name, expected in declared_files.items():
                actual = extracted_hashes.get(rel_name)
                if actual is None:
                    raise ValueError(f"Bundle integrity check failed: missing {rel_name}")
                if actual != expected:
                    raise ValueError(f"Bundle integrity check failed: sha256 mismatch for {rel_name}")
        declared_content = str(manifest_data.get("content_sha256") or "")
        if declared_content and compute_skills_content_sha256(extracted_hashes) != declared_content:
            raise ValueError("Bundle integrity check failed: content_sha256 mismatch")
        if expected_content_sha256 and declared_content and declared_content != expected_content_sha256:
            raise ValueError(
                "Bundle integrity check failed: bundle content_sha256 does not match remote manifest"
            )

    return {
        "manifest": manifest_data,
        "skills": sorted(synced_skills),
        "staged_top": sorted(set(staged_top)),
        "files_sha256": dict(sorted(extracted_hashes.items())),
        "content_sha256": compute_skills_content_sha256(extracted_hashes) if extracted_hashes else "",
    }


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _replace_file_atomic(src: Path, dst: Path) -> None:
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _resolve_extra_agents_targets(
    skills_root: Path,
    *,
    agents_md_path: Path | str | None,
    state: dict[str, Any] | None,
    manifest: dict[str, Any] | None,
) -> tuple[list[Path], list[str]]:
    targets: list[Path] = []
    warnings: list[str] = []
    if agents_md_path is not None and str(agents_md_path).strip():
        explicit = Path(str(agents_md_path).strip()).expanduser().resolve()
        if explicit != (skills_root / "AGENTS.md").resolve():
            if is_inferbench_source_repo(explicit):
                warnings.append(f"跳过源码仓库 AGENTS.md：{explicit}")
            else:
                targets.append(explicit)
        return targets, warnings

    ws_candidate = workspace_agents_candidate(skills_root)
    if ws_candidate is not None and ws_candidate.exists():
        if is_inferbench_managed_agents_md(ws_candidate, state=state, manifest=manifest):
            targets.append(ws_candidate.resolve())
        else:
            warnings.append(f"检测到非托管的工作区 AGENTS.md，未自动覆盖：{ws_candidate}")
    return targets, warnings


def _commit_staged_bundle(
    staging_root: Path,
    skills_root: Path,
    *,
    staged: dict[str, Any],
    extra_agents_targets: list[Path],
    state_payload: dict[str, Any],
) -> None:
    """Atomically swap staged files into ``skills_root`` with backup and rollback on error."""
    backup_root = Path(tempfile.mkdtemp(prefix=".inferbench-skills-backup-", dir=str(skills_root.parent)))
    rollback_actions: list[tuple[str, Path, Any]] = []
    extra_backups: list[tuple[Path, Path | None]] = []
    try:
        old_entries = [
            p
            for p in (*(skills_root / top for top in sorted(staged["staged_top"])), *sorted(skills_root.glob(f"{_SKILL_PREFIX}*")))
            if p.exists() or p.is_symlink()
        ]
        for entry in old_entries:
            if entry.is_symlink():
                rollback_actions.append(("restore_symlink", entry, os.readlink(entry)))
                entry.unlink()
            else:
                backup_target = backup_root / entry.name
                shutil.move(str(entry), str(backup_target))
                rollback_actions.append(("restore_move", entry, backup_target))

        for item_name in (*sorted(staged["staged_top"]), *sorted(staged["skills"])):
            dst = skills_root / item_name
            shutil.move(str(staging_root / item_name), str(dst))
            rollback_actions.append(("remove_new", dst, None))

        staged_agents = skills_root / "AGENTS.md"
        if staged_agents.is_file():
            for extra in extra_agents_targets:
                extra.parent.mkdir(parents=True, exist_ok=True)
                bak: Path | None = None
                if extra.is_symlink():
                    rollback_actions.append(("restore_symlink", extra, os.readlink(extra)))
                    extra.unlink()
                elif extra.exists():
                    bak = extra.parent / f".{extra.name}.ib-bak.{os.getpid()}"
                    shutil.copy2(extra, bak)
                extra_backups.append((extra, bak))
                _replace_file_atomic(staged_agents, extra)

        _write_json_atomic(skills_root / SYNC_STATE_FILENAME, state_payload)
    except Exception:
        for action, target, meta in reversed(rollback_actions):
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target, ignore_errors=True)
                elif target.exists() or target.is_symlink():
                    target.unlink()
                if action == "restore_move" and Path(meta).exists():
                    shutil.move(str(meta), str(target))
                elif action == "restore_symlink":
                    target.symlink_to(meta)
            except OSError:
                pass
        for extra, bak in extra_backups:
            if bak is not None and bak.is_file():
                try:
                    os.replace(bak, extra)
                except OSError:
                    pass
        raise
    finally:
        for _, bak in extra_backups:
            if bak is not None and bak.exists():
                try:
                    bak.unlink()
                except OSError:
                    pass
        shutil.rmtree(backup_root, ignore_errors=True)


def _extract_server_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: headers[k] for k in _SERVER_VERSION_HEADER_KEYS if headers.get(k)}


def _not_synced_response(
    skills_root: Path,
    local_info: dict[str, Any],
    comparison: dict[str, Any],
    *,
    action_hint: str,
    server_headers: dict[str, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    out = {
        "synced": False,
        "skills_dir": str(skills_root),
        "agents_md": str(skills_root / "AGENTS.md") if (skills_root / "AGENTS.md").is_file() else None,
        "skill_count": local_info["skill_count"],
        "skills": local_info["skills"],
        "synced_agents_md_paths": [],
        "reload_required": False,
        "reload_files": [],
        "warnings": [],
        **extra,
        **comparison,
        "action_hint": action_hint,
    }
    if server_headers:
        out["server_headers"] = server_headers
    return out


def _not_synced_304(
    skills_root: Path,
    local_info: dict[str, Any],
    etag: str | None,
    server_headers: dict[str, str],
) -> dict[str, Any]:
    return _not_synced_response(
        skills_root,
        local_info,
        {
            "up_to_date": True,
            "status": "up_to_date",
            "direction": "none",
            "previous_version": local_info["version"],
            "version": local_info["version"],
            "protocol_version": local_info["protocol_version"],
            "protocol_breaking": False,
            "previous_content_sha256": local_info["content_sha256"],
            "content_sha256": local_info["content_sha256"],
            "bundle_digest": local_info["bundle_digest"],
            "etag": etag or local_info.get("etag"),
            "added_skills": [],
            "updated_skills": [],
            "removed_skills": [],
        },
        action_hint="up_to_date",
        server_headers=server_headers,
        http_status=304,
    )


def _sync_unlocked(
    client: Any,
    skills_root: Path,
    *,
    force: bool,
    check_only: bool,
    dry_run: bool,
    allow_downgrade: bool,
    allow_source_repo: bool,
    agents_md_path: Path | str | None,
) -> dict[str, Any]:
    local_info = inspect_local_skills(skills_root, agents_md_path=agents_md_path)
    remote_manifest: dict[str, Any] | None = None
    remote_headers: dict[str, str] = {}
    comparison: dict[str, Any] | None = None

    if hasattr(client, "fetch_agent_manifest"):
        inm = (
            local_info.get("etag")
            if (not force and local_info["installed"] and not local_info["local_modified"] and local_info.get("etag"))
            else None
        )
        m_status, m_headers, m_body = client.fetch_agent_manifest(if_none_match=inm)
        remote_headers = m_headers or {}
        if m_status == 304:
            return _not_synced_304(
                skills_root, local_info, remote_headers.get("etag"), _extract_server_headers(remote_headers)
            )
        remote_manifest = m_body or {}
        comparison = compare_skills_versions(local_info, remote_manifest)
        srv_hdrs = _extract_server_headers(remote_headers)
        if comparison["up_to_date"] and not force:
            return _not_synced_response(skills_root, local_info, comparison, action_hint="up_to_date", server_headers=srv_hdrs)
        if check_only or dry_run:
            return _not_synced_response(
                skills_root,
                local_info,
                comparison,
                action_hint=comparison["action_hint"],
                server_headers=srv_hdrs,
                dry_run=dry_run,
                check_only=check_only,
            )
        if comparison["status"] == "downgrade_required" and not allow_downgrade:
            return _not_synced_response(
                skills_root,
                local_info,
                comparison,
                action_hint="blocked",
                server_headers=srv_hdrs,
                blocked=True,
                reason="downgrade_not_allowed",
            )

    if local_info["is_source_repo"] and not allow_source_repo:
        raise ValueError(f"Refusing to overwrite InferBench source repository skills: {skills_root}")

    if hasattr(client, "fetch_agent_bundle"):
        b_status, b_headers, raw = client.fetch_agent_bundle(if_none_match=None)
        remote_headers = {**remote_headers, **(b_headers or {})}
        if b_status == 304:
            return _not_synced_304(
                skills_root, local_info, remote_headers.get("etag"), _extract_server_headers(remote_headers)
            )
    else:
        raw = client.fetch_agent_bundle_bytes()

    skills_root.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix=".inferbench-skills-stage-", dir=str(skills_root.parent)))
    try:
        expected_content = str(remote_manifest.get("content_sha256") or "") if remote_manifest else None
        staged = _extract_and_verify_bundle(raw, staging_root, expected_content_sha256=expected_content or None)
        old_manifest = safe_read_json(skills_root / "manifest.json")
        extra_targets, warnings = _resolve_extra_agents_targets(
            skills_root, agents_md_path=agents_md_path, state=local_info.get("state"), manifest=old_manifest
        )
        bm = staged["manifest"] or {}
        final_version = str(bm.get("version") or (remote_manifest or {}).get("version") or "") or None
        final_proto = str(bm.get("protocol_version") or (remote_manifest or {}).get("protocol_version") or "") or None
        final_content = str(bm.get("content_sha256") or staged["content_sha256"] or "") or None
        final_digest = str(bm.get("bundle_digest") or (remote_manifest or {}).get("bundle_digest") or "")
        if not final_digest and final_version and final_proto and final_content:
            final_digest = compute_skills_bundle_digest(
                version=final_version, protocol_version=final_proto, content_sha256=final_content
            )
        final_etag = (
            remote_headers.get("etag")
            or (remote_manifest or {}).get("etag")
            or (format_skills_etag(final_digest) if final_digest else "")
            or None
        )
        srv_hdrs = _extract_server_headers(remote_headers)
        synced_agents = ([str(skills_root / "AGENTS.md")] if "AGENTS.md" in staged["staged_top"] else []) + [
            str(p) for p in extra_targets if "AGENTS.md" in staged["staged_top"]
        ]
        state_payload: dict[str, Any] = {
            "version": final_version,
            "protocol_version": final_proto,
            "content_sha256": final_content,
            "bundle_digest": final_digest or None,
            "etag": final_etag,
            "source_control_url": getattr(client, "base_url", None),
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "managed_agents_md_paths": synced_agents,
            "skills": staged["skills"],
        }
        if srv_hdrs:
            state_payload["server_headers"] = srv_hdrs
        _commit_staged_bundle(
            staging_root, skills_root, staged=staged, extra_agents_targets=extra_targets, state_payload=state_payload
        )
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    diff = (
        {
            k: comparison[k]
            for k in ("added_skills", "updated_skills", "removed_skills", "status", "direction", "protocol_breaking")
        }
        if comparison is not None
        else {
            "added_skills": sorted(set(staged["skills"]) - set(local_info["skills"])),
            "updated_skills": sorted(set(staged["skills"]) & set(local_info["skills"])),
            "removed_skills": sorted(set(local_info["skills"]) - set(staged["skills"])),
            "status": "synced",
            "direction": "install" if not local_info["installed"] else "sync",
            "protocol_breaking": False,
        }
    )
    reload_files = list(synced_agents)
    if "tool_contract.json" in staged["staged_top"]:
        reload_files.append(str(skills_root / "tool_contract.json"))
    reload_files.extend(str(skills_root / s / "SKILL.md") for s in (*diff["added_skills"], *diff["updated_skills"]))
    result: dict[str, Any] = {
        "synced": True,
        "up_to_date": True,
        "action_hint": "reload_skills",
        "skills_dir": str(skills_root),
        "agents_md": str(skills_root / "AGENTS.md") if "AGENTS.md" in staged["staged_top"] else None,
        "synced_agents_md_paths": synced_agents,
        "previous_version": local_info["version"],
        "version": final_version,
        "protocol_version": final_proto,
        "previous_content_sha256": local_info["content_sha256"],
        "content_sha256": final_content,
        "bundle_digest": final_digest or None,
        "etag": final_etag,
        "skill_count": len(staged["skills"]),
        "skills": staged["skills"],
        "reload_required": True,
        "reload_files": reload_files,
        "warnings": warnings,
        **diff,
    }
    if srv_hdrs:
        result["server_headers"] = srv_hdrs
    return result


def sync_remote_skills_bundle(
    client: Any,
    skills_dir: Path,
    *,
    force: bool = False,
    check_only: bool = False,
    dry_run: bool = False,
    allow_downgrade: bool = True,
    allow_source_repo: bool = False,
    agents_md_path: Path | str | None = None,
) -> dict[str, Any]:
    """Version-aware fetch, verify, and atomic sync of `/v1/agent/bundle`."""
    skills_root = skills_dir.expanduser().resolve()
    kwargs = {
        "force": force,
        "check_only": check_only,
        "dry_run": dry_run,
        "allow_downgrade": allow_downgrade,
        "allow_source_repo": allow_source_repo,
        "agents_md_path": agents_md_path,
    }
    if check_only or dry_run:
        return _sync_unlocked(client, skills_root, **kwargs)
    if not allow_source_repo and is_inferbench_source_repo(skills_root):
        raise ValueError(f"Refusing to overwrite InferBench source repository skills: {skills_root}")
    with _skills_sync_lock(skills_root):
        return _sync_unlocked(client, skills_root, **kwargs)


__all__ = [
    "DEFAULT_MANAGED_TOP_FILES",
    "MAX_BUNDLE_FILES",
    "MAX_BUNDLE_FILE_BYTES",
    "MAX_BUNDLE_TOTAL_BYTES",
    "SYNC_STATE_FILENAME",
    "compare_skills_versions",
    "inspect_local_skills",
    "is_inferbench_source_repo",
    "resolve_skills_dir",
    "sync_remote_skills_bundle",
]
