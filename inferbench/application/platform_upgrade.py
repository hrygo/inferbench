"""Control Plane All-in-One platform upgrade & installer package management."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench import __version__
from inferbench.domain.protocol import generate_id
from inferbench.domain.versioning import compare_versions, parse_semver

logger = logging.getLogger(__name__)

INSTALLER_FILENAME_RE = re.compile(
    r"^inferbench-installer-(x86_64|aarch64)-[A-Za-z0-9._-]+\.tar\.gz$"
)
MAX_INSTALLER_SIZE_BYTES = 1024 * 1024 * 1024  # 1 GiB
MIN_FREE_DISK_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
ACTIVE_PLATFORM_UPGRADE_STATUSES = frozenset({"launching", "running", "restarting"})
TERMINAL_PLATFORM_UPGRADE_STATUSES = frozenset({"succeeded", "failed", "rolled_back"})

_INSTALLER_PHASE_MILESTONES: tuple[tuple[str, str, str], ...] = (
    ("All-in-One installation did not complete", "rolling_back", "安装中断，正在协同回滚控制面与本机 Agent"),
    ("Control plane installation did not complete", "rolling_back", "控制面安装未完成，正在恢复旧版本快照"),
    ("rolling back", "rolling_back", "升级未完成，正在自动回滚控制面与配置"),
    ("Extracting installer support files", "extracting", "正在解压安装脚本与辅助工具"),
    ("Extracting runtime and application files", "extracting", "正在解压运行时与应用文件"),
    ("Checking disk headroom", "preflight", "正在检查磁盘余量与在途任务门禁"),
    ("Verifying Python runtime", "preflight", "正在校验便携 Python 运行时与依赖"),
    ("Stopping the existing control plane", "backing_up", "正在停止旧控制面以采集静态快照"),
    ("Capturing static SQLite", "backing_up", "正在备份 SQLite、配置与运行态文件"),
    ("Publishing release and writing environment files", "installing", "正在切换新版本目录并写入环境配置"),
    ("Starting control plane service", "restarting", "正在启动新版控制面服务"),
    ("Waiting up to 60s for control plane health", "verifying", "正在等待新版控制面健康检查（≤ 60s）"),
    ("[2/3] Installing local agent", "local_agent", "正在同步更新同宿本机 Agent"),
    ("[3/3] Verifying node registration", "verifying_node", "正在验收本机 Agent 注册与就绪状态"),
    ("[finalize] Seeding versioned Agent bank", "seeding", "正在预置双架构 Agent 种子包并清理旧版本"),
)

_PHASE_ORDER: dict[str, int] = {
    "launching": 0,
    "extracting": 1,
    "preflight": 2,
    "backing_up": 3,
    "installing": 4,
    "restarting": 5,
    "control_restarted_awaiting_finalize": 6,
    "verifying": 7,
    "local_agent": 8,
    "verifying_node": 9,
    "seeding": 10,
    "rolling_back": 11,
}


def _detect_installer_phase(line: str) -> tuple[str, str] | None:
    """Map an installer stdout/stderr milestone line to ``(phase, detail_zh)``."""
    text = str(line or "")
    for needle, phase, detail in _INSTALLER_PHASE_MILESTONES:
        if needle in text:
            return phase, detail
    return None


class PlatformUpgradeError(Exception):
    """Structured error surfaced by platform upgrade endpoints."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.hint = hint


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_host_arch(raw: str | None = None) -> str:
    machine = str(raw or platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return machine or "x86_64"


def _default_control_url() -> str:
    env_url = os.environ.get("INFERBENCH_CONTROL_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    port = (
        os.environ.get("INFERBENCH_CONTROL_PORT", "").strip()
        or os.environ.get("INFERBENCH_PORT", "").strip()
        or "8800"
    )
    return "://".join(("http", f"127.0.0.1:{port}"))


def _inspect_installer_tarball(path: Path, *, expected_arch: str | None = None) -> dict[str, Any]:
    """Validate an All-in-One installer tarball and return its manifest metadata."""
    try:
        tf = tarfile.open(path, "r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise PlatformUpgradeError(
            "INVALID_INSTALLER_ARCHIVE",
            f"Installer package is not a valid gzip tar archive: {exc}",
            status_code=422,
        ) from exc

    manifest_data: dict[str, Any] | None = None
    has_install_control = False
    has_install_inferbench = False
    with tf:
        for member in tf.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise PlatformUpgradeError(
                    "UNSAFE_ARCHIVE_PATH",
                    f"Installer archive contains unsafe path: {member.name}",
                    status_code=422,
                )
            if member.issym() or member.islnk():
                link_target = member.linkname
                if member.issym():
                    # Symlink targets are relative to the link's directory. Canonical
                    # runtimes contain internal symlinks with ".." (e.g. terminfo
                    # aliases), so allow them only when they stay inside the archive.
                    base = posixpath.dirname(member.name)
                    resolved_target = posixpath.normpath(posixpath.join(base, link_target))
                else:
                    resolved_target = posixpath.normpath(link_target)
                escapes_archive = (
                    not link_target
                    or posixpath.isabs(link_target)
                    or resolved_target == ".."
                    or resolved_target.startswith("../")
                    or resolved_target.startswith("/")
                )
                if escapes_archive:
                    raise PlatformUpgradeError(
                        "UNSAFE_ARCHIVE_SYMLINK",
                        f"Installer archive contains unsafe link target: {member.name}",
                        status_code=422,
                    )
            norm_parts = [p for p in member_path.parts if p not in ("", ".")]
            if norm_parts and norm_parts[-1] == "install-control.sh":
                has_install_control = True
            if norm_parts and norm_parts[-1] == "install-inferbench.sh":
                has_install_inferbench = True
            if norm_parts and norm_parts[-1] in {"manifest.json", "kit_manifest.json"} and len(norm_parts) <= 2 and member.isfile():
                raw_file = tf.extractfile(member)
                if raw_file is not None:
                    try:
                        parsed = json.loads(raw_file.read().decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise PlatformUpgradeError(
                            "INVALID_INSTALLER_MANIFEST",
                            f"manifest.json is invalid JSON: {exc}",
                            status_code=422,
                        ) from exc
                    if isinstance(parsed, dict):
                        manifest_data = parsed

    if manifest_data is None:
        raise PlatformUpgradeError(
            "MISSING_INSTALLER_MANIFEST",
            "Installer archive is missing manifest.json / kit_manifest.json",
            status_code=422,
        )
    if not has_install_control:
        raise PlatformUpgradeError(
            "MISSING_CONTROL_INSTALLER",
            "Installer archive does not contain install-control.sh (expected All-in-One installer)",
            status_code=422,
        )
    if not has_install_inferbench:
        raise PlatformUpgradeError(
            "MISSING_UNIFIED_INSTALLER",
            "Installer archive does not contain install-inferbench.sh (expected All-in-One installer)",
            status_code=422,
        )

    role = str(manifest_data.get("role") or manifest_data.get("kind") or "allinone").strip().lower()
    if role not in {"all", "allinone", "all-in-one", "all_in_one", "installer", "control", "control_and_agent"}:
        raise PlatformUpgradeError(
            "NOT_ALLINONE_INSTALLER",
            f"Archive role '{role}' is not an All-in-One installer package",
            status_code=422,
        )

    version = str(manifest_data.get("inferbench_version") or manifest_data.get("version") or "").strip()
    if not version:
        raise PlatformUpgradeError(
            "MISSING_INSTALLER_VERSION",
            "manifest.json is missing inferbench_version",
            status_code=422,
        )
    try:
        parse_semver(version)
    except ValueError as exc:
        raise PlatformUpgradeError(
            "INVALID_INSTALLER_VERSION",
            f"manifest.json has invalid semver version '{version}': {exc}",
            status_code=422,
        ) from exc

    pkg_arch = _normalize_host_arch(str(manifest_data.get("arch") or ""))
    if expected_arch and pkg_arch and pkg_arch != expected_arch:
        raise PlatformUpgradeError(
            "INSTALLER_ARCH_CONFLICT",
            f"Filename architecture '{expected_arch}' does not match manifest architecture '{pkg_arch}'",
            status_code=422,
        )

    return {
        "inferbench_version": version,
        "arch": pkg_arch or (expected_arch or "unknown"),
        "role": role,
        "protocol_version": str(manifest_data.get("protocol_version") or ""),
        "built_at": str(manifest_data.get("built_at") or ""),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class PlatformUpgradeService:
    """Manage All-in-One installer uploads and detached Control Plane upgrades."""

    def __init__(
        self,
        *,
        state_dir: Path,
        cluster_token: str = "",
        upgrade_readiness_fn: Callable[[], Mapping[str, Any]],
        trigger_agent_ota_fn: Callable[[Mapping[str, Any], str, str], tuple[dict[str, Any], bool]],
        get_rollout_fn: Callable[[str], dict[str, Any]] | None = None,
        agent_packages_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        host_arch: str | None = None,
        max_package_bytes: int = MAX_INSTALLER_SIZE_BYTES,
        min_free_disk_bytes: int = MIN_FREE_DISK_BYTES,
        disk_usage_fn: Callable[[Path], Any] | None = None,
        privilege_check_fn: Callable[[], bool] | None = None,
        launcher_fn: Callable[[dict[str, Any], Path], None] | None = None,
        stale_timeout_sec: float = 900.0,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.installer_dir = self.state_dir / "installers"
        self.installer_dir.mkdir(parents=True, exist_ok=True)
        self._prune_stale_part_files()
        self._state_path = self.state_dir / "platform_upgrade_state.json"
        self._cluster_token = str(cluster_token or "")
        self._upgrade_readiness_fn = upgrade_readiness_fn
        self._trigger_agent_ota_fn = trigger_agent_ota_fn
        self._get_rollout_fn = get_rollout_fn
        self._agent_packages_fn = agent_packages_fn
        self._event_callback = event_callback
        self._host_arch = _normalize_host_arch(host_arch)
        self._max_package_bytes = max(1024, int(max_package_bytes))
        self._min_free_disk_bytes = max(0, int(min_free_disk_bytes))
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._privilege_check_fn = privilege_check_fn or self._default_privilege_check
        self._launcher_fn = launcher_fn or self._default_launch_upgrade
        self._stale_timeout_sec = max(1.0, float(stale_timeout_sec))
        self._lock = threading.RLock()
        self._priv_cache_result: bool | None = None
        self._priv_cache_expires_at: float = 0.0
        self._priv_cache_ttl_sec: float = 30.0

    def _emit(self, event_type: str, **payload: Any) -> None:
        if self._event_callback is None:
            return
        try:
            self._event_callback({"type": event_type, **payload})
        except Exception:  # pragma: no cover
            logger.exception("Failed to emit platform upgrade event %s", event_type)

    def _load_state(self) -> dict[str, Any] | None:
        if not self._state_path.is_file():
            return None
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed to read platform upgrade state %s: %s", self._state_path, exc)
            return None
        return dict(raw) if isinstance(raw, dict) else None

    def _save_state(self, state: Mapping[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self._state_path)

    def _prune_stale_part_files(self, *, max_age_sec: float = 3600.0) -> None:
        cutoff = time.time() - max_age_sec
        try:
            for entry in self.installer_dir.iterdir():
                if not entry.name.startswith(".") or not entry.name.endswith(".part"):
                    continue
                try:
                    if not entry.is_symlink() and entry.is_file() and entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _load_reconciled_state_locked(self) -> dict[str, Any] | None:
        state = self._load_state()
        if state and str(state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES:
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat(timespec="seconds")
            applied = self._apply_fallback_if_present(state, now_iso=now_iso)
            if applied is not None:
                return applied
            timed_out = self._reconcile_dead_timed_out_state(state, now_dt=now_dt)
            if timed_out is not None:
                return timed_out
        return state

    def active_upgrade_id(self) -> str:
        with self._lock:
            state = self._load_reconciled_state_locked()
            if not state:
                return ""
            if str(state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES:
                return str(state.get("upgrade_id") or "")
            return ""

    def is_active(self) -> bool:
        return bool(self.active_upgrade_id())

    def _metadata_path(self, package_path: Path) -> Path:
        return package_path.with_name(package_path.name + ".meta.json")

    def _read_package_record(self, package_path: Path) -> dict[str, Any] | None:
        match = INSTALLER_FILENAME_RE.fullmatch(package_path.name)
        if match is None or not package_path.is_file():
            return None
        st = package_path.stat()
        meta_path = self._metadata_path(package_path)
        meta: dict[str, Any] | None = None
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if (
                    isinstance(loaded, dict)
                    and int(loaded.get("size_bytes") or -1) == int(st.st_size)
                    and abs(float(loaded.get("mtime") or -1.0) - float(st.st_mtime)) < 1e-3
                ):
                    meta = loaded
            except (OSError, ValueError):
                meta = None
        if meta is None:
            try:
                inspected = _inspect_installer_tarball(package_path, expected_arch=match.group(1))
            except PlatformUpgradeError:
                return None
            meta = {
                "filename": package_path.name,
                "path": str(package_path.resolve()),
                "arch": inspected["arch"],
                "inferbench_version": inspected["inferbench_version"],
                "protocol_version": inspected["protocol_version"],
                "role": inspected["role"],
                "sha256": _sha256_file(package_path),
                "size_bytes": int(st.st_size),
                "mtime": float(st.st_mtime),
            }
            try:
                tmp = meta_path.with_name(f".{package_path.name}.{generate_id('meta')}.meta.tmp")
                tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, meta_path)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        rec = dict(meta)
        rec["matches_host_arch"] = rec.get("arch") == self._host_arch
        return rec

    def _preflight_snapshot(self) -> dict[str, Any]:
        disk_free_bytes: int | None = None
        disk_ok = True
        try:
            usage = self._disk_usage_fn(self.state_dir)
            disk_free_bytes = int(getattr(usage, "free", 0))
            disk_ok = disk_free_bytes >= self._min_free_disk_bytes
        except OSError:
            disk_free_bytes = None
            disk_ok = True
        return {
            "disk_free_bytes": disk_free_bytes,
            "disk_required_bytes": self._min_free_disk_bytes,
            "disk_ok": disk_ok,
            "privilege_ok": self._check_privilege_cached(),
        }

    def list_installer_packages(self) -> dict[str, Any]:
        packages: list[dict[str, Any]] = []
        if self.installer_dir.is_dir():
            for entry in sorted(self.installer_dir.iterdir(), key=lambda p: p.name):
                if not entry.name.endswith(".tar.gz"):
                    continue
                rec = self._read_package_record(entry)
                if rec is not None:
                    packages.append(rec)
        packages.sort(key=lambda item: float(item.get("mtime") or 0.0), reverse=True)
        return {
            "packages": packages,
            "host_arch": self._host_arch,
            "current_version": __version__,
            "installer_dir": str(self.installer_dir),
            "preflight": self._preflight_snapshot(),
        }

    def delete_installer_package(self, filename: str, *, actor_name: str = "human") -> dict[str, Any]:
        """Delete a stored All-in-One installer package unless actively used by an upgrade."""
        raw_name = Path(str(filename or "").replace("\\", "/")).name.strip()
        if not raw_name or raw_name != str(filename or "").strip() or INSTALLER_FILENAME_RE.fullmatch(raw_name) is None:
            raise PlatformUpgradeError(
                "INVALID_INSTALLER_FILENAME",
                "Filename must match inferbench-installer-(x86_64|aarch64)-<version>.tar.gz",
                status_code=422,
            )
        with self._lock:
            cur_state = self._load_reconciled_state_locked()
            if (
                cur_state
                and str(cur_state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES
                and str(cur_state.get("package_filename") or "") == raw_name
            ):
                raise PlatformUpgradeError(
                    "INSTALLER_IN_USE",
                    f"Installer package is currently used by active platform upgrade {cur_state.get('upgrade_id')}",
                    status_code=409,
                    hint="请等待当前平台升级完成后再删除该安装包。",
                )
            raw_path = self.installer_dir / raw_name
            if raw_path.is_symlink():
                raise PlatformUpgradeError(
                    "UNSAFE_INSTALLER_PATH",
                    f"Refusing to delete symlink installer path: {raw_name}",
                    status_code=422,
                )
            package_path = raw_path.resolve()
            if not package_path.is_file() or package_path.parent != self.installer_dir.resolve():
                raise PlatformUpgradeError(
                    "INSTALLER_NOT_FOUND",
                    f"Installer package not found: {raw_name}",
                    status_code=404,
                )
            size_bytes = int(package_path.stat().st_size)
            package_path.unlink()
            self._metadata_path(package_path).unlink(missing_ok=True)
        self._emit(
            "installer_package_deleted",
            filename=raw_name,
            freed_bytes=size_bytes,
            actor=actor_name,
        )
        return {
            "deleted": True,
            "filename": raw_name,
            "freed_bytes": size_bytes,
            "preflight": self._preflight_snapshot(),
        }

    async def save_installer_package_stream(
        self,
        filename: str,
        chunk_iter: AsyncIterable[bytes],
        *,
        actor_name: str = "human",
        content_length: int | None = None,
        is_disconnected_fn: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        raw_name = Path(str(filename or "").replace("\\", "/")).name.strip()
        match = INSTALLER_FILENAME_RE.fullmatch(raw_name)
        if match is None:
            raise PlatformUpgradeError(
                "INVALID_INSTALLER_FILENAME",
                "Filename must match inferbench-installer-(x86_64|aarch64)-<version>.tar.gz",
                status_code=422,
                hint="请上传 All-in-One 离线安装包（如 inferbench-installer-x86_64-v1.6.2.tar.gz）",
            )
        if content_length is not None and content_length > self._max_package_bytes:
            raise PlatformUpgradeError(
                "PACKAGE_TOO_LARGE",
                f"Installer package exceeds {self._max_package_bytes // (1024 * 1024)} MiB limit",
                status_code=413,
            )
        expected_arch = match.group(1)
        self.installer_dir.mkdir(parents=True, exist_ok=True)
        raw_path = self.installer_dir / raw_name
        if raw_path.is_symlink():
            raise PlatformUpgradeError(
                "UNSAFE_INSTALLER_PATH",
                f"Refusing to overwrite symlink installer path: {raw_name}",
                status_code=422,
            )
        with self._lock:
            cur_state = self._load_reconciled_state_locked()
            if (
                cur_state
                and str(cur_state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES
                and str(cur_state.get("package_filename") or "") == raw_name
            ):
                raise PlatformUpgradeError(
                    "INSTALLER_IN_USE",
                    f"Installer package is currently used by active platform upgrade {cur_state.get('upgrade_id')}",
                    status_code=409,
                    hint="请等待当前平台升级完成后再覆盖该安装包。",
                )
        extra_size = int(content_length) if (content_length is not None and content_length > 0) else 0
        required_free = self._min_free_disk_bytes + extra_size
        if required_free > 0:
            usage = self._disk_usage_fn(self.installer_dir)
            free_bytes = int(getattr(usage, "free", 0))
            if free_bytes < required_free:
                raise PlatformUpgradeError(
                    "INSUFFICIENT_DISK_SPACE",
                    f"Insufficient free disk space ({free_bytes} bytes available, {required_free} required)",
                    status_code=507,
                )
        dest = raw_path.resolve()
        if dest.parent != self.installer_dir.resolve():
            raise PlatformUpgradeError(
                "UNSAFE_INSTALLER_PATH",
                f"Installer destination escapes installer directory: {raw_name}",
                status_code=422,
            )
        tmp = dest.with_name(f".{raw_name}.{generate_id('part')}.part")
        hasher = hashlib.sha256()
        total_bytes = 0
        try:
            with tmp.open("wb") as fh:
                async for chunk in chunk_iter:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > self._max_package_bytes:
                        raise PlatformUpgradeError(
                            "PACKAGE_TOO_LARGE",
                            f"Installer package exceeds {self._max_package_bytes // (1024 * 1024)} MiB limit",
                            status_code=413,
                        )
                    hasher.update(chunk)
                    fh.write(chunk)
                fh.flush()
                await asyncio.to_thread(os.fsync, fh.fileno())
            if total_bytes == 0:
                raise PlatformUpgradeError(
                    "EMPTY_PACKAGE",
                    "Uploaded installer package is empty",
                    status_code=422,
                )
            inspected = await asyncio.to_thread(
                _inspect_installer_tarball, tmp, expected_arch=expected_arch
            )
            if is_disconnected_fn is not None and await is_disconnected_fn():
                raise PlatformUpgradeError(
                    "UPLOAD_CANCELLED",
                    "Client disconnected before committing installer package",
                    status_code=499,
                )
            os.chmod(tmp, 0o644)
            with self._lock:
                cur_state = self._load_reconciled_state_locked()
                if (
                    cur_state
                    and str(cur_state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES
                    and str(cur_state.get("package_filename") or "") == raw_name
                ):
                    raise PlatformUpgradeError(
                        "INSTALLER_IN_USE",
                        f"Installer package is currently used by active platform upgrade {cur_state.get('upgrade_id')}",
                        status_code=409,
                    )
                if raw_path.is_symlink():
                    raise PlatformUpgradeError(
                        "UNSAFE_INSTALLER_PATH",
                        f"Refusing to overwrite symlink installer path: {raw_name}",
                        status_code=422,
                    )
                os.replace(tmp, raw_path)
                st = raw_path.stat()
                rec = {
                    "filename": raw_path.name,
                    "path": str(dest),
                    "arch": inspected["arch"],
                    "inferbench_version": inspected["inferbench_version"],
                    "protocol_version": inspected["protocol_version"],
                    "role": inspected["role"],
                    "sha256": hasher.hexdigest(),
                    "size_bytes": int(st.st_size),
                    "mtime": float(st.st_mtime),
                    "matches_host_arch": inspected["arch"] == self._host_arch,
                }
                meta_path = self._metadata_path(raw_path)
                meta_tmp = meta_path.with_name(f".{raw_name}.{generate_id('meta')}.meta.tmp")
                try:
                    meta_tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(meta_tmp, meta_path)
                except OSError:
                    try:
                        meta_tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise

        self._emit(
            "installer_package_uploaded",
            filename=dest.name,
            inferbench_version=rec["inferbench_version"],
            arch=rec["arch"],
            size_bytes=rec["size_bytes"],
            actor=actor_name,
        )
        return rec

    @staticmethod
    def _default_privilege_check() -> bool:
        if Path("/run/systemd/system").is_dir() and not shutil.which("systemd-run"):
            return False
        geteuid = getattr(os, "geteuid", None)
        if callable(geteuid) and geteuid() == 0:
            return True
        if shutil.which("sudo"):
            try:
                proc = subprocess.run(
                    ["sudo", "-n", "true"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
                return proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
        return False

    def _check_privilege_cached(self) -> bool:
        if self._privilege_check_fn != self._default_privilege_check:
            return bool(self._privilege_check_fn())
        now = time.monotonic()
        with self._lock:
            if self._priv_cache_result is not None and now < self._priv_cache_expires_at:
                return self._priv_cache_result
        result = bool(self._default_privilege_check())
        with self._lock:
            self._priv_cache_result = result
            self._priv_cache_expires_at = time.monotonic() + self._priv_cache_ttl_sec
        return result

    @staticmethod
    def _count_active_items(value: Any) -> int:
        if isinstance(value, (list, tuple, set)):
            return len(value)
        if isinstance(value, int):
            return max(0, value)
        return 0

    def start_platform_upgrade(
        self,
        payload: Mapping[str, Any],
        *,
        actor_name: str = "human",
    ) -> dict[str, Any]:
        package_filename = Path(str(payload.get("package_filename") or "").replace("\\", "/")).name.strip()
        if not package_filename or INSTALLER_FILENAME_RE.fullmatch(package_filename) is None:
            raise PlatformUpgradeError(
                "INVALID_INSTALLER_FILENAME",
                "package_filename must match inferbench-installer-(x86_64|aarch64)-<version>.tar.gz",
                status_code=422,
            )
        allow_downgrade = bool(payload.get("allow_downgrade", False))
        auto_upgrade_agents = bool(payload.get("auto_upgrade_agents", False))
        canary_first = bool(payload.get("canary_first", True))
        try:
            max_concurrency = max(1, min(8, int(payload.get("max_concurrency", 2))))
            drain_timeout_sec = max(10, min(7200, int(payload.get("drain_timeout_sec", 600))))
            failure_threshold = max(1, min(100, int(payload.get("failure_threshold", 2))))
        except (TypeError, ValueError) as exc:
            raise PlatformUpgradeError(
                "INVALID_REQUEST",
                f"Invalid numeric upgrade parameter: {exc}",
                status_code=422,
            ) from exc
        raw_busy_policy = str(payload.get("busy_policy") or "drain_wait").strip().lower()
        busy_policy = "drain_wait" if raw_busy_policy == "drain" else raw_busy_policy
        if busy_policy not in {"drain_wait", "skip"}:
            raise PlatformUpgradeError(
                "INVALID_BUSY_POLICY",
                f"Unsupported busy_policy: {raw_busy_policy} (must be 'drain_wait' or 'skip')",
                status_code=422,
            )

        with self._lock:
            cur_state = self._load_reconciled_state_locked()
            if cur_state and str(cur_state.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES:
                raise PlatformUpgradeError(
                    "PLATFORM_UPGRADE_IN_PROGRESS",
                    "A Control Plane platform upgrade is already in progress",
                    status_code=409,
                )

            package_path = (self.installer_dir / package_filename).resolve()
            if not package_path.is_file() or package_path.parent != self.installer_dir.resolve():
                raise PlatformUpgradeError(
                    "INSTALLER_NOT_FOUND",
                    f"Installer package not found: {package_filename}",
                    status_code=404,
                )
            rec = self._read_package_record(package_path)
            if rec is None:
                raise PlatformUpgradeError(
                    "INVALID_INSTALLER_ARCHIVE",
                    f"Installer package failed validation: {package_filename}",
                    status_code=422,
                )

            if rec["arch"] != self._host_arch:
                raise PlatformUpgradeError(
                    "ARCH_MISMATCH",
                    f"Installer arch '{rec['arch']}' does not match Control Plane host arch '{self._host_arch}'",
                    status_code=422,
                )

            target_version = str(rec["inferbench_version"])
            cmp = compare_versions(target_version, __version__)
            if cmp < 0 and not allow_downgrade:
                raise PlatformUpgradeError(
                    "DOWNGRADE_NOT_ALLOWED",
                    f"Target version {target_version} is older than current version {__version__}; set allow_downgrade=true",
                    status_code=422,
                )

            readiness = dict(self._upgrade_readiness_fn() or {})
            active_rollouts = self._count_active_items(readiness.get("active_rollouts"))
            if active_rollouts > 0:
                raise PlatformUpgradeError(
                    "AGENT_UPGRADE_IN_PROGRESS",
                    "Cannot start Control Plane platform upgrade while an Agent OTA rollout is active",
                    status_code=409,
                )
            running_experiments = self._count_active_items(readiness.get("running_experiments"))
            active_deployments = self._count_active_items(readiness.get("active_deployments"))
            active_exports = self._count_active_items(readiness.get("active_exports"))
            if not readiness.get("ready", True) or any(
                (running_experiments, active_deployments, active_exports)
            ):
                raise PlatformUpgradeError(
                    "CLUSTER_BUSY",
                    "Control Plane has active experiments, studies, rollback journals, deployments, or exports; wait until idle before upgrading",
                    status_code=409,
                )

            usage = self._disk_usage_fn(self.state_dir)
            free_bytes = int(getattr(usage, "free", 0))
            if free_bytes < self._min_free_disk_bytes:
                raise PlatformUpgradeError(
                    "INSUFFICIENT_DISK_SPACE",
                    f"Insufficient free disk space ({free_bytes} bytes available, {self._min_free_disk_bytes} required)",
                    status_code=507,
                )

            if not self._privilege_check_fn():
                raise PlatformUpgradeError(
                    "PRIVILEGE_REQUIRED",
                    "Control Plane process lacks root or passwordless sudo privileges to execute in-place upgrade",
                    status_code=403,
                    hint="请以 root 运行控制面或配置免密 sudo 后重试，或在控制面宿主机手工执行 install-inferbench.sh --kit-tar <安装包>",
                )

            upgrade_id = generate_id("plat")
            now = _now_iso()
            state: dict[str, Any] = {
                "upgrade_id": upgrade_id,
                "status": "running",
                "phase": "launching",
                "from_version": __version__,
                "target_version": target_version,
                "package_filename": package_filename,
                "package_sha256": str(rec.get("sha256") or ""),
                "auto_upgrade_agents": auto_upgrade_agents,
                "canary_first": canary_first,
                "max_concurrency": max_concurrency,
                "busy_policy": busy_policy,
                "drain_timeout_sec": drain_timeout_sec,
                "failure_threshold": failure_threshold,
                "allow_downgrade": allow_downgrade,
                "actor_name": str(actor_name or "human"),
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "rollout_id": None,
                "agent_ota_note": "",
                "error_code": "",
                "error_message": "",
                "output_tail": "",
            }
            prev_state = self._load_state()
            self._save_state(state)

        try:
            self._launcher_fn(dict(state), package_path)
        except PlatformUpgradeError:
            with self._lock:
                current = self._load_state()
                if current and str(current.get("upgrade_id") or "") == upgrade_id:
                    if prev_state is not None:
                        self._save_state(prev_state)
                    else:
                        self._state_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            with self._lock:
                current = self._load_state()
                if (
                    current
                    and str(current.get("upgrade_id") or "") == upgrade_id
                    and str(current.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES
                ):
                    failed = dict(current)
                    failed["status"] = "failed"
                    failed["phase"] = "launch_failed"
                    failed["error_code"] = "UPGRADE_LAUNCH_FAILED"
                    failed["error_message"] = str(exc)
                    failed["updated_at"] = _now_iso()
                    failed["finished_at"] = failed["updated_at"]
                    self._save_state(failed)
            raise PlatformUpgradeError(
                "UPGRADE_LAUNCH_FAILED",
                f"Failed to launch detached platform upgrade worker: {exc}",
                status_code=500,
            ) from exc

        self._emit(
            "platform_upgrade_started",
            upgrade_id=upgrade_id,
            from_version=__version__,
            target_version=target_version,
            package_filename=package_filename,
            actor=actor_name,
        )
        return dict(state)

    def _worker_lock_path(self, upgrade_id: str) -> Path:
        return (self.state_dir / f".plat_worker_{upgrade_id}.lock").resolve()

    def _worker_fallback_path(self, upgrade_id: str) -> Path:
        return (self.state_dir / f".plat_worker_{upgrade_id}.fallback.json").resolve()

    def _worker_progress_path(self, upgrade_id: str) -> Path:
        return (self.state_dir / f".plat_worker_{upgrade_id}.progress.json").resolve()

    def _worker_log_path(self, upgrade_id: str) -> Path:
        return (self.state_dir / f"platform_upgrade_{upgrade_id}.log").resolve()

    def _is_worker_lock_held(self, upgrade_id: str) -> bool:
        lock_path = self._worker_lock_path(upgrade_id)
        if not lock_path.is_file():
            return False
        try:
            import fcntl
        except ImportError:  # pragma: no cover
            return False
        try:
            fd = os.open(str(lock_path), os.O_RDONLY)
        except PermissionError:
            # Conservatively assume an unreadable lock file (e.g. root-owned) may still be held.
            logger.warning("Cannot open worker lock file %s due to permissions; assuming active", lock_path)
            return True
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def _prune_old_worker_logs(self, *, keep: int = 20) -> None:
        try:
            logs = sorted(
                self.state_dir.glob("platform_upgrade_*.log"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in logs[max(1, int(keep)):]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def _build_worker_config(
        self,
        state: dict[str, Any],
        package_path: Path,
        *,
        detached_as_root: bool = False,
    ) -> dict[str, Any]:
        upgrade_id = str(state["upgrade_id"])
        control_url = _default_control_url()
        finalize_url = f"{control_url}/v1/system/platform-upgrade/finalize"
        is_root = callable(getattr(os, "geteuid", None)) and os.geteuid() == 0
        use_sudo = not (is_root or detached_as_root)
        getuid = getattr(os, "getuid", None)
        getgid = getattr(os, "getgid", None)
        owner_uid = int(getuid()) if callable(getuid) else None
        owner_gid = int(getgid()) if callable(getgid) else None
        installer_args: list[str] = [
            "--kit-tar",
            str(package_path.resolve()),
            "--yes",
            "--platform-upgrade-id",
            upgrade_id,
            "--state-dir",
            str(self.state_dir.resolve()),
        ]
        install_root = os.environ.get("INFERBENCH_INSTALL_ROOT", "").strip()
        if install_root:
            installer_args.extend(["--install-root", install_root])
        env_dir = os.environ.get("INFERBENCH_ENV_DIR", "").strip()
        if env_dir:
            installer_args.extend(["--env-dir", env_dir])
        service_manager = os.environ.get("INFERBENCH_SERVICE_MANAGER", "").strip()
        if service_manager in {"auto", "systemd", "process", "none"}:
            installer_args.extend(["--service-manager", service_manager])
        tmp_base = (self.state_dir / ".plat_tmp").resolve()
        return {
            "upgrade_id": upgrade_id,
            "package_path": str(package_path.resolve()),
            "finalize_url": finalize_url,
            "token_file": str((self.state_dir / f".plat_token_{upgrade_id}").resolve()),
            "log_file": str(self._worker_log_path(upgrade_id)),
            "lock_file": str(self._worker_lock_path(upgrade_id)),
            "fallback_file": str(self._worker_fallback_path(upgrade_id)),
            "progress_file": str(self._worker_progress_path(upgrade_id)),
            "phase_milestones": [list(item) for item in _INSTALLER_PHASE_MILESTONES],
            "phase_order": dict(_PHASE_ORDER),
            "tmp_base": str(tmp_base),
            "owner_uid": owner_uid,
            "owner_gid": owner_gid,
            "use_sudo": use_sudo,
            "installer_args": installer_args,
        }

    @staticmethod
    def _render_worker_script(config: Mapping[str, Any]) -> str:
        cfg_json = json.dumps(dict(config), ensure_ascii=False)
        return (
            "#!/usr/bin/env python3\n"
            "from __future__ import annotations\n\n"
            "import json\n"
            "import os\n"
            "import re\n"
            "import shutil\n"
            "import subprocess\n"
            "import tarfile\n"
            "import tempfile\n"
            "import time\n"
            "import urllib.error\n"
            "import urllib.request\n"
            "from pathlib import Path\n\n"
            "try:\n"
            "    import fcntl\n"
            "except ImportError:\n"
            "    fcntl = None  # type: ignore[assignment]\n\n"
            f"CFG = json.loads({cfg_json!r})\n\n"
            "def _chown_to_control_owner(path: Path) -> None:\n"
            "    uid = CFG.get('owner_uid')\n"
            "    gid = CFG.get('owner_gid')\n"
            "    geteuid = getattr(os, 'geteuid', None)\n"
            "    chown = getattr(os, 'chown', None)\n"
            "    if uid is None or gid is None or not callable(geteuid) or not callable(chown):\n"
            "        return\n"
            "    if geteuid() != 0:\n"
            "        return\n"
            "    try:\n"
            "        chown(str(path), int(uid), int(gid))\n"
            "    except OSError:\n"
            "        pass\n\n"
            "def _redact(text: str, token: str) -> str:\n"
            "    out = text\n"
            "    if token:\n"
            "        out = out.replace(token, '***')\n"
            "    out = re.sub(r'(?i)(Authorization\\s*:\\s*Bearer\\s+)\\S+', r'\\1***', out)\n"
            "    out = re.sub(\n"
            "        r'(?i)([\"\\']?(?:X-Cluster-Token|INFERBENCH_(?:CLUSTER_|INSTALL_|ADMIN_)?TOKEN|cluster_token|password|secret|api[_-]?key|\\btoken\\b)[\"\\']?\\s*[:=]\\s*[\"\\']?)[^\\s\"\\',}]+',\n"
            "        r'\\1***',\n"
            "        out,\n"
            "    )\n"
            "    out = re.sub(r'(?i)(--(?:token|enroll-code)\\s+)\\S+', r'\\1***', out)\n"
            "    out = re.sub(r'(?i)([?&](?:token|key|secret)=)[^&\\s]+', r'\\1***', out)\n"
            "    out = re.sub(r'\\b(?:ib|ibnode|ibjoin)_[A-Za-z0-9._-]{8,}\\b', '***', out)\n"
            "    return out\n\n"
            "def _open_private_log(log_file: Path):\n"
            "    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)\n"
            "    fd = os.open(str(log_file), flags, 0o600)\n"
            "    try:\n"
            "        os.fchmod(fd, 0o600)\n"
            "    except OSError:\n"
            "        pass\n"
            "    _chown_to_control_owner(log_file)\n"
            "    return os.fdopen(fd, 'a', encoding='utf-8')\n\n"
            "def _extract_unified_installer(package_path: Path, workdir: Path) -> Path | None:\n"
            "    with tarfile.open(package_path, 'r:gz') as tf:\n"
            "        for member in tf:\n"
            "            if not member.isfile():\n"
            "                continue\n"
            "            parts = [p for p in Path(member.name).parts if p not in ('', '.')]\n"
            "            if parts and parts[-1] == 'install-inferbench.sh':\n"
            "                raw = tf.extractfile(member)\n"
            "                if raw is None:\n"
            "                    continue\n"
            "                target = workdir / 'install-inferbench.sh'\n"
            "                target.write_bytes(raw.read())\n"
            "                os.chmod(target, 0o700)\n"
            "                return target\n"
            "    return None\n\n"
            "def _write_fallback(fallback_file: Path, data: dict) -> None:\n"
            "    tmp = fallback_file.with_suffix('.tmp')\n"
            "    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)\n"
            "    fd = os.open(str(tmp), flags, 0o600)\n"
            "    with os.fdopen(fd, 'w', encoding='utf-8') as fh:\n"
            "        json.dump(data, fh, ensure_ascii=False)\n"
            "    _chown_to_control_owner(tmp)\n"
            "    os.replace(tmp, fallback_file)\n"
            "    _chown_to_control_owner(fallback_file)\n\n"
            "def _detect_phase(line: str) -> tuple[str, str] | None:\n"
            "    for needle, phase, detail in CFG.get('phase_milestones') or ():\n"
            "        if needle in line:\n"
            "            return str(phase), str(detail)\n"
            "    return None\n\n"
            "def _write_progress(progress_file: Path, upgrade_id: str, phase: str, detail: str, last_phase: str = '') -> None:\n"
            "    try:\n"
            "        data = {'upgrade_id': upgrade_id, 'phase': phase, 'phase_detail': detail, 'updated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
            "        if last_phase and last_phase != 'rolling_back':\n"
            "            data['last_phase'] = last_phase\n"
            "        _write_fallback(progress_file, data)\n"
            "    except OSError:\n"
            "        pass\n\n"
            "def _detect_coordinated_rollback(output_tail: str) -> bool:\n"
            "    return (\n"
            "        'OK: coordinated rollback completed' in output_tail\n"
            "        or 'OK: control-plane rollback completed' in output_tail\n"
            "    )\n\n"
            "def main() -> int:\n"
            "    upgrade_id = str(CFG['upgrade_id'])\n"
            "    package_path = Path(str(CFG['package_path']))\n"
            "    finalize_url = str(CFG['finalize_url'])\n"
            "    token_file = Path(str(CFG['token_file']))\n"
            "    log_file = Path(str(CFG['log_file']))\n"
            "    lock_file = Path(str(CFG['lock_file']))\n"
            "    fallback_file = Path(str(CFG['fallback_file']))\n"
            "    progress_file = Path(str(CFG['progress_file']))\n"
            "    tmp_base = Path(str(CFG['tmp_base']))\n"
            "    tmp_base.mkdir(parents=True, exist_ok=True)\n"
            "    try:\n"
            "        os.chmod(tmp_base, 0o700)\n"
            "    except OSError:\n"
            "        pass\n"
            "    _chown_to_control_owner(tmp_base)\n"
            "    lock_fd = None\n"
            "    try:\n"
            "        lock_fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)\n"
            "        _chown_to_control_owner(lock_file)\n"
            "        if fcntl is not None:\n"
            "            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "        os.ftruncate(lock_fd, 0)\n"
            "        os.write(lock_fd, f'{os.getpid()}\\n'.encode('ascii'))\n"
            "    except OSError:\n"
            "        pass\n\n"
            "    token = token_file.read_text(encoding='utf-8').strip() if token_file.is_file() else ''\n"
            "    workdir = Path(tempfile.mkdtemp(prefix=f'plat-{upgrade_id}-', dir=str(tmp_base)))\n"
            "    os.chmod(workdir, 0o700)\n"
            "    status = 'succeeded'\n"
            "    error_code = ''\n"
            "    error_message = ''\n"
            "    installer_rc = 0\n"
            "    phase_order = CFG.get('phase_order') or {}\n"
            "    last_rank = int(phase_order.get('extracting', 1))\n"
            "    last_forward_phase = 'extracting'\n"
            "    try:\n"
            "        _write_progress(progress_file, upgrade_id, 'extracting', '正在解压安装脚本与辅助工具', last_forward_phase)\n"
            "        installer = _extract_unified_installer(package_path, workdir)\n"
            "        if installer is None:\n"
            "            status = 'failed'\n"
            "            error_code = 'MISSING_UNIFIED_INSTALLER'\n"
            "            error_message = 'install-inferbench.sh not found in installer archive'\n"
            "            with _open_private_log(log_file) as lf:\n"
            "                lf.write(error_message + '\\n')\n"
            "        else:\n"
            "            last_phase = ('extracting', '正在解压安装脚本与辅助工具')\n"
            "            cmd: list[str] = []\n"
            "            if bool(CFG.get('use_sudo')):\n"
            "                cmd.extend(['sudo', '-n'])\n"
            "            cmd.extend(['bash', str(installer), *[str(a) for a in CFG['installer_args']]])\n"
            "            proc = subprocess.Popen(\n"
            "                cmd,\n"
            "                stdout=subprocess.PIPE,\n"
            "                stderr=subprocess.STDOUT,\n"
            "                text=True,\n"
            "                encoding='utf-8',\n"
            "                errors='replace',\n"
            "            )\n"
            "            with _open_private_log(log_file) as lf:\n"
            "                assert proc.stdout is not None\n"
            "                for line in proc.stdout:\n"
            "                    lf.write(_redact(line, token))\n"
            "                    lf.flush()\n"
            "                    detected = _detect_phase(line)\n"
            "                    if detected is not None:\n"
            "                        det_phase, det_detail = detected\n"
            "                        det_rank = int(phase_order.get(det_phase, -1))\n"
            "                        if det_phase == 'rolling_back':\n"
            "                            if last_phase[0] != 'rolling_back':\n"
            "                                last_phase = detected\n"
            "                                _write_progress(progress_file, upgrade_id, det_phase, det_detail, last_forward_phase)\n"
            "                        elif det_rank >= last_rank and detected != last_phase and last_phase[0] != 'rolling_back':\n"
            "                            last_rank = det_rank\n"
            "                            last_forward_phase = det_phase\n"
            "                            last_phase = detected\n"
            "                            _write_progress(progress_file, upgrade_id, det_phase, det_detail, last_forward_phase)\n"
            "            installer_rc = proc.wait()\n"
            "            if installer_rc != 0:\n"
            "                status = 'failed'\n"
            "                error_code = 'INSTALLER_FAILED'\n"
            "                error_message = f'install-inferbench.sh exited with code {installer_rc}'\n"
            "    except Exception as exc:\n"
            "        status = 'failed'\n"
            "        error_code = 'WORKER_EXCEPTION'\n"
            "        error_message = _redact(str(exc), token)\n"
            "        try:\n"
            "            with _open_private_log(log_file) as lf:\n"
            "                lf.write(f'worker exception: {error_message}\\n')\n"
            "        except OSError:\n"
            "            pass\n"
            "    finally:\n"
            "        shutil.rmtree(workdir, ignore_errors=True)\n"
            "        try:\n"
            "            token_file.unlink(missing_ok=True)\n"
            "        except OSError:\n"
            "            pass\n\n"
            "    output_tail = ''\n"
            "    try:\n"
            "        if log_file.is_file():\n"
            "            raw_log = log_file.read_bytes()[-16384:].decode('utf-8', errors='replace')\n"
            "            output_tail = _redact(raw_log, token)[-4000:]\n"
            "    except OSError:\n"
            "        output_tail = ''\n\n"
            "    if status == 'failed' and installer_rc != 0 and _detect_coordinated_rollback(output_tail):\n"
            "        status = 'rolled_back'\n"
            "        error_code = 'INSTALLER_ROLLED_BACK'\n"
            "        error_message = f'install-inferbench.sh exited with code {installer_rc} (coordinated rollback completed)'\n\n"
            "    result_obj = {\n"
            "        'upgrade_id': upgrade_id,\n"
            "        'status': status,\n"
            "        'last_phase': last_forward_phase,\n"
            "        'error_code': error_code,\n"
            "        'error_message': error_message,\n"
            "        'output_tail': output_tail,\n"
            "    }\n"
            "    payload = json.dumps(result_obj, ensure_ascii=False).encode('utf-8')\n"
            "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
            "    delivered = False\n"
            "    for _ in range(30):\n"
            "        req = urllib.request.Request(\n"
            "            finalize_url,\n"
            "            data=payload,\n"
            "            headers={'Content-Type': 'application/json', 'X-Cluster-Token': token},\n"
            "            method='POST',\n"
            "        )\n"
            "        try:\n"
            "            with opener.open(req, timeout=10.0) as resp:\n"
            "                if 200 <= resp.status < 300:\n"
            "                    delivered = True\n"
            "                    break\n"
            "        except urllib.error.HTTPError as exc:\n"
            "            try:\n"
            "                with _open_private_log(log_file) as lf:\n"
            "                    lf.write(f'finalize HTTP {exc.code}\\n')\n"
            "            except OSError:\n"
            "                pass\n"
            "            if 400 <= int(exc.code) < 500:\n"
            "                break\n"
            "        except (urllib.error.URLError, OSError):\n"
            "            pass\n"
            "        time.sleep(2.0)\n"
            "    if not delivered:\n"
            "        try:\n"
            "            _write_fallback(fallback_file, result_obj)\n"
            "        except OSError:\n"
            "            pass\n\n"
            "    if lock_fd is not None:\n"
            "        try:\n"
            "            if fcntl is not None:\n"
            "                fcntl.flock(lock_fd, fcntl.LOCK_UN)\n"
            "        except OSError:\n"
            "            pass\n"
            "        try:\n"
            "            os.close(lock_fd)\n"
            "        except OSError:\n"
            "            pass\n"
            "    try:\n"
            "        lock_file.unlink(missing_ok=True)\n"
            "    except OSError:\n"
            "        pass\n"
            "    try:\n"
            "        progress_file.unlink(missing_ok=True)\n"
            "    except OSError:\n"
            "        pass\n"
            "    try:\n"
            "        Path(__file__).unlink(missing_ok=True)\n"
            "    except OSError:\n"
            "        pass\n"
            "    return 0 if status == 'succeeded' else 1\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n"
        )

    def _build_launch_command(
        self,
        upgrade_id: str,
        helper_path: Path,
        *,
        is_root: bool,
        has_systemd: bool,
        systemd_run_bin: str | None,
        sudo_bin: str | None,
        py_exec: str,
    ) -> tuple[list[str], bool]:
        """Return ``(launch_cmd, detached_as_root)`` ensuring cgroup isolation under systemd."""
        unit_name = f"inferbench-plat-{upgrade_id}"
        if has_systemd:
            if not systemd_run_bin:
                raise PlatformUpgradeError(
                    "SYSTEMD_RUN_REQUIRED",
                    "systemd-run is required on systemd hosts to isolate the upgrade worker from control-plane cgroup",
                    status_code=403,
                )
            if is_root:
                return (
                    [
                        systemd_run_bin,
                        "--quiet",
                        "--no-block",
                        "--collect",
                        f"--unit={unit_name}",
                        py_exec,
                        str(helper_path),
                    ],
                    True,
                )
            if sudo_bin:
                return (
                    [
                        sudo_bin,
                        "-n",
                        systemd_run_bin,
                        "--quiet",
                        "--no-block",
                        "--collect",
                        f"--unit={unit_name}",
                        py_exec,
                        str(helper_path),
                    ],
                    True,
                )
            raise PlatformUpgradeError(
                "SYSTEMD_RUN_REQUIRED",
                "sudo is required for non-root systemd hosts to launch the detached upgrade worker",
                status_code=403,
            )
        return ([py_exec, str(helper_path)], is_root)

    def _default_launch_upgrade(self, state: dict[str, Any], package_path: Path) -> None:
        """Spawn a detached stdlib-only Python worker outside the control plane cgroup."""
        upgrade_id = str(state["upgrade_id"])
        is_root = callable(getattr(os, "geteuid", None)) and os.geteuid() == 0
        has_systemd = Path("/run/systemd/system").is_dir()
        systemd_run_bin = shutil.which("systemd-run")
        sudo_bin = shutil.which("sudo")
        py_exec = sys.executable or shutil.which("python3") or "python3"
        helper_path = self.state_dir / f".plat_worker_{upgrade_id}.py"

        cmd, detached_as_root = self._build_launch_command(
            upgrade_id,
            helper_path,
            is_root=is_root,
            has_systemd=has_systemd,
            systemd_run_bin=systemd_run_bin,
            sudo_bin=sudo_bin,
            py_exec=py_exec,
        )
        self._prune_old_worker_logs()
        config = self._build_worker_config(state, package_path, detached_as_root=detached_as_root)
        private_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        token_file = Path(str(config["token_file"]))
        lock_path = Path(str(config["lock_file"]))
        launched = False
        try:
            tok_fd = os.open(str(token_file), private_flags, 0o600)
            try:
                os.fchmod(tok_fd, 0o600)
            except OSError:
                pass
            with os.fdopen(tok_fd, "w", encoding="utf-8") as tfh:
                tfh.write(self._cluster_token)

            # Pre-create lock file owned by Control Plane user so non-root startup can always inspect it.
            try:
                lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(lock_fd)
            except OSError:
                pass

            helper_fd = os.open(str(helper_path), private_flags, 0o700)
            try:
                os.fchmod(helper_fd, 0o700)
            except OSError:
                pass
            with os.fdopen(helper_fd, "w", encoding="utf-8") as hfh:
                hfh.write(self._render_worker_script(config))

            if has_systemd and systemd_run_bin and shutil.which("systemctl"):
                unit_name = f"inferbench-plat-{upgrade_id}.service"
                reset_cmd = (
                    ["systemctl", "reset-failed", unit_name]
                    if is_root
                    else ([sudo_bin, "-n", "systemctl", "reset-failed", unit_name] if sudo_bin else None)
                )
                if reset_cmd:
                    subprocess.run(
                        reset_cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )

            if "--no-block" in cmd:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()[:300]
                    raise RuntimeError(
                        f"systemd-run failed with exit code {proc.returncode}"
                        + (f": {detail}" if detail else "")
                    )
                launched = True
                return

            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            launched = True
        finally:
            if not launched:
                for artifact in (token_file, helper_path, lock_path):
                    try:
                        artifact.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _maybe_trigger_agent_ota(self, state: dict[str, Any]) -> None:
        if not state.get("auto_upgrade_agents") or state.get("rollout_id"):
            return
        raw_bp = str(state.get("busy_policy") or "drain_wait").strip().lower()
        normalized_bp = "drain_wait" if raw_bp in {"", "drain"} else raw_bp
        ota_payload = {
            "target_version": str(state.get("target_version") or __version__),
            "all_outdated": True,
            "canary_first": bool(state.get("canary_first", True)),
            "max_concurrency": max(1, min(8, int(state.get("max_concurrency", 2)))),
            "busy_policy": normalized_bp,
            "drain_timeout_sec": int(state.get("drain_timeout_sec", 600)),
            "failure_threshold": int(state.get("failure_threshold", 2)),
            "allow_downgrade": bool(state.get("allow_downgrade", False)),
        }
        try:
            rollout, _created = self._trigger_agent_ota_fn(
                ota_payload,
                str(state.get("actor_name") or "human"),
                f"plat-{state['upgrade_id']}",
            )
            state["rollout_id"] = str(rollout.get("rollout_id") or "") or None
            state["agent_ota_note"] = "triggered" if state["rollout_id"] else ""
        except Exception as exc:
            code = getattr(exc, "code", "")
            if code == "NO_UPGRADE_TARGETS":
                state["agent_ota_note"] = "no_outdated_agents"
            else:
                state["agent_ota_note"] = f"agent_ota_error:{code or type(exc).__name__}"
                logger.warning("Auto Agent OTA after platform upgrade failed: %s", exc)

    def _resolve_last_phase(
        self,
        state: Mapping[str, Any],
        payload: Mapping[str, Any] | None = None,
    ) -> str:
        if payload is not None:
            raw = str(payload.get("last_phase") or "").strip()
            if raw and raw != "rolling_back":
                return raw
        upgrade_id = str(state.get("upgrade_id") or "").strip()
        if upgrade_id:
            prog = self._read_progress_overlay(upgrade_id)
            if prog is not None:
                if prog["phase"] and prog["phase"] != "rolling_back":
                    return prog["phase"]
                if prog.get("last_phase") and prog["last_phase"] != "rolling_back":
                    return prog["last_phase"]
        prior_last = str(state.get("last_phase") or "").strip()
        if prior_last and prior_last != "rolling_back":
            return prior_last
        cur_phase = str(state.get("phase") or "").strip()
        return cur_phase if cur_phase != "rolling_back" else ""

    def finalize_platform_upgrade(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        upgrade_id = str(payload.get("upgrade_id") or "").strip()
        if not upgrade_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", upgrade_id):
            raise PlatformUpgradeError(
                "INVALID_REQUEST",
                "upgrade_id is required and must match [A-Za-z0-9_-]{1,64}",
                status_code=422,
            )
        status = str(payload.get("status") or "succeeded").strip().lower()
        if status not in TERMINAL_PLATFORM_UPGRADE_STATUSES:
            raise PlatformUpgradeError(
                "INVALID_STATUS",
                f"Finalize status must be one of {sorted(TERMINAL_PLATFORM_UPGRADE_STATUSES)}",
                status_code=422,
            )

        with self._lock:
            state = self._load_state()
            if not state or str(state.get("upgrade_id") or "") != upgrade_id:
                raise PlatformUpgradeError(
                    "UPGRADE_NOT_FOUND",
                    f"Platform upgrade not found: {upgrade_id}",
                    status_code=404,
                )
            if str(state.get("status") or "").lower() in TERMINAL_PLATFORM_UPGRADE_STATUSES:
                return dict(state)

            now = _now_iso()
            last_phase = self._resolve_last_phase(state, payload)
            state["status"] = status
            state["last_phase"] = last_phase
            state["phase"] = "completed" if status == "succeeded" else status
            state["new_version"] = str(payload.get("new_version") or __version__)
            state["error_code"] = str(payload.get("error_code") or "")
            state["error_message"] = str(payload.get("error_message") or "")
            if payload.get("output_tail") is not None:
                state["output_tail"] = str(payload.get("output_tail") or "")[-4000:]
            state["updated_at"] = now
            state["finished_at"] = now
            if status == "succeeded":
                self._maybe_trigger_agent_ota(state)
            self._save_state(state)

        self._emit(
            "platform_upgrade_finalized",
            upgrade_id=upgrade_id,
            status=status,
            rollout_id=state.get("rollout_id"),
            new_version=state.get("new_version"),
        )
        return dict(state)

    def _apply_fallback_if_present(self, state: dict[str, Any], *, now_iso: str) -> dict[str, Any] | None:
        upgrade_id = str(state.get("upgrade_id") or "").strip()
        if not upgrade_id:
            return None
        fb_path = self._worker_fallback_path(upgrade_id)
        if not fb_path.is_file():
            return None
        try:
            fb = json.loads(fb_path.read_text(encoding="utf-8"))
        except OSError as exc:
            logger.warning("Failed to read fallback report %s (retaining file): %s", fb_path, exc)
            return None
        except ValueError:
            try:
                fb_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        if not isinstance(fb, dict):
            try:
                fb_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        status = str(fb.get("status") or "").strip().lower()
        if status not in TERMINAL_PLATFORM_UPGRADE_STATUSES:
            try:
                fb_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        last_phase = self._resolve_last_phase(state, fb)
        state["status"] = status
        state["last_phase"] = last_phase
        state["phase"] = "completed_fallback" if status == "succeeded" else status
        state["new_version"] = __version__
        state["error_code"] = str(fb.get("error_code") or "")
        state["error_message"] = str(fb.get("error_message") or "")
        if fb.get("output_tail") is not None:
            state["output_tail"] = str(fb.get("output_tail") or "")[-4000:]
        state["updated_at"] = now_iso
        state["finished_at"] = now_iso
        if status == "succeeded":
            self._maybe_trigger_agent_ota(state)
        self._save_state(state)
        try:
            fb_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._emit(
            "platform_upgrade_reconciled",
            upgrade_id=upgrade_id,
            status=status,
            rollout_id=state.get("rollout_id"),
        )
        return dict(state)

    def _elapsed_since_start(self, state: Mapping[str, Any], now_dt: datetime) -> float:
        started_raw = str(state.get("started_at") or "")
        if not started_raw:
            return 0.0
        try:
            dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (now_dt - dt).total_seconds())
        except ValueError:
            return self._stale_timeout_sec + 1.0

    def _reconcile_dead_timed_out_state(
        self,
        state: dict[str, Any],
        *,
        now_dt: datetime,
    ) -> dict[str, Any] | None:
        upgrade_id = str(state.get("upgrade_id") or "").strip()
        if upgrade_id and self._is_worker_lock_held(upgrade_id):
            return None
        elapsed = self._elapsed_since_start(state, now_dt)
        if elapsed < self._stale_timeout_sec:
            return None
        now_iso = now_dt.isoformat(timespec="seconds")
        target_version = str(state.get("target_version") or "")
        state["last_phase"] = self._resolve_last_phase(state)
        state["status"] = "failed"
        state["phase"] = "reconciled_timeout"
        state["error_code"] = "UPGRADE_TIMEOUT"
        state["error_message"] = (
            f"Platform upgrade worker exited or timed out without reaching {target_version} (current {__version__})"
        )
        state["updated_at"] = now_iso
        state["finished_at"] = now_iso
        self._save_state(state)
        self._emit(
            "platform_upgrade_reconciled",
            upgrade_id=upgrade_id,
            status="failed",
        )
        return dict(state)

    def reconcile_on_startup(self) -> dict[str, Any] | None:
        with self._lock:
            state = self._load_state()
            if not state:
                return None
            if str(state.get("status") or "").lower() not in ACTIVE_PLATFORM_UPGRADE_STATUSES:
                return None

            upgrade_id = str(state.get("upgrade_id") or "").strip()
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat(timespec="seconds")

            # 1. If the worker finished while HTTP finalize failed, apply its fallback report.
            fallback_applied = self._apply_fallback_if_present(state, now_iso=now_iso)
            if fallback_applied is not None:
                return fallback_applied

            # 2. If the detached worker is still running (holding flock), NEVER force-fail or
            # prematurely mark succeeded — wait for its finalize callback.
            if upgrade_id and self._is_worker_lock_held(upgrade_id):
                state["phase"] = "control_restarted_awaiting_finalize"
                state["updated_at"] = now_iso
                self._save_state(state)
                return dict(state)

            target_version = str(state.get("target_version") or "")
            from_version = str(state.get("from_version") or "").strip()
            if (
                target_version
                and target_version == __version__
                and (not from_version or from_version != target_version)
            ):
                state["status"] = "succeeded"
                state["phase"] = "completed_reconciled"
                state["new_version"] = __version__
                state["updated_at"] = now_iso
                state["finished_at"] = now_iso
                self._maybe_trigger_agent_ota(state)
                self._save_state(state)
                self._emit(
                    "platform_upgrade_reconciled",
                    upgrade_id=upgrade_id,
                    status="succeeded",
                    rollout_id=state.get("rollout_id"),
                )
                return dict(state)

            return self._reconcile_dead_timed_out_state(state, now_dt=now_dt)

    def _read_live_log_tail(self, upgrade_id: str, *, max_chars: int = 4000) -> str:
        if not upgrade_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", upgrade_id):
            return ""
        log_path = self._worker_log_path(upgrade_id)
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(str(log_path), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return ""
                size = st.st_size
                if size > 16384:
                    os.lseek(fd, size - 16384, os.SEEK_SET)
                raw = os.read(fd, 16384)
            finally:
                os.close(fd)
            text = raw.decode("utf-8", errors="replace")[-max_chars:]
            text = re.sub(r"(?i)(Authorization\s*:\s*Bearer\s+)\S+", r"\1***", text)
            text = re.sub(r"(?i)(--(?:token|enroll-code)\s+)\S+", r"\1***", text)
            text = re.sub(r"\b(?:ib|ibnode|ibjoin)_[A-Za-z0-9._-]{8,}\b", "***", text)
            return text
        except OSError:
            return ""

    def _read_progress_overlay(self, upgrade_id: str) -> dict[str, str] | None:
        if not upgrade_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", upgrade_id):
            return None
        prog_path = self._worker_progress_path(upgrade_id)
        if not prog_path.is_file():
            return None
        try:
            raw = json.loads(prog_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or str(raw.get("upgrade_id") or "") != upgrade_id:
            return None
        phase = str(raw.get("phase") or "").strip()
        detail = str(raw.get("phase_detail") or "").strip()
        if not phase:
            return None
        return {
            "phase": phase,
            "phase_detail": detail,
            "last_phase": str(raw.get("last_phase") or "").strip(),
        }

    def _current_agent_seed_arches(self, expected_version: str) -> list[str]:
        if self._agent_packages_fn is None:
            return []
        try:
            packages = list(self._agent_packages_fn() or ())
        except Exception:
            return []
        target = str(expected_version or __version__).strip().lstrip("v")
        arches: set[str] = set()
        for pkg in packages:
            if not isinstance(pkg, Mapping):
                continue
            pkg_ver = str(pkg.get("inferbench_version") or pkg.get("version") or "").strip().lstrip("v")
            arch = _normalize_host_arch(str(pkg.get("arch") or ""))
            if arch and (not target or pkg_ver == target):
                arches.add(arch)
        return sorted(arches)

    def get_platform_upgrade_status(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_reconciled_state_locked()
        if not state:
            idle_res: dict[str, Any] = {
                "status": "idle",
                "active": False,
                "current_version": __version__,
                "host_arch": self._host_arch,
                "live_output_tail": "",
            }
            if self._agent_packages_fn is not None:
                idle_res["agent_seed_arches"] = self._current_agent_seed_arches(__version__)
            return idle_res
        result = dict(state)
        is_active = str(result.get("status") or "").lower() in ACTIVE_PLATFORM_UPGRADE_STATUSES
        result["active"] = is_active
        result["current_version"] = __version__
        result["host_arch"] = self._host_arch
        upgrade_id = str(result.get("upgrade_id") or "").strip()
        if is_active and upgrade_id:
            prog = self._read_progress_overlay(upgrade_id)
            if prog is not None:
                prog_last = str(prog.get("last_phase") or "").strip()
                cur_phase = str(result.get("phase") or "launching")
                prog_phase = prog["phase"]
                if cur_phase == "control_restarted_awaiting_finalize":
                    if _PHASE_ORDER.get(prog_phase, -1) > _PHASE_ORDER["control_restarted_awaiting_finalize"]:
                        result["phase"] = prog_phase
                        result["phase_detail"] = prog["phase_detail"]
                        if prog_last and prog_last != "rolling_back":
                            result["last_phase"] = prog_last
                else:
                    result["phase"] = prog_phase
                    result["phase_detail"] = prog["phase_detail"]
                    if prog_last and prog_last != "rolling_back":
                        result["last_phase"] = prog_last
        live_tail = self._read_live_log_tail(upgrade_id)
        result["live_output_tail"] = live_tail or str(result.get("output_tail") or "")[-4000:]
        if self._agent_packages_fn is not None:
            seed_ver = str(result.get("new_version") or result.get("target_version") or __version__)
            result["agent_seed_arches"] = self._current_agent_seed_arches(seed_ver)
        rollout_id = str(result.get("rollout_id") or "").strip()
        if rollout_id and self._get_rollout_fn is not None:
            try:
                rollout = self._get_rollout_fn(rollout_id)
                result["agent_rollout"] = {
                    "rollout_id": rollout_id,
                    "status": rollout.get("status"),
                    "summary": rollout.get("summary") or {},
                }
            except Exception:
                pass
        return result


__all__ = [
    "ACTIVE_PLATFORM_UPGRADE_STATUSES",
    "INSTALLER_FILENAME_RE",
    "MAX_INSTALLER_SIZE_BYTES",
    "MIN_FREE_DISK_BYTES",
    "PlatformUpgradeError",
    "PlatformUpgradeService",
]
