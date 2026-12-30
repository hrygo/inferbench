"""NodeTransportPort: ISP-segregated control-plane to Node Agent HTTP transport contracts."""

from __future__ import annotations

from typing import Any, Mapping, Protocol

from inferbench.domain.models import ErrorEnvelope, Lease, Node, NodeCapabilities, StageSpec, TelemetrySample


class NodeTransportError(RuntimeError):
    """Carries a structured ErrorEnvelope for Node Agent communication failures."""

    def __init__(self, envelope: ErrorEnvelope) -> None:
        self.envelope = envelope
        super().__init__(envelope.message)


class NodeLifecycleTransportPort(Protocol):
    """Read-only discovery, health, preflight, and process/model probing on a Node Agent."""

    def health(self, node: Node) -> dict[str, Any]: ...

    def capabilities(self, node: Node) -> NodeCapabilities: ...

    def collect_preflight(self, node: Node) -> bytes: ...

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]: ...

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]: ...

    def probe_topology(self, node: Node, *, refresh: bool = False) -> dict[str, Any]: ...

    def start_self_upgrade(self, node: Node, payload: Mapping[str, Any]) -> dict[str, Any]: ...

    def get_self_upgrade_status(self, node: Node) -> dict[str, Any]: ...


class NodeTelemetryTransportPort(Protocol):
    """Continuous and on-demand telemetry collection and sampler controls on a Node Agent."""

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample: ...

    def telemetry_history(
        self,
        node: Node,
        *,
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]: ...

    def telemetry_status(self, node: Node) -> dict[str, Any]: ...

    def start_telemetry_sampler(
        self,
        node: Node,
        *,
        interval_sec: float | None = None,
        idle_interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]: ...

    def stop_telemetry_sampler(self, node: Node) -> dict[str, Any]: ...


class NodeExecutionTransportPort(Protocol):
    """Exclusive lease management and local benchmark execution on a Node Agent."""

    def acquire_lease(
        self,
        node: Node,
        *,
        run_id: str,
        idempotency_key: str,
        ttl_sec: int,
        device_scope: tuple[int, ...] | None = None,
    ) -> Lease: ...

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease: ...

    def release_lease(self, node: Node, *, run_id: str) -> bool: ...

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

    def flush_engine_cache(
        self,
        node: Node,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]: ...


class NodeTransportPort(
    NodeLifecycleTransportPort,
    NodeTelemetryTransportPort,
    NodeExecutionTransportPort,
    Protocol,
):
    """Composite transport interface for control plane communication with target Node Agents."""
