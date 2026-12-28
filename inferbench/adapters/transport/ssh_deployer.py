"""Pure-stdlib SSH/SCP deployer for pushing and installing InferBench Agent packages.

Uses system OpenSSH (`ssh`/`scp`) with an ephemeral `SSH_ASKPASS` script so passwords
never appear in process argv, SQLite state, SSE events, or HTTP responses.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as _secrets
import shlex
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inferbench.domain.versioning import parse_semver

_VALID_EXTS = (".run", ".tar.gz")
_PACKAGE_INDEX_NAME = ".package_index.json"
_PACKAGE_INDEX_SCHEMA = 1
_MAX_OUTPUT_CHARS = 4000
_TIMEOUT_RETURNCODE = 124
_CANCELLED_RETURNCODE = 130
_KNOWN_HOSTS_WARNING_RE = re.compile(
    r"^\s*Warning:\s*Permanently added .* to the list of known hosts\.?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SshDeployRequest:
    node_id: str
    host_ip: str
    ssh_host: str
    ssh_port: int
    ssh_user: str
    ssh_password: str
    arch: str
    vendor: str
    agent_port: int
    control_url: str
    cluster_token: str
    auto_install: bool = True
    package_path: str | None = None
    remote_dir: str = "/tmp/inferbench-deploy"
    connect_timeout_sec: int = 15
    push_timeout_sec: int = 300
    install_timeout_sec: int = 240


@dataclass(frozen=True)
class SshDeployResult:
    status: str  # "pushed" | "installed" | "failed"
    is_root: bool
    installed: bool
    package_name: str
    package_path: str
    remote_path: str
    manual_install_command: str
    message: str
    output_tail: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "is_root": self.is_root,
            "installed": self.installed,
            "package_name": self.package_name,
            "package_path": self.package_path,
            "remote_path": self.remote_path,
            "manual_install_command": self.manual_install_command,
            "message": self.message,
            "output_tail": self.output_tail,
            "error": self.error,
        }


def _infer_package_arch(filename: str) -> str:
    low = filename.lower()
    if "aarch64" in low or "arm64" in low:
        return "aarch64"
    if "x86_64" in low or "amd64" in low:
        return "x86_64"
    return "unknown"


def _package_kind(filename: str) -> str:
    low = filename.lower()
    if low.endswith(".run"):
        return "run"
    if low.endswith(".tar.gz"):
        return "tar_gz"
    return "unknown"


def _is_candidate_agent_package(path: Path) -> bool:
    if not path.is_file():
        return False
    low = path.name.lower()
    if not low.endswith(".tar.gz") or not low.startswith("inferbench-agent-"):
        return False
    return _infer_package_arch(path.name) in {"x86_64", "aarch64"}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect_agent_package(path: Path) -> dict[str, Any] | None:
    """Read a canonical agent manifest and return its public package record."""

    try:
        st = path.stat()
        with tarfile.open(path, "r:gz") as archive:
            member = archive.extractfile("kit_manifest.json")
            if member is None:
                return None
            manifest = json.loads(member.read().decode("utf-8"))
    except (OSError, tarfile.TarError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    arch = str(manifest.get("arch") or "").strip().lower()
    version = str(manifest.get("inferbench_version") or "").strip()
    protocol_version = str(manifest.get("protocol_version") or "").strip()
    role = str(manifest.get("role") or "").strip().lower()
    kit = str(manifest.get("kit") or "").strip().lower()
    if arch not in {"x86_64", "aarch64"} or arch != _infer_package_arch(path.name):
        return None
    if not version or not protocol_version or role != "agent" or kit != "inferbench-agent":
        return None
    try:
        parse_semver(version)
    except ValueError:
        return None
    sha256 = _sha256_file(path)
    return {
        "filename": path.name,
        "path": str(path.resolve()),
        "arch": arch,
        "kind": "tar_gz",
        "size_bytes": int(st.st_size),
        "mtime": float(st.st_mtime),
        "package_id": sha256[:16],
        "inferbench_version": version,
        "protocol_version": protocol_version,
        "sha256": sha256,
        "role": role,
        "self_contained": bool(manifest.get("self_contained") is True),
    }


def _load_package_index(directory: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads((directory / _PACKAGE_INDEX_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != _PACKAGE_INDEX_SCHEMA:
        return {}
    entries = raw.get("entries")
    return dict(entries) if isinstance(entries, dict) else {}


def _write_package_index(directory: Path, entries: dict[str, dict[str, Any]]) -> None:
    payload = {"schema": _PACKAGE_INDEX_SCHEMA, "entries": entries}
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=".package_index.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            tmp_path = Path(stream.name)
        os.replace(tmp_path, directory / _PACKAGE_INDEX_NAME)
        tmp_path = None
    except OSError:
        pass
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def discover_agent_packages(
    search_dirs: Sequence[Path],
    *,
    arch: str | None = None,
) -> list[dict[str, Any]]:
    """Discover metadata-rich canonical ``inferbench-agent-*.tar.gz`` archives."""
    seen: set[Path] = set()
    items: list[tuple[tuple[int, Any, float], dict[str, Any]]] = []
    want_arch = (arch or "").strip().lower()

    for raw_dir in search_dirs:
        directory = Path(raw_dir)
        if not directory.is_dir():
            continue
        cached_entries = _load_package_index(directory)
        next_entries: dict[str, dict[str, Any]] = {}
        for entry in directory.iterdir():
            if not _is_candidate_agent_package(entry):
                continue
            try:
                resolved = entry.resolve()
                st = resolved.stat()
            except OSError:
                continue
            if resolved in seen:
                continue
            signature = {"size_bytes": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
            cached = cached_entries.get(resolved.name)
            if (
                isinstance(cached, dict)
                and cached.get("signature") == signature
                and isinstance(cached.get("record"), dict)
            ):
                rec = dict(cached["record"])
            else:
                inspected = _inspect_agent_package(resolved)
                if inspected is None:
                    continue
                rec = inspected
            seen.add(resolved)
            rec["path"] = str(resolved)
            next_entries[resolved.name] = {"signature": signature, "record": rec}
            arch_match = 1 if (want_arch and rec["arch"] == want_arch) else 0
            version = parse_semver(str(rec["inferbench_version"]))
            items.append(((arch_match, version, float(rec["mtime"])), rec))
        _write_package_index(directory, next_entries)

    items.sort(key=lambda pair: pair[0], reverse=True)
    return [rec for _, rec in items]


def resolve_agent_package(
    search_dirs: Sequence[Path],
    *,
    arch: str,
    explicit_path: str | None = None,
) -> Path:
    """Resolve the local agent installer package path or raise FileNotFoundError/ValueError."""
    if explicit_path and explicit_path.strip():
        candidate = Path(explicit_path.strip()).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"Agent package not found: {candidate}")
        if not any(candidate.name.lower().endswith(ext) for ext in _VALID_EXTS):
            raise ValueError(f"Unsupported agent package extension (expected .run or .tar.gz): {candidate.name}")
        explicit_arch = _infer_package_arch(candidate.name)
        if candidate.name.lower().endswith(".tar.gz"):
            inspected = _inspect_agent_package(candidate)
            if inspected is not None:
                explicit_arch = str(inspected.get("arch") or explicit_arch)
        want = arch.strip().lower()
        if not want or explicit_arch != want:
            raise ValueError(
                f"所选安装包架构（{explicit_arch}）与目标节点架构（{want}）不一致：{candidate.name}；"
                f"请改选或上传 {want} 安装包"
            )
        return candidate.resolve()

    discovered = discover_agent_packages(search_dirs, arch=arch)
    want_arch = arch.strip().lower()
    matching = [item for item in discovered if item["arch"] == want_arch]
    if matching:
        return Path(matching[0]["path"])
    other_arches = sorted(
        {str(item["arch"]) for item in discovered if item["arch"] != want_arch}
    )
    if other_arches:
        detail = f"当前仅有 {'/'.join(other_arches)} 安装包"
    elif discovered:
        detail = "当前仅有未标注架构的安装包，无法匹配目标架构"
    else:
        detail = "控制面尚未检测到任何预置安装包"
    dirs_text = ", ".join(str(d) for d in search_dirs[:3])
    hint_name = f"inferbench-agent-{want_arch}-*.tar.gz"
    raise FileNotFoundError(
        f"未找到 {want_arch} 架构的 Agent 安装包（角色 .tar.gz 归档）：{detail}。"
        f"请在 Web UI 点击「上传安装包」上传 {hint_name}，或放入：{dirs_text}"
    )


def build_remote_install_command(
    *,
    remote_pkg_path: str,
    remote_dir: str,
    control_url: str,
    cluster_token: str = "",
    token_file_path: str = "",
    node_id: str,
    host_ip: str,
    vendor: str,
    agent_port: int,
    include_sudo_for_display: bool = False,
    redact_token_path: bool = True,
    delete_token_file: bool = False,
) -> tuple[str, str]:
    """Return (executable_command, redacted_display_command) for remote agent installation.

    Never embeds ``cluster_token`` in argv; always uses ``--token-file``.
    """
    del cluster_token  # Intentionally never placed into shell argv.
    q_pkg = shlex.quote(remote_pkg_path)
    q_dir = shlex.quote(remote_dir)
    q_tok = shlex.quote(token_file_path or f"{remote_dir.rstrip('/')}/inferbench.token")
    common_flags = [
        "--control-url",
        shlex.quote(control_url),
        "--node-id",
        shlex.quote(node_id),
        "--host-ip",
        shlex.quote(host_ip),
        "--vendor",
        shlex.quote(vendor),
        "--port",
        str(int(agent_port)),
    ]
    if delete_token_file:
        common_flags.append("--delete-token-file")
    exec_flags = ["--token-file", q_tok, *common_flags]
    disp_tok = shlex.quote("<TOKEN_FILE_0600>") if redact_token_path else q_tok
    disp_flags = ["--token-file", disp_tok, *common_flags]

    prefix = "sudo " if include_sudo_for_display else ""
    if remote_pkg_path.lower().endswith(".run"):
        # Both the compat agent .run and the unified installer .run accept
        # ``--mode agent``; without it the unified installer would default to
        # ``all`` and install a second control plane on the compute node.
        exec_cmd = f"bash {q_pkg} --mode agent {' '.join(exec_flags)}"
        disp_cmd = f"{prefix}bash {q_pkg} --mode agent {' '.join(disp_flags)}"
        return exec_cmd, disp_cmd

    bootstrap_rel = "deploy/bootstrap-agent.sh"
    bootstrap_path = f"{remote_dir.rstrip('/')}/{bootstrap_rel}"
    q_bootstrap = shlex.quote(bootstrap_path)
    exec_cmd = (
        f"tar -xzf {q_pkg} -C {q_dir} {bootstrap_rel} && "
        f"bash {q_bootstrap} --kit-tar {q_pkg} {' '.join(exec_flags)}"
    )
    disp_cmd = (
        f"tar -xzf {q_pkg} -C {q_dir} {bootstrap_rel} && "
        f"{prefix}bash {q_bootstrap} --kit-tar {q_pkg} {' '.join(disp_flags)}"
    )
    return exec_cmd, disp_cmd


def _sanitize_output(text: str, *, secrets: Sequence[str]) -> str:
    cleaned = text or ""
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    if len(cleaned) > _MAX_OUTPUT_CHARS:
        return cleaned[-_MAX_OUTPUT_CHARS:]
    return cleaned


def _clean_ssh_output(text: str, *, secrets: Sequence[str]) -> str:
    """Strip harmless known_hosts warnings before truncating and redacting output."""

    lines = [
        line
        for line in (text or "").splitlines()
        if not _KNOWN_HOSTS_WARNING_RE.match(line)
    ]
    return _sanitize_output("\n".join(lines), secrets=secrets).strip()


def _classify_ssh_failure(output: str) -> str:
    low = (output or "").lower()
    if (
        "permission denied" in low
        or "authentication failed" in low
        or "no supported authentication methods" in low
        or "too many authentication failures" in low
    ):
        return (
            "SSH 认证失败：账号或密码不正确，或目标机 sshd 禁止该用户密码登录（root 常见为 "
            "PermitRootLogin prohibit-password）。请核对账号密码，或在控制机配置可登录目标机的 "
            "SSH 密钥（密码留空即可尝试密钥登录）。"
        )
    if "connection refused" in low:
        return "SSH 连接被拒绝：目标机 sshd 未监听该端口，请核对 SSH 端口与服务状态。"
    if "timed out" in low or "timeout" in low or "no route to host" in low or "network is unreachable" in low:
        return "SSH 连接超时或网络不可达：请检查目标机 IP、SSH 端口、防火墙与路由。"
    if "could not resolve hostname" in low or "name or service not known" in low or "nodename nor servname" in low:
        return "SSH 主机名解析失败：请检查节点 IP / 主机名。"
    if "connection reset" in low or "kex_exchange_identification" in low or "connection closed" in low:
        return "SSH 握手失败：目标端口可能不是 SSH 服务，或连接被中间设备中断。"
    if "host key verification failed" in low:
        return "SSH 主机密钥校验失败：请核对目标主机身份。"
    return "SSH 连接或认证失败。"


def _ssh_options(connect_timeout_sec: int, *, password_auth: bool) -> list[str]:
    """Build OpenSSH options; allow key auth always, add password auth only when provided."""

    options = [
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        f"ConnectTimeout={int(connect_timeout_sec)}",
        "-o",
        "NumberOfPasswordPrompts=1",
    ]
    if password_auth:
        options += [
            "-o",
            "PreferredAuthentications=publickey,password,keyboard-interactive",
        ]
    else:
        options += [
            "-o",
            "BatchMode=yes",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "PreferredAuthentications=publickey",
        ]
    return options


class SshAgentDeployer:
    """Push InferBench agent installers over SSH/SCP and optionally install as root."""

    def __init__(self, search_dirs: Sequence[Path]) -> None:
        self._search_dirs = tuple(Path(d) for d in search_dirs)

    @property
    def search_dirs(self) -> tuple[Path, ...]:
        return self._search_dirs

    def list_packages(self, *, arch: str | None = None) -> list[dict[str, Any]]:
        return discover_agent_packages(self._search_dirs, arch=arch)

    def _get_active_cancel_event(self) -> threading.Event | None:
        tls = getattr(self, "_active_cancel", None)
        return getattr(tls, "event", None) if tls is not None else None

    def _run_with_password(
        self,
        cmd: Sequence[str],
        *,
        password: str,
        timeout_sec: int,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cancel_event = self._get_active_cancel_event()
        if cancel_event is not None and cancel_event.is_set():
            return subprocess.CompletedProcess(list(cmd), _CANCELLED_RETURNCODE, stdout="cancelled", stderr="")
        env = dict(os.environ)
        if password:
            with tempfile.TemporaryDirectory(prefix="inferbench-askpass-") as tmp_dir:
                askpass = Path(tmp_dir) / "askpass.sh"
                askpass.write_text("#!/bin/sh\nprintf '%s\\n' \"$_INFERBENCH_SSH_PW\"\n", encoding="utf-8")
                os.chmod(askpass, stat.S_IRWXU)
                env["_INFERBENCH_SSH_PW"] = password
                env["SSH_ASKPASS"] = str(askpass)
                env["SSH_ASKPASS_REQUIRE"] = "force"
                env["DISPLAY"] = env.get("DISPLAY") or "inferbench:0"
                return self._exec(
                    cmd,
                    env=env,
                    timeout_sec=timeout_sec,
                    stdin_text=stdin_text,
                    cancel_event=cancel_event,
                )
        env.pop("_INFERBENCH_SSH_PW", None)
        env.pop("SSH_ASKPASS", None)
        env.pop("SSH_ASKPASS_REQUIRE", None)
        return self._exec(
            cmd,
            env=env,
            timeout_sec=timeout_sec,
            stdin_text=stdin_text,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _exec(
        cmd: Sequence[str],
        *,
        env: dict[str, str],
        timeout_sec: int,
        stdin_text: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if cancel_event is None:
            try:
                return subprocess.run(
                    list(cmd),
                    input=stdin_text if stdin_text is not None else None,
                    stdin=None if stdin_text is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout_sec,
                    env=env,
                    start_new_session=True,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                partial = exc.stdout or ""
                if isinstance(partial, bytes):
                    partial = partial.decode("utf-8", errors="replace")
                detail = f"command timed out after {timeout_sec}s"
                output = f"{partial.rstrip()}\n{detail}".strip()
                return subprocess.CompletedProcess(list(cmd), _TIMEOUT_RETURNCODE, stdout=output, stderr="")

        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=True,
        )
        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except OSError:
                pass
        deadline = time.monotonic() + max(1, int(timeout_sec))
        while proc.poll() is None:
            if cancel_event.is_set():
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
                try:
                    out, _ = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    out, _ = proc.communicate()
                return subprocess.CompletedProcess(list(cmd), _CANCELLED_RETURNCODE, stdout=out or "cancelled", stderr="")
            if time.monotonic() >= deadline:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
                try:
                    out, _ = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    out, _ = proc.communicate()
                detail = f"command timed out after {timeout_sec}s"
                output = f"{(out or '').rstrip()}\n{detail}".strip()
                return subprocess.CompletedProcess(list(cmd), _TIMEOUT_RETURNCODE, stdout=output, stderr="")
            time.sleep(0.2)
        out, _ = proc.communicate()
        return subprocess.CompletedProcess(list(cmd), int(proc.returncode or 0), stdout=out or "", stderr="")

    def probe_host(
        self,
        *,
        ssh_host: str,
        ssh_port: int = 22,
        ssh_user: str,
        ssh_password: str,
        connect_timeout_sec: int = 10,
    ) -> dict[str, Any]:
        """Verify SSH credentials and auto-detect remote UID, arch, hostname, accelerator vendor, and install state."""
        if not shutil.which("ssh"):
            raise RuntimeError("OpenSSH client (`ssh`) is not installed on the Control Plane host")
        for val_name, val in (("ssh_host", ssh_host), ("ssh_user", ssh_user)):
            if not val.strip():
                raise ValueError(f"{val_name} is required")
            if "\n" in val or "\r" in val:
                raise ValueError(f"Newline characters are not permitted in {val_name}")
        if not (1 <= int(ssh_port) <= 65535):
            raise ValueError("ssh_port must be between 1 and 65535")

        ssh_common = _ssh_options(connect_timeout_sec, password_auth=bool(ssh_password))
        target = f"{ssh_user.strip()}@{ssh_host.strip()}"
        probe_cmd = (
            "v=cpu; c=0; "
            "if command -v hy-smi >/dev/null 2>&1; then v=hygon; c=$(hy-smi -L 2>/dev/null | grep -cE '^Card|DCU|Device' || true); "
            "elif command -v npu-smi >/dev/null 2>&1; then v=ascend; c=$(npu-smi info -l 2>/dev/null | awk -F: '/Total Count/{gsub(/[^0-9]/,\"\",$2); print $2; exit}'); "
            "elif command -v nvidia-smi >/dev/null 2>&1; then v=nvidia; c=$(nvidia-smi -L 2>/dev/null | wc -l | tr -d ' '); fi; "
            "s=0; if [ \"$(id -u)\" = 0 ] || sudo -n true >/dev/null 2>&1; then s=1; fi; "
            "iv=''; if [ -f /opt/inferbench/current/VERSION ]; then iv=$(head -n 1 /opt/inferbench/current/VERSION 2>/dev/null | tr -d '\r\n'); fi; "
            "printf '%s|%s|%s|%s|%s|%s|%s|%s\\n' \"$(id -un)\" \"$(id -u)\" \"$(uname -m)\" \"$(hostname)\" \"$v\" \"${c:-0}\" \"$s\" \"$iv\""
        )
        proc = self._run_with_password(
            ["ssh", *ssh_common, "-p", str(int(ssh_port)), target, probe_cmd],
            password=ssh_password,
            timeout_sec=int(connect_timeout_sec) + 10,
        )
        cleaned = _clean_ssh_output(proc.stdout or "", secrets=(ssh_password,))
        if proc.returncode != 0:
            return {
                "ok": False,
                "remote_user": ssh_user.strip(),
                "uid": None,
                "is_root": ssh_user.strip() == "root",
                "arch": "unknown",
                "hostname": "",
                "vendor": "unknown",
                "card_count": 0,
                "sudo_nopasswd": False,
                "installed_version": "",
                "message": _classify_ssh_failure(cleaned),
                "error": cleaned or f"ssh probe failed (exit={proc.returncode})",
            }

        lines = [line.strip() for line in cleaned.splitlines() if "|" in line]
        parts = lines[-1].split("|") if lines else []
        remote_user = parts[0].strip() if len(parts) > 0 and parts[0].strip() else ssh_user.strip()
        uid_str = parts[1].strip() if len(parts) > 1 else ""
        uid = int(uid_str) if uid_str.isdigit() else None
        raw_arch = parts[2].strip().lower() if len(parts) > 2 else ""
        arch = (
            "aarch64"
            if raw_arch in ("aarch64", "arm64")
            else ("x86_64" if raw_arch in ("x86_64", "amd64") else "unknown")
        )
        hostname = parts[3].strip() if len(parts) > 3 else ""
        raw_vendor = parts[4].strip().lower() if len(parts) > 4 else ""
        vendor = raw_vendor if raw_vendor in ("hygon", "ascend", "nvidia", "cpu") else "unknown"
        raw_cards = parts[5].strip() if len(parts) > 5 else ""
        card_count = int(raw_cards) if raw_cards.isdigit() else 0
        sudo_nopasswd = (parts[6].strip() == "1") if len(parts) > 6 else False
        installed_version = parts[7].strip() if len(parts) > 7 else ""
        is_root = (uid == 0) if uid is not None else (remote_user == "root")
        role_text = "root 权限（可直接自动安装）" if is_root else f"普通用户（uid={uid}，将仅推送并生成 sudo 命令）"
        accel_text = f" · {vendor}" + (f"×{card_count}" if card_count > 0 else "") if vendor != "unknown" else ""
        ver_text = f" · 已装 {installed_version}" if installed_version else ""
        return {
            "ok": True,
            "remote_user": remote_user,
            "uid": uid,
            "is_root": is_root,
            "arch": arch,
            "hostname": hostname,
            "vendor": vendor,
            "card_count": card_count,
            "sudo_nopasswd": sudo_nopasswd,
            "installed_version": installed_version,
            "message": f"SSH 连通成功：{remote_user} · {role_text} · {arch}{accel_text}" + (f" · {hostname}" if hostname else "") + ver_text,
            "error": "",
        }

    def deploy(
        self,
        req: SshDeployRequest,
        *,
        on_phase: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> SshDeployResult:
        if not hasattr(self, "_active_cancel"):
            self._active_cancel = threading.local()
        prev_cancel = getattr(self._active_cancel, "event", None)
        self._active_cancel.event = cancel_event
        try:
            return self._deploy_impl(req, on_phase=on_phase, cancel_event=cancel_event)
        finally:
            self._active_cancel.event = prev_cancel

    def _deploy_impl(
        self,
        req: SshDeployRequest,
        *,
        on_phase: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> SshDeployResult:
        def _phase(name: str) -> None:
            if on_phase is not None:
                on_phase(name)

        if not shutil.which("ssh") or not shutil.which("scp"):
            raise RuntimeError("OpenSSH client (`ssh` and `scp`) is not installed on the Control Plane host")

        for val_name, val in (
            ("ssh_host", req.ssh_host),
            ("ssh_user", req.ssh_user),
            ("remote_dir", req.remote_dir),
            ("control_url", req.control_url),
        ):
            if "\n" in val or "\r" in val:
                raise ValueError(f"Newline characters are not permitted in {val_name}")

        _phase("locating_package")
        local_pkg = resolve_agent_package(
            self._search_dirs,
            arch=req.arch,
            explicit_path=req.package_path,
        )
        remote_dir = req.remote_dir.rstrip("/") or "/tmp/inferbench-deploy"
        remote_pkg = f"{remote_dir}/{local_pkg.name}"
        remote_token_file = f"{remote_dir}/.inferbench-token-{os.getpid()}-{_secrets.token_hex(4)}"
        is_root = req.ssh_user.strip() == "root"

        exec_cmd, display_cmd = build_remote_install_command(
            remote_pkg_path=remote_pkg,
            remote_dir=remote_dir,
            control_url=req.control_url,
            token_file_path=remote_token_file,
            node_id=req.node_id,
            host_ip=req.host_ip,
            vendor=req.vendor,
            agent_port=req.agent_port,
            include_sudo_for_display=not is_root,
        )

        ssh_common = _ssh_options(req.connect_timeout_sec, password_auth=bool(req.ssh_password))
        target = f"{req.ssh_user}@{req.ssh_host}"
        secrets = (req.ssh_password, req.cluster_token)

        _phase("pushing_package")
        mkdir_proc = self._run_with_password(
            ["ssh", *ssh_common, "-p", str(int(req.ssh_port)), target, f"mkdir -p {shlex.quote(remote_dir)}"],
            password=req.ssh_password,
            timeout_sec=req.connect_timeout_sec + 15,
        )
        if mkdir_proc.returncode != 0:
            err_tail = _clean_ssh_output(mkdir_proc.stdout or "", secrets=secrets)
            return SshDeployResult(
                status="failed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message=f"SSH 连接失败：{_classify_ssh_failure(err_tail)}",
                output_tail=err_tail,
                error=err_tail or f"ssh mkdir failed (exit={mkdir_proc.returncode})",
            )

        scp_proc = self._run_with_password(
            ["scp", *ssh_common, "-P", str(int(req.ssh_port)), str(local_pkg), f"{target}:{remote_pkg}"],
            password=req.ssh_password,
            timeout_sec=req.push_timeout_sec,
        )
        if scp_proc.returncode != 0:
            err_tail = _clean_ssh_output(scp_proc.stdout or "", secrets=secrets)
            return SshDeployResult(
                status="failed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message=f"推送 Agent 安装包失败：{_classify_ssh_failure(err_tail)}",
                output_tail=err_tail,
                error=err_tail or f"scp failed (exit={scp_proc.returncode})",
            )

        if not is_root or not req.auto_install:
            reason = (
                f"当前 SSH 用户为 {req.ssh_user}（非 root），已将安装包推送至 {remote_pkg}；请使用 root 或 sudo 执行安装命令。"
                if not is_root
                else f"已将安装包推送至 {remote_pkg}（未勾选自动安装）。"
            )
            # Push-only deploys return a copy-paste command. Stage the 600-permission
            # token file on the target first, otherwise --token-file would point at a
            # path that does not exist and the printed command cannot be run as-is.
            q_tok = shlex.quote(remote_token_file)
            stage_proc = self._run_with_password(
                [
                    "ssh",
                    *ssh_common,
                    "-p",
                    str(int(req.ssh_port)),
                    target,
                    f"umask 077 && cat > {q_tok} && chmod 600 {q_tok}",
                ],
                password=req.ssh_password,
                timeout_sec=req.connect_timeout_sec + 15,
                stdin_text=f"{req.cluster_token}\n",
            )
            token_staged = stage_proc.returncode == 0
            if token_staged:
                token_note = (
                    f"已将临时 Token 文件写入目标机 {remote_token_file}（权限 600），"
                    f"命令已附带 --delete-token-file，安装完成后自动删除；如中途放弃可执行 rm -f {remote_token_file} 清理。"
                )
            else:
                token_note = (
                    f"未能自动写入 Token 文件，请在目标机创建权限 600 的 {remote_token_file}，"
                    "内容填控制面 control.env 中的 INFERBENCH_CLUSTER_TOKEN，再执行命令。"
                )
            _, manual_cmd = build_remote_install_command(
                remote_pkg_path=remote_pkg,
                remote_dir=remote_dir,
                control_url=req.control_url,
                token_file_path=remote_token_file,
                node_id=req.node_id,
                host_ip=req.host_ip,
                vendor=req.vendor,
                agent_port=req.agent_port,
                include_sudo_for_display=not is_root,
                redact_token_path=False,
                delete_token_file=True,
            )
            return SshDeployResult(
                status="pushed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=manual_cmd,
                message=reason + " " + token_note,
                output_tail="" if token_staged else _clean_ssh_output(stage_proc.stdout or "", secrets=secrets),
                error="",
            )

        _phase("installing_agent")
        q_tok = shlex.quote(remote_token_file)
        wrapped_cmd = (
            f"umask 077 && cat > {q_tok} && "
            f"chmod 600 {q_tok} && "
            f"trap 'rm -f {q_tok}' EXIT && "
            f"{exec_cmd}"
        )
        install_proc = self._run_with_password(
            ["ssh", *ssh_common, "-p", str(int(req.ssh_port)), target, wrapped_cmd],
            password=req.ssh_password,
            timeout_sec=req.install_timeout_sec,
            stdin_text=f"{req.cluster_token}\n",
        )
        out_tail = _clean_ssh_output(install_proc.stdout or "", secrets=secrets)
        if cancel_event is not None and cancel_event.is_set():
            return SshDeployResult(
                status="cancelled",
                is_root=True,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message="部署任务已被手动取消。",
                output_tail=out_tail,
                error="cancelled",
            )
        if install_proc.returncode != 0:
            return SshDeployResult(
                status="failed",
                is_root=True,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message=f"安装包已推送至 {remote_pkg}，但 root 自动安装失败（exit={install_proc.returncode}）。",
                output_tail=out_tail,
                error=out_tail or f"remote install failed (exit={install_proc.returncode})",
            )

        # The package has been consumed by the remote installer; avoid leaving
        # hundreds of MiB behind in the temporary staging directory. Cleanup is
        # best-effort and never turns a successful installation into a failure.
        self._run_with_password(
            [
                "ssh",
                *ssh_common,
                "-p",
                str(int(req.ssh_port)),
                target,
                f"rm -f {shlex.quote(remote_pkg)}",
            ],
            password=req.ssh_password,
            timeout_sec=req.connect_timeout_sec + 15,
        )

        return SshDeployResult(
            status="installed",
            is_root=True,
            installed=True,
            package_name=local_pkg.name,
            package_path=str(local_pkg),
            remote_path=remote_pkg,
            manual_install_command=display_cmd,
            message=f"已通过 root 推送并完成 Agent 安装（{remote_pkg}）。",
            output_tail=out_tail,
            error="",
        )
