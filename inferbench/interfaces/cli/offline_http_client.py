"""HTTP client mixin for filtered fleet export and isolated offline snapshot APIs."""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import Any


class OfflineSnapshotHttpClientMixin:
    """Zero-dependency HTTP helpers mixed into ControlPlaneHttpClient."""

    def preview_fleet_export(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/fleet-exports/preview", body=payload)  # type: ignore[attr-defined]

    def create_fleet_export(self, payload: dict[str, Any], *, async_mode: bool = True) -> dict[str, Any]:
        qs = "true" if async_mode else "false"
        return self.request_json("POST", f"/v1/fleet-exports?async={qs}", body=payload)  # type: ignore[attr-defined]

    def get_fleet_export(self, export_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/fleet-exports/{urllib.parse.quote(export_id)}")  # type: ignore[attr-defined]

    def download_fleet_export(self, export_id: str, output_path: Path) -> Path:
        return self.download_file(  # type: ignore[attr-defined]
            f"/v1/fleet-exports/{urllib.parse.quote(export_id)}/download",
            output_path,
        )

    def offline_import_auto(
        self,
        file_path: Path,
        *,
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        filename: str | None = None,
    ) -> dict[str, Any]:
        target_name = (filename or file_path.name).strip()
        params = {"filename": target_name, "conflict_policy": conflict_policy}
        if display_name:
            params["display_name"] = display_name
        if source_cluster:
            params["source_cluster"] = source_cluster
        if notes:
            params["notes"] = notes
        qs = urllib.parse.urlencode(params)
        return self.upload_file_stream(  # type: ignore[attr-defined]
            f"/v1/offline/import?{qs}",
            file_path,
            extra_headers={"X-Filename": target_name},
        )

    def import_offline_snapshot(
        self,
        file_path: Path,
        *,
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        filename: str | None = None,
    ) -> dict[str, Any]:
        target_name = (filename or file_path.name).strip()
        params = {"filename": target_name, "conflict_policy": conflict_policy}
        if display_name:
            params["display_name"] = display_name
        if source_cluster:
            params["source_cluster"] = source_cluster
        if notes:
            params["notes"] = notes
        qs = urllib.parse.urlencode(params)
        return self.upload_file_stream(  # type: ignore[attr-defined]
            f"/v1/offline-snapshots/import?{qs}",
            file_path,
            extra_headers={"X-Filename": target_name},
        )

    def list_offline_snapshots(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/offline-snapshots")  # type: ignore[attr-defined]

    def get_offline_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}")  # type: ignore[attr-defined]

    def update_offline_snapshot(self, snapshot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json(  # type: ignore[attr-defined]
            "PATCH",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}",
            body=payload,
        )

    def delete_offline_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}")  # type: ignore[attr-defined]

    def compare_offline_snapshots(self, left_id: str, right_id: str) -> dict[str, Any]:
        qs = urllib.parse.urlencode({"left": left_id, "right": right_id})
        return self.request_json("GET", f"/v1/offline-snapshots/compare?{qs}")  # type: ignore[attr-defined]

    def get_offline_overview(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/overview")  # type: ignore[attr-defined]

    def list_offline_nodes(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/nodes")  # type: ignore[attr-defined]

    def get_offline_node_observability(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/nodes/{urllib.parse.quote(node_id)}/observability",
        )

    def get_offline_node_telemetry(
        self,
        snapshot_id: str,
        node_id: str,
        *,
        window: str = "all",
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        qs = urllib.parse.urlencode({"window": window, "granularity": granularity, "limit": int(limit)})
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/nodes/{urllib.parse.quote(node_id)}/telemetry?{qs}",
        )

    def list_offline_services(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/services")  # type: ignore[attr-defined]

    def get_offline_service(self, snapshot_id: str, service_id: str) -> dict[str, Any]:
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/services/{urllib.parse.quote(service_id)}",
        )

    def get_offline_service_telemetry(
        self,
        snapshot_id: str,
        service_id: str,
        *,
        window: str = "all",
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        qs = urllib.parse.urlencode({"window": window, "granularity": granularity, "limit": int(limit)})
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/services/{urllib.parse.quote(service_id)}/telemetry?{qs}",
        )

    def get_offline_global_topology(self, snapshot_id: str) -> dict[str, Any]:
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/topology/global",
        )

    def get_offline_node_topology(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/nodes/{urllib.parse.quote(node_id)}/topology",
        )

    def list_offline_topology_changes(self, snapshot_id: str, *, node_id: str = "", limit: int = 100) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if node_id:
            params["node_id"] = node_id
        qs = urllib.parse.urlencode(params)
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/topology/changes?{qs}",
        )

    def list_offline_events(self, snapshot_id: str, *, node_id: str = "", severity: str = "", limit: int = 200) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if node_id:
            params["node_id"] = node_id
        if severity:
            params["severity"] = severity
        qs = urllib.parse.urlencode(params)
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/events?{qs}",
        )

    def list_offline_linked_experiments(self, snapshot_id: str, *, service_id: str = "") -> dict[str, Any]:
        suffix = f"?{urllib.parse.urlencode({'service_id': service_id})}" if service_id else ""
        return self.request_json(  # type: ignore[attr-defined]
            "GET",
            f"/v1/offline-snapshots/{urllib.parse.quote(snapshot_id)}/linked-experiments{suffix}",
        )
