"""ISP ports and domain errors for filtered fleet snapshot export and isolated offline mirrors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from inferbench.domain.fleet_snapshot import (
    FleetExportPreview,
    FleetExportScope,
    FleetSnapshotManifest,
)


class FleetSnapshotValidationError(ValueError):
    """Raised when a fleet snapshot archive or scope fails structural/integrity validation."""


class FleetSnapshotConflictError(RuntimeError):
    """Raised when importing a duplicate fleet snapshot under conflict_policy='error'."""


class OfflineSnapshotNotFoundError(KeyError):
    """Raised when a referenced offline snapshot ID does not exist."""


class FleetSnapshotExporterPort(Protocol):
    """Produces filtered fleet + service + topology + telemetry snapshot archives."""

    def preview(
        self,
        scope: FleetExportScope,
        *,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
    ) -> FleetExportPreview: ...

    def export_to_tar(
        self,
        scope: FleetExportScope,
        output_dir: Path,
        *,
        export_id: str,
        global_topology: Mapping[str, Any],
        services: Sequence[Mapping[str, Any]],
        embedded_experiments_tar: Path | None = None,
    ) -> tuple[Path, FleetSnapshotManifest]: ...


class OfflineSnapshotStorePort(Protocol):
    """Manages physically isolated read-only mirror.db files and catalog metadata."""

    def list_snapshots(self) -> list[dict[str, Any]]: ...
    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]: ...
    def find_by_archive_sha256(self, archive_sha256: str) -> dict[str, Any] | None: ...
    def update_snapshot_meta(
        self,
        snapshot_id: str,
        *,
        display_name: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]: ...
    def delete_snapshot(self, snapshot_id: str) -> dict[str, Any]: ...
    def get_overview(self, snapshot_id: str) -> dict[str, Any]: ...
    def list_nodes(self, snapshot_id: str) -> list[dict[str, Any]]: ...
    def get_node_observability(self, snapshot_id: str, node_id: str) -> dict[str, Any]: ...
    def query_node_telemetry(
        self,
        snapshot_id: str,
        node_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]: ...
    def list_services(self, snapshot_id: str) -> list[dict[str, Any]]: ...
    def get_service(self, snapshot_id: str, service_id: str) -> dict[str, Any]: ...
    def query_service_telemetry(
        self,
        snapshot_id: str,
        service_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]: ...
    def get_global_topology(self, snapshot_id: str) -> dict[str, Any]: ...
    def get_node_topology(self, snapshot_id: str, node_id: str) -> dict[str, Any]: ...
    def list_topology_changes(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...
    def list_events(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        severity: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]: ...
    def list_linked_experiments(self, snapshot_id: str, *, service_id: str | None = None) -> list[dict[str, Any]]: ...
    def compare_snapshots(self, left_id: str, right_id: str) -> dict[str, Any]: ...
