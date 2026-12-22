"""Closed-loop Markdown & HTML report renderer (Jinja2 when available, stdlib fallback)."""

from __future__ import annotations

import html
import json
from pathlib import Path

from inferbench.ports.analysis import AnalysisReport

try:
    from jinja2 import Environment, FileSystemLoader  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Environment = None
    FileSystemLoader = None

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


class ReportRenderer:
    """Renders AnalysisReport into Markdown, JSON, and standalone HTML."""

    def render_markdown(self, report: AnalysisReport) -> str:
        if Environment is not None and FileSystemLoader is not None and (_TEMPLATES_DIR / "closed_loop.md.j2").is_file():
            env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=False)
            return env.get_template("closed_loop.md.j2").render(report=report)

        lines = [
            f"# {report.title}",
            "",
            f"- Generated: `{report.generated_at}`",
            f"- Bundle Format: `{report.bundle_format}`",
            f"- Overall Verdict: **{report.overall_verdict}**",
            "",
            "## S0 Hardware Audits",
        ]
        for a in report.s0_audits:
            lines.append(f"- `{a.get('archive')}`: **{a.get('status')}** (redlines={len(a.get('redlines', []))})")
        lines.append("")
        lines.append("## Performance Gate Verdicts")
        for p in report.perf_comparisons:
            ai = p.get("atomic_insights") if isinstance(p.get("atomic_insights"), dict) else {}
            extras: list[str] = []
            if ai.get("cold_vs_warm_speedup") is not None:
                extras.append(f"Cold/Warm={ai['cold_vs_warm_speedup']}x")
            if ai.get("best_goodput_rps") is not None:
                extras.append(f"Goodput={ai['best_goodput_rps']} rps")
            if ai.get("bg_decode_itl_p95_ms") is not None:
                extras.append(f"BG ITL P95={ai['bg_decode_itl_p95_ms']}ms")
            if ai.get("burst_prefill_ttft_p95_ms") is not None:
                extras.append(f"Burst Prefill TTFT P95={ai['burst_prefill_ttft_p95_ms']}ms")
            if ai.get("tool_call_valid_rate") is not None:
                extras.append(f"ToolCallValid={round(float(ai['tool_call_valid_rate']) * 100, 1)}%")
            unsup = p.get("unsupported_metrics") if isinstance(p.get("unsupported_metrics"), dict) else {}
            if unsup:
                extras.append(f"Unsupported={len(unsup)} ({p.get('telemetry_level', 'aggregate')}/{p.get('semantic_scope', 'generic')})")
            extra_str = f", Atomic Insights: {', '.join(extras)}" if extras else ""
            lines.append(
                f"- `{p.get('run_id')}`: **{p.get('verdict')}** "
                f"(scope={p.get('semantic_scope', 'full')}, telemetry={p.get('telemetry_level', 'per_request')}, "
                f"TTFT P95={p.get('ttft_p95_ms')}ms, TPOT P95={p.get('tpot_p95_ms')}ms, "
                f"TPS={p.get('agg_output_tps')}{extra_str})"
            )
        return "\n".join(lines) + "\n"

    def render_html(self, report: AnalysisReport) -> str:
        if Environment is not None and FileSystemLoader is not None and (_TEMPLATES_DIR / "closed_loop.html.j2").is_file():
            env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=True)
            return env.get_template("closed_loop.html.j2").render(report=report)
        md = self.render_markdown(report)
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            f"<title>{html.escape(report.title)}</title></head>"
            f"<body><pre>{html.escape(md)}</pre></body></html>\n"
        )

    @staticmethod
    def render_json(report: AnalysisReport) -> str:
        payload = {
            "title": report.title,
            "generated_at": report.generated_at,
            "bundle_format": report.bundle_format,
            "overall_verdict": report.overall_verdict,
            "s0_audits": list(report.s0_audits),
            "perf_comparisons": list(report.perf_comparisons),
            "intel_scores": list(report.intel_scores),
            "tp_quality_triages": list(report.tp_quality_triages),
            "summary": dict(report.summary),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
