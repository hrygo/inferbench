"""Composition root factories wiring concrete adapters into application use cases."""

from __future__ import annotations

from inferbench.adapters.analysis import (
    BundleIngestor,
    IntelSandboxScorer,
    PerfComparator,
    ReportRenderer,
    S0Auditor,
    TPQualityTriageEngine,
)
from inferbench.adapters.export.handback_v2_exporter import HandbackV2Exporter
from inferbench.adapters.ledger import TuningLedgerBridge
from inferbench.application.analysis_uc import AnalyzeBundleUseCase, SyncToLedgerUseCase
from inferbench.application.export_uc import ExportScopedBundleUseCase
from inferbench.ports.storage import ArtifactStorePort, ExperimentRepoPort


def build_export_scoped_bundle_use_case(
    repo: ExperimentRepoPort,
    artifacts: ArtifactStorePort,
) -> ExportScopedBundleUseCase:
    """Wire HandbackV2Exporter into ExportScopedBundleUseCase."""
    return ExportScopedBundleUseCase(repo, HandbackV2Exporter(repo, artifacts))


def build_analyze_bundle_use_case() -> AnalyzeBundleUseCase:
    """Wire default Zone B analysis adapters into AnalyzeBundleUseCase."""
    return AnalyzeBundleUseCase(
        ingestor=BundleIngestor(),
        s0_auditor=S0Auditor(),
        perf_comparator=PerfComparator(),
        intel_scorer=IntelSandboxScorer(),
        tp_triage=TPQualityTriageEngine(),
        renderer=ReportRenderer(),
    )


def build_sync_to_ledger_use_case(
    *,
    portal_url: str = "",
    portal_token: str = "",
) -> SyncToLedgerUseCase:
    """Wire default BundleIngestor and contract exporter/transport into the use case."""
    return SyncToLedgerUseCase(
        ingestor=BundleIngestor(),
        ledger_sink=TuningLedgerBridge(portal_url=portal_url, portal_token=portal_token),
    )
