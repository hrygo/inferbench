"""Target-URL validation: a planned stage may only send load to its own locked node."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from inferbench.domain.models import LoadMode, Node

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def normalize_target_host(value: str) -> str:
    """Normalize a hostname/IP for exact allowlist comparison (never resolves DNS)."""

    raw = str(value or "").strip().strip("[]").lower().rstrip(".")
    if not raw:
        return ""
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return raw


def allowed_target_hosts(node: Node, load_mode: LoadMode) -> frozenset[str]:
    """Hosts a stage locked on ``node`` may target.

    Production nodes only own ``host_ip`` / ``hostname``; ``local_agent`` may also
    target loopback. Operators can declare an explicit shared-service allowlist via
    ``NodeCapabilities.allowed_target_hosts`` (admin-controlled agent config), which
    keeps the K8s mock-LLM simulation working without letting users pick arbitrary hosts.
    """

    allowed: set[str] = set()
    for candidate in (node.host_ip, node.hostname):
        normalized = normalize_target_host(candidate)
        if normalized:
            allowed.add(normalized)
    if node.capabilities is not None:
        for candidate in node.capabilities.allowed_target_hosts:
            normalized = normalize_target_host(candidate)
            if normalized:
                allowed.add(normalized)
    if load_mode == LoadMode.LOCAL_AGENT:
        allowed.update(_LOOPBACK_HOSTS)
    return frozenset(allowed)


def validate_stage_target_urls(
    *,
    node: Node,
    load_mode: LoadMode,
    target_urls: tuple[str, ...],
    stage_name: str = "",
) -> None:
    """Reject target URLs that do not belong to the stage's planned/locked node."""

    allowed = allowed_target_hosts(node, load_mode)
    label = stage_name or node.node_id
    for raw_url in target_urls:
        url = str(raw_url or "").strip()
        if not url:
            continue
        parts = urlsplit(url)
        if parts.scheme.lower() not in _ALLOWED_SCHEMES:
            raise ValueError(f"Stage {label!r} target URL must use http/https: {url!r}")
        host = normalize_target_host(parts.hostname or "")
        if not host:
            raise ValueError(f"Stage {label!r} target URL is missing a host: {url!r}")
        if host not in allowed:
            allowed_text = ", ".join(sorted(allowed)) or "(none)"
            raise ValueError(
                f"Stage {label!r} target URL host {parts.hostname!r} does not belong to planned node "
                f"{node.node_id!r} (host_ip={node.host_ip!r}, allowed hosts: {allowed_text}). "
                "Each stage may only target its own locked node; split multi-node targets into separate stages."
            )
