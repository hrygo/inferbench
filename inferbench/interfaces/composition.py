"""Lazy composition root wiring platform adapters into application use cases."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from inferbench.ports.storage import (
    ExperimentRepoPort,
    LeaseRepoPort,
    NodeRepoPort,
    NodeTelemetryRepoPort,
    ObservabilityEventRepoPort,
    TelemetryStorePort,
)
from inferbench.ports.transport import NodeLifecycleTransportPort, NodeTelemetryTransportPort

if TYPE_CHECKING:
    from inferbench.adapters.storage.mirror_stage_repo import SqliteMirrorStageRepo
    from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
    from inferbench.application.analysis_uc import AnalyzeBundleUseCase
    from inferbench.application.export_uc import ExportMirrorBundleUseCase
    from inferbench.application.fleet_observer import FleetObservabilityService
    from inferbench.application.import_uc import ImportMirrorBundleUseCase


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


def build_export_mirror_use_case(
    repo: ExperimentRepoPort,
    *,
    artifact_root: Path,
    telemetry_db_path: Path | None = None,
    service_repo: Any | None = None,
) -> ExportMirrorBundleUseCase:
    """Wire MirrorExporter into ExportMirrorBundleUseCase."""
    from inferbench.adapters.export.mirror_exporter import MirrorExporter
    from inferbench.application.export_uc import ExportMirrorBundleUseCase

    exporter = MirrorExporter(
        repo,
        artifact_root=artifact_root,
        telemetry_db_path=telemetry_db_path,
        service_repo=service_repo,
    )
    return ExportMirrorBundleUseCase(repo, exporter)


def build_import_mirror_use_case(
    repo: ExperimentRepoPort,
    mirror_repo: SqliteMirrorStageRepo,
    mirror_store: SqliteOfflineSnapshotStore,
    *,
    artifact_root: Path,
    telemetry_db_path: Path | None = None,
) -> ImportMirrorBundleUseCase:
    """Wire MirrorImporter into ImportMirrorBundleUseCase."""
    from inferbench.adapters.export.mirror_importer import MirrorImporter
    from inferbench.application.import_uc import ImportMirrorBundleUseCase

    importer = MirrorImporter(
        repo,
        mirror_repo,
        mirror_store,
        artifact_root=artifact_root,
    )
    return ImportMirrorBundleUseCase(repo, importer)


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
