"""Shared port-layer exceptions (no adapter imports)."""

from __future__ import annotations


class OptimisticLockError(RuntimeError):
    """Raised when resource_version / If-Match does not match current state."""


class LeaseConflictError(RuntimeError):
    """Raised when a target node already holds a conflicting active lease."""
