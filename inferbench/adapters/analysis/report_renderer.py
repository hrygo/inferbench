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

    @staticmethod
    def _routing_summary(entry: object) -> str:
        if not isinstance(entry, dict):
            return ""
        sources: list[dict] = [entry]
        for key in ("routing", "dp_rank_routing", "extra_metadata", "routing_summary", "summary"):
            val = entry.get(key)
            if isinstance(val, dict):
                sources.append(val)

        def pick(*keys: str) -> object:
            for src in sources:
                for key in keys:
                    if key in src and src.get(key) is not None:
                        return src[key]
            return None

        owner = pick("dp_routing_owner")
        effective = pick("effective_dp_size")
        dist = pick("dp_rank_distribution")
        fb = pick("dp_rank_fallback_count", "fallback_count")
        url_fb = pick("url_route_fallback_count")
        overhead = pick("routing_retry_overhead_ms")
        if all(v is None for v in (owner, effective, dist, fb, url_fb, overhead)):
            return ""
        bits: list[str] = []
        if owner is not None:
            bits.append(f"owner={owner}")
        if effective is not None:
            bits.append(f"effective_dp_size={effective}")
        if isinstance(dist, dict) and dist:
            bits.append(
                "dp_rank_distribution="
                + ",".join(f"{k}:{v}" for k, v in sorted(dist.items(), key=lambda kv: str(kv[0])))
            )
        bits.append(f"dp_rank_fallback_count={0 if fb is None else fb}")
        bits.append(f"url_route_fallback_count={0 if url_fb is None else url_fb}")
        if overhead is not None:
            bits.append(f"routing_retry_overhead_ms={overhead}")
        text = ", ".join(bits)
        degraded = bool(pick("tainted") or pick("routing_degraded"))
        taint_reasons = pick("taint_reasons")
        warnings = pick("routing_warnings")
        skew = pick("dp_skew", "routing_skew")
        warn_bits: list[str] = []
        if isinstance(warnings, (list, tuple)):
            warn_bits.extend(str(w) for w in warnings if str(w).strip())
        if isinstance(skew, dict) and skew.get("warning"):
            warn_bits.append(str(skew["warning"]))
        if degraded:
            text = "TAINTED / ROUTING DEGRADED — " + text
        if isinstance(taint_reasons, (list, tuple)) and taint_reasons:
            text += "; taint_reasons=" + "; ".join(str(r) for r in taint_reasons)
        if warn_bits:
            text += "; warnings=" + " | ".join(dict.fromkeys(warn_bits))
        return text

    def render_markdown(self, report: AnalysisReport) -> str:
        if Environment is not None and FileSystemLoader is not None and (_TEMPLATES_DIR / "closed_loop.md.j2").is_file():
            env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=False)
            env.globals["routing_summary"] = self._routing_summary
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
            if ai.get("single_stream_tps_max") is not None:
                extras.append(f"SingleStream={ai['single_stream_tps_max']} tok/s")
            if ai.get("bg_decode_itl_p95_ms") is not None:
                extras.append(f"BG ITL P95={ai['bg_decode_itl_p95_ms']}ms")
            if ai.get("burst_prefill_ttft_p95_ms") is not None:
                extras.append(f"Burst Prefill TTFT P95={ai['burst_prefill_ttft_p95_ms']}ms")
            if ai.get("tool_call_valid_rate") is not None:
                extras.append(f"ToolCallValid={round(float(ai['tool_call_valid_rate']) * 100, 1)}%")
            unsup = p.get("unsupported_metrics") if isinstance(p.get("unsupported_metrics"), dict) else {}
            extra_str = f", Atomic Insights: {', '.join(extras)}" if extras else ""
            unsup_str = f", Unsupported={len(unsup)}" if unsup else ""
            lines.append(
                f"- `{p.get('run_id')}`: **{p.get('verdict')}** "
                f"(scope={p.get('semantic_scope', 'full')}, telemetry={p.get('telemetry_level', 'per_request')}, "
                f"TTFT P95={p.get('ttft_p95_ms')}ms, TPOT P95={p.get('tpot_p95_ms')}ms, "
                f"TPS={p.get('agg_output_tps')}{extra_str}{unsup_str})"
            )
        routing_lines = [
            f"- `{p.get('run_id')}`: {self._routing_summary(p)}"
            for p in report.perf_comparisons
            if self._routing_summary(p)
        ]
        if routing_lines:
            lines.append("")
            lines.append("## Routing Summary")
            lines.extend(routing_lines)
        return "\n".join(lines) + "\n"

    def render_html(self, report: AnalysisReport) -> str:
        if Environment is not None and FileSystemLoader is not None and (_TEMPLATES_DIR / "closed_loop.html.j2").is_file():
            env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=True)
            env.globals["routing_summary"] = self._routing_summary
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

    @staticmethod
    def render_pareto_svg(scorecard: object) -> str:
        data = scorecard.to_dict() if hasattr(scorecard, "to_dict") else dict(scorecard or {})
        views = data.get("pareto_views") or []
        if not views:
            return "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"640\" height=\"80\"><text x=\"10\" y=\"40\">No Pareto view</text></svg>"
        view = views[0]
        axes = view.get("axes") or []
        points = view.get("points") or []
        metrics = [a.get("metric") for a in axes]
        xs = [float((p.get("metrics") or {}).get(metrics[0])) for p in points if isinstance((p.get("metrics") or {}).get(metrics[0]), (int, float))]
        ys = [float((p.get("metrics") or {}).get(metrics[1] if len(metrics) > 1 else metrics[0])) for p in points if isinstance((p.get("metrics") or {}).get(metrics[1] if len(metrics) > 1 else metrics[0]), (int, float))]
        minx, maxx = (min(xs), max(xs)) if xs else (0.0, 1.0)
        miny, maxy = (min(ys), max(ys)) if ys else (0.0, 1.0)
        def px(v: float) -> float: return 50 + (v - minx) / ((maxx - minx) or 1.0) * 560
        def py(v: float) -> float: return 340 - (v - miny) / ((maxy - miny) or 1.0) * 280
        glyphs: list[str] = []
        for p in points:
            m = p.get("metrics") or {}
            xv, yv = m.get(metrics[0]), m.get(metrics[1] if len(metrics) > 1 else metrics[0])
            if not isinstance(xv, (int, float)) or not isinstance(yv, (int, float)):
                continue
            fill = "#9ca3af" if p.get("ghost") else ("none" if p.get("hollow") else "#2563eb")
            stroke = "#9ca3af" if p.get("ghost") else ("#6b7280" if p.get("hollow") else "#1d4ed8")
            dash = " stroke-dasharray=\"6 4\"" if p.get("ghost") or p.get("hollow") else ""
            opacity = "0.55" if p.get("ghost") or p.get("hollow") else "1"
            violations = ", ".join(str(v) for v in (p.get("p0_violations") or []))
            deltas = ", ".join(f"{k}: {v}%" for k, v in (p.get("delta_pct") or {}).items() if v is not None)
            badge = f" ⛔ {violations}" if violations else ""
            delta_text = f"<text x=\"{px(float(xv)) + 9:.1f}\" y=\"{py(float(yv)) + 7:.1f}\" font-size=\"10\" fill=\"#b91c1c\">{html.escape(deltas)}</text>" if deltas else ""
            glyphs.append(f"<circle cx=\"{px(float(xv)):.1f}\" cy=\"{py(float(yv)):.1f}\" r=\"6\" fill=\"{fill}\" stroke=\"{stroke}\" opacity=\"{opacity}\"{dash}/>"
                           f"<text x=\"{px(float(xv)) + 9:.1f}\" y=\"{py(float(yv)) - 8:.1f}\" font-size=\"12\"{' fill=\"#b91c1c\"' if violations else ''}>{html.escape(str(p.get('label') or p.get('arm_id')) + badge)}</text>{delta_text}")
        axis_text = " vs ".join(html.escape(str(a)) for a in metrics)
        return ("<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"640\" height=\"390\" role=\"img\" aria-label=\"Pareto frontier\">"
                f"<text x=\"12\" y=\"18\" font-size=\"13\">{axis_text}</text>" + "".join(glyphs) + "</svg>")

    def render_scorecard_markdown(self, scorecard: object, *, trace_base: str = "/v1/studies") -> str:
        data = scorecard.to_dict() if hasattr(scorecard, "to_dict") else dict(scorecard or {})
        lines = [f"# Study {data.get('study_id')} Scorecard", "",
                 f"- Final verdict: **{data.get('final_verdict', 'PENDING')}**",
                 f"- Baseline: `{data.get('baseline_arm_id')}`",
                 f"- CI status: `{data.get('ci_status', 'not_available')}`", "",
                 "| Arm | Role | Verdict | Goodput tok/s/GPU | TPOT P95 ms | Trace |",
                 "|---|---|---|---:|---:|---|"]
        for row in data.get("rows") or []:
            m = row.get("metrics") or {}
            link = f"{trace_base}/{data.get('study_id')}/arms/{row.get('arm_id')}/trace"
            tp = m.get("s2b_tpot_p95_ms", "not_measured")
            lines.append(f"| {row.get('label', row.get('arm_id'))} | {row.get('role', '')} | {row.get('verdict', 'PENDING')} | {m.get('goodput_tok_s_per_gpu', 'not_measured')} | {tp} | [requests.jsonl.gz]({link}) |")
        lines.extend(["", "## Ghost Pareto Overlay (inline SVG)", "", self.render_pareto_svg(data), ""])
        return "\n".join(lines)

    def render_scorecard_html(self, scorecard: object, *, trace_base: str = "/v1/studies") -> str:
        data = scorecard.to_dict() if hasattr(scorecard, "to_dict") else dict(scorecard or {})
        rows = data.get("rows") or []
        cell_parts: list[str] = []
        for r in rows:
            vals = (r.get("label") or r.get("arm_id"), r.get("role", ""), r.get("verdict", "PENDING"),
                    (r.get("metrics") or {}).get("goodput_tok_s_per_gpu", "not_measured"),
                    (r.get("metrics") or {}).get("s2b_tpot_p95_ms", "not_measured"))
            tds = "".join(f"<td>{html.escape(str(v))}</td>" for v in vals)
            href = f"{trace_base}/{data.get('study_id')}/arms/{r.get('arm_id')}/trace"
            cell_parts.append(f"<tr>{tds}<td><a href=\"{html.escape(href)}\">requests.jsonl.gz</a></td></tr>")
        cells = "".join(cell_parts)
        return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                f"<title>Study {html.escape(str(data.get('study_id')))} Scorecard</title></head><body>"
                f"<h1>{html.escape(str(data.get('final_verdict', 'PENDING')))}</h1>"
                "<table><thead><tr><th>Arm</th><th>Role</th><th>Verdict</th><th>Goodput</th><th>TPOT P95</th><th>Trace</th></tr></thead><tbody>"
                + cells + "</tbody></table>" + self.render_pareto_svg(data) + "</body></html>\n")

    def render_study_scorecard(self, scorecard: object, *, fmt: str = "markdown", trace_base: str = "/v1/studies") -> str:
        data = scorecard.to_dict() if hasattr(scorecard, "to_dict") else dict(scorecard or {})
        if fmt == "json":
            return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        if fmt == "html":
            return self.render_scorecard_html(data, trace_base=trace_base)
        return self.render_scorecard_markdown(data, trace_base=trace_base)
