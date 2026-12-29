"""Pure helpers for Control Plane Agent OTA planning and scheduling."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.domain.models import Node, NodeStatus
from inferbench.domain.protocol import is_protocol_compatible
from inferbench.domain.upgrade import TERMINAL_NODE_UPGRADE_STATUSES
from inferbench.domain.versioning import compare_versions, parse_semver

_TERMINAL_NODE_VALUES = frozenset(item.value for item in TERMINAL_NODE_UPGRADE_STATUSES)
_ACTIVE_TASK_VALUES = frozenset({"downloading", "installing", "verifying"})
_IN_FLIGHT_VALUES = _ACTIVE_TASK_VALUES | {"draining"}


class AgentUpgradeError(RuntimeError):
    """Structured error mapped to a Control Plane HTTP response."""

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


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    value = str(raw).strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _truthy(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _sanitize_tail(value: Any, *, limit: int = 4096) -> str:
    """Redact credentials/private-key blocks and cap serialized log tails."""

    text = str(value or "")
    text = re.sub(
        r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?-----END [^-\n]*PRIVATE KEY-----",
        "[redacted private key]",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if any(
            marker in low
            for marker in (
                "inferbench_cluster_token",
                "x-cluster-token",
                "authorization:",
                "-----begin private key-----",
                "-----begin rsa private key-----",
                "-----begin openssh private key-----",
            )
        ):
            cleaned.append("[redacted sensitive line]")
        else:
            cleaned.append(line)
    encoded = "\n".join(cleaned).encode("utf-8", errors="ignore")
    if len(encoded) > limit:
        encoded = encoded[-limit:]
    return encoded.decode("utf-8", errors="ignore")


def node_is_co_located(node: Node) -> bool:
    caps = node.capabilities
    roles = tuple(caps.roles) if caps is not None else ()
    return bool(caps is not None and (caps.is_control_host or caps.co_located)) or "control" in {
        role.strip().lower() for role in roles
    }


def classify_node(
    node: Node,
    target_version: str,
    package: Mapping[str, Any] | None,
) -> str:
    if node_is_co_located(node):
        return "co_located"
    if node.status != NodeStatus.ONLINE:
        return "offline"
    try:
        cmp = compare_versions(node.agent_version, target_version)
    except ValueError:
        cmp = -1
    if cmp == 0:
        return "up_to_date"
    if cmp > 0:
        return "ahead"
    if package is None:
        return "blocked"
    return "eligible"


def node_payload(
    node: Node,
    target_version: str,
    package: Mapping[str, Any] | None,
) -> dict[str, Any]:
    caps = node.capabilities
    roles = tuple(caps.roles) if caps is not None else ()
    co_located = node_is_co_located(node)
    classification = classify_node(node, target_version, package)
    public: dict[str, Any] = {
        "node_id": node.node_id,
        "hostname": node.hostname,
        "host_ip": node.host_ip,
        "arch": node.arch.value,
        "status": node.status.value,
        "agent_version": node.agent_version,
        "target_version": target_version,
        "classification": classification,
        "co_located": co_located,
        "roles": list(roles),
        "busy": False,
        "draining_rollout_id": node.draining_rollout_id,
        "package_id": str((package or {}).get("package_id") or ""),
        "package_name": str((package or {}).get("filename") or ""),
        "package_sha256": str((package or {}).get("sha256") or ""),
        "package_size_bytes": int((package or {}).get("size_bytes") or 0),
    }
    return public


def packages_by_arch(
    catalog: Iterable[Mapping[str, Any]],
    target_version: str,
) -> dict[str, dict[str, Any]]:
    by_arch: dict[str, dict[str, Any]] = {}
    for raw in catalog:
        if not isinstance(raw, Mapping):
            continue
        pkg = dict(raw)
        if str(pkg.get("role") or "").lower() not in {"", "agent"}:
            continue
        if pkg.get("self_contained") is not True:
            continue
        if str(pkg.get("inferbench_version") or "") != target_version:
            continue
        if not is_protocol_compatible(str(pkg.get("protocol_version") or ""), PROTOCOL_VERSION):
            continue
        arch = str(pkg.get("arch") or "").strip().lower()
        if arch not in {"x86_64", "aarch64"}:
            continue
        current = by_arch.get(arch)
        if current is None or float(pkg.get("mtime") or 0.0) > float(current.get("mtime") or 0.0):
            by_arch[arch] = pkg
    return by_arch


def normalize_upgrade_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    target = str(payload.get("target_version") or __version__).strip()
    parse_semver(target)
    max_concurrency = int(payload.get("max_concurrency", 2))
    if not 1 <= max_concurrency <= 8:
        raise AgentUpgradeError(
            "INVALID_REQUEST",
            "max_concurrency must be within 1..8",
            status_code=422,
        )
    busy_policy = str(payload.get("busy_policy") or "skip").strip().lower()
    if busy_policy not in {"skip", "drain_wait"}:
        raise AgentUpgradeError(
            "INVALID_REQUEST",
            "busy_policy must be 'skip' or 'drain_wait'",
            status_code=422,
        )
    drain_timeout = int(payload.get("drain_timeout_sec", 1800))
    failure_threshold = int(payload.get("failure_threshold", 1))
    if drain_timeout < 0:
        raise AgentUpgradeError("INVALID_REQUEST", "drain_timeout_sec must be >= 0", status_code=422)
    if failure_threshold < 1:
        raise AgentUpgradeError("INVALID_REQUEST", "failure_threshold must be >= 1", status_code=422)
    node_ids_raw = payload.get("node_ids") or []
    if isinstance(node_ids_raw, str):
        node_ids = [part.strip() for part in node_ids_raw.split(",") if part.strip()]
    else:
        node_ids = [str(item).strip() for item in node_ids_raw if str(item).strip()]
    return {
        "target_version": target,
        "node_ids": sorted(set(node_ids)),
        "all_outdated": _truthy(payload.get("all_outdated"), default=False),
        "canary_first": _truthy(payload.get("canary_first"), default=True),
        "max_concurrency": max_concurrency,
        "busy_policy": busy_policy,
        "drain_timeout_sec": drain_timeout,
        "failure_threshold": failure_threshold,
        "allow_downgrade": _truthy(payload.get("allow_downgrade"), default=False),
    }


def request_hash(request: Mapping[str, Any]) -> str:
    canonical = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = [
    "AgentUpgradeError",
    "classify_node",
    "node_is_co_located",
    "node_payload",
    "normalize_upgrade_request",
    "packages_by_arch",
    "request_hash",
]
