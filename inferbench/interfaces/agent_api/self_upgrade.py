"""Native, no-SSH Agent self-upgrade (OTA) support.

The Node Agent only accepts a fixed, validated upgrade contract and only
downloads packages from its configured control-plane URL.  All package I/O
and process management stays inside this module so the HTTP service continues
to expose a narrow whitelist of operations.
"""

from __future__ import annotations

import fcntl
import hmac
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.domain.protocol import is_protocol_compatible
from inferbench.domain.versioning import compare_versions, parse_semver
from inferbench.interfaces.agent_api.self_upgrade_runner import (
    launch_detached_upgrader,
    write_run_upgrade_script,
)
from inferbench.interfaces.agent_api.self_upgrade_support import (
    _ACTIVE_STATES,
    _DEFAULT_PACKAGE_SIZE_BYTES,
    _MIB,
    _PACKAGE_ID_RE,
    _READ_TIMEOUT_SEC,
    _SAFE_UPGRADE_ID_RE,
    _SHA256_RE,
    _TERMINAL_STATES,
    _TOTAL_DOWNLOAD_TIMEOUT_SEC,
    AgentUpgradeRequestError,
    _AsyncUpgradeFailure,
    _atomic_write_json,
    _host_arch,
    _nearest_existing,
    _NoRedirect,
    _read_json_mapping,
    _sanitize_upgrade_output,
    _sha256_file,
    _truthy,
    _utc_now,
)

logger = logging.getLogger(__name__)


