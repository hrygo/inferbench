"""Lazy composition root wiring Zone-specific adapters into application use cases."""

from __future__ import annotations

from typing import TYPE_CHECKING

from inferbench.ports.storage import ArtifactStorePort, ExperimentRepoPort

if TYPE_CHECKING:
    from inferbench.application.analysis_uc import AnalyzeBundleUseCase
    from inferbench.application.export_uc import ExportScopedBundleUseCase


def build_export_scoped_bundle_use_case(
    repo: ExperimentRepoPort,
    artifacts: ArtifactStorePort,
) -> ExportScopedBundleUseCase:
    """Wire HandbackV2Exporter into ExportScopedBundleUseCase."""
    from inferbench.adapters.export.handback_v2_exporter import HandbackV2Exporter
    from inferbench.application.export_uc import ExportScopedBundleUseCase

    return ExportScopedBundleUseCase(repo, HandbackV2Exporter(repo, artifacts))


def build_analyze_bundle_use_case() -> AnalyzeBundleUseCase:
    """Wire default Zone B analysis adapters into AnalyzeBundleUseCase."""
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
