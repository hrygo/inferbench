"""CollectorPort: narrow hardware and inference-engine telemetry interface."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from inferbench.domain.models import NodeCapabilities, TelemetrySample


class CollectorPort(Protocol):
    """Port implemented by vendor/host collectors (Hygon DCU, Ascend NPU, NVIDIA GPU, psutil, Prometheus)."""

    def probe(self) -> bool:
        """Return True if this collector's underlying hardware/CLI is available on this host."""
        ...

    def capabilities(self) -> NodeCapabilities:
        """Inspect host & accelerator capabilities."""
        ...

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        netns_pid_by_url: Mapping[str, int] | None = None,
        endpoint_identities: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> TelemetrySample:
        """Collect one point-in-time telemetry sample with hard timeout semantics."""
        ...

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        """Collect read-only S0 preflight bundle (`*_raw.tar.gz`) with dual-pass redaction."""
        ...
