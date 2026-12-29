"""Shared port-layer exceptions (no adapter imports)."""

from __future__ import annotations


class OptimisticLockError(RuntimeError):
    """Raised when resource_version / If-Match does not match current state."""


class LeaseConflictError(RuntimeError):
    """Raised when a target node already holds a conflicting active lease."""


class NodeDrainingError(RuntimeError):
    """Raised when a node is reserved for an Agent OTA draining window."""


class NodeUpgradeBusyError(RuntimeError):
    """Raised when a node already has a non-terminal OTA task in another rollout."""

    def __init__(self, node_id: str, rollout_id: str) -> None:
        self.node_id = node_id
        self.rollout_id = rollout_id
        super().__init__(f"Node {node_id} is already reserved by rollout {rollout_id}")


class ImportedStudyReadonlyError(RuntimeError):
    """Raised when mutating a Study imported from an offline mirror snapshot."""


class ParamDriftError(RuntimeError):
    """Raised when live service fingerprint differs from expected Study arm parameters."""

    def __init__(self, message: str, *, param_diff: dict | None = None, observed_fingerprint: str = "", expected_fingerprint: str = "") -> None:
        self.param_diff = dict(param_diff or {})
        self.observed_fingerprint = observed_fingerprint
        self.expected_fingerprint = expected_fingerprint
        super().__init__(message)


class EndpointUnreachableError(RuntimeError):
    """Raised when a target inference endpoint cannot be reached during live reprobe."""


class InvalidPreflightEndpointError(ValueError):
    """Raised when a preflight request supplies an endpoint that violates server-resolved service registry."""
