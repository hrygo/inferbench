"""Fleet management use cases: node registration, heartbeat reconciliation & clock skew check."""

from __future__ import annotations

import shlex
import time
from datetime import datetime, timezone

from inferbench import __version__
from inferbench.domain.models import Arch, Node, NodeCapabilities, NodeStatus, Vendor
from inferbench.domain.policies import NODE_HEARTBEAT_TIMEOUT_SEC, is_clock_skew_excessive
from inferbench.ports.storage import NodeRepoPort


def reconcile_stale_node_statuses(
    repo: NodeRepoPort,
    *,
    stale_after_sec: float = NODE_HEARTBEAT_TIMEOUT_SEC,
    now_utc: datetime | None = None,
) -> list[Node]:
    """Persist ONLINE/DEGRADED -> OFFLINE transitions for stale heartbeats."""
    now = now_utc or datetime.now(timezone.utc)
    reconciled: list[Node] = []
    for node in repo.list_nodes():
        if node.status in (NodeStatus.ONLINE, NodeStatus.DEGRADED) and node.last_seen_at:
            try:
                last_seen = datetime.fromisoformat(node.last_seen_at.replace("Z", "+00:00"))
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
                if (now - last_seen).total_seconds() > stale_after_sec:
                    node = repo.upsert_node(
                        Node(
                            node_id=node.node_id,
                            hostname=node.hostname,
                            host_ip=node.host_ip,
                            agent_port=node.agent_port,
                            arch=node.arch,
                            vendor=node.vendor,
                            card_count=node.card_count,
                            capabilities=node.capabilities,
                            protocol_version=node.protocol_version,
                            agent_version=node.agent_version,
                            clock_skew_ms=node.clock_skew_ms,
                            last_seen_at=node.last_seen_at,
                            status=NodeStatus.OFFLINE,
                            draining_rollout_id=node.draining_rollout_id,
                            display_name=node.display_name,
                            description=node.description,
                        )
                    )
            except ValueError:
                pass
        reconciled.append(node)
    return reconciled


