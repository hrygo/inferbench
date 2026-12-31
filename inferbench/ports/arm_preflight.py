"""Arm preflight port (multi-node cooldown, fingerprint, cache isolation)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from inferbench.domain.study import PreflightCheck


@runtime_checkable
class ArmPreflightPort(Protocol):
    def check_cooldown(self, node_ids: Sequence[str], *, max_residual_vram_pct: float = 1.0) -> PreflightCheck: ...
    def assert_arm_fingerprint(self, endpoint: str, engine: str, expected: dict[str, Any]) -> PreflightCheck: ...
    def flush_and_verify_cache(self, endpoint: str, engine: str) -> PreflightCheck: ...
