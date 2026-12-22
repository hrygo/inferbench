"""Port contracts for logical InferenceService persistence and scoped leases."""

from __future__ import annotations

from typing import Protocol

from inferbench.domain.inference_service import InferenceService, LeaseScope


class ServiceConflictError(RuntimeError):
    """Raised on duplicate service ID, active-lease delete block, or forbidden mutation."""


class InferenceServiceRepoPort(Protocol):
    def upsert_service(self, service: InferenceService) -> InferenceService: ...
    def get_service(self, service_id: str) -> InferenceService | None: ...
    def list_services(
        self,
        *,
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> list[InferenceService]: ...
    def delete_service(self, service_id: str) -> bool: ...
    def list_lease_scopes_for_node(self, node_id: str, *, now_iso: str | None = None) -> list[LeaseScope]: ...
    def list_lease_scopes_for_service(self, service_id: str, *, now_iso: str | None = None) -> list[LeaseScope]: ...
    def list_active_lease_scopes(self, *, now_iso: str) -> list[LeaseScope]: ...
    def purge_expired_lease_scopes(self, now_iso: str) -> int: ...