class FleetService:
    def __init__(self, repo: NodeRepoPort) -> None:
        self._repo = repo

    def register_node(
        self,
        *,
        node_id: str,
        hostname: str,
        host_ip: str,
        agent_port: int = 8810,
        arch: Arch = Arch.X86_64,
        vendor: Vendor = Vendor.HYGON,
        card_count: int = 8,
        capabilities: NodeCapabilities | None = None,
        protocol_version: str = "1.0",
        agent_version: str = __version__,
        display_name: str = "",
        description: str = "",
    ) -> Node:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        existing = self._repo.get_node(node_id)
        node = Node(
            node_id=node_id,
            hostname=hostname,
            host_ip=host_ip,
            agent_port=agent_port,
            arch=arch,
            vendor=vendor,
            card_count=card_count,
            capabilities=capabilities,
            protocol_version=protocol_version,
            agent_version=agent_version,
            clock_skew_ms=0.0,
            last_seen_at=now_iso,
            status=NodeStatus.ONLINE,
            draining_rollout_id=existing.draining_rollout_id if existing else "",
            display_name=existing.display_name if existing else display_name,
            description=existing.description if existing else description,
        )
        return self._repo.upsert_node(node)

    def update_node_display(
        self,
        node_id: str,
        *,
        display_name: str | None = None,
        description: str | None = None,
    ) -> Node:
        """Update mutable display fields for a registered node without reinstalling."""
        clean_name: str | None = None
        clean_desc: str | None = None
        if display_name is not None:
            clean_name = str(display_name).strip()
            if len(clean_name) > 128:
                raise ValueError("display_name must be at most 128 characters")
            if any(ord(ch) < 32 for ch in clean_name):
                raise ValueError("display_name must not contain control characters")
        if description is not None:
            clean_desc = str(description).strip()
            if len(clean_desc) > 500:
                raise ValueError("description must be at most 500 characters")
        if clean_name is None and clean_desc is None:
            raise ValueError("At least one display field (display_name, description) is required")
        return self._repo.update_node_display(
            node_id,
            display_name=clean_name,
            description=clean_desc,
        )

    def record_heartbeat(
        self,
        node_id: str,
        *,
        peer_wall_clock_ns: int | None = None,
        agent_version: str | None = None,
    ) -> Node:
        existing = self._repo.get_node(node_id)
        if not existing:
            raise KeyError(f"Node not registered: {node_id}")
        skew_ms = existing.clock_skew_ms
        if peer_wall_clock_ns is not None:
            skew_ms = round((peer_wall_clock_ns - time.time_ns()) / 1_000_000.0, 2)
        status = NodeStatus.DEGRADED if is_clock_skew_excessive(skew_ms) else NodeStatus.ONLINE
        updated = Node(
            node_id=existing.node_id,
            hostname=existing.hostname,
            host_ip=existing.host_ip,
            agent_port=existing.agent_port,
            arch=existing.arch,
            vendor=existing.vendor,
            card_count=existing.card_count,
            capabilities=existing.capabilities,
            protocol_version=existing.protocol_version,
            agent_version=agent_version or existing.agent_version,
            clock_skew_ms=skew_ms,
            last_seen_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status=status,
            draining_rollout_id=existing.draining_rollout_id,
            display_name=existing.display_name,
            description=existing.description,
        )
        return self._repo.upsert_node(updated)

    def reconcile_stale_nodes(
        self,
        *,
        stale_after_sec: float = NODE_HEARTBEAT_TIMEOUT_SEC,
        now_utc: datetime | None = None,
    ) -> list[Node]:
        """Mark ONLINE/DEGRADED nodes whose last_seen_at exceeded stale_after_sec as OFFLINE."""
        return reconcile_stale_node_statuses(
            self._repo,
            stale_after_sec=stale_after_sec,
            now_utc=now_utc,
        )

    def list_nodes(self, *, stale_after_sec: float = NODE_HEARTBEAT_TIMEOUT_SEC) -> list[Node]:
        return self.reconcile_stale_nodes(stale_after_sec=stale_after_sec)

    def delete_node(self, node_id: str) -> bool:
        existing = self._repo.get_node(node_id)
        if existing is None:
            raise KeyError(f"Node not found: {node_id}")
        return self._repo.delete_node(node_id)

    def build_bootstrap_command(
        self,
        *,
        control_url: str,
        kit_tar: str,
        token_file: str | None = None,
        enroll_code: str | None = None,
        download_from_control: bool = False,
        package_sha256: str | None = None,
        node_id: str | None = None,
        host_ip: str | None = None,
        vendor: str | None = None,
        port: int | None = None,
    ) -> str:
        from urllib.parse import quote as url_quote

        clean_kit = str(kit_tar or "").strip() or "inferbench-installer-x86_64.tar.gz"
        if enroll_code:
            auth_arg = f"--enroll-code {shlex.quote(enroll_code)}"
        elif token_file:
            auth_arg = f"--token-file {shlex.quote(token_file)}"
        else:
            # The admin already has the cluster token: the installer reads it from
            # stdin (interactive no-echo prompt on a TTY), avoiding a manual token file.
            auth_arg = "--token-stdin"

        extra_flags: list[str] = []
        if node_id:
            extra_flags.append(f"--node-id {shlex.quote(node_id)}")
        if host_ip:
            extra_flags.append(f"--host-ip {shlex.quote(host_ip)}")
        if vendor:
            extra_flags.append(f"--vendor {shlex.quote(vendor)}")
        if port:
            extra_flags.append(f"--port {int(port)}")

        if download_from_control and control_url and clean_kit != "auto":
            base = control_url.rstrip("/")
            pkg_name = clean_kit.rsplit("/", 1)[-1]
            dl_url = f"{base}/v1/nodes/agent-packages/{url_quote(pkg_name, safe='')}/download"
            local_tmp = f"/tmp/{pkg_name}"
            q_tmp = shlex.quote(local_tmp)
            prefix_cmds: list[str] = []
            stdin_pipe_suffix = ""
            if enroll_code:
                prefix_cmds.append(
                    f"curl -fsSL -H {shlex.quote(f'X-Enrollment-Code: {enroll_code}')} {shlex.quote(dl_url)} -o {q_tmp}"
                )
            elif token_file:
                prefix_cmds.append(
                    f'curl -fsSL -H "X-Cluster-Token: $(tr -d \'\\r\\n\' < {shlex.quote(token_file)})" {shlex.quote(dl_url)} -o {q_tmp}'
                )
            else:
                prefix_cmds.append(
                    "IFS= read -rsp 'InferBench 管理员 Token（不回显）: ' _IB_TOK && printf '\\n' >&2"
                )
                prefix_cmds.append(
                    f'curl -fsSL -H "X-Cluster-Token: $_IB_TOK" {shlex.quote(dl_url)} -o {q_tmp}'
                )
                stdin_pipe_suffix = ' <<< "$_IB_TOK"'
            if package_sha256:
                prefix_cmds.append(f"printf '%s  %s\\n' {shlex.quote(package_sha256)} {q_tmp} | sha256sum -c -")
            if pkg_name.endswith(".run"):
                run_parts = [
                    f"sudo bash {q_tmp} --mode agent",
                    f"--control-url {shlex.quote(control_url)}",
                    auth_arg,
                    *extra_flags,
                ]
            else:
                run_parts = [
                    f"tar -xzf {q_tmp} deploy/bootstrap-agent.sh &&",
                    "sudo bash deploy/bootstrap-agent.sh",
                    f"--control-url {shlex.quote(control_url)}",
                    auth_arg,
                    f"--kit-tar {q_tmp}",
                    *extra_flags,
                ]
            return " && ".join([*prefix_cmds, " ".join(run_parts) + stdin_pipe_suffix])

        if clean_kit == "auto":
            detect = (
                "KIT=$(ls -t inferbench-installer-*.run inferbench-agent-*.run "
                "inferbench-installer-*.tar.gz inferbench-agent-*.tar.gz 2>/dev/null | head -n 1) && "
                '[ -n "$KIT" ] || { echo "ERROR: 当前目录未找到 inferbench 安装包" >&2; exit 2; }; '
            )
            common = " ".join([f"--control-url {shlex.quote(control_url)}", auth_arg, *extra_flags])
            return (
                detect
                + f'case "$KIT" in *.run) sudo bash "$KIT" --mode agent {common} ;; '
                + f'*) tar -xzf "$KIT" deploy/bootstrap-agent.sh && sudo bash deploy/bootstrap-agent.sh {common} --kit-tar "$KIT" ;; esac'
            )

        q_tar = shlex.quote(clean_kit)
        if clean_kit.endswith(".run"):
            parts = [
                f"sudo bash {q_tar} --mode agent",
                f"--control-url {shlex.quote(control_url)}",
                auth_arg,
            ]
        else:
            parts = [
                f"tar -xzf {q_tar} deploy/bootstrap-agent.sh &&",
                "sudo bash deploy/bootstrap-agent.sh",
                f"--control-url {shlex.quote(control_url)}",
                auth_arg,
                f"--kit-tar {q_tar}",
            ]
        parts.extend(extra_flags)
        return " ".join(parts)
