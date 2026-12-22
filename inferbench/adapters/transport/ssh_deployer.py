"""Pure-stdlib SSH/SCP deployer for pushing and installing InferBench Agent packages.

Uses system OpenSSH (`ssh`/`scp`) with an ephemeral `SSH_ASKPASS` script so passwords
never appear in process argv, SQLite state, SSE events, or HTTP responses.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_VALID_EXTS = (".run", ".tar.gz")
_MAX_OUTPUT_CHARS = 4000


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
    if not (low.endswith(".run") or low.endswith(".tar.gz")):
        return False
    if "control" in low and "agent" not in low:
        return False
    return "inferbench" in low


def discover_agent_packages(
    search_dirs: Sequence[Path],
    *,
    arch: str | None = None,
) -> list[dict[str, Any]]:
    """Discover local `.run` or `.tar.gz` agent installers across candidate directories."""
    seen: set[Path] = set()
    items: list[tuple[tuple[int, int, int, float], dict[str, Any]]] = []
    want_arch = (arch or "").strip().lower()

    for raw_dir in search_dirs:
        directory = Path(raw_dir)
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not _is_candidate_agent_package(entry):
                continue
            resolved = entry.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            st = resolved.stat()
            pkg_arch = _infer_package_arch(resolved.name)
            pkg_kind = _package_kind(resolved.name)
            is_agent_named = 1 if "agent" in resolved.name.lower() else 0
            arch_match = 1 if (want_arch and pkg_arch == want_arch) else 0
            kind_rank = 1 if pkg_kind == "run" else 0
            rec = {
                "filename": resolved.name,
                "path": str(resolved),
                "arch": pkg_arch,
                "kind": pkg_kind,
                "size_bytes": int(st.st_size),
                "mtime": float(st.st_mtime),
            }
            items.append(((arch_match, kind_rank, is_agent_named, float(st.st_mtime)), rec))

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
        return candidate.resolve()

    discovered = discover_agent_packages(search_dirs, arch=arch)
    want_arch = arch.strip().lower()
    matching = [item for item in discovered if item["arch"] in (want_arch, "unknown")]
    if matching:
        return Path(matching[0]["path"])
    dirs_text = ", ".join(str(d) for d in search_dirs)
    raise FileNotFoundError(
        f"No InferBench agent package (.run or .tar.gz) found for arch={arch}. "
        f"Searched: {dirs_text}. Place a kit under one of these directories or specify package_path."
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
    exec_flags = ["--token-file", q_tok, *common_flags]
    disp_flags = ["--token-file", shlex.quote("<TOKEN_FILE_0600>"), *common_flags]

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


class SshAgentDeployer:
    """Push InferBench agent installers over SSH/SCP and optionally install as root."""

    def __init__(self, search_dirs: Sequence[Path]) -> None:
        self._search_dirs = tuple(Path(d) for d in search_dirs)

    @property
    def search_dirs(self) -> tuple[Path, ...]:
        return self._search_dirs

    def list_packages(self, *, arch: str | None = None) -> list[dict[str, Any]]:
        return discover_agent_packages(self._search_dirs, arch=arch)

    def _run_with_password(
        self,
        cmd: Sequence[str],
        *,
        password: str,
        timeout_sec: int,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="inferbench-askpass-") as tmp_dir:
            askpass = Path(tmp_dir) / "askpass.sh"
            askpass.write_text("#!/bin/sh\nprintf '%s\\n' \"$_INFERBENCH_SSH_PW\"\n", encoding="utf-8")
            os.chmod(askpass, stat.S_IRWXU)
            env = dict(os.environ)
            env["_INFERBENCH_SSH_PW"] = password
            env["SSH_ASKPASS"] = str(askpass)
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = env.get("DISPLAY") or "inferbench:0"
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
            except subprocess.TimeoutExpired:
                return subprocess.CompletedProcess(
                    args=[cmd[0] if cmd else "ssh"],
                    returncode=124,
                    stdout=f"SSH command timed out after {timeout_sec}s",
                )

    def probe_host(
        self,
        *,
        ssh_host: str,
        ssh_port: int = 22,
        ssh_user: str,
        ssh_password: str,
        connect_timeout_sec: int = 10,
    ) -> dict[str, Any]:
        """Verify SSH credentials and auto-detect remote UID, arch, and hostname."""
        if not shutil.which("ssh"):
            raise RuntimeError("OpenSSH client (`ssh`) is not installed on the Control Plane host")
        for val_name, val in (("ssh_host", ssh_host), ("ssh_user", ssh_user)):
            if not val.strip():
                raise ValueError(f"{val_name} is required")
            if "\n" in val or "\r" in val:
                raise ValueError(f"Newline characters are not permitted in {val_name}")
        if not ssh_password:
            raise ValueError("ssh_password is required")
        if not (1 <= int(ssh_port) <= 65535):
            raise ValueError("ssh_port must be between 1 and 65535")

        ssh_common = [
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            f"ConnectTimeout={int(connect_timeout_sec)}",
            "-o",
            "NumberOfPasswordPrompts=1",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "PreferredAuthentications=password,keyboard-interactive",
        ]
        target = f"{ssh_user.strip()}@{ssh_host.strip()}"
        probe_cmd = "printf '%s|%s|%s|%s\\n' \"$(id -un)\" \"$(id -u)\" \"$(uname -m)\" \"$(hostname)\""
        proc = self._run_with_password(
            ["ssh", *ssh_common, "-p", str(int(ssh_port)), target, probe_cmd],
            password=ssh_password,
            timeout_sec=int(connect_timeout_sec) + 10,
        )
        cleaned = _sanitize_output(proc.stdout or "", secrets=(ssh_password,)).strip()
        if proc.returncode != 0:
            return {
                "ok": False,
                "remote_user": ssh_user.strip(),
                "uid": None,
                "is_root": ssh_user.strip() == "root",
                "arch": "unknown",
                "hostname": "",
                "message": "SSH 连接或认证失败。",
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
        is_root = (uid == 0) if uid is not None else (remote_user == "root")
        role_text = "root 权限（可直接自动安装）" if is_root else f"普通用户（uid={uid}，将仅推送并生成 sudo 命令）"
        return {
            "ok": True,
            "remote_user": remote_user,
            "uid": uid,
            "is_root": is_root,
            "arch": arch,
            "hostname": hostname,
            "message": f"SSH 连通成功：{remote_user} · {role_text} · {arch}" + (f" · {hostname}" if hostname else ""),
            "error": "",
        }

    def deploy(
        self,
        req: SshDeployRequest,
        *,
        on_phase: Callable[[str], None] | None = None,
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
        remote_token_file = f"{remote_dir}/.inferbench-token-{os.getpid()}"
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

        ssh_common = [
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            f"ConnectTimeout={int(req.connect_timeout_sec)}",
            "-o",
            "NumberOfPasswordPrompts=1",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "PreferredAuthentications=password,keyboard-interactive",
        ]
        target = f"{req.ssh_user}@{req.ssh_host}"
        secrets = (req.ssh_password, req.cluster_token)

        _phase("pushing_package")
        mkdir_proc = self._run_with_password(
            ["ssh", *ssh_common, "-p", str(int(req.ssh_port)), target, f"mkdir -p {shlex.quote(remote_dir)}"],
            password=req.ssh_password,
            timeout_sec=req.connect_timeout_sec + 15,
        )
        if mkdir_proc.returncode != 0:
            err_tail = _sanitize_output(mkdir_proc.stdout or "", secrets=secrets).strip()
            return SshDeployResult(
                status="failed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message="SSH 连接或创建远端目录失败。",
                output_tail=err_tail,
                error=err_tail or f"ssh mkdir failed (exit={mkdir_proc.returncode})",
            )

        scp_proc = self._run_with_password(
            ["scp", *ssh_common, "-P", str(int(req.ssh_port)), str(local_pkg), f"{target}:{remote_pkg}"],
            password=req.ssh_password,
            timeout_sec=req.push_timeout_sec,
        )
        if scp_proc.returncode != 0:
            err_tail = _sanitize_output(scp_proc.stdout or "", secrets=secrets).strip()
            return SshDeployResult(
                status="failed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message="推送 Agent 安装包失败。",
                output_tail=err_tail,
                error=err_tail or f"scp failed (exit={scp_proc.returncode})",
            )

        if not is_root or not req.auto_install:
            reason = (
                f"当前 SSH 用户为 {req.ssh_user}（非 root），已将安装包推送至 {remote_pkg}；请使用 root 或 sudo 执行安装命令。"
                if not is_root
                else f"已将安装包推送至 {remote_pkg}（未勾选自动安装）。"
            )
            return SshDeployResult(
                status="pushed",
                is_root=is_root,
                installed=False,
                package_name=local_pkg.name,
                package_path=str(local_pkg),
                remote_path=remote_pkg,
                manual_install_command=display_cmd,
                message=reason,
                output_tail="",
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
        out_tail = _sanitize_output(install_proc.stdout or "", secrets=secrets).strip()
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
