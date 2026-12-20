"""Zone B offline analysis, sandbox scoring, and /tuning v2 ledger sink ports."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class IngestedBundle:
    """Normalized representation of either inferbench.export.v1 or legacy handback_*.tar.gz."""

    source_path: Path
    extracted_dir: Path
    format_kind: str  # "inferbench.export.v1" | "legacy_handback"
    manifest: dict[str, Any] = field(default_factory=dict)
    experiments: tuple[dict[str, Any], ...] = ()
    runs: tuple[dict[str, Any], ...] = ()
    preflight_tars: tuple[Path, ...] = ()
    perf_jsons: tuple[Path, ...] = ()
    intel_tars: tuple[Path, ...] = ()
    probe_tars: tuple[Path, ...] = ()


@dataclass(frozen=True)
class AnalysisReport:
    """Structured offline analysis output ready for rendering or ledger bridging."""

    title: str
    generated_at: str
    bundle_format: str
    s0_audits: tuple[dict[str, Any], ...] = ()
    perf_comparisons: tuple[dict[str, Any], ...] = ()
    intel_scores: tuple[dict[str, Any], ...] = ()
    tp_quality_triages: tuple[dict[str, Any], ...] = ()
    overall_verdict: str = "PENDING"
    summary: dict[str, Any] = field(default_factory=dict)


class BundleIngestorPort(Protocol):
    def ingest(self, archive_path: Path, *, work_dir: Path) -> IngestedBundle: ...


class AnalyzerPort(Protocol):
    def analyze(self, bundle: IngestedBundle) -> AnalysisReport: ...


class S0AuditorPort(Protocol):
    def audit_preflight_tar(self, tar_path: Path) -> dict[str, Any]: ...

    def render_markdown(self, audit: dict[str, Any]) -> str: ...


class PerfComparatorPort(Protocol):
    def evaluate_run_summary(self, run_id: str, summary: dict[str, Any]) -> dict[str, Any]: ...


class SandboxScorerPort(Protocol):
    def score_intel_bundle(self, intel_tar: Path) -> dict[str, Any]: ...


class TPQualityTriagePort(Protocol):
    def triage(self, metrics: dict[str, Any]) -> dict[str, Any]: ...

    def triage_probe_archive(self, archive_path: Path) -> dict[str, Any]: ...


class ReportRendererPort(Protocol):
    def render_markdown(self, report: AnalysisReport) -> str: ...

    def render_html(self, report: AnalysisReport) -> str: ...

    def render_json(self, report: AnalysisReport) -> str: ...


class LedgerSinkPort(Protocol):
    def sync_bundle(
        self,
        bundle: IngestedBundle,
        *,
        dry_run: bool = False,
        file_path: Path | None = None,
        resource_id: str = "node:node-4",
    ) -> dict[str, Any]: ...
