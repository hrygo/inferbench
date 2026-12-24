"""Port abstraction for Gate-0 DP routing topology probes (no adapter imports)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class RoutingProbeResult:
    """Sanitized outcome of one routing metadata / wire capability probe."""

    reachable: bool = False
    status_code: int | None = None
    dp_routing_owner: str = "unknown"
    effective_dp_size: int = 1
    attn_dp_size: int = 1
    wire_mode: str = "none"
    wire_mode_declared: bool = False
    detection_source: str = "unknown"
    warnings: tuple[str, ...] = ()
    skipped_due_auth: bool = False
    conflict: bool = False
    cross_rank_isolation_ok: bool | None = None
    cross_rank_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reachable": self.reachable,
            "status_code": self.status_code,
            "dp_routing_owner": self.dp_routing_owner,
            "effective_dp_size": self.effective_dp_size,
            "attn_dp_size": self.attn_dp_size,
            "wire_mode": self.wire_mode,
            "wire_mode_declared": self.wire_mode_declared,
            "detection_source": self.detection_source,
            "warnings": list(self.warnings),
            "skipped_due_auth": self.skipped_due_auth,
            "conflict": self.conflict,
            "cross_rank_isolation_ok": self.cross_rank_isolation_ok,
            "cross_rank_detail": self.cross_rank_detail,
        }


@runtime_checkable
class RoutingProbePort(Protocol):
    """Gate-0 live probe contract (I/O isolated behind this protocol)."""

    def probe(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout_sec: float = 3.0,
        engine: str = "",
        wire_mode: str = "",
        verify_cross_rank_isolation: bool = False,
    ) -> RoutingProbeResult:
        ...

    def probe_wire_mode(
        self,
        base_url: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout_sec: float = 3.0,
        preferred: str = "json_body",
        rejected_wire_modes: tuple[str, ...] = (),
    ) -> tuple[str, tuple[str, ...]]:
        ...
