"""Report rendering includes routing observability and stays legacy-tolerant."""

from __future__ import annotations

from inferbench.adapters.analysis.report_renderer import ReportRenderer
from inferbench.ports.analysis import AnalysisReport


def test_report_renders_routing_summary_and_tainted_banner() -> None:
    rep = AnalysisReport(
        title="routing", generated_at="2026-01-01T00:00:00+00:00", bundle_format="handback_v2",
        overall_verdict="PASS",
        perf_comparisons=(
            {"run_id": "run-1", "verdict": "PASS", "dp_routing_owner": "client_routed",
             "effective_dp_size": 4, "dp_rank_distribution": {"0": 10, "1": 10},
             "dp_rank_fallback_count": 1, "url_route_fallback_count": 2,
             "routing_retry_overhead_ms": 12.5, "routing_degraded": True, "tainted": True,
             "taint_reasons": ["dp_routing_rejected"],
             "dp_skew": {"warning": "DP rank starvation skew"}},
        ),
    )
    renderer = ReportRenderer()
    md = renderer.render_markdown(rep)
    assert "Routing Summary" in md and "dp_routing_owner" not in md
    assert "owner=client_routed" in md and "effective_dp_size=4" in md
    assert "TAINTED / ROUTING DEGRADED" in md and "DP rank starvation skew" in md
    assert "routing_retry_overhead_ms=12.5" in md
    html = renderer.render_html(rep)
    assert "Routing Summary" in html and "owner=client_routed" in html


def test_report_renders_legacy_entry_without_routing_keys() -> None:
    rep = AnalysisReport(
        title="legacy", generated_at="2026-01-01T00:00:00+00:00", bundle_format="handback_v2",
        overall_verdict="PASS", perf_comparisons=({"run_id": "r", "verdict": "PASS"},),
    )
    md = ReportRenderer().render_markdown(rep)
    assert "Routing Summary" not in md and "legacy" in md