class NodeAgentSelfUpgrade:
    """State machine, package downloader, and detached upgrader launcher."""

    def __init__(
        self,
        *,
        node_id: str,
        cluster_token: str,
        control_url: str,
        work_root: Path,
        install_root: Path | str,
        env_dir: Path | str,
        service_manager: str,
        is_control_host: bool,
        agent_port: int,
        upgrade_lock: threading.RLock,
        active_leases_fn: Callable[[], Any],
        running_jobs_fn: Callable[[], Any],
        current_version_fn: Callable[[], str] | None = None,
        download_fn: Callable[[dict[str, Any], Path], Path] | None = None,
        launch_fn: Callable[[dict[str, Any], Path], None] | None = None,
    ) -> None:
        self.node_id = node_id
        self.cluster_token = cluster_token
        self.control_url = str(control_url or "").strip().rstrip("/")
        self.work_root = Path(work_root)
        self.install_root = Path(install_root)
        self.env_dir = Path(env_dir)
        self.service_manager = str(service_manager or "auto").strip().lower() or "auto"
        self.is_control_host = bool(is_control_host)
        self.agent_port = int(agent_port)
        self._upgrade_lock = upgrade_lock
        self._active_leases_fn = active_leases_fn
        self._running_jobs_fn = running_jobs_fn
        self._current_version_fn = current_version_fn or (lambda: __version__)
        self._download_fn = download_fn
        self._launch_fn = launch_fn
        self.upgrades_root = self.work_root / "upgrades"
        self.state_path = self.upgrades_root / "state.json"
        self.lock_path = self.upgrades_root / ".upgrade.lock"
        self._upgrade_in_progress = False
        self._threads: set[threading.Thread] = set()
        self._threads_guard = threading.Lock()
        self._stop_event = threading.Event()
        self.upgrades_root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.upgrades_root, 0o700)
        except OSError:
            pass
        self.reconcile_startup_state()

    # ------------------------------------------------------------------
    # Persistent state and startup reconciliation
    # ------------------------------------------------------------------

    def _read_state(self) -> dict[str, Any] | None:
        return _read_json_mapping(self.state_path)

    def _write_state(self, payload: Mapping[str, Any]) -> None:
        _atomic_write_json(self.state_path, payload, mode=0o600)

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {"status": "idle"}

    def _normalized_state(self, raw: Mapping[str, Any] | None) -> dict[str, Any]:
        if not raw:
            return self._idle_state()
        status = str(raw.get("status") or "idle").strip().lower()
        if status not in _ACTIVE_STATES | _TERMINAL_STATES | {"idle"}:
            status = "failed"
        return {
            "upgrade_id": str(raw.get("upgrade_id") or ""),
            "from_version": str(raw.get("from_version") or ""),
            "target_version": str(raw.get("target_version") or ""),
            "status": status,
            "error_code": str(raw.get("error_code") or ""),
            "rolled_back": _truthy(raw.get("rolled_back"), default=False),
            "started_at": raw.get("started_at"),
            "finished_at": raw.get("finished_at"),
            "output_tail": _sanitize_upgrade_output(raw.get("output_tail") or ""),
        }

    def _lock_is_held(self) -> bool:
        """Probe the cross-process upgrade lock without leaving a descriptor open."""

        if not self.lock_path.exists():
            return False
        flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.lock_path, flags)
        except OSError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False
        finally:
            os.close(fd)

    def in_progress(self) -> bool:
        """Return whether a self-upgrade currently owns the Agent."""

        if self._upgrade_in_progress:
            state = self._normalized_state(self._read_state())
            if state["status"] in _TERMINAL_STATES:
                self._upgrade_in_progress = False
        if self._upgrade_in_progress:
            return True
        if self._lock_is_held():
            return True
        state = self._normalized_state(self._read_state())
        return state["status"] in _ACTIVE_STATES

    def reconcile_startup_state(self) -> None:
        """Resolve crash-interrupted states when no detached process holds the lock."""

        with self._upgrade_lock:
            state = self._normalized_state(self._read_state())
            if state["status"] not in _ACTIVE_STATES or self._lock_is_held():
                self._upgrade_in_progress = state["status"] in _ACTIVE_STATES
                return
            now = _utc_now()
            if state["status"] == "downloading":
                state.update(
                    status="failed",
                    error_code="AGENT_RESTARTED_DURING_DOWNLOAD",
                    rolled_back=False,
                    finished_at=now,
                )
            else:
                installed_version = str(self._current_version_fn() or "")
                if installed_version == state["target_version"]:
                    state.update(
                        status="succeeded",
                        error_code="",
                        rolled_back=False,
                        finished_at=now,
                    )
                else:
                    state.update(
                        status="failed",
                        error_code="AGENT_RESTARTED_DURING_INSTALL",
                        rolled_back=False,
                        finished_at=now,
                    )
            self._write_state(state)
            self._upgrade_in_progress = False

    # ------------------------------------------------------------------
    # Synchronous validation and preflight
    # ------------------------------------------------------------------

    @staticmethod
    def _invalid(message: str, *, hint: str = "") -> AgentUpgradeRequestError:
        return AgentUpgradeRequestError(
            code="INVALID_IDENTIFIER",
            message=message,
            status_code=422,
            hint=hint,
        )

    def _normalize_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        upgrade_id = str(payload.get("upgrade_id") or "").strip()
        package_id = str(payload.get("package_id") or "").strip()
        expected_sha256 = str(payload.get("expected_sha256") or "").strip().lower()
        target_version = str(payload.get("target_version") or "").strip()
        if not _SAFE_UPGRADE_ID_RE.fullmatch(upgrade_id):
            raise self._invalid(
                "upgrade_id must match ^upg_[a-z0-9]{12,32}$",
                hint="Use the upgrade_id generated by the control plane.",
            )
        if not _PACKAGE_ID_RE.fullmatch(package_id):
            raise self._invalid("package_id must be a 16-character lowercase hex identifier")
        if not _SHA256_RE.fullmatch(expected_sha256):
            raise self._invalid("expected_sha256 must be a 64-character lowercase hex digest")
        try:
            parse_semver(target_version)
        except ValueError as exc:
            raise self._invalid(str(exc)) from exc
        try:
            size_bytes = int(payload.get("size_bytes") or 0)
        except (TypeError, ValueError) as exc:
            raise self._invalid("size_bytes must be a non-negative integer") from exc
        return {
            "upgrade_id": upgrade_id,
            "package_id": package_id,
            "expected_sha256": expected_sha256,
            "target_version": target_version,
            "size_bytes": size_bytes,
            "allow_downgrade": _truthy(payload.get("allow_downgrade"), default=False),
        }

    def _resolved_service_manager(self) -> str:
        if self.service_manager != "auto":
            return self.service_manager
        if (
            os.geteuid() == 0
            and Path("/run/systemd/system").is_dir()
            and shutil.which("systemctl")
            and shutil.which("systemd-run")
        ):
            return "systemd"
        return "process"

    @staticmethod
    def _path_writable(path: Path) -> bool:
        existing = _nearest_existing(path)
        if not existing.is_dir():
            return False
        return os.access(existing, os.W_OK | os.X_OK)

    def _check_privilege(self) -> None:
        resolved = self._resolved_service_manager()
        paths = [
            self.install_root,
            self.env_dir,
            self.work_root,
            self.install_root / "bin",
            self.install_root / "run",
        ]
        if resolved == "systemd":
            paths.append(Path("/etc/systemd/system"))
            if not (shutil.which("systemctl") and shutil.which("systemd-run")):
                raise AgentUpgradeRequestError(
                    code="UPGRADE_PRIVILEGE_DENIED",
                    message="systemd mode requires passwordless systemctl and systemd-run access",
                    status_code=403,
                    hint="Run the Agent as root or use --service-manager process.",
                )
            try:
                probe = subprocess.run(
                    ["systemd-run", "--version"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                probe = None
            if probe is None or probe.returncode != 0:
                raise AgentUpgradeRequestError(
                    code="UPGRADE_PRIVILEGE_DENIED",
                    message="systemd-run --version probe failed",
                    status_code=403,
                    hint="Verify systemd-run is callable or use --service-manager process.",
                )
        if not all(self._path_writable(path) for path in paths):
            raise AgentUpgradeRequestError(
                code="UPGRADE_PRIVILEGE_DENIED",
                message="Agent runtime identity lacks write access to upgrade paths",
                status_code=403,
                hint="Verify install_root, env_dir, run_dir, unit directory, and work_root permissions.",
            )

    def _check_disk(self, size_bytes: int) -> None:
        declared = size_bytes if size_bytes > 0 else _DEFAULT_PACKAGE_SIZE_BYTES
        work_existing = _nearest_existing(self.work_root)
        install_existing = _nearest_existing(self.install_root)
        work_usage = shutil.disk_usage(work_existing)
        install_usage = shutil.disk_usage(install_existing)
        try:
            same_fs = work_existing.stat().st_dev == install_existing.stat().st_dev
        except OSError:
            same_fs = False
        if same_fs:
            required = max(2048 * _MIB, math.ceil(3.5 * declared))
            if min(work_usage.free, install_usage.free) < required:
                raise AgentUpgradeRequestError(
                    code="INSUFFICIENT_DISK_SPACE",
                    message=(
                        f"Need at least {required} bytes free for upgrade; "
                        f"work_root={work_usage.free}, install_root={install_usage.free}"
                    ),
                    status_code=507,
                )
            return
        work_required = max(1024 * _MIB, math.ceil(1.5 * declared))
        install_required = max(2048 * _MIB, math.ceil(2.5 * declared))
        if work_usage.free < work_required or install_usage.free < install_required:
            raise AgentUpgradeRequestError(
                code="INSUFFICIENT_DISK_SPACE",
                message=(
                    f"Need work_root >= {work_required} and install_root >= {install_required} bytes free; "
                    f"work_root={work_usage.free}, install_root={install_usage.free}"
                ),
                status_code=507,
            )

    def _has_work(self) -> bool:
        try:
            leases = self._active_leases_fn()
        except Exception:
            return True
        try:
            jobs = self._running_jobs_fn()
        except Exception:
            return True
        return bool(leases) or bool(jobs)

    def _fail_state(
        self,
        state: dict[str, Any],
        *,
        code: str,
        status: str = "failed",
        rolled_back: bool = False,
        output_tail: str = "",
    ) -> dict[str, Any]:
        updated = dict(state)
        updated.update(
            status=status,
            error_code=code,
            rolled_back=bool(rolled_back),
            output_tail=_sanitize_upgrade_output(output_tail),
            finished_at=_utc_now(),
        )
        self._upgrade_in_progress = False
        self._write_state(updated)
        return updated

    def start(self, payload: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        """Synchronously validate an OTA request and start asynchronous download."""

        request = self._normalize_request(payload)
        upgrade_id = request["upgrade_id"]
        with self._upgrade_lock:
            existing = self._normalized_state(self._read_state())
            # Idempotency is deliberately checked before the cross-process lock
            # and busy checks: network retries for the same attempt must not turn
            # into UPGRADE_IN_PROGRESS while the download/install is active.
            if existing.get("upgrade_id") == upgrade_id:
                self._upgrade_in_progress = existing["status"] in _ACTIVE_STATES
                return existing, False
            if existing["status"] in _ACTIVE_STATES or self._lock_is_held():
                raise AgentUpgradeRequestError(
                    code="UPGRADE_IN_PROGRESS",
                    message="Another Agent upgrade is already in progress",
                    status_code=409,
                    retryable=True,
                )
            if self.is_control_host:
                raise AgentUpgradeRequestError(
                    code="CO_LOCATED_CONTROL_HOST",
                    message="Agents co-located with the control plane upgrade with the control plane",
                    status_code=409,
                )
            if self._has_work():
                raise AgentUpgradeRequestError(
                    code="AGENT_BUSY",
                    message="Node has active leases or running jobs and cannot self-upgrade",
                    status_code=409,
                    retryable=True,
                )
            current_version = str(self._current_version_fn() or __version__)
            try:
                cmp = compare_versions(request["target_version"], current_version)
            except ValueError:
                cmp = -1
            if cmp < 0 and not request["allow_downgrade"]:
                raise AgentUpgradeRequestError(
                    code="DOWNGRADE_NOT_ALLOWED",
                    message=(
                        f"Target {request['target_version']} is older than current {current_version}; "
                        "set allow_downgrade=true to permit an operator-approved rollback"
                    ),
                    status_code=422,
                )
            self._check_privilege()
            self._check_disk(int(request["size_bytes"]))
            now = _utc_now()
            state: dict[str, Any] = {
                "upgrade_id": upgrade_id,
                "from_version": current_version,
                "target_version": request["target_version"],
                "status": "downloading",
                "error_code": "",
                "rolled_back": False,
                "started_at": now,
                "finished_at": None,
                "output_tail": "",
            }
            self._write_state(state)
            self._upgrade_in_progress = True
        thread = threading.Thread(
            target=self._run_download_and_install,
            args=(dict(request), dict(state)),
            name=f"inferbench-agent-upgrade-{upgrade_id}",
            daemon=True,
        )
        with self._threads_guard:
            self._threads.add(thread)
        thread.start()
        return {"upgrade_id": upgrade_id, "status": "accepted"}, True

    def status(self) -> dict[str, Any]:
        with self._upgrade_lock:
            return self._normalized_state(self._read_state())

    # ------------------------------------------------------------------
    # Download, integrity verification, and detached execution
    # ------------------------------------------------------------------

    def _upgrade_dir(self, upgrade_id: str) -> Path:
        if not _SAFE_UPGRADE_ID_RE.fullmatch(upgrade_id):
            raise ValueError(f"Invalid upgrade_id: {upgrade_id!r}")
        root = self.upgrades_root.resolve()
        target = (root / upgrade_id).resolve()
        if target.parent != root:
            raise ValueError(f"Invalid upgrade directory: {upgrade_id!r}")
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        return target

    def _download_package(self, request: dict[str, Any], part_path: Path) -> Path:
        if self._download_fn is not None:
            package = Path(self._download_fn(request, part_path))
            return package
        if not self.control_url:
            raise _AsyncUpgradeFailure("DOWNLOAD_FAILED", "control_url is not configured")
        encoded_id = urllib.parse.quote(request["package_id"], safe="")
        url = f"{self.control_url}/v1/nodes/agent-packages/{encoded_id}/download"
        opener = urllib.request.build_opener(_NoRedirect())
        deadline = time.monotonic() + _TOTAL_DOWNLOAD_TIMEOUT_SEC
        last_error = "download did not run"
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = "total download timeout exceeded"
                break
            offset = part_path.stat().st_size if part_path.exists() else 0
            headers = {
                "Accept": "application/octet-stream",
                "X-Cluster-Token": self.cluster_token,
                "X-Protocol-Version": PROTOCOL_VERSION,
            }
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with opener.open(req, timeout=min(_READ_TIMEOUT_SEC, max(1.0, remaining))) as resp:
                    status_code = int(getattr(resp, "status", getattr(resp, "code", 200)))
                    if status_code == 206:
                        content_range = str(resp.headers.get("Content-Range") or "")
                        match = re.match(r"bytes\s+(\d+)-", content_range, re.IGNORECASE)
                        if offset <= 0 or (match is not None and int(match.group(1)) != offset):
                            raise _AsyncUpgradeFailure(
                                "DOWNLOAD_FAILED",
                                "control plane returned an invalid partial-content range",
                            )
                        mode = "ab"
                    elif status_code == 200:
                        # The server ignored Range: restart from byte zero.
                        mode = "wb"
                    else:
                        raise _AsyncUpgradeFailure(
                            "DOWNLOAD_FAILED", f"unexpected package download HTTP {status_code}"
                        )
                    with part_path.open(mode) as stream:
                        while True:
                            if time.monotonic() > deadline:
                                raise _AsyncUpgradeFailure("DOWNLOAD_FAILED", "total download timeout exceeded")
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            stream.write(chunk)
                        stream.flush()
                        try:
                            os.fsync(stream.fileno())
                        except OSError:
                            pass
                return part_path
            except _AsyncUpgradeFailure as exc:
                last_error = str(exc)
                if exc.code == "DOWNLOAD_FAILED" and "invalid partial" in last_error:
                    part_path.unlink(missing_ok=True)
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code in {401, 403, 404}:
                    break
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_error = str(exc)
            if attempt < 2:
                time.sleep(min(2.0 ** attempt, max(0.0, deadline - time.monotonic())))
        raise _AsyncUpgradeFailure("DOWNLOAD_FAILED", last_error)

    def _verify_package(
        self,
        request: Mapping[str, Any],
        downloaded_path: Path,
    ) -> Path:
        expected_size = int(request.get("size_bytes") or 0)
        try:
            actual_size = downloaded_path.stat().st_size
        except OSError as exc:
            raise _AsyncUpgradeFailure("PACKAGE_INTEGRITY_FAILED", str(exc)) from exc
        if expected_size > 0 and actual_size != expected_size:
            raise _AsyncUpgradeFailure(
                "PACKAGE_INTEGRITY_FAILED",
                f"package size mismatch: expected {expected_size}, got {actual_size}",
            )
        actual_sha256 = _sha256_file(downloaded_path)
        if not hmac.compare_digest(actual_sha256, str(request["expected_sha256"])):
            raise _AsyncUpgradeFailure(
                "PACKAGE_INTEGRITY_FAILED",
                "downloaded package SHA-256 does not match expected_sha256",
            )
        try:
            with tarfile.open(downloaded_path, "r:gz") as archive:
                member = archive.extractfile("kit_manifest.json")
                if member is None:
                    raise ValueError("kit_manifest.json is missing")
                manifest = json.loads(member.read().decode("utf-8"))
        except (OSError, tarfile.TarError, KeyError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _AsyncUpgradeFailure("PACKAGE_INTEGRITY_FAILED", str(exc)) from exc
        if not isinstance(manifest, dict):
            raise _AsyncUpgradeFailure("PACKAGE_INTEGRITY_FAILED", "kit_manifest.json must be an object")
        expected_arch = _host_arch()
        if str(manifest.get("arch") or "").strip().lower() != expected_arch:
            raise _AsyncUpgradeFailure(
                "PACKAGE_INTEGRITY_FAILED",
                f"package arch {manifest.get('arch')!r} does not match host {expected_arch!r}",
            )
        if str(manifest.get("role") or "").strip().lower() not in {"agent", "all"}:
            raise _AsyncUpgradeFailure("PACKAGE_INTEGRITY_FAILED", "package role must be agent or all")
        if manifest.get("self_contained") is not True:
            raise _AsyncUpgradeFailure("PACKAGE_INTEGRITY_FAILED", "package is not self_contained")
        if str(manifest.get("inferbench_version") or "").strip() != str(request["target_version"]):
            raise _AsyncUpgradeFailure(
                "PACKAGE_INTEGRITY_FAILED",
                "package inferbench_version does not match target_version",
            )
        protocol_version = str(manifest.get("protocol_version") or "").strip()
        if protocol_version and not is_protocol_compatible(protocol_version, PROTOCOL_VERSION):
            raise _AsyncUpgradeFailure(
                "PACKAGE_INTEGRITY_FAILED",
                f"package protocol_version {protocol_version!r} is incompatible",
            )
        final_path = downloaded_path.with_name("package.tar.gz")
        if downloaded_path != final_path:
            os.replace(downloaded_path, final_path)
        return final_path

    def _run_download_and_install(self, request: dict[str, Any], state: dict[str, Any]) -> None:
        upgrade_id = str(request["upgrade_id"])
        upgrade_dir = self._upgrade_dir(upgrade_id)
        part_path = upgrade_dir / "package.tar.gz.part"
        package_path: Path | None = None
        try:
            try:
                downloaded = self._download_package(request, part_path)
                package_path = self._verify_package(request, downloaded)
            except _AsyncUpgradeFailure as exc:
                self._cleanup_package_files(upgrade_dir)
                with self._upgrade_lock:
                    self._fail_state(state, code=exc.code, output_tail=str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - async boundary must persist failures
                logger.exception("Agent self-upgrade download failed")
                self._cleanup_package_files(upgrade_dir)
                with self._upgrade_lock:
                    self._fail_state(state, code="DOWNLOAD_FAILED", output_tail=str(exc))
                return

            with self._upgrade_lock:
                if self._has_work():
                    self._cleanup_package_files(upgrade_dir)
                    self._fail_state(state, code="AGENT_BUSY")
                    return
                installing = dict(state)
                installing.update(
                    status="installing",
                    error_code="",
                    finished_at=None,
                )
                self._write_state(installing)
                state = installing
                self._upgrade_in_progress = True

            run_script = self._write_run_upgrade_script(request, package_path)
            try:
                self._launch_detached(request, run_script)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Failed to launch detached Agent upgrader")
                self._cleanup_package_files(upgrade_dir)
                with self._upgrade_lock:
                    self._fail_state(state, code="INSTALL_FAILED", output_tail=str(exc))
                return
        finally:
            with self._threads_guard:
                self._threads.discard(threading.current_thread())

    @staticmethod
    def _cleanup_package_files(upgrade_dir: Path) -> None:
        for name in ("package.tar.gz.part", "package.tar.gz"):
            try:
                (upgrade_dir / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _write_run_upgrade_script(
        self,
        request: Mapping[str, Any],
        package_path: Path,
    ) -> Path:
        upgrade_id = str(request["upgrade_id"])
        upgrade_dir = self._upgrade_dir(upgrade_id)
        return write_run_upgrade_script(
            upgrade_dir=upgrade_dir,
            lock_path=self.lock_path,
            state_path=self.state_path,
            upgrade_id=upgrade_id,
            target_version=str(request["target_version"]),
            package_path=package_path,
            bootstrap_path=self.install_root / "current" / "deploy" / "bootstrap-agent.sh",
            install_root=self.install_root,
            env_dir=self.env_dir,
            work_root=self.work_root,
            service_manager=self._resolved_service_manager(),
            allow_non_root=bool(os.geteuid() != 0),
        )

    def _launch_detached(self, request: Mapping[str, Any], script_path: Path) -> None:
        if self._launch_fn is not None:
            self._launch_fn(dict(request), script_path)
            return
        launch_detached_upgrader(
            manager=self._resolved_service_manager(),
            upgrade_id=str(request["upgrade_id"]),
            script_path=script_path,
        )

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._threads_guard:
            threads = list(self._threads)
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=0.5)


__all__ = ["AgentUpgradeRequestError", "NodeAgentSelfUpgrade"]
