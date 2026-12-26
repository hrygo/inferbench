"""Application use case orchestrating filtered fleet export and isolated offline mirrors."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.fleet_snapshot import FleetExportScope
from inferbench.domain.models import ActorKind, AuditEvent
from inferbench.domain.protocol import generate_id
from inferbench.ports.fleet_snapshot import FleetSnapshotExporterPort, OfflineSnapshotStorePort


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class FleetSnapshotUseCase:
    """Coordinates truth-source filtering, async fleet export, safe import, and RO mirror queries."""

    def __init__(
        self,
        *,
        audit_repo: Any,
        topology_service: Any,
        service_registry: Any,
        exporter: FleetSnapshotExporterPort,
        importer: Any,
        store: OfflineSnapshotStorePort,
        exports_dir: Path,
        event_callback: Any = None,
    ) -> None:
        self._audit = audit_repo
        self._topology = topology_service
        self._services = service_registry
        self._exporter = exporter
        self._importer = importer
        self._store = store
        self._exports_dir = Path(exports_dir)
        self._exports_dir.mkdir(parents=True, exist_ok=True)
        self._emit = event_callback or (lambda _ev: None)
        self._lock = threading.RLock()
        self._exports: dict[str, dict[str, Any]] = {}

    @property
    def exports_dir(self) -> Path:
        return self._exports_dir

    def _filtered_truth_sources(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        topo = self._topology.build_global_topology()
        svcs = self._services.list_services()
        return dict(topo), [dict(s) for s in svcs]

    def _audit_event(self, actor: ActorKind | str, action: str, target_id: str, detail: Mapping[str, Any]) -> None:
        eff_actor = actor if isinstance(actor, ActorKind) else ActorKind.HUMAN
        if isinstance(actor, str):
            try:
                eff_actor = ActorKind(actor.strip().lower())
            except ValueError:
                eff_actor = ActorKind.HUMAN
        self._audit.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=_now_iso(),
                actor=eff_actor,
                action=action,
                target_type="fleet_snapshot",
                target_id=target_id,
                detail=dict(detail),
            )
        )

    # --- Filtered Production Export ---

    def preview_export(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        scope = FleetExportScope.from_dict(payload)
        topo, svcs = self._filtered_truth_sources()
        preview = self._exporter.preview(scope, global_topology=topo, services=svcs)
        return preview.to_dict()

    def _run_export(self, export_id: str, scope: FleetExportScope, actor: ActorKind | str) -> dict[str, Any]:
        try:
            topo, svcs = self._filtered_truth_sources()
            archive_path, manifest = self._exporter.export_to_tar(
                scope,
                self._exports_dir,
                export_id=export_id,
                global_topology=topo,
                services=svcs,
            )
            rec = {
                "export_id": export_id,
                "status": "completed",
                "filename": archive_path.name,
                "archive_path": str(archive_path),
                "size_bytes": archive_path.stat().st_size,
                "sensitivity_mode": manifest.sensitivity_mode,
                "contains_real_ips": manifest.contains_real_ips,
                "source_cluster": manifest.source_cluster,
                "display_name": manifest.display_name,
                "counts": dict(manifest.counts),
                "filter_stats": dict(manifest.filter_stats),
                "updated_at": _now_iso(),
                "error": "",
            }
            with self._lock:
                self._exports[export_id] = rec
            self._audit_event(
                actor,
                "fleet_export_created",
                export_id,
                {
                    "filename": archive_path.name,
                    "sensitivity_mode": manifest.sensitivity_mode,
                    "contains_real_ips": manifest.contains_real_ips,
                    "counts": manifest.counts,
                },
            )
            self._emit({"type": "fleet_export_completed", "export_id": export_id, "filename": archive_path.name})
            return dict(rec)
        except Exception as exc:
            rec = {
                "export_id": export_id,
                "status": "failed",
                "filename": "",
                "archive_path": "",
                "size_bytes": 0,
                "updated_at": _now_iso(),
                "error": str(exc),
            }
            with self._lock:
                self._exports[export_id] = rec
            return dict(rec)

    def create_export(
        self,
        payload: Mapping[str, Any] | None,
        *,
        actor: ActorKind | str = ActorKind.HUMAN,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        scope = FleetExportScope.from_dict(payload)
        export_id = generate_id("fltexp")
        if not async_mode:
            return self._run_export(export_id, scope, actor)
        pending = {
            "export_id": export_id,
            "status": "running",
            "filename": "",
            "archive_path": "",
            "size_bytes": 0,
            "sensitivity_mode": scope.sensitivity_mode,
            "contains_real_ips": (scope.sensitivity_mode == "internal_raw"),
            "source_cluster": scope.source_cluster,
            "updated_at": _now_iso(),
            "error": "",
        }
        with self._lock:
            self._exports[export_id] = pending
        thread = threading.Thread(
            target=self._run_export,
            args=(export_id, scope, actor),
            name=f"inferbench-fleet-export-{export_id[-6:]}",
            daemon=True,
        )
        thread.start()
        return dict(pending)

    def get_export(self, export_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._exports.get(export_id)
            if rec is None:
                raise KeyError(f"Fleet export not found: {export_id}")
            return dict(rec)

    def public_export_record(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in rec.items() if k != "archive_path"}

    # --- Offline Snapshot Import & Lifecycle ---

    def import_archive(
        self,
        archive_path: Path,
        *,
        imported_by: str = "human",
        actor: ActorKind | str = ActorKind.HUMAN,
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        source_filename: str = "",
    ) -> dict[str, Any]:
        result = self._importer.import_from_tar(
            archive_path,
            imported_by=imported_by,
            conflict_policy=conflict_policy,
            display_name=display_name,
            source_cluster=source_cluster,
            notes=notes,
            source_filename=source_filename,
        )
        snap = result.get("snapshot") or {}
        if result.get("status") == "imported":
            self._audit_event(
                actor,
                "offline_snapshot_imported",
                str(snap.get("snapshot_id") or ""),
                {
                    "display_name": snap.get("display_name"),
                    "source_cluster": snap.get("source_cluster"),
                    "sensitivity_mode": snap.get("sensitivity_mode"),
                    "contains_real_ips": snap.get("contains_real_ips"),
                    "source_filename": source_filename or archive_path.name,
                },
            )
        return result

    def list_snapshots(self) -> list[dict[str, Any]]:
        return self._store.list_snapshots()

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_snapshot(snapshot_id)

    def update_snapshot(
        self,
        snapshot_id: str,
        *,
        display_name: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        return self._store.update_snapshot_meta(snapshot_id, display_name=display_name, notes=notes)

    def delete_snapshot(self, snapshot_id: str, *, actor: ActorKind | str = ActorKind.HUMAN) -> dict[str, Any]:
        res = self._store.delete_snapshot(snapshot_id)
        self._audit_event(actor, "offline_snapshot_deleted", snapshot_id, res)
        return res

    # --- Isolated Read-Only Queries ---

    def get_overview(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_overview(snapshot_id)

    def list_nodes(self, snapshot_id: str) -> list[dict[str, Any]]:
        return self._store.list_nodes(snapshot_id)

    def get_node_observability(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self._store.get_node_observability(snapshot_id, node_id)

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
    ) -> dict[str, Any]:
        return self._store.query_node_telemetry(
            snapshot_id,
            node_id,
            window=window,
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            granularity=granularity,
            limit=limit,
        )

    def list_services(self, snapshot_id: str) -> list[dict[str, Any]]:
        return self._store.list_services(snapshot_id)

    def get_service(self, snapshot_id: str, service_id: str) -> dict[str, Any]:
        return self._store.get_service(snapshot_id, service_id)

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
    ) -> dict[str, Any]:
        return self._store.query_service_telemetry(
            snapshot_id,
            service_id,
            window=window,
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            granularity=granularity,
            limit=limit,
        )

    def get_global_topology(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_global_topology(snapshot_id)

    def get_node_topology(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self._store.get_node_topology(snapshot_id, node_id)

    def list_topology_changes(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._store.list_topology_changes(snapshot_id, node_id=node_id, limit=limit)

    def list_events(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        severity: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self._store.list_events(snapshot_id, node_id=node_id, severity=severity, limit=limit)

    def list_linked_experiments(self, snapshot_id: str) -> list[dict[str, Any]]:
        return self._store.list_linked_experiments(snapshot_id)

    def compare_snapshots(self, left_id: str, right_id: str) -> dict[str, Any]:
        return self._store.compare_snapshots(left_id, right_id)
