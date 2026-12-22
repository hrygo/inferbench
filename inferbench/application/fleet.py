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
    ) -> Node:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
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
        )
        return self._repo.upsert_node(node)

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
        token_file: str = "/root/inferbench.token",
        node_id: str | None = None,
        host_ip: str | None = None,
        vendor: str | None = None,
        port: int | None = None,
    ) -> str:
        q_tar = shlex.quote(kit_tar)
        q_token_file = shlex.quote(token_file)
        if kit_tar.endswith(".run"):
            parts = [
                f"sudo bash {q_tar} --mode agent",
                f"--control-url {shlex.quote(control_url)}",
                f"--token-file {q_token_file}",
            ]
        else:
            parts = [
                f"tar -xzf {q_tar} deploy/bootstrap-agent.sh &&",
                f"sudo bash deploy/bootstrap-agent.sh --control-url {shlex.quote(control_url)}",
                f"--token-file {q_token_file}",
                f"--kit-tar {q_tar}",
            ]
        if node_id:
            parts.append(f"--node-id {shlex.quote(node_id)}")
        if host_ip:
            parts.append(f"--host-ip {shlex.quote(host_ip)}")
        if vendor:
            parts.append(f"--vendor {shlex.quote(vendor)}")
        if port:
            parts.append(f"--port {int(port)}")
        return " ".join(parts)
