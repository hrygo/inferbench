"""Logical inference service domain models (M:N decoupled from physical nodes).

Pure stdlib module with zero I/O or framework dependencies.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class ServiceSource(str, Enum):
    DISCOVERED = "discovered"
    COMPOSITE = "composite"
    EXTERNAL_GATEWAY = "external_gateway"


class TargetKind(str, Enum):
    DIRECT = "direct"
    ROUTER = "router"
    GATEWAY = "gateway"


class IsolationPolicy(str, Enum):
    EXCLUSIVE_NODES = "exclusive_nodes"
    DEVICE_SCOPED = "device_scoped"


VALID_SERVICE_STATUSES = frozenset({"active", "degraded", "stale", "archived"})
AUTHORITATIVE_DEVICE_SOURCES = frozenset({"smi", "device_mount", "env"})


def canonical_service_id(source: ServiceSource, canonical_key: str) -> str:
    """Return a deterministic ``svc_<12-hex>`` primary key."""
    digest = hashlib.sha256(f"{source.value}:{canonical_key}".encode("utf-8")).hexdigest()[:12]
    return f"svc_{digest}"


@dataclass(frozen=True)
class ServiceMember:
    node_id: str
    instance_id: str = ""
    role: str = "unified"
    physical_device_indices: tuple[int, ...] = ()
    device_attribution_source: str = "unknown"
    metrics_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "instance_id": self.instance_id,
            "role": self.role,
            "physical_device_indices": list(self.physical_device_indices),
            "device_attribution_source": self.device_attribution_source,
            "metrics_urls": list(self.metrics_urls),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ServiceMember:
        raw_devs = data.get("physical_device_indices") or ()
        devs = tuple(sorted({int(x) for x in raw_devs if str(x).strip().isdigit()}))
        raw_metrics = data.get("metrics_urls") or ()
        metrics = tuple(dict.fromkeys(str(u).strip() for u in raw_metrics if str(u).strip()))
        return cls(
            node_id=str(data.get("node_id") or "").strip(),
            instance_id=str(data.get("instance_id") or "").strip(),
            role=str(data.get("role") or "unified").strip().lower(),
            physical_device_indices=devs,
            device_attribution_source=str(data.get("device_attribution_source") or "unknown").strip().lower(),
            metrics_urls=metrics,
        )


@dataclass(frozen=True)
class LeaseScope:
    node_id: str
    device_scope: tuple[int, ...] | None = None
    service_id: str = ""
    scope_id: str = ""
    run_id: str = ""
    experiment_id: str = ""
    idempotency_key: str = ""
    holder: str = ""
    owner_name: str = ""
    acquired_at: str = ""
    expires_at: str = ""

    def conflicts_with(self, other: LeaseScope) -> bool:
        """True if two lease scopes overlap on the same physical node."""
        if self.node_id != other.node_id:
            return False
        if self.device_scope is None or other.device_scope is None:
            return True
        return bool(set(self.device_scope) & set(other.device_scope))

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_id": self.scope_id,
            "node_id": self.node_id,
            "service_id": self.service_id,
            "run_id": self.run_id,
            "experiment_id": self.experiment_id,
            "idempotency_key": self.idempotency_key,
            "holder": self.holder,
            "owner_name": self.owner_name,
            "device_scope": list(self.device_scope) if self.device_scope is not None else None,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LeaseScope:
        raw_scope = data.get("device_scope")
        if raw_scope is None:
            scope: tuple[int, ...] | None = None
        else:
            scope = tuple(sorted({int(x) for x in raw_scope if str(x).strip().isdigit()}))
        return cls(
            scope_id=str(data.get("scope_id") or "").strip(),
            node_id=str(data.get("node_id") or "").strip(),
            service_id=str(data.get("service_id") or "").strip(),
            run_id=str(data.get("run_id") or "").strip(),
            experiment_id=str(data.get("experiment_id") or "").strip(),
            idempotency_key=str(data.get("idempotency_key") or "").strip(),
            holder=str(data.get("holder") or "").strip(),
            owner_name=str(data.get("owner_name") or "").strip(),
            device_scope=scope,
            acquired_at=str(data.get("acquired_at") or "").strip(),
            expires_at=str(data.get("expires_at") or "").strip(),
        )


@dataclass(frozen=True)
class InferenceService:
    service_id: str
    display_name: str
    source: ServiceSource
    target_kind: TargetKind
    entry_urls: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    architecture: str = "standalone"
    dp_size: int = 1
    members: tuple[ServiceMember, ...] = ()
    isolation_policy: IsolationPolicy = IsolationPolicy.EXCLUSIVE_NODES
    topology_fingerprint: str = ""
    status: str = "active"
    user_overrides: dict[str, Any] = field(default_factory=dict)
    discovered_snapshot: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    last_seen_at: str | None = None

    def effective_entry_urls(self) -> tuple[str, ...]:
        override_urls = self.user_overrides.get("entry_urls")
        if isinstance(override_urls, (list, tuple)) and override_urls:
            return tuple(dict.fromkeys(str(u).strip() for u in override_urls if str(u).strip()))
        return self.entry_urls

    def member_node_ids(self) -> tuple[str, ...]:
        return tuple(sorted({m.node_id for m in self.members if m.node_id}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_id": self.service_id,
            "display_name": self.display_name,
            "source": self.source.value,
            "target_kind": self.target_kind.value,
            "entry_urls": list(self.entry_urls),
            "models": list(self.models),
            "architecture": self.architecture,
            "dp_size": int(self.dp_size),
            "members": [m.to_dict() for m in self.members],
            "member_node_ids": list(self.member_node_ids()),
            "isolation_policy": self.isolation_policy.value,
            "topology_fingerprint": self.topology_fingerprint,
            "status": self.status,
            "user_overrides": dict(self.user_overrides),
            "discovered_snapshot": dict(self.discovered_snapshot),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_seen_at": self.last_seen_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InferenceService:
        raw_members = data.get("members") or ()
        raw_urls = data.get("entry_urls") or ()
        raw_models = data.get("models") or ()
        return cls(
            service_id=str(data.get("service_id") or "").strip(),
            display_name=str(data.get("display_name") or "").strip(),
            source=ServiceSource(str(data.get("source") or ServiceSource.DISCOVERED.value).strip()),
            target_kind=TargetKind(str(data.get("target_kind") or TargetKind.DIRECT.value).strip()),
            entry_urls=tuple(dict.fromkeys(str(u).strip() for u in raw_urls if str(u).strip())),
            models=tuple(dict.fromkeys(str(m).strip() for m in raw_models if str(m).strip())),
            architecture=str(data.get("architecture") or "standalone").strip(),
            dp_size=max(1, int(data.get("dp_size") or 1)),
            members=tuple(ServiceMember.from_dict(m) for m in raw_members if isinstance(m, Mapping)),
            isolation_policy=IsolationPolicy(
                str(data.get("isolation_policy") or IsolationPolicy.EXCLUSIVE_NODES.value).strip()
            ),
            topology_fingerprint=str(data.get("topology_fingerprint") or "").strip(),
            status=str(data.get("status") or "active").strip().lower(),
            user_overrides=dict(data.get("user_overrides") or {}),
            discovered_snapshot=dict(data.get("discovered_snapshot") or {}),
            created_at=str(data.get("created_at") or "").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
            last_seen_at=str(data["last_seen_at"]).strip() if data.get("last_seen_at") else None,
        )
