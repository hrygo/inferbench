"""EngineCacheCleanerPort: contract for clearing inference engine KV / prefix caches."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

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
    ) -> list[CacheCleanupEndpointResult]: ...
