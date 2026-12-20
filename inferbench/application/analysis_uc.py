"""Zone B application use cases: AnalyzeBundleUseCase & SyncToLedgerUseCase."""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.ports.analysis import (
    AnalysisReport,
    BundleIngestorPort,
    IngestedBundle,
    LedgerSinkPort,
    PerfComparatorPort,
    ReportRendererPort,
    S0AuditorPort,
    SandboxScorerPort,
    TPQualityTriagePort,
)


class AnalyzeBundleUseCase:
    """Ingests inferbench.export.v1 or legacy handback_*.tar.gz and produces a closed-loop report."""

    def __init__(
        self,
        *,
        ingestor: BundleIngestorPort,
        s0_auditor: S0AuditorPort,
        perf_comparator: PerfComparatorPort,
        intel_scorer: SandboxScorerPort,
        tp_triage: TPQualityTriagePort,
        renderer: ReportRendererPort,
    ) -> None:
        self._ingestor = ingestor
        self._s0 = s0_auditor
        self._perf = perf_comparator
        self._intel = intel_scorer
        self._tp = tp_triage
        self._renderer = renderer

    def execute(
        self,
        archive_path: Path,
        *,
        out_dir: Path | None = None,
    ) -> tuple[AnalysisReport, dict[str, Path]]:
        with tempfile.TemporaryDirectory() as td:
            bundle = self._ingestor.ingest(archive_path, work_dir=Path(td))
            report = self._analyze_bundle(bundle)

        written: dict[str, Path] = {}
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            md_p = out_dir / "closed_loop_report.md"
            html_p = out_dir / "closed_loop_report.html"
            json_p = out_dir / "closed_loop_report.json"
            md_p.write_text(self._renderer.render_markdown(report), encoding="utf-8")
            html_p.write_text(self._renderer.render_html(report), encoding="utf-8")
            json_p.write_text(self._renderer.render_json(report), encoding="utf-8")
            written = {"md": md_p, "html": html_p, "json": json_p}
            if report.s0_audits:
                rendered_s0 = [self._s0.render_markdown(a) for a in report.s0_audits]
                s0_p = out_dir / "s0_report.md"
                s0_p.write_text("\n\n".join(rendered_s0), encoding="utf-8")
                written["s0_md"] = s0_p
                if len(report.s0_audits) > 1:
                    for idx, (audit, md_text) in enumerate(zip(report.s0_audits, rendered_s0, strict=True)):
                        raw_id = str(audit.get("node_id") or audit.get("archive_name") or f"node_{idx + 1}")
                        safe_id = "".join(c if c.isalnum() or c in "-_." else "_" for c in raw_id)
                        per_node = out_dir / f"s0_report_{safe_id}.md"
                        per_node.write_text(md_text, encoding="utf-8")
                        written[f"s0_md_{safe_id}"] = per_node
        return report, written

    def _analyze_bundle(self, bundle: IngestedBundle) -> AnalysisReport:
        s0_audits = tuple(self._s0.audit_preflight_tar(p) for p in bundle.preflight_tars)
        perf_list: list[dict[str, Any]] = []
        tp_triages: list[dict[str, Any]] = []

        tp_diag_keys = ("logprob_kl_max", "tag_leak_count", "empty_content_count", "niah_acc")
        for rdoc in bundle.runs:
            robj = rdoc.get("run") if isinstance(rdoc.get("run"), dict) else rdoc
            rid = str(robj.get("run_id") or "unknown")
            summary = robj.get("summary") if isinstance(robj.get("summary"), dict) else {}
            if summary:
                perf_list.append(self._perf.evaluate_run_summary(rid, summary))
                if any(k in summary for k in tp_diag_keys):
                    tp_triages.append({"run_id": rid, **self._tp.triage(summary)})
                for st in summary.get("stages") or ():
                    st_metrics = st.get("metrics") if isinstance(st, dict) else None
                    if isinstance(st_metrics, dict) and any(k in st_metrics for k in tp_diag_keys):
                        tp_triages.append(
                            {
                                "run_id": rid,
                                "stage_name": st.get("stage_name", ""),
                                **self._tp.triage(st_metrics),
                            }
                        )

        for probe_tar in bundle.probe_tars:
            tp_triages.append(self._tp.triage_probe_archive(probe_tar))

        if not perf_list:
            for pf in bundle.perf_jsons:
                data = json.loads(pf.read_text(encoding="utf-8"))
                perf_list.append(self._perf.evaluate_run_summary(pf.stem, data))

        intel_scores = tuple(self._intel.score_intel_bundle(p) for p in bundle.intel_tars)

        any_fail = any(a.get("status") == "FAIL" for a in s0_audits) or any(
            p.get("verdict") == "FAIL" for p in perf_list
        )
        verdict = (
            "FAIL"
            if any_fail
            else ("PASS" if (s0_audits or perf_list or intel_scores or tp_triages) else "PENDING")
        )

        return AnalysisReport(
            title=f"inferbench 离线闭环分析报告 — {bundle.source_path.name}",
            generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            bundle_format=bundle.format_kind,
            s0_audits=s0_audits,
            perf_comparisons=tuple(perf_list),
            intel_scores=intel_scores,
            tp_quality_triages=tuple(tp_triages),
            overall_verdict=verdict,
            summary={
                "s0_count": len(s0_audits),
                "perf_count": len(perf_list),
                "intel_count": len(intel_scores),
                "tp_triage_count": len(tp_triages),
                "tp_triages": tp_triages,
            },
        )


class SyncToLedgerUseCase:
    def __init__(self, *, ingestor: BundleIngestorPort, ledger_sink: LedgerSinkPort) -> None:
        self._ingestor = ingestor
        self._bridge = ledger_sink

    def execute(
        self,
        archive_path: Path,
        *,
        dry_run: bool = False,
        file_path: Path | None = None,
        resource_id: str = "node:node-4",
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as td:
            bundle = self._ingestor.ingest(archive_path, work_dir=Path(td))
            return self._bridge.sync_bundle(
                bundle, dry_run=dry_run, file_path=file_path, resource_id=resource_id
            )
