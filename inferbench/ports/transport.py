"""NodeTransportPort: control-plane to Node Agent HTTP transport contract."""

from __future__ import annotations

from typing import Any, Protocol

from inferbench.domain.models import ErrorEnvelope, Lease, Node, NodeCapabilities, StageSpec, TelemetrySample


class NodeTransportError(RuntimeError):
    """Carries a structured ErrorEnvelope for Node Agent communication failures."""

    def __init__(self, envelope: ErrorEnvelope) -> None:
        self.envelope = envelope
        super().__init__(envelope.message)


class NodeTransportPort(Protocol):
    """Narrow interface for control plane communication with target Node Agents."""

    def health(self, node: Node) -> dict[str, Any]: ...

    def capabilities(self, node: Node) -> NodeCapabilities: ...

    def acquire_lease(
        self,
        node: Node,
        *,
        run_id: str,
        idempotency_key: str,
        ttl_sec: int,
    ) -> Lease: ...

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease: ...

    def release_lease(self, node: Node, *, run_id: str) -> bool: ...

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample: ...

    def collect_preflight(self, node: Node) -> bytes: ...

    def probe_topology(self, node: Node, *, refresh: bool = False) -> dict[str, Any]: ...

    def start_local_bench(
        self,
        node: Node,
        *,
        job_id: str,
        spec: StageSpec,
        run_id: str = "",
    ) -> dict[str, Any]: ...

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]: ...

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool: ...
