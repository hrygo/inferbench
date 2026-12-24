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
