"""Target-URL validation for single-node stages and logical InferenceService stages."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from inferbench.domain.inference_service import InferenceService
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


def normalize_endpoint_origin(url: str) -> tuple[str, str, int] | None:
    """Parse an http(s) URL into canonical ``(scheme, host, port)``."""
    raw = str(url or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    host = normalize_target_host(parts.hostname or "")
    if not host:
        return None
    try:
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return (scheme, host, int(port))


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
    """Validate basic HTTP(S) target URL syntax for a stage.

    Inference endpoints commonly use K8s Pod/Service/Ingress IPs or load-balancer
    addresses that differ from the physical node's ``host_ip`` / ``hostname``, so
    host-to-node allowlist matching is intentionally not enforced here.
    """

    _ = (load_mode,)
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
        try:
            _ = parts.port
        except ValueError as exc:
            raise ValueError(f"Stage {label!r} target URL has an invalid port: {url!r}") from exc


def validate_service_stage_target(
    *,
    service: InferenceService,
    locked_node_ids: set[str],
    target_urls: tuple[str, ...],
    stage_name: str = "",
) -> None:
    """Validate stage targets against a logical InferenceService and its locked members."""
    label = stage_name or service.service_id
    member_nodes = set(service.member_node_ids())
    unlocked = sorted(member_nodes - set(locked_node_ids))
    if unlocked:
        raise ValueError(
            f"Stage {label!r} targets service {service.service_id!r} whose member nodes are not all locked: "
            f"missing {unlocked}"
        )

    allowed_origins: set[tuple[str, str, int]] = set()
    for candidate in (*service.entry_urls, *service.effective_entry_urls()):
        origin = normalize_endpoint_origin(candidate)
        if origin is not None:
            allowed_origins.add(origin)

    if not allowed_origins:
        raise ValueError(f"Service {service.service_id!r} has no valid http/https entry_urls")

    for raw_url in target_urls:
        url = str(raw_url or "").strip()
        if not url:
            continue
        origin = normalize_endpoint_origin(url)
        if origin is None:
            raise ValueError(f"Stage {label!r} target URL must be a valid http/https URL: {url!r}")
        if origin not in allowed_origins:
            raise ValueError(
                f"Stage {label!r} target URL {url!r} is not registered on service {service.service_id!r}"
            )
