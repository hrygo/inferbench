#!/usr/bin/env python3
"""Standalone zero-CLI Agent Skills version check and atomic sync helper.

Pure Python 3 standard library (compatible with Python 3.8+). Credentials are
read strictly from environment variables or client.env files; never via CLI flags.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

SYNC_STATE_FILENAME = ".inferbench-skills-state.json"
MANAGED_TOP_FILES = ("AGENTS.md", "tool_contract.json", "manifest.json")
SKILL_PREFIX = "inferbench-"
MANAGED_AGENTS_MARKERS = ("InferBench 运行时 Agent 指南", "/v1/agent/manifest")
DEFAULT_SYS_ENV = Path("/etc/inferbench/dsh-client.env")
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
_SEMVER_RE = re.compile(
    r"^[vV]?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


class _HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _content_sha256(files_sha256: Dict[str, str]) -> str:
    norm = {str(k): str(files_sha256[k]) for k in sorted(files_sha256)}
    return _sha256_bytes(json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))


def _bundle_digest(version: str, protocol_version: str, content_sha256: str) -> str:
    payload = {"version": str(version), "protocol_version": str(protocol_version), "content_sha256": str(content_sha256)}
    return _sha256_bytes(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))


def _safe_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _parse_env_file(path: Path) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    try:
        if not path.is_file():
            return parsed
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                parsed[key] = val
    except OSError:
        return parsed
    return parsed


def _load_env(env_file: Optional[str]) -> Dict[str, str]:
    sys_override = os.environ.get("INFERBENCH_SYSTEM_ENV_FILE", "").strip()
    sys_path = Path(sys_override).expanduser() if sys_override else DEFAULT_SYS_ENV
    user_path = Path.home() / ".config" / "inferbench" / "client.env"
    explicit = str(env_file or "").strip() or os.environ.get("INFERBENCH_ENV_FILE", "").strip()
    if explicit:
        exp_path = Path(explicit).expanduser()
        if exp_path == user_path:
            merged = _parse_env_file(sys_path)
            merged.update(_parse_env_file(user_path))
            return merged
        return _parse_env_file(exp_path)
    merged = _parse_env_file(sys_path)
    if user_path.is_file():
        merged.update(_parse_env_file(user_path))
    return merged


def _is_source_repo(path: Path) -> bool:
    cur = path.expanduser().resolve()
    for root in (cur, *cur.parents[:3]):
        if (root / "pyproject.toml").is_file() and (root / "inferbench" / "__init__.py").is_file() and (root / ".agents" / "AGENTS.md").is_file():
            return True
    return False


def _resolve_skills_dir(explicit: str, file_env: Dict[str, str]) -> Path:
    if explicit.strip():
        return Path(explicit.strip()).expanduser()
    env_val = str(os.environ.get("INFERBENCH_SKILLS_DIR") or file_env.get("INFERBENCH_SKILLS_DIR") or "").strip()
    if env_val:
        return Path(env_val).expanduser()
    script_parent = Path(__file__).resolve().parents[2]
    if (script_parent / "inferbench-onboarding" / "SKILL.md").is_file():
        return script_parent
    local_ws = Path.cwd() / ".agents" / "skills"
    if local_ws.is_dir() and not _is_source_repo(Path.cwd()):
        return local_ws
    return Path.home() / ".agents" / "skills"


def _parse_semver(raw: str) -> Optional[Tuple[Tuple[int, int, int], Tuple[str, ...]]]:
    match = _SEMVER_RE.fullmatch(str(raw or "").strip())
    if match is None:
        return None
    pre = tuple(match.group("pre").split(".")) if match.group("pre") else ()
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch"))), pre


def _compare_versions(left: str, right: str) -> int:
    pa, pb = _parse_semver(left), _parse_semver(right)
    if pa is None or pb is None:
        return 0 if left == right else (-1 if left < right else 1)
    if pa[0] != pb[0]:
        return -1 if pa[0] < pb[0] else 1
    if not pa[1] and not pb[1]:
        return 0
    if not pa[1]:
        return 1
    if not pb[1]:
        return -1
    for idx in range(min(len(pa[1]), len(pb[1]))):
        la, rb = pa[1][idx], pb[1][idx]
        if la == rb:
            continue
        la_n, rb_n = la.isdigit(), rb.isdigit()
        if la_n and rb_n:
            return -1 if int(la) < int(rb) else 1
        if la_n != rb_n:
            return -1 if la_n else 1
        return -1 if la < rb else 1
    return 0 if len(pa[1]) == len(pb[1]) else (-1 if len(pa[1]) < len(pb[1]) else 1)


def _is_managed_agents_md(path: Path, state: Optional[Dict[str, Any]], manifest: Optional[Dict[str, Any]]) -> bool:
    if not path.is_file():
        return False
    if isinstance(state, dict) and isinstance(state.get("managed_agents_md_paths"), list):
        resolved = str(path.resolve())
        if any(str(Path(item).expanduser().resolve()) == resolved for item in state["managed_agents_md_paths"] if item):
            return True
    expected = manifest.get("files_sha256", {}).get("AGENTS.md") if isinstance(manifest, dict) and isinstance(manifest.get("files_sha256"), dict) else None
    if isinstance(expected, str) and expected:
        try:
            if _sha256_file(path) == expected:
                return True
        except OSError:
            pass
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return False
    return all(marker in head for marker in MANAGED_AGENTS_MARKERS)


def _ws_agents_candidate(skills_root: Path) -> Optional[Path]:
    if skills_root.name == "skills" and skills_root.parent.name == ".agents":
        ws_root = skills_root.parent.parent
        if not _is_source_repo(ws_root):
            return ws_root / "AGENTS.md"
    return None


def _collect_managed_extras(root: Path, agents_md_path: Optional[str], state: Optional[Dict[str, Any]], manifest: Optional[Dict[str, Any]]) -> List[Path]:
    seen = {str((root / "AGENTS.md").resolve())}
    extras: List[Path] = []

    def _add(cand: Path) -> None:
        resolved = cand.expanduser().resolve()
        if str(resolved) not in seen and not _is_source_repo(resolved):
            seen.add(str(resolved))
            extras.append(resolved)

    if isinstance(state, dict) and isinstance(state.get("managed_agents_md_paths"), list):
        for item in state["managed_agents_md_paths"]:
            if item:
                _add(Path(str(item)))
    if agents_md_path and agents_md_path.strip():
        _add(Path(agents_md_path.strip()))
    ws_cand = _ws_agents_candidate(root)
    if ws_cand is not None and ws_cand.exists() and _is_managed_agents_md(ws_cand, state, manifest):
        _add(ws_cand)
    return extras


def _iter_skill_files(skill_dir: Path) -> List[Path]:
    return [
        p for p in sorted(skill_dir.rglob("*"))
        if p.is_file() and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(skill_dir).parts)
    ]


def inspect_local(skills_dir: Path, agents_md_path: Optional[str] = None) -> Dict[str, Any]:
    root = skills_dir.expanduser().resolve()
    source_repo = _is_source_repo(root)
    manifest = _safe_json(root / "manifest.json")
    state = _safe_json(root / SYNC_STATE_FILENAME)
    skill_names: List[str] = []
    has_symlink = False
    disk_hashes: Dict[str, str] = {}
    drifted_agents: List[str] = []
    if root.is_dir():
        has_symlink = any((root / top).is_symlink() for top in MANAGED_TOP_FILES)
        for entry in sorted(root.glob(f"{SKILL_PREFIX}*")):
            if entry.is_symlink():
                has_symlink = True
            if entry.is_dir() and (entry / "SKILL.md").is_file():
                skill_names.append(entry.name)
                for fp in _iter_skill_files(entry):
                    disk_hashes[fp.relative_to(root).as_posix()] = _sha256_file(fp)
        if (root / "tool_contract.json").is_file():
            disk_hashes["tool_contract.json"] = _sha256_file(root / "tool_contract.json")
        if (root / "AGENTS.md").is_file():
            disk_hashes["AGENTS.md"] = _sha256_file(root / "AGENTS.md")
        else:
            candidates = [Path(agents_md_path).expanduser()] if agents_md_path else []
            ws_cand = _ws_agents_candidate(root)
            if ws_cand is not None:
                candidates.append(ws_cand)
            for cand in candidates:
                if _is_managed_agents_md(cand, state, manifest):
                    disk_hashes["AGENTS.md"] = _sha256_file(cand)
                    break

    disk_content = _content_sha256(disk_hashes) if disk_hashes else ""
    m_files = manifest.get("files_sha256") if isinstance(manifest, dict) and isinstance(manifest.get("files_sha256"), dict) else {}
    m_content = str(manifest.get("content_sha256") or "") if isinstance(manifest, dict) else ""
    if not m_content and m_files:
        m_content = _content_sha256(m_files)
    missing = sorted(k for k in m_files if k not in disk_hashes)
    modified = sorted(k for k in m_files if k in disk_hashes and disk_hashes[k] != m_files[k])
    expected_agents = m_files.get("AGENTS.md") if m_files else None
    if isinstance(expected_agents, str) and expected_agents:
        for extra in _collect_managed_extras(root, agents_md_path, state, manifest):
            try:
                if not extra.is_file() or _sha256_file(extra) != expected_agents:
                    drifted_agents.append(str(extra))
            except OSError:
                drifted_agents.append(str(extra))

    version = str(manifest.get("version") or "") if isinstance(manifest, dict) else ""
    proto = str(manifest.get("protocol_version") or "") if isinstance(manifest, dict) else ""
    b_digest = str(manifest.get("bundle_digest") or "") if isinstance(manifest, dict) else ""
    if not b_digest and version and proto and m_content:
        b_digest = _bundle_digest(version, proto, m_content)
    etag = str(state["etag"]) if (isinstance(state, dict) and state.get("etag")) else (f'"{b_digest[:24]}"' if b_digest else "")
    managed_mode = "source_repo" if source_repo else ("symlinked_install" if has_symlink else ("managed" if skill_names else "not_installed"))
    return {
        "skills_dir": str(root), "installed": bool(skill_names), "managed_mode": managed_mode,
        "is_source_repo": source_repo, "manifest_present": manifest is not None,
        "version": version or None, "protocol_version": proto or None,
        "content_sha256": m_content or disk_content or None, "disk_content_sha256": disk_content or None,
        "bundle_digest": b_digest or None, "etag": etag or None, "skills": skill_names,
        "skill_count": len(skill_names), "local_modified": bool(missing or modified or drifted_agents),
        "missing_files": missing, "modified_files": modified, "drifted_agents_md_paths": drifted_agents,
        "files_sha256": dict(sorted(disk_hashes.items())), "state": state,
    }


def _skill_of(rel: str) -> Optional[str]:
    return rel.split("/", 1)[0] if rel.startswith(SKILL_PREFIX) else None


def compare_versions(local_info: Dict[str, Any], remote: Dict[str, Any]) -> Dict[str, Any]:
    l_ver, r_ver = str(local_info.get("version") or ""), str(remote.get("version") or "")
    l_pro, r_pro = str(local_info.get("protocol_version") or ""), str(remote.get("protocol_version") or "")
    l_cnt, r_cnt = str(local_info.get("content_sha256") or ""), str(remote.get("content_sha256") or "")
    r_files = remote.get("files_sha256") if isinstance(remote.get("files_sha256"), dict) else {}
    legacy_remote = not r_cnt and not r_files
    if not r_cnt and r_files:
        r_cnt = _content_sha256(r_files)
    l_files = local_info.get("files_sha256") if isinstance(local_info.get("files_sha256"), dict) else {}
    added = sorted(k for k in r_files if k not in l_files) if r_files else []
    removed = sorted(k for k in l_files if k not in r_files) if r_files else []
    modified = sorted(k for k in r_files if k in l_files and r_files[k] != l_files[k]) if r_files else []
    l_sk = {s for s in (_skill_of(p) for p in l_files) if s} if r_files else set()
    r_sk = {s for s in (_skill_of(p) for p in r_files) if s} if r_files else set()
    proto_break = bool(l_pro and r_pro and l_pro.split(".", 1)[0] != r_pro.split(".", 1)[0])
    local_mod = bool(local_info.get("local_modified"))
    if not local_info.get("installed"):
        status, direction = "not_installed", "install"
    elif not l_ver:
        status, direction = ("up_to_date", "none") if (r_cnt and local_info.get("disk_content_sha256") == r_cnt and not local_mod) else ("version_unknown", "sync")
    else:
        cmp_v = _compare_versions(l_ver, r_ver) if r_ver else 0
        if cmp_v < 0:
            status, direction = "upgrade_available", "upgrade"
        elif cmp_v > 0:
            status, direction = "downgrade_required", "downgrade"
        elif l_pro and r_pro and l_pro != r_pro:
            status, direction = "protocol_mismatch", "sync"
        elif (r_cnt and l_cnt != r_cnt) or local_mod:
            status, direction = "content_drift", "sync"
        else:
            status, direction = "up_to_date", "none"
    return {
        "status": status, "direction": direction, "up_to_date": status == "up_to_date",
        "action_hint": "up_to_date" if status == "up_to_date" else "run_sync",
        "previous_version": l_ver or None, "version": r_ver or None,
        "local_protocol_version": l_pro or None, "protocol_version": r_pro or None,
        "protocol_breaking": proto_break, "previous_content_sha256": l_cnt or None,
        "content_sha256": r_cnt or None, "bundle_digest": remote.get("bundle_digest"),
        "etag": remote.get("etag"), "remote_legacy_manifest": legacy_remote, "local_modified": local_mod,
        "drifted_agents_md_paths": list(local_info.get("drifted_agents_md_paths") or []),
        "added_files": added, "modified_files": modified, "removed_files": removed,
        "added_skills": sorted(r_sk - l_sk),
        "updated_skills": sorted({s for s in (_skill_of(p) for p in (*added, *modified, *removed)) if s and s in l_sk and s in r_sk}),
        "removed_skills": sorted(l_sk - r_sk),
        "agents_md_changed": "AGENTS.md" in (*added, *modified, *removed),
        "tool_contract_changed": "tool_contract.json" in (*added, *modified, *removed),
    }


@contextlib.contextmanager
def _sync_lock(skills_root: Path, timeout_sec: float = 30.0) -> Iterator[None]:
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


def _http_get(base_url: str, path: str, token: str, *, accept: str, timeout: float, if_none_match: Optional[str] = None) -> Tuple[int, Dict[str, str], bytes]:
    headers = {"Accept": accept, "X-Actor": "dsh_agent"}
    if token:
        headers["X-Cluster-Token"] = token
    if if_none_match:
        headers["If-None-Match"] = if_none_match
    req = urllib.request.Request(f"{base_url}{path}", headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:  # noqa: S310
            return int(getattr(resp, "status", 200)), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        if int(exc.code) == 304:
            return 304, ({k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}), b""
        raise _HttpStatusError(int(exc.code), exc.read().decode("utf-8", errors="replace")) from exc
    except OSError as exc:
        raise _HttpStatusError(0, str(exc)) from exc


def _read_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, total_so_far: int) -> bytes:
    chunks: List[bytes] = []
    entry_bytes = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            entry_bytes += len(chunk)
            if entry_bytes > MAX_BUNDLE_FILE_BYTES:
                raise ValueError(f"Bundle exceeds safety limit: {info.filename} exceeds {MAX_BUNDLE_FILE_BYTES} bytes")
            if total_so_far + entry_bytes > MAX_BUNDLE_TOTAL_BYTES:
                raise ValueError(f"Bundle exceeds safety limit: total uncompressed size exceeds {MAX_BUNDLE_TOTAL_BYTES} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_and_verify(raw: bytes, staging: Path, expected_content: Optional[str]) -> Dict[str, Any]:
    hashes: Dict[str, str] = {}
    skills = set()
    staged_top: List[str] = []
    manifest: Optional[Dict[str, Any]] = None
    staging_res = str(staging.resolve()) + os.sep
    file_count = total_bytes = 0
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        for info in zf.infolist():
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
            is_top = posix in MANAGED_TOP_FILES
            if not is_top and (not rel.parts or not rel.parts[0].startswith(SKILL_PREFIX)):
                continue
            dest = (staging / rel).resolve()
            if not str(dest).startswith(staging_res):
                raise ValueError(f"Unsafe bundle target: {info.filename}")
            data = _read_bounded(zf, info, total_bytes)
            total_bytes += len(data)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            if posix == "manifest.json":
                parsed = json.loads(data.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("Invalid manifest.json in remote skills bundle")
                manifest = parsed
                staged_top.append(posix)
            else:
                hashes[posix] = _sha256_bytes(data)
                staged_top.append(posix) if is_top else skills.add(rel.parts[0])
    if manifest is not None:
        decl_files = manifest.get("files_sha256")
        if isinstance(decl_files, dict):
            for k, exp in decl_files.items():
                if hashes.get(k) is None:
                    raise ValueError(f"Bundle integrity check failed: missing {k}")
                if hashes[k] != exp:
                    raise ValueError(f"Bundle integrity check failed: sha256 mismatch for {k}")
        decl_cnt = str(manifest.get("content_sha256") or "")
        if decl_cnt and _content_sha256(hashes) != decl_cnt:
            raise ValueError("Bundle integrity check failed: content_sha256 mismatch")
        if expected_content and decl_cnt and decl_cnt != expected_content:
            raise ValueError("Bundle integrity check failed: bundle content_sha256 does not match remote manifest")
    return {"manifest": manifest, "skills": sorted(skills), "staged_top": sorted(set(staged_top)), "content_sha256": _content_sha256(hashes) if hashes else ""}


def _commit(staging: Path, root: Path, staged: Dict[str, Any], extra_targets: List[Path], state_payload: Dict[str, Any]) -> None:
    backup = Path(tempfile.mkdtemp(prefix=".inferbench-skills-backup-", dir=str(root.parent)))
    rollback: List[Tuple[str, Path, Any]] = []
    extra_baks: List[Tuple[Path, Optional[Path]]] = []
    try:
        old_entries = [p for p in (*(root / top for top in sorted(staged["staged_top"])), *sorted(root.glob(f"{SKILL_PREFIX}*"))) if p.exists() or p.is_symlink()]
        for entry in old_entries:
            if entry.is_symlink():
                rollback.append(("symlink", entry, os.readlink(entry)))
                entry.unlink()
            else:
                bt = backup / entry.name
                shutil.move(str(entry), str(bt))
                rollback.append(("move", entry, bt))
        for item in (*sorted(staged["staged_top"]), *sorted(staged["skills"])):
            dst = root / item
            shutil.move(str(staging / item), str(dst))
            rollback.append(("remove", dst, None))
        staged_agents = root / "AGENTS.md"
        if staged_agents.is_file():
            for extra in extra_targets:
                extra.parent.mkdir(parents=True, exist_ok=True)
                bak: Optional[Path] = None
                if extra.is_symlink():
                    rollback.append(("symlink", extra, os.readlink(extra)))
                    extra.unlink()
                elif extra.exists():
                    bak = extra.parent / f".{extra.name}.ib-bak.{os.getpid()}"
                    shutil.copy2(extra, bak)
                extra_baks.append((extra, bak))
                tmp = extra.parent / f".{extra.name}.tmp.{os.getpid()}"
                shutil.copy2(staged_agents, tmp)
                os.replace(tmp, extra)
        state_tmp = root / f".{SYNC_STATE_FILENAME}.tmp.{os.getpid()}"
        state_tmp.write_text(json.dumps(state_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(state_tmp, root / SYNC_STATE_FILENAME)
    except Exception:
        for action, target, meta in reversed(rollback):
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target, ignore_errors=True)
                elif target.exists() or target.is_symlink():
                    target.unlink()
                if action == "move" and Path(meta).exists():
                    shutil.move(str(meta), str(target))
                elif action == "symlink":
                    target.symlink_to(meta)
            except OSError:
                pass
        for extra, bak in extra_baks:
            if bak is not None and bak.is_file():
                try:
                    os.replace(bak, extra)
                except OSError:
                    pass
        raise
    finally:
        for _, bak in extra_baks:
            if bak is not None and bak.exists():
                try:
                    bak.unlink()
                except OSError:
                    pass
        shutil.rmtree(backup, ignore_errors=True)


def _emit(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _offline_skip(reason: str) -> int:
    _emit({"synced": False, "skipped": True, "up_to_date": False, "status": "offline_or_unreachable", "action_hint": "continue_offline", "reason": reason})
    return 0


def _server_hdrs(hdrs: Dict[str, str]) -> Dict[str, str]:
    return {k: hdrs[k] for k in _SERVER_VERSION_HEADER_KEYS if hdrs.get(k)}


def _sync_locked(args: argparse.Namespace, skills_dir: Path, base_url: str, token: str) -> int:
    local_info = inspect_local(skills_dir, args.agents_md_path or None)
    inm = local_info.get("etag") if (local_info["installed"] and not local_info["local_modified"] and not args.force and local_info.get("etag")) else None
    m_status, m_hdrs, m_raw = _http_get(base_url, "/v1/agent/manifest", token, accept="application/json", timeout=args.timeout, if_none_match=inm)
    srv_hdrs = _server_hdrs(m_hdrs)
    if m_status == 304:
        out: Dict[str, Any] = {"synced": False, "up_to_date": True, "status": "up_to_date", "direction": "none", "action_hint": "up_to_date", "http_status": 304, "skills_dir": local_info["skills_dir"], "etag": m_hdrs.get("etag") or local_info.get("etag"), "reload_required": False, "reload_files": [], "warnings": []}
        if srv_hdrs:
            out["server_headers"] = srv_hdrs
        _emit(out)
        return 0
    remote = json.loads(m_raw.decode("utf-8", errors="replace")) if m_raw.strip() else {}
    cmp = compare_versions(local_info, remote)
    if cmp["up_to_date"] and not args.force:
        out = {"synced": False, "skills_dir": local_info["skills_dir"], "reload_required": False, "reload_files": [], "warnings": [], **cmp}
        if srv_hdrs:
            out["server_headers"] = srv_hdrs
        _emit(out)
        return 0
    if args.check_only or args.dry_run:
        out = {"synced": False, "check_only": args.check_only, "dry_run": args.dry_run, "skills_dir": local_info["skills_dir"], "reload_required": False, "reload_files": [], "warnings": [], **cmp}
        if srv_hdrs:
            out["server_headers"] = srv_hdrs
        _emit(out)
        return 0
    if cmp["status"] == "downgrade_required" and args.no_downgrade:
        out = {"synced": False, "blocked": True, "reason": "downgrade_not_allowed", "skills_dir": local_info["skills_dir"], "reload_required": False, "reload_files": [], "warnings": [], **cmp, "action_hint": "blocked"}
        if srv_hdrs:
            out["server_headers"] = srv_hdrs
        _emit(out)
        return 2
    if local_info["is_source_repo"] and not args.allow_source_repo:
        print(f"Refusing to overwrite InferBench source repository skills: {local_info['skills_dir']}", file=sys.stderr)
        return 2

    b_status, b_hdrs, b_raw = _http_get(base_url, "/v1/agent/bundle", token, accept="application/zip", timeout=args.timeout)
    srv_hdrs = _server_hdrs({**m_hdrs, **b_hdrs})
    if b_status == 304:
        out = {"synced": False, "up_to_date": True, "status": "up_to_date", "direction": "none", "action_hint": "up_to_date", "http_status": 304, "skills_dir": local_info["skills_dir"], "etag": b_hdrs.get("etag") or local_info.get("etag"), "reload_required": False, "reload_files": [], "warnings": []}
        if srv_hdrs:
            out["server_headers"] = srv_hdrs
        _emit(out)
        return 0

    root = Path(local_info["skills_dir"])
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".inferbench-skills-stage-", dir=str(root.parent)))
    try:
        staged = _extract_and_verify(b_raw, staging, str(remote.get("content_sha256") or "") or None)
        extra_targets: List[Path] = []
        warnings: List[str] = []
        old_manifest = _safe_json(root / "manifest.json")
        if args.agents_md_path.strip():
            exp = Path(args.agents_md_path.strip()).expanduser().resolve()
            if exp != (root / "AGENTS.md").resolve():
                warnings.append(f"跳过源码仓库 AGENTS.md：{exp}") if _is_source_repo(exp) else extra_targets.append(exp)
        else:
            ws_cand = _ws_agents_candidate(root)
            if ws_cand is not None and ws_cand.exists():
                extra_targets.append(ws_cand.resolve()) if _is_managed_agents_md(ws_cand, local_info.get("state"), old_manifest) else warnings.append(f"检测到非托管的工作区 AGENTS.md，未自动覆盖：{ws_cand}")
        bm = staged["manifest"] or {}
        final_ver = str(bm.get("version") or remote.get("version") or "") or None
        final_pro = str(bm.get("protocol_version") or remote.get("protocol_version") or "") or None
        final_cnt = str(bm.get("content_sha256") or staged["content_sha256"] or "") or None
        final_dig = str(bm.get("bundle_digest") or remote.get("bundle_digest") or "") or (_bundle_digest(final_ver, final_pro, final_cnt) if (final_ver and final_pro and final_cnt) else None)
        final_etag = b_hdrs.get("etag") or m_hdrs.get("etag") or remote.get("etag") or (f'"{final_dig[:24]}"' if final_dig else None)
        synced_agents = ([str(root / "AGENTS.md")] if "AGENTS.md" in staged["staged_top"] else []) + [str(p) for p in extra_targets if "AGENTS.md" in staged["staged_top"]]
        state_payload: Dict[str, Any] = {"version": final_ver, "protocol_version": final_pro, "content_sha256": final_cnt, "bundle_digest": final_dig, "etag": final_etag, "source_control_url": base_url, "synced_at": datetime.now(timezone.utc).isoformat(), "managed_agents_md_paths": synced_agents, "skills": staged["skills"]}
        if srv_hdrs:
            state_payload["server_headers"] = srv_hdrs
        _commit(staging, root, staged, extra_targets, state_payload)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    reload_files = list(synced_agents) + ([str(root / "tool_contract.json")] if "tool_contract.json" in staged["staged_top"] else []) + [str(root / s / "SKILL.md") for s in (*cmp["added_skills"], *cmp["updated_skills"])]
    out = {"synced": True, "up_to_date": True, "action_hint": "reload_skills", "skills_dir": str(root), "agents_md": str(root / "AGENTS.md") if "AGENTS.md" in staged["staged_top"] else None, "synced_agents_md_paths": synced_agents, "previous_version": local_info["version"], "version": final_ver, "protocol_version": final_pro, "previous_content_sha256": local_info["content_sha256"], "content_sha256": final_cnt, "bundle_digest": final_dig, "etag": final_etag, "skill_count": len(staged["skills"]), "skills": staged["skills"], "status": cmp["status"], "direction": cmp["direction"], "protocol_breaking": cmp["protocol_breaking"], "added_skills": cmp["added_skills"], "updated_skills": cmp["updated_skills"], "removed_skills": cmp["removed_skills"], "reload_required": True, "reload_files": reload_files, "warnings": warnings}
    if srv_hdrs:
        out["server_headers"] = srv_hdrs
    _emit(out)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Version-aware Agent Skills sync helper (zero CLI, stdlib only)")
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ("status", "sync"):
        p = sub.add_parser(cmd)
        p.add_argument("--skills-dir", default="")
        p.add_argument("--agents-md-path", default="")
        p.add_argument("--control-url", default="")
        p.add_argument("--env-file", default="")
        p.add_argument("--timeout", type=float, default=15.0)
        if cmd == "status":
            p.add_argument("--offline", action="store_true")
            p.add_argument("--exit-code", action="store_true")
        else:
            p.add_argument("--check-only", action="store_true")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--force", action="store_true")
            p.add_argument("--no-downgrade", action="store_true")
            p.add_argument("--allow-source-repo", action="store_true")
            p.add_argument("--best-effort", action="store_true")
    args = parser.parse_args(argv)
    file_env = _load_env(args.env_file or None)
    skills_dir = _resolve_skills_dir(args.skills_dir, file_env)
    if args.command == "status" and args.offline:
        _emit({"mode": "offline", "local": inspect_local(skills_dir, args.agents_md_path or None)})
        return 0

    base_url = (args.control_url or os.environ.get("INFERBENCH_CONTROL_URL") or file_env.get("INFERBENCH_CONTROL_URL") or "").strip().rstrip("/")
    token = (os.environ.get("INFERBENCH_TOKEN") or file_env.get("INFERBENCH_TOKEN") or os.environ.get("INFERBENCH_CLUSTER_TOKEN") or "").strip()
    best_effort = bool(getattr(args, "best_effort", False))
    if not base_url:
        return _offline_skip("INFERBENCH_CONTROL_URL or --control-url is required") if best_effort else (print("INFERBENCH_CONTROL_URL or --control-url is required", file=sys.stderr) or 2)

    try:
        if args.command == "status":
            local_info = inspect_local(skills_dir, args.agents_md_path or None)
            inm = local_info.get("etag") if (local_info["installed"] and not local_info["local_modified"] and local_info.get("etag")) else None
            m_status, m_hdrs, m_raw = _http_get(base_url, "/v1/agent/manifest", token, accept="application/json", timeout=args.timeout, if_none_match=inm)
            if m_status == 304:
                _emit({"mode": "online", "status": "up_to_date", "up_to_date": True, "action_hint": "up_to_date", "http_status": 304, "local": local_info, "etag": m_hdrs.get("etag") or local_info.get("etag")})
                return 0
            remote = json.loads(m_raw.decode("utf-8", errors="replace")) if m_raw.strip() else {}
            cmp = compare_versions(local_info, remote)
            _emit({"mode": "online", "http_status": m_status, "local": local_info, "remote": {"version": remote.get("version"), "protocol_version": remote.get("protocol_version"), "content_sha256": remote.get("content_sha256"), "bundle_digest": remote.get("bundle_digest"), "etag": remote.get("etag") or m_hdrs.get("etag"), "skills_count": remote.get("skills_count")}, **cmp})
            return 3 if (args.exit_code and not cmp["up_to_date"]) else 0

        if args.check_only or args.dry_run:
            return _sync_locked(args, skills_dir, base_url, token)
        resolved_skills = skills_dir.expanduser().resolve()
        if not args.allow_source_repo and _is_source_repo(resolved_skills):
            print(f"Refusing to overwrite InferBench source repository skills: {resolved_skills}", file=sys.stderr)
            return 2
        with _sync_lock(resolved_skills):
            return _sync_locked(args, skills_dir, base_url, token)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except _HttpStatusError as exc:
        if best_effort and exc.status_code == 0:
            return _offline_skip(str(exc))
        if exc.status_code in (401, 403):
            print(f"Skills sync authentication failed ({exc.status_code}, fix_token): {exc.detail}", file=sys.stderr)
        else:
            print(f"Skills sync failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, TimeoutError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"Skills sync failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
