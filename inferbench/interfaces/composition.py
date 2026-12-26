"""Lazy composition root wiring platform adapters into application use cases."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from inferbench.ports.storage import (
    ArtifactStorePort,
    ExperimentRepoPort,
    LeaseRepoPort,
    NodeRepoPort,
    NodeTelemetryRepoPort,
    ObservabilityEventRepoPort,
    TelemetryStorePort,
)
from inferbench.ports.transport import NodeLifecycleTransportPort, NodeTelemetryTransportPort

if TYPE_CHECKING:
    from inferbench.application.analysis_uc import AnalyzeBundleUseCase
    from inferbench.application.export_uc import ExportScopedBundleUseCase
    from inferbench.application.fleet_observer import FleetObservabilityService
    from inferbench.application.fleet_snapshot_uc import FleetSnapshotUseCase
    from inferbench.application.import_uc import ImportSnapshotBundleUseCase


def build_telemetry_store(db_path: Path) -> TelemetryStorePort:
    """Wire SqliteTelemetryStore behind the TelemetryStorePort contract."""
    from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore

    return SqliteTelemetryStore(db_path)


def build_fleet_observability_service(
    *,
    node_repo: NodeRepoPort,
    lease_repo: LeaseRepoPort,
    telemetry_repo: NodeTelemetryRepoPort,
    event_repo: ObservabilityEventRepoPort,
    lifecycle_transport: NodeLifecycleTransportPort,
    telemetry_transport: NodeTelemetryTransportPort,
    sync_interval_sec: float = 15.0,
    event_callback: Callable[[dict[str, object]], None] | None = None,
) -> FleetObservabilityService:
    """Wire FleetObservabilityService with strict ISP repository and transport ports."""
    from inferbench.application.fleet_observer import FleetObservabilityService

    return FleetObservabilityService(
        node_repo=node_repo,
        lease_repo=lease_repo,
        telemetry_repo=telemetry_repo,
        event_repo=event_repo,
        lifecycle_transport=lifecycle_transport,
        telemetry_transport=telemetry_transport,
        sync_interval_sec=sync_interval_sec,
        event_callback=event_callback,
    )


def build_export_scoped_bundle_use_case(
    repo: ExperimentRepoPort,
    artifacts: ArtifactStorePort,
    *,
    service_repo: Any | None = None,
) -> ExportScopedBundleUseCase:
    """Wire HandbackV2Exporter into ExportScopedBundleUseCase."""
    from inferbench.adapters.export.handback_v2_exporter import HandbackV2Exporter
    from inferbench.application.export_uc import ExportScopedBundleUseCase

    return ExportScopedBundleUseCase(repo, HandbackV2Exporter(repo, artifacts, service_repo=service_repo))


def build_import_snapshot_bundle_use_case(
    repo: ExperimentRepoPort,
    artifacts: ArtifactStorePort,
) -> ImportSnapshotBundleUseCase:
    """Wire HandbackV2Importer into ImportSnapshotBundleUseCase."""
    from inferbench.adapters.export.handback_v2_importer import HandbackV2Importer
    from inferbench.application.import_uc import ImportSnapshotBundleUseCase

    return ImportSnapshotBundleUseCase(repo, HandbackV2Importer(repo, artifacts))


def build_analyze_bundle_use_case() -> AnalyzeBundleUseCase:
    """Wire default offline analysis adapters into AnalyzeBundleUseCase."""
    from inferbench.adapters.analysis import (
        BundleIngestor,
        IntelSandboxScorer,
        PerfComparator,
        ReportRenderer,
        S0Auditor,
        TPQualityTriageEngine,
    )
    from inferbench.application.analysis_uc import AnalyzeBundleUseCase

    return AnalyzeBundleUseCase(
        ingestor=BundleIngestor(),
        s0_auditor=S0Auditor(),
        perf_comparator=PerfComparator(),
        intel_scorer=IntelSandboxScorer(),
        tp_triage=TPQualityTriageEngine(),
        renderer=ReportRenderer(),
    )


def build_fleet_snapshot_use_case(
    *,
    repo: ExperimentRepoPort,
    telemetry_store: TelemetryStorePort,
    topology_service: object,
    service_registry: object,
    catalog_db_path: Path,
    state_dir: Path,
    exports_dir: Path,
    experiment_exporter: object = None,
    experiment_importer: object = None,
    event_callback: Callable[[dict[str, object]], None] | None = None,
) -> FleetSnapshotUseCase:
    """Wire filtered fleet snapshot export/import and read-only offline mirrors."""
    from inferbench.adapters.export.fleet_snapshot_exporter import FleetSnapshotExporter
    from inferbench.adapters.export.fleet_snapshot_importer import FleetSnapshotImporter
    from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
    from inferbench.application.fleet_snapshot_uc import FleetSnapshotUseCase

    store = SqliteOfflineSnapshotStore(catalog_db_path=catalog_db_path, state_dir=state_dir)
    exporter = FleetSnapshotExporter(repo, telemetry_store)
    importer = FleetSnapshotImporter(store)
    return FleetSnapshotUseCase(
        audit_repo=repo,
        topology_service=topology_service,
        service_registry=service_registry,
        exporter=exporter,
        importer=importer,
        store=store,
        exports_dir=exports_dir,
        experiment_exporter=experiment_exporter,
        experiment_importer=experiment_importer,
        event_callback=event_callback,
    )
