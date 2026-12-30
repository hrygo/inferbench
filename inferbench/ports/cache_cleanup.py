"""Ports for clearing inference engine KV / prefix caches and probing dedicated cold-reset replicas."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from inferbench.domain.cache_cleanup import CacheCleanupEndpointResult


class EngineCacheCleanerPort(Protocol):
    """Executes inference engine cache flush calls over HTTP for target URLs."""

    def flush_targets(
        self,
        target_urls: Sequence[str],
        *,
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
        headers: Mapping[str, str] | None = None,
    ) -> list[CacheCleanupEndpointResult]: ...


class ColdResetReplicaProbePort(Protocol):
    """Probes replica metadata and sends single-request same-prefix usage checks."""

    def inspect_replica(
        self,
        target_url: str,
        *,
        engine_hint: str = "",
        timeout_sec: float = 15.0,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def send_prefix_probe(
        self,
        target_url: str,
        *,
        model: str,
        prefix_text: str,
        timeout_sec: float = 30.0,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...
