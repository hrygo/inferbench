"""Self-contained offline HTML5 report renderer for InferBench weekly briefings.

Produces a single portable HTML5 file with inline SVG visualizations, KPI sparklines,
a recessed A/B/N four-view workbench with synchronized arm inspector, viewport-clamped
tooltips, scroll-spy navigation, container-query responsive tables, and print styles.
Executive prioritization is expressed through information hierarchy, never labeled in UI copy.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import timedelta, timezone
from typing import Any

from .redaction import opt_float, opt_int, parse_iso_dt
from .svg_charts import (
    render_abn_diverging_delta_svg,
    render_abn_parallel_coords_svg,
    render_abn_pareto_svg,
    render_health_and_errors_svg,
    render_instance_efficiency_svg,
    render_kpi_sparkline_svg,
    render_multiweek_engineering_svg,
    render_multiweek_productivity_svg,
    render_multiweek_stability_svg,
    render_node_rollup_heatmap_svg,
    render_publication_dumbbell_svg,
    render_vendor_supply_svg,
)

_CATEGORY_LABELS: tuple[tuple[str, str], ...] = (
    ("eval_fidelity", "评测保真与目录覆盖"),
    ("credibility_bugfix", "口径可信度与故障归因"),
    ("orchestration_ops", "编排、规模化与运维效率"),
    ("docs_assets", "文档、基线与工程资产"),
    ("other", "其他研发变更"),
)

_SCOPE_LABELS: dict[str, str] = {
    "mirror_cluster_state": "全池口径",
    "observed_in_mirrors": "观测口径",
    "unavailable": "待接入",
}

_CSS = """
:root {
  --canvas: #F5F7FA;
  --surface: #FFFFFF;
  --recessed: #EBF0F6;
  --band: #EEF1F6;
  --border: #DCE2EC;
  --border-strong: #CBD5E1;
  --ink: #0F172A;
  --slate: #334155;
  --muted: #475569;
  --cobalt: #1D4ED8;
  --cobalt-soft: #DBEAFE;
  --teal: #0F766E;
  --teal-soft: #CCFBF1;
  --amber: #B45309;
  --amber-soft: #FEF3C7;
  --crimson: #BE123C;
  --crimson-soft: #FFE4E6;
  --radius: 10px;
  --font-sans: system-ui, -apple-system, 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
  --font-mono: ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace;
}

*, *::before, *::after { box-sizing: border-box; }

html {
  scroll-behavior: smooth;
  scrollbar-gutter: stable;
  background: var(--canvas);
  color: var(--ink);
  font-family: var(--font-sans);
  line-height: 1.55;
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; }
}

body { margin: 0; background: var(--canvas); color: var(--ink); }

.visually-hidden:where(:not(:focus-within, :active)) {
  position: absolute;
  clip-path: inset(50%);
  overflow: hidden;
  inline-size: 1px;
  block-size: 1px;
  margin: -1px;
  padding: 0;
  border: 0;
  white-space: nowrap;
}

.skip-link:focus-visible {
  position: fixed;
  inset-block-start: 0.75rem;
  inset-inline-start: 0.75rem;
  z-index: 100;
  padding: 0.5rem 0.9rem;
  background: var(--cobalt);
  color: #fff;
  border-radius: 6px;
  text-decoration: none;
  font-weight: 600;
}

:where(a:any-link, button, summary, [tabindex="0"]):focus-visible {
  outline: 3px solid var(--cobalt);
  outline-offset: 2px;
}

.top-bar {
  position: sticky;
  inset-block-start: 0;
  z-index: 40;
  background: rgba(245, 247, 250, 0.94);
  backdrop-filter: blur(8px);
  border-block-end: 1px solid var(--border);
}

.top-bar-inner {
  max-inline-size: 1320px;
  margin-inline: auto;
  padding-inline: clamp(1rem, 3vw, 2rem);
  padding-block: 0.6rem;
  display: flex;
  flex-wrap: wrap;
  align-items: safe center;
  gap: 0.65rem 1.25rem;
}

.brand-mark {
  font-size: 0.92rem;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--ink);
  white-space: nowrap;
}

.section-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 0.2rem 0.95rem;
  flex: 1 1 auto;
}

.section-nav a {
  font-size: 0.84rem;
  color: var(--slate);
  text-decoration: none;
  padding-block: 0.25rem;
  border-block-end: 2px solid transparent;
  white-space: nowrap;
}

.section-nav a:hover,
.section-nav a[aria-current="location"] {
  color: var(--cobalt);
  border-block-end-color: var(--cobalt);
  font-weight: 600;
}

.btn-action {
  appearance: none;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font: inherit;
  font-size: 0.8rem;
  font-weight: 600;
  padding: 0.34rem 0.78rem;
  border-radius: 6px;
  cursor: pointer;
  min-block-size: 32px;
}

.btn-action:hover { border-color: var(--cobalt); color: var(--cobalt); }

.page-main {
  max-inline-size: 1320px;
  margin-inline: auto;
  padding-inline: clamp(1rem, 3vw, 2rem);
  padding-block: 1.4rem 3rem;
  display: flex;
  flex-direction: column;
  gap: 2.15rem;
}

.report-hero {
  background: var(--surface);
  border: 1px solid var(--border);
  border-block-start: 4px solid var(--ink);
  border-radius: var(--radius);
  padding: 1.35rem 1.55rem 1.25rem;
  display: flex;
  flex-direction: column;
  gap: 1.05rem;
}

.hero-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 0.5rem 1.5rem;
}

.hero-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem;
}

.hero-head h1 {
  margin: 0;
  font-size: clamp(1.45rem, 2.4vw, 1.9rem);
  letter-spacing: -0.025em;
  line-height: 1.2;
}

.meta-line {
  margin: 0;
  font-size: 0.83rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(225px, 1fr));
  gap: 0.85rem;
}

.kpi-card {
  background: var(--canvas);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.82rem 0.95rem;
  display: flex;
  flex-direction: column;
  gap: 0.28rem;
}

.kpi-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.kpi-label {
  font-size: 0.78rem;
  color: var(--muted);
  font-weight: 600;
}

.kpi-spark {
  inline-size: 86px;
  block-size: 24px;
  flex-shrink: 0;
}

.kpi-value {
  font-size: 1.55rem;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  line-height: 1.18;
}

.kpi-unit {
  font-size: 0.8rem;
  font-weight: 500;
  color: var(--muted);
  margin-inline-start: 0.22rem;
}

.kpi-foot {
  font-size: 0.77rem;
  color: var(--slate);
  font-variant-numeric: tabular-nums;
  display: flex;
  flex-wrap: wrap;
  gap: 0.3rem 0.55rem;
  align-items: center;
}

.pill {
  display: inline-flex;
  align-items: center;
  padding: 0.1rem 0.48rem;
  border-radius: 999px;
  font-size: 0.73rem;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
}

.pill-cobalt { background: var(--cobalt-soft); color: var(--cobalt); }
.pill-teal { background: var(--teal-soft); color: var(--teal); }
.pill-amber { background: var(--amber-soft); color: var(--amber); }
.pill-crimson { background: var(--crimson-soft); color: var(--crimson); }
.pill-slate { background: var(--band); color: var(--slate); }

.briefing-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
  gap: 1rem;
  border-block-start: 1px solid var(--border);
  padding-block-start: 0.95rem;
}

.brief-col h3 {
  margin: 0 0 0.5rem;
  font-size: 0.86rem;
  font-weight: 700;
  color: var(--ink);
}

.judgment-list {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.judgment-item {
  border-inline-start: 3px solid var(--cobalt);
  background: var(--canvas);
  padding: 0.48rem 0.72rem;
  border-radius: 0 6px 6px 0;
  font-size: 0.84rem;
  color: var(--slate);
}

.judgment-item.is-positive { border-inline-start-color: var(--teal); }
.judgment-item.is-warning { border-inline-start-color: var(--amber); }
.judgment-item.is-critical { border-inline-start-color: var(--crimson); }

.judgment-verdict {
  font-weight: 700;
  color: var(--ink);
  margin-inline-end: 0.35rem;
}

.decision-item {
  border-inline-start: 3px solid var(--crimson);
  background: #FFF7F8;
  padding: 0.48rem 0.72rem;
  border-radius: 0 6px 6px 0;
  font-size: 0.83rem;
  color: var(--slate);
}

.decision-item.is-blocker {
  border-inline-start-color: var(--amber);
  background: #FFFBEB;
}

.decision-action { font-weight: 700; color: var(--ink); }
.decision-meta { display: block; margin-block-start: 0.15rem; font-size: 0.78rem; color: var(--muted); }

.report-section {
  display: flex;
  flex-direction: column;
  gap: 0.95rem;
  scroll-margin-block-start: 4.5rem;
}

.recessed-band {
  background: var(--recessed);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 1.2rem 1.25rem;
}

.section-header {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 0.4rem 1rem;
  border-block-end: 2px solid var(--ink);
  padding-block-end: 0.38rem;
}

.section-header h2 {
  margin: 0;
  font-size: 1.22rem;
  letter-spacing: -0.015em;
}

.section-sub {
  font-size: 0.82rem;
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem 0.6rem;
}

.chart-panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 0.92rem 1.02rem;
  container-type: inline-size;
  margin: 0;
}

.chart-panel figcaption {
  margin-block-start: 0.5rem;
  padding-block-start: 0.4rem;
  border-block-start: 1px dashed var(--border);
  font-size: 0.79rem;
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 0.2rem 0.75rem;
}

.cap-insight { color: var(--slate); font-weight: 500; }

.chart-title {
  margin: 0 0 0.48rem;
  font-size: 0.94rem;
  font-weight: 700;
  color: var(--ink);
}

.chart-svg {
  display: block;
  inline-size: 100%;
  block-size: auto;
  font-variant-numeric: tabular-nums;
}

.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 440px), 1fr));
  gap: 0.95rem;
}

.grid-asymmetric {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr));
  gap: 0.95rem;
}

@media (min-width: 960px) {
  .grid-asymmetric { grid-template-columns: 1fr 1.48fr; }
}

.tab-list { display: flex; flex-wrap: wrap; gap: 0.45rem; }

.tab-btn {
  appearance: none;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--slate);
  font: inherit;
  font-size: 0.84rem;
  font-weight: 600;
  padding: 0.42rem 0.88rem;
  border-radius: 7px;
  cursor: pointer;
  min-block-size: 36px;
}

.tab-btn[aria-selected="true"] {
  background: var(--ink);
  border-color: var(--ink);
  color: #fff;
}

.study-panel[hidden] { display: none; }

.study-banner {
  background: var(--surface);
  border: 1px solid var(--border);
  border-inline-start: 4px solid var(--teal);
  border-radius: 8px;
  padding: 0.82rem 1rem;
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin-block-end: 0.85rem;
}

.study-banner-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem 1rem;
}

.study-banner-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.42rem;
  font-weight: 700;
  font-size: 0.98rem;
}

.study-rationale {
  margin: 0;
  font-size: 0.83rem;
  color: var(--slate);
}

.arm-pill-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.4rem;
  padding-block-start: 0.45rem;
  border-block-start: 1px solid var(--border);
}

.arm-pill-btn {
  appearance: none;
  border: 1px solid var(--border-strong);
  background: var(--canvas);
  color: var(--ink);
  font: inherit;
  font-size: 0.77rem;
  font-weight: 600;
  padding: 0.22rem 0.6rem;
  border-radius: 999px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
}

.arm-pill-btn.is-active {
  border-color: var(--cobalt);
  background: var(--cobalt-soft);
  color: var(--cobalt);
}

.arm-inspector {
  background: var(--ink);
  color: #F8FAFC;
  border-radius: 7px;
  padding: 0.5rem 0.8rem;
  font-size: 0.8rem;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
  margin-block-end: 0.85rem;
}

.arm-inspector[hidden] { display: none; }

.arm-inspector-clear {
  appearance: none;
  border: 1px solid rgba(255, 255, 255, 0.35);
  background: transparent;
  color: #F8FAFC;
  font: inherit;
  font-size: 0.74rem;
  padding: 0.16rem 0.55rem;
  border-radius: 4px;
  cursor: pointer;
}

.study-workbench[data-active-arm] .arm-item {
  opacity: 0.22;
  transition: opacity 0.14s ease;
}

.study-workbench[data-active-arm] .arm-item.is-active { opacity: 1; }
.study-workbench[data-active-arm] tr.arm-item.is-active { background: var(--cobalt-soft); }

.arm-item { cursor: pointer; }

.table-wrapper {
  overflow: auto;
  max-inline-size: 100%;
  container-type: inline-size;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface);
}

table {
  inline-size: 100%;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.81rem;
  font-variant-numeric: tabular-nums;
}

caption {
  text-align: start;
  padding: 0.5rem 0.72rem;
  font-weight: 600;
  color: var(--ink);
  background: var(--band);
  border-block-end: 1px solid var(--border);
}

thead { position: sticky; inset-block-start: 0; z-index: 2; background: var(--band); }

th, td {
  padding: 0.45rem 0.62rem;
  border-block-end: 1px solid var(--border);
  text-align: start;
  vertical-align: middle;
  white-space: nowrap;
}

tbody th {
  position: sticky;
  inset-inline-start: 0;
  background: var(--surface);
  z-index: 1;
  font-weight: 600;
}

tbody tr:last-child th, tbody tr:last-child td { border-block-end: 0; }

.cell-sub {
  display: block;
  font-size: 0.72rem;
  font-weight: 500;
  color: var(--muted);
}

.cell-sub.is-good { color: var(--teal); font-weight: 600; }
.cell-sub.is-bad { color: var(--crimson); font-weight: 600; }

.micro-bar {
  display: block;
  inline-size: 64px;
  block-size: 4px;
  background: var(--band);
  border-radius: 999px;
  overflow: clip;
  margin-block-start: 2px;
}

.micro-fill {
  display: block;
  block-size: 100%;
  background: var(--cobalt);
  inline-size: var(--pct, 0%);
}

.micro-fill.is-teal { background: var(--teal); }
.micro-fill.is-crimson { background: var(--crimson); }

@container (width < 540px) {
  .responsive-stack table,
  .responsive-stack thead,
  .responsive-stack tbody,
  .responsive-stack tr,
  .responsive-stack th,
  .responsive-stack td { display: block; white-space: normal; }
  .responsive-stack thead { display: none; }
  .responsive-stack tr { margin-block-end: 0.7rem; border: 1px solid var(--border); border-radius: 6px; }
  .responsive-stack tbody th { position: sticky; inset-block-start: 0; background: var(--band); }
  .responsive-stack td::before { content: attr(data-label) ": "; font-weight: 600; color: var(--muted); }
}

.disclosure {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.5rem 0.85rem;
}

.disclosure summary {
  cursor: pointer;
  font-size: 0.83rem;
  font-weight: 600;
  color: var(--slate);
  padding-block: 0.2rem;
}

.disclosure[open] summary { margin-block-end: 0.6rem; }

.quality-list { display: flex; flex-direction: column; gap: 0.6rem; }

.quality-row {
  display: grid;
  grid-template-columns: minmax(150px, 1.2fr) minmax(110px, 2fr) auto;
  align-items: center;
  gap: 0.65rem;
  font-size: 0.82rem;
}

.meter-track { block-size: 10px; background: var(--band); border-radius: 999px; overflow: clip; }
.meter-fill { block-size: 100%; background: var(--teal); border-radius: 999px; inline-size: var(--pct, 0%); }
.meter-fill.is-warn { background: var(--amber); }
.meter-fill.is-fail { background: var(--crimson); }

.leverage-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 0.85rem;
}

.leverage-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.85rem 1rem;
}

.leverage-card h3 {
  margin: 0 0 0.45rem;
  font-size: 0.9rem;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
}

.leverage-card ul, .leverage-card ol {
  margin: 0;
  padding-inline-start: 1.15rem;
  font-size: 0.82rem;
  color: var(--slate);
}

.leverage-card li + li { margin-block-start: 0.3rem; }

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.45rem;
}

.empty-callout {
  background: var(--surface);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius);
  padding: 1.15rem;
  color: var(--muted);
  font-size: 0.86rem;
}

.chart-tooltip {
  position: fixed;
  z-index: 90;
  max-inline-size: min(360px, 90vw);
  padding: 0.45rem 0.72rem;
  border-radius: 6px;
  background: var(--ink);
  color: #F8FAFC;
  font-size: 0.77rem;
  line-height: 1.4;
  pointer-events: none;
  box-shadow: 0 6px 20px rgba(15, 23, 42, 0.22);
}

.chart-tooltip[hidden] { display: none; }

.mono { font-family: var(--font-mono); font-size: 0.9em; }

.site-footer {
  max-inline-size: 1320px;
  margin-inline: auto;
  padding-inline: clamp(1rem, 3vw, 2rem);
  padding-block: 1rem 2rem;
  border-block-start: 1px solid var(--border);
  font-size: 0.77rem;
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 0.4rem 1.2rem;
}

@media print {
  * { print-color-adjust: exact; -webkit-print-color-adjust: exact; }
  .top-bar, .btn-action, .skip-link, .chart-tooltip, .arm-inspector, .arm-pill-bar { display: none !important; }
  body, html { background: #fff; }
  .page-main { max-inline-size: none; padding: 0; gap: 1.2rem; }
  .recessed-band { background: #fff; border-color: #CBD5E1; padding: 0.85rem; }
  .chart-panel, .study-banner, .table-wrapper, .report-hero, .leverage-card { break-inside: avoid; border-color: #CBD5E1; }
  .study-panel[hidden] { display: block !important; margin-block-start: 1rem; }
}
"""

_JS = """
(() => {
  const printBtn = document.getElementById("btn-print-report");
  if (printBtn) printBtn.addEventListener("click", () => window.print());

  // Scroll-spy for sticky navigation
  const navLinks = Array.from(document.querySelectorAll('.section-nav a[href^="#"]'));
  if ("IntersectionObserver" in window && navLinks.length) {
    const byId = new Map(navLinks.map((a) => [a.getAttribute("href").slice(1), a]));
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        navLinks.forEach((a) => a.removeAttribute("aria-current"));
        const active = byId.get(entry.target.id);
        if (active) active.setAttribute("aria-current", "location");
      });
    }, { rootMargin: "-20% 0px -65% 0px", threshold: 0 });
    byId.forEach((_, id) => {
      const el = document.getElementById(id);
      if (el) io.observe(el);
    });
  }

  // Viewport-clamped tooltip for SVG data-tip targets
  const tipEl = document.getElementById("chart-tooltip");
  let activeTipTarget = null;
  const hideTip = () => {
    if (tipEl) tipEl.hidden = true;
    activeTipTarget = null;
  };
  const showTip = (target, clientX, clientY) => {
    if (!tipEl) return;
    const text = target.getAttribute("data-tip");
    if (!text) return;
    activeTipTarget = target;
    tipEl.textContent = text;
    tipEl.hidden = false;
    const pad = 12;
    const rect = tipEl.getBoundingClientRect();
    let x = clientX + pad;
    let y = clientY + pad;
    if (x + rect.width + 8 > window.innerWidth) x = Math.max(8, clientX - rect.width - pad);
    if (y + rect.height + 8 > window.innerHeight) y = Math.max(8, clientY - rect.height - pad);
    tipEl.style.left = x + "px";
    tipEl.style.top = y + "px";
  };

  document.querySelectorAll("[data-tip]").forEach((el) => {
    el.addEventListener("pointerenter", (ev) => showTip(el, ev.clientX, ev.clientY));
    el.addEventListener("pointermove", (ev) => {
      if (activeTipTarget === el) showTip(el, ev.clientX, ev.clientY);
    });
    el.addEventListener("pointerleave", hideTip);
    el.addEventListener("focus", () => {
      const r = el.getBoundingClientRect();
      showTip(el, r.left + r.width / 2, r.top);
    });
    el.addEventListener("blur", hideTip);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") hideTip();
  });

  // Accessible Study tab strip (click + ArrowLeft/ArrowRight/Home/End)
  document.querySelectorAll("[data-tab-group]").forEach((group) => {
    const tabs = Array.from(group.querySelectorAll('[role="tab"]'));
    const panels = tabs.map((t) => document.getElementById(t.getAttribute("aria-controls") || ""));
    const activate = (targetIdx, moveFocus = false) => {
      tabs.forEach((tab, idx) => {
        const active = idx === targetIdx;
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.tabIndex = active ? 0 : -1;
        if (panels[idx]) panels[idx].hidden = !active;
        if (active && moveFocus) tab.focus();
      });
    };
    tabs.forEach((tab, idx) => {
      tab.addEventListener("click", () => activate(idx, false));
      tab.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowRight") { ev.preventDefault(); activate((idx + 1) % tabs.length, true); }
        else if (ev.key === "ArrowLeft") { ev.preventDefault(); activate((idx - 1 + tabs.length) % tabs.length, true); }
        else if (ev.key === "Home") { ev.preventDefault(); activate(0, true); }
        else if (ev.key === "End") { ev.preventDefault(); activate(tabs.length - 1, true); }
      });
    });
  });

  // Synchronized cross-highlighting + pinned arm inspector across A/B/N Quad-View panels
  document.querySelectorAll(".study-workbench").forEach((bench) => {
    let pinnedArm = "";
    const inspector = bench.querySelector(".arm-inspector");
    const inspectorText = bench.querySelector(".arm-inspector-text");
    const clearBtn = bench.querySelector(".arm-inspector-clear");

    const applyHighlight = (armId, isPinned) => {
      const items = bench.querySelectorAll(".arm-item");
      if (!armId) {
        bench.removeAttribute("data-active-arm");
        items.forEach((el) => el.classList.remove("is-active"));
        if (inspector) inspector.hidden = true;
        return;
      }
      bench.setAttribute("data-active-arm", armId);
      let tipSummary = "";
      items.forEach((el) => {
        const match = el.getAttribute("data-arm-id") === armId;
        el.classList.toggle("is-active", match);
        if (match && !tipSummary) {
          tipSummary = el.getAttribute("data-summary") || el.getAttribute("data-tip") || armId;
        }
      });
      if (inspector && inspectorText) {
        if (isPinned) {
          inspectorText.textContent = "已锁定对比：" + tipSummary;
          inspector.hidden = false;
        } else {
          inspector.hidden = true;
        }
      }
    };

    bench.querySelectorAll(".arm-item").forEach((el) => {
      const armId = el.getAttribute("data-arm-id") || "";
      if (!armId) return;
      el.addEventListener("mouseenter", () => { if (!pinnedArm) applyHighlight(armId, false); });
      el.addEventListener("mouseleave", () => { if (!pinnedArm) applyHighlight("", false); });
      el.addEventListener("focus", () => { if (!pinnedArm) applyHighlight(armId, false); });
      el.addEventListener("blur", () => { if (!pinnedArm) applyHighlight("", false); });
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        pinnedArm = pinnedArm === armId ? "" : armId;
        applyHighlight(pinnedArm, Boolean(pinnedArm));
      });
    });

    if (clearBtn) {
      clearBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        pinnedArm = "";
        applyHighlight("", false);
      });
    }
    bench.addEventListener("click", () => {
      if (pinnedArm) {
        pinnedArm = "";
        applyHighlight("", false);
      }
    });
  });
})();
"""


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _fmt(val: Any, placeholder: str = "—", digits: int | None = None, suffix: str = "") -> str:
    if val is None or val == "" or isinstance(val, bool):
        return placeholder
    if isinstance(val, (int, float)) and digits is not None:
        return f"{val:.{digits}f}{suffix}"
    return f"{val}{suffix}"


def _format_local_window(win: Mapping[str, Any]) -> str:
    s_dt = parse_iso_dt(str(win.get("start_utc") or ""))
    e_dt = parse_iso_dt(str(win.get("end_utc") or ""))
    if s_dt is None or e_dt is None:
        return "—"
    tz8 = timezone(timedelta(hours=8))
    s_loc = s_dt.astimezone(tz8)
    e_loc = (e_dt - timedelta(seconds=1)).astimezone(tz8)
    return f"{s_loc.strftime('%Y-%m-%d')} ~ {e_loc.strftime('%Y-%m-%d')}（UTC+8）"


def _wow_pill(delta_map: Mapping[str, Any], key: str, *, suffix: str = "", higher_is_good: bool = True) -> str:
    val = opt_float(delta_map.get(key))
    if val is None:
        return '<span class="pill pill-slate">环比 —</span>'
    sign = "+" if val > 0 else ""
    good = (val >= 0) if higher_is_good else (val <= 0)
    cls = "pill-teal" if abs(val) > 0 and good else ("pill-crimson" if abs(val) > 0 else "pill-slate")
    return f'<span class="pill {cls}">环比 {sign}{val:g}{_esc(suffix)}</span>'


def _verdict_pill(verdict: str) -> str:
    v = str(verdict or "PENDING").upper()
    mapping = {
        "PASS": ("通过", "pill-teal"),
        "PASS_GREEN": ("绿灯通过", "pill-teal"),
        "PASSED": ("已核验", "pill-teal"),
        "SINGLE_WINNER": ("单一赢家", "pill-cobalt"),
        "PROMOTED": ("已晋级", "pill-teal"),
        "PUBLISHED": ("已发布", "pill-teal"),
        "SEALED": ("已封板", "pill-cobalt"),
        "WARN": ("预警", "pill-amber"),
        "PASS_YELLOW": ("黄灯通过", "pill-amber"),
        "DUAL_POOL_COMPLEMENTARY": ("双池互补", "pill-amber"),
        "RUNNING": ("运行中", "pill-amber"),
        "FAIL": ("未过", "pill-crimson"),
        "FAIL_RED": ("红灯拦截", "pill-crimson"),
        "FAILED": ("失败", "pill-crimson"),
        "ERROR": ("错误", "pill-crimson"),
        "INCOMPARABLE": ("不可比", "pill-slate"),
        "UNSEALED": ("未封板", "pill-slate"),
        "PENDING": ("待裁决", "pill-slate"),
    }
    lbl, cls = mapping.get(v, (v, "pill-slate"))
    return f'<span class="pill {cls}">{_esc(lbl)}</span>'


def _render_gate_pills(gate_counts: Mapping[str, Any]) -> str:
    if not gate_counts:
        return '<span class="pill pill-slate">暂无</span>'
    parts = []
    for k, cls, cn in (("PASS", "pill-teal", "通过"), ("WARN", "pill-amber", "预警"), ("FAIL", "pill-crimson", "未过"), ("INCONCLUSIVE", "pill-slate", "待定")):
        cnt = opt_int(gate_counts.get(k)) or 0
        if cnt > 0:
            parts.append(f'<span class="pill {cls}">{cn} {cnt}</span>')
    return " ".join(parts) if parts else '<span class="pill pill-slate">暂无</span>'


def _productivity_takeaway(history: Sequence[Mapping[str, Any]]) -> str:
    if len(history) < 2:
        p = history[0] if history else {}
        gp = opt_float(p.get("peak_goodput_tok_s_per_card"))
        return f"当前周独占单卡 Goodput 峰值 {_fmt(gp, digits=1)} tok/s/card，接入多周历史后自动计算累积增幅。"
    first_gp = opt_float(history[0].get("peak_goodput_tok_s_per_card"))
    last_gp = opt_float(history[-1].get("peak_goodput_tok_s_per_card"))
    last_pk = opt_float(history[-1].get("peak_tok_s_per_card"))
    if first_gp and last_gp and first_gp > 0:
        pct = (last_gp - first_gp) / first_gp * 100.0
        gap_txt = f"，最新周有效转化率 {last_gp / last_pk * 100:.1f}%" if last_pk and last_pk > 0 else ""
        return f"近 {len(history)} 周独占单卡 Goodput {pct:+.1f}%（{first_gp:.1f} → {last_gp:.1f} tok/s/card）{gap_txt}。"
    return f"已对齐 {len(history)} 周连续窗口，阴影带越窄代表有效 Goodput 转化越高。"


def _stability_takeaway(history: Sequence[Mapping[str, Any]]) -> str:
    if not history:
        return "暂无稳定性趋势数据。"
    last = history[-1]
    hm = opt_float(last.get("hbm_peak_pct_max"))
    sr = opt_float(last.get("success_rate"))
    rt = opt_int(last.get("retracted_delta_total"))
    bits = []
    if hm is not None:
        state = "逼近 95% 熔断线" if hm >= 90.0 else "处于安全水位"
        bits.append(f"本周 HBM 峰值 {hm:.1f}%（{state}）")
    if sr is not None:
        bits.append(f"执行达成率 {sr * 100:.1f}%")
    if rt is not None:
        bits.append(f"retracted 增量 {rt}")
    return "，".join(bits) + "。" if bits else "同屏对照资源水位与异常计数。"


def _engineering_takeaway(history: Sequence[Mapping[str, Any]]) -> str:
    if len(history) < 2:
        return "左轴拆解四类工程杠杆 PR 投入，顶部菱形标注证据仓封板产出。"
    c0 = opt_float(history[0].get("issue_to_pr_median_hours"))
    c1 = opt_float(history[-1].get("issue_to_pr_median_hours"))
    pub_sum = sum(opt_int(p.get("publication_count")) or 0 for p in history)
    if c0 and c1:
        return f"Issue→PR 闭环中位耗时由 {c0:.0f}h 降至 {c1:.0f}h，近 {len(history)} 周累计封板修订 {pub_sum} 份。"
    return f"近 {len(history)} 周累计封板修订 {pub_sum} 份。"


def _study_takeaway(study: Mapping[str, Any]) -> str:
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    winners = [str(a.get("label") or "") for a in arms if a.get("is_winner")]
    blocked = [str(a.get("label") or "") for a in arms if str(a.get("verdict") or "").upper() == "FAIL_RED"]
    bits = []
    if winners:
        bits.append(f"入选赢家：{' / '.join(winners)}")
    if blocked:
        bits.append(f"红灯拦截：{' / '.join(blocked)}")
    return "；".join(bits) if bits else "悬停、聚焦或点击任意实验臂可跨四视图同步高亮。"


def _render_briefing_notes(narr: Mapping[str, Any]) -> str:
    judgments = narr.get("key_judgments") if isinstance(narr.get("key_judgments"), list) else []
    blockers = narr.get("blockers") if isinstance(narr.get("blockers"), list) else []
    decisions = narr.get("decisions") if isinstance(narr.get("decisions"), list) else []
    if not (judgments or blockers or decisions):
        return ""

    j_items: list[str] = []
    for raw in judgments:
        if isinstance(raw, Mapping):
            verdict = str(raw.get("verdict") or "").strip()
            detail = str(raw.get("detail") or "").strip()
            tone = str(raw.get("tone") or "neutral").strip().lower()
            t_cls = f" is-{tone}" if tone in {"positive", "warning", "critical"} else ""
            if verdict or detail:
                v_html = f'<span class="judgment-verdict">{_esc(verdict)}</span>' if verdict else ""
                j_items.append(f'<li class="judgment-item{t_cls}">{v_html}{_esc(detail)}</li>')
        elif str(raw).strip():
            j_items.append(f'<li class="judgment-item">{_esc(str(raw).strip())}</li>')

    r_items: list[str] = []
    for raw in decisions:
        if isinstance(raw, Mapping):
            action = str(raw.get("action") or "").strip()
            rationale = str(raw.get("rationale") or "").strip()
            risk = str(raw.get("risk") or "").strip()
            meta = " · ".join(x for x in (rationale, f"风险：{risk}" if risk else "") if x)
            if action:
                meta_html = f'<span class="decision-meta">{_esc(meta)}</span>' if meta else ""
                r_items.append(f'<li class="decision-item"><span class="decision-action">拍板：{ _esc(action)}</span>{meta_html}</li>')
        elif str(raw).strip():
            r_items.append(f'<li class="decision-item"><span class="decision-action">拍板：{_esc(str(raw).strip())}</span></li>')

    for raw in blockers:
        if str(raw).strip():
            r_items.append(f'<li class="decision-item is-blocker">{_esc(str(raw).strip())}</li>')

    left = f'<div class="brief-col"><h3>核心判断</h3><ul class="judgment-list">{"".join(j_items)}</ul></div>' if j_items else ""
    right = f'<div class="brief-col"><h3>待拍板与关键阻塞</h3><ul class="judgment-list">{"".join(r_items)}</ul></div>' if r_items else ""
    return f'<div class="briefing-grid">{left}{right}</div>'


def _render_study_matrix_table(study: Mapping[str, Any]) -> str:
    sid = _esc(study.get("study_id") or "")
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    cap_id = f"cap-study-{sid}"
    max_gp = max([v for a in arms if (v := opt_float((a.get("metrics") or {}).get("goodput_tok_s_per_gpu"))) is not None] or [1.0])
    max_gp = max(max_gp, 1.0)

    rows_html: list[str] = []
    for arm in arms:
        aid = str(arm.get("arm_id") or "")
        lbl = str(arm.get("label") or aid)
        role = str(arm.get("role") or "challenger")
        verdict = str(arm.get("verdict") or "PENDING")
        comp = str(arm.get("comparability") or "COMPARABLE")
        waivers = arm.get("waivers") if isinstance(arm.get("waivers"), list) else []
        cli_sum = str(arm.get("cli_summary") or "").strip()
        m = arm.get("metrics") if isinstance(arm.get("metrics"), Mapping) else {}
        dmap = arm.get("delta_vs_control_pct") if isinstance(arm.get("delta_vs_control_pct"), Mapping) else {}

        gp_val = opt_float(m.get("goodput_tok_s_per_gpu"))
        gp_pct = max(0.0, min(100.0, gp_val / max_gp * 100.0)) if gp_val is not None else 0.0
        gp_d = opt_float(dmap.get("goodput_tok_s_per_gpu"))
        gp_sub = f'<span class="cell-sub {"is-good" if gp_d >= 0 else "is-bad"}">{gp_d:+.1f}%</span>' if gp_d is not None else ""

        ttft_val = opt_float(m.get("ttft_p95_ms"))
        ttft_d = opt_float(dmap.get("ttft_p95_ms"))
        ttft_sub = f'<span class="cell-sub {"is-good" if ttft_d <= 0 else "is-bad"}">{ttft_d:+.1f}%</span>' if ttft_d is not None else ""

        hbm_val = opt_float(m.get("hbm_peak_pct"))
        q_raw = opt_float(m.get("quality_pass_rate"))
        q_pct = max(0.0, min(100.0, q_raw * 100.0)) if q_raw is not None else 0.0
        q_cls = "micro-fill is-crimson" if (q_raw is not None and q_raw < 0.85) else "micro-fill is-teal"
        q_txt = f"{q_pct:.1f}%" if q_raw is not None else "—"

        win_tag = ' <span class="pill pill-cobalt">赢家</span>' if arm.get("is_winner") else ""
        pf_tag = ' <span class="pill pill-teal">前沿</span>' if arm.get("is_pareto_optimal") else ""
        cli_html = f'<span class="cell-sub mono">{_esc(cli_sum)}</span>' if cli_sum else ""
        role_cn = "基线" if role == "control" else ("锚点" if role == "quality_anchor" else "挑战")
        comp_cn = "可比" if comp == "COMPARABLE" else ("不可比" if comp == "INCOMPARABLE" else comp)
        wv_txt = ", ".join(str(x) for x in waivers) if waivers else "无豁免"
        summary_str = f"{lbl}（{role_cn}）· Goodput {_fmt(gp_val, digits=1)} · TTFT {_fmt(ttft_val, digits=0)}ms · HBM {_fmt(hbm_val, digits=1)}% · 质量 {q_txt}"

        rows_html.append(
            f'<tr class="arm-item" data-arm-id="{_esc(aid)}" data-summary="{_esc(summary_str)}" tabindex="0">'
            f'<th scope="row">{_esc(lbl)}{win_tag}{pf_tag}{cli_html}</th>'
            f'<td data-label="角色">{_esc(role_cn)}</td>'
            f'<td data-label="裁决">{_verdict_pill(verdict)}</td>'
            f'<td data-label="Goodput/卡">{_esc(_fmt(gp_val, digits=1))}<span class="micro-bar"><span class="micro-fill" style="--pct:{gp_pct:.1f}%"></span></span>{gp_sub}</td>'
            f'<td data-label="TTFT P95">{_esc(_fmt(ttft_val, digits=0, suffix=" ms"))}{ttft_sub}</td>'
            f'<td data-label="HBM 峰值">{_esc(_fmt(hbm_val, digits=1, suffix="%"))}</td>'
            f'<td data-label="质量">{_esc(q_txt)}' + (f'<span class="micro-bar"><span class="{q_cls}" style="--pct:{q_pct:.1f}%"></span></span>' if q_raw is not None else "") + "</td>"
            f'<td data-label="可比/豁免">{_esc(comp_cn)}<span class="cell-sub">{_esc(wv_txt)}</span></td>'
            "</tr>"
        )
    return (
        f'<div tabindex="0" role="region" aria-labelledby="{cap_id}" class="table-wrapper responsive-stack">'
        f'<table><caption id="{cap_id}">实验臂门禁、质量与可比性矩阵（点击行锁定四视图对比）</caption>'
        "<thead><tr>"
        '<th scope="col">实验臂</th><th scope="col">角色</th><th scope="col">裁决</th>'
        '<th scope="col">Goodput/卡</th><th scope="col">TTFT P95</th><th scope="col">HBM 峰值</th>'
        '<th scope="col">质量</th><th scope="col">可比/豁免</th>'
        "</tr></thead>"
        f'<tbody>{"".join(rows_html)}</tbody></table></div>'
    )


def _render_arm_pill_bar(study: Mapping[str, Any]) -> str:
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    if not arms:
        return ""
    pills: list[str] = []
    for arm in arms:
        aid = str(arm.get("arm_id") or "")
        lbl = str(arm.get("label") or aid)
        verdict = str(arm.get("verdict") or "PENDING").upper()
        role = str(arm.get("role") or "challenger").lower()
        glyph = "★" if arm.get("is_winner") else ("■" if role == "control" else ("▲" if verdict == "PASS_YELLOW" else ("⊗" if verdict == "FAIL_RED" else ("◌" if verdict == "INCOMPARABLE" else "●"))))
        pills.append(
            f'<button type="button" class="arm-pill-btn arm-item" data-arm-id="{_esc(aid)}">{glyph} {_esc(lbl)}</button>'
        )
    return f'<div class="arm-pill-bar" role="group" aria-label="快速锁定实验臂"><span class="meta-line">联动高亮：</span>{"".join(pills)}</div>'


def _render_studies_section(studies_data: Mapping[str, Any]) -> str:
    studies = studies_data.get("studies") if isinstance(studies_data.get("studies"), list) else []
    if not studies:
        return (
            '<section id="abn-studies" class="report-section recessed-band">'
            '<div class="section-header"><h2>多臂 A/B/N 对照实验</h2>'
            '<span class="section-sub">四视图联动工作台（帕累托前沿 / 平行坐标 / 方向增益 / 门禁矩阵）</span></div>'
            '<div class="empty-callout">本周期离线镜像未包含 <code>studies/*/study_bundle.json</code>；'
            "导出含 Study 的镜像后将自动渲染四视图高维对比分析。</div></section>"
        )

    tabs_html: list[str] = []
    panels_html: list[str] = []
    multi = len(studies) > 1
    for idx, st in enumerate(studies):
        sid = str(st.get("study_id") or f"study-{idx}")
        sname = str(st.get("name") or sid)
        panel_id = f"study-panel-{_esc(sid)}"
        tab_id = f"study-tab-{_esc(sid)}"
        selected = "true" if idx == 0 else "false"
        hidden_attr = "" if idx == 0 else " hidden"
        if multi:
            tabs_html.append(
                f'<button type="button" role="tab" id="{tab_id}" class="tab-btn" '
                f'aria-selected="{selected}" aria-controls="{panel_id}" tabindex="{"0" if idx == 0 else "-1"}">'
                f"{_esc(sname)}（{_esc(st.get('arm_count') or 0)} 臂）</button>"
            )

        rsp = st.get("routing_split_policy") if isinstance(st.get("routing_split_policy"), Mapping) else {}
        c_star = opt_float(rsp.get("split_concurrency_c_star"))
        rsp_pill = f'<span class="pill pill-teal">分流阈值 c* = {c_star:g}</span>' if c_star is not None else ""
        rationale = str(st.get("verdict_rationale") or "").strip()
        rationale_html = f'<p class="study-rationale">{_esc(rationale)}</p>' if rationale else ""
        role_attr = f' role="tabpanel" aria-labelledby="{tab_id}"' if multi else ""
        panels_html.append(
            f'<div id="{panel_id}" class="study-panel study-workbench"{role_attr}{hidden_attr}>'
            '<div class="study-banner"><div class="study-banner-top">'
            f'<div class="study-banner-title"><span>{_esc(sname)}</span>'
            f'<span class="pill pill-slate mono">{_esc(sid)}</span>'
            f'<span class="pill pill-slate">{_esc(st.get("topology_mode") or "—")}</span>'
            f'{_verdict_pill(str(st.get("final_verdict_type") or "PENDING"))}'
            f'{_verdict_pill(str(st.get("publication_status") or "UNSEALED"))}{rsp_pill}</div>'
            f'<div class="meta-line">臂数 {st.get("arm_count", 0)} · 豁免 {st.get("waiver_count", 0)} · '
            f'S4 {_esc(st.get("s4_verification_status") or "—")}</div></div>'
            f"{rationale_html}{_render_arm_pill_bar(st)}</div>"
            '<div class="arm-inspector" aria-live="polite" hidden>'
            '<span class="arm-inspector-text"></span>'
            '<button type="button" class="arm-inspector-clear">清除锁定</button></div>'
            '<div class="grid-2">'
            f'<figure class="chart-panel">{render_abn_pareto_svg(st)}'
            f'<figcaption><span class="cap-insight">{_esc(_study_takeaway(st))}</span><span>来源：离线镜像实测</span></figcaption></figure>'
            f'<figure class="chart-panel">{render_abn_parallel_coords_svg(st)}'
            "<figcaption><span>单轴独立归一化，缺失值自动断线不强转 0</span><span>来源：离线镜像实测</span></figcaption></figure>"
            f'<figure class="chart-panel">{render_abn_diverging_delta_svg(st)}'
            "<figcaption><span>方向感知：延迟/显存降低向右（正收益）</span><span>来源：离线镜像实测</span></figcaption></figure>"
            f'<div class="chart-panel"><h3 class="chart-title">门禁、质量与可比性矩阵</h3>{_render_study_matrix_table(st)}</div>'
            "</div></div>"
        )

    tab_bar = f'<div class="tab-list" role="tablist" aria-label="对照实验列表">{"".join(tabs_html)}</div>' if multi else ""
    return (
        '<section id="abn-studies" class="report-section recessed-band" data-tab-group="studies">'
        '<div class="section-header"><h2>多臂 A/B/N 对照实验</h2>'
        f'<span class="section-sub">共 {studies_data.get("study_count", 0)} 个 Study · '
        f'{studies_data.get("total_arms", 0)} 个实验臂 · {studies_data.get("total_waivers", 0)} 条豁免</span></div>'
        f'{tab_bar}{"".join(panels_html)}</section>'
    )


def _render_history_table(history: Sequence[Mapping[str, Any]]) -> str:
    if not history:
        return ""
    rows: list[str] = []
    for p in history:
        wk = str(p.get("week_code") or "")
        succ = opt_float(p.get("success_rate"))
        succ_txt = f"{succ * 100:.1f}%" if succ is not None else "—"
        rows.append(
            "<tr>"
            f'<th scope="row">{_esc(wk)}</th>'
            f'<td data-label="单卡峰值">{_esc(_fmt(opt_float(p.get("peak_tok_s_per_card")), digits=1))}</td>'
            f'<td data-label="Goodput/卡">{_esc(_fmt(opt_float(p.get("peak_goodput_tok_s_per_card")), digits=1))}</td>'
            f'<td data-label="SLO 拐点 rps">{_esc(_fmt(opt_float(p.get("best_slo_knee_request_rate_rps")), digits=1))}</td>'
            f'<td data-label="HBM 均值/峰值">{_esc(_fmt(opt_float(p.get("avg_hbm_peak_pct")), digits=1))}% / {_esc(_fmt(opt_float(p.get("hbm_peak_pct_max")), digits=1))}%</td>'
            f'<td data-label="完成率">{_esc(succ_txt)}</td>'
            f'<td data-label="压测卡时">{_esc(_fmt(opt_float(p.get("bench_card_hours_measured")), digits=1))}</td>'
            f'<td data-label="PR/封板">{opt_int(p.get("merged_pr_count")) or 0} / {opt_int(p.get("publication_count")) or 0}</td>'
            "</tr>"
        )
    return (
        '<details class="disclosure"><summary>展开跨多周原始指标汇总表</summary>'
        '<div tabindex="0" role="region" aria-labelledby="cap-history" class="table-wrapper responsive-stack">'
        '<table><caption id="cap-history">跨多周关键指标明细</caption>'
        "<thead><tr>"
        '<th scope="col">周次</th><th scope="col">单卡峰值</th><th scope="col">Goodput/卡</th>'
        '<th scope="col">SLO 拐点 rps</th><th scope="col">HBM 均值/峰值</th><th scope="col">完成率</th>'
        '<th scope="col">压测卡时</th><th scope="col">PR / 封板</th>'
        f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></details>'
    )


def _render_publications_section(pub: Mapping[str, Any], narrative: Mapping[str, Any]) -> str:
    pubs = pub.get("publications") if isinstance(pub.get("publications"), list) else []
    q_rows: list[str] = []
    for p in pubs:
        pid = str(p.get("campaign_id") or p.get("publication_id") or "")
        flags = p.get("risk_flags") if isinstance(p.get("risk_flags"), list) else []
        flag_html = " ".join(f'<span class="pill pill-amber">{_esc(f)}</span>' for f in flags)
        for q in p.get("quality_results") or []:
            if not isinstance(q, Mapping):
                continue
            pr = opt_float(q.get("pass_rate"))
            pct = max(0.0, min(100.0, pr * 100.0)) if pr is not None else 0.0
            verdict = str(q.get("verdict") or "INCONCLUSIVE").upper()
            bar_cls = "meter-fill is-warn" if verdict == "WARN" else ("meter-fill is-fail" if verdict == "FAIL" else "meter-fill")
            cnt_txt = (
                f"{q.get('passed_count')}/{q.get('total_count')}"
                if q.get("passed_count") is not None and q.get("total_count") is not None
                else "—"
            )
            q_rows.append(
                '<div class="quality-row">'
                f'<div><strong>{_esc(pid)}</strong> · <span class="mono">{_esc(q.get("suite_code") or "")}</span></div>'
                f'<div class="meter-track"><div class="{bar_cls}" style="--pct:{pct:.1f}%"></div></div>'
                f'<div><span class="mono">{pct:.1f}% ({_esc(cnt_txt)})</span> {_verdict_pill(verdict)} {flag_html}</div>'
                "</div>"
            )
            flag_html = ""

    insights = narrative.get("tuning_insights") if isinstance(narrative.get("tuning_insights"), list) else []
    insights_html = ""
    if insights:
        items = "".join(f'<li class="judgment-item is-positive">{_esc(x)}</li>' for x in insights if str(x).strip())
        if items:
            insights_html = f'<div class="chart-panel"><h3 class="chart-title">调优机理、资产沉淀与口径校正</h3><ul class="judgment-list">{items}</ul></div>'

    quality_block = (
        f'<div class="chart-panel"><h3 class="chart-title">防降智质量门禁明细</h3><div class="quality-list">{"".join(q_rows)}</div></div>'
        if q_rows
        else ""
    )
    gate_pills = _render_gate_pills(pub.get("gate_counts") if isinstance(pub.get("gate_counts"), Mapping) else {})
    return (
        '<section id="publications" class="report-section">'
        '<div class="section-header"><h2>调优封板成效与防降智门禁</h2>'
        f'<span class="section-sub">有效封板修订 {pub.get("publication_count", 0)} 份 {gate_pills}</span></div>'
        f'<figure class="chart-panel">{render_publication_dumbbell_svg(pubs)}'
        "<figcaption><span>箭头方向表示基线至候选值的实际迁移</span><span>来源：证据仓封板</span></figcaption></figure>"
        f"{quality_block}{insights_html}</section>"
    )


def _render_engineering_and_next_section(gh: Mapping[str, Any], narrative: Mapping[str, Any]) -> str:
    releases = gh.get("releases") if isinstance(gh.get("releases"), list) else []
    rel_pills = " ".join(f'<span class="pill pill-cobalt">{_esc(r.get("tag"))}</span>' for r in releases)
    prs_by_cat = gh.get("prs_by_category") if isinstance(gh.get("prs_by_category"), Mapping) else {}
    cards: list[str] = []
    for key, label in _CATEGORY_LABELS:
        rows = prs_by_cat.get(key) if isinstance(prs_by_cat.get(key), list) else []
        if not rows:
            continue
        items = "".join(f'<li><span class="mono">PR #{_esc(pr.get("number"))}</span> {_esc(pr.get("title"))}</li>' for pr in rows)
        cards.append(f'<div class="leverage-card"><h3><span>{_esc(label)}</span><span class="pill pill-slate">{len(rows)}</span></h3><ul>{items}</ul></div>')

    open_issues = gh.get("open_issues") if isinstance(gh.get("open_issues"), list) else []
    if open_issues:
        items = "".join(
            f'<li><span class="mono">Issue #{_esc(iss.get("number"))}</span> {_esc(iss.get("title"))}</li>'
            for iss in open_issues[:10]
        )
        cards.append(f'<div class="leverage-card"><h3><span>高影响在途事项</span><span class="pill pill-amber">{len(open_issues)}</span></h3><ul>{items}</ul></div>')

    next_week = narrative.get("next_week") if isinstance(narrative.get("next_week"), list) else []
    decisions = narrative.get("decisions") if isinstance(narrative.get("decisions"), list) else []
    plan_blocks: list[str] = []
    if next_week:
        plan_blocks.append(
            '<div class="leverage-card"><h3><span>下周重点队列</span><span class="pill pill-cobalt">计划</span></h3>'
            f'<ul>{"".join(f"<li>{_esc(x)}</li>" for x in next_week if str(x).strip())}</ul></div>'
        )
    if decisions:
        d_lis: list[str] = []
        for raw in decisions:
            if isinstance(raw, Mapping):
                act = str(raw.get("action") or "").strip()
                rat = str(raw.get("rationale") or "").strip()
                if act:
                    d_lis.append(f'<li><strong>{_esc(act)}</strong>{f" — {_esc(rat)}" if rat else ""}</li>')
            elif str(raw).strip():
                d_lis.append(f"<li>{_esc(str(raw).strip())}</li>")
        if d_lis:
            plan_blocks.append(
                f'<div class="leverage-card"><h3><span>待拍板清单</span><span class="pill pill-crimson">待裁决</span></h3><ol>{"".join(d_lis)}</ol></div>'
            )

    cycle = gh.get("issue_to_pr_cycle_hours") if isinstance(gh.get("issue_to_pr_cycle_hours"), Mapping) else {}
    body = "".join(cards) if cards else '<div class="empty-callout">本周期无 GitHub 合并 PR 数据。</div>'
    plan_html = f'<div class="grid-2">{"".join(plan_blocks)}</div>' if plan_blocks else ""
    return (
        '<section id="engineering" class="report-section">'
        '<div class="section-header"><h2>平台工程杠杆与下周计划</h2>'
        f'<span class="section-sub">合并 PR {gh.get("merged_pr_count", 0)} · 关闭 Issue {gh.get("issues_closed_count", 0)} · '
        f'Issue→PR 中位 {_esc(_fmt(opt_float(cycle.get("median")), digits=1, suffix="h"))} '
        f'(p90 {_esc(_fmt(opt_float(cycle.get("p90")), digits=1, suffix="h"))}, n={cycle.get("sample_count", 0)}) '
        f'{rel_pills}</span></div>'
        f'<div class="leverage-grid">{body}</div>{plan_html}</section>'
    )


def _render_local_control_strip(cp: Mapping[str, Any]) -> str:
    if not cp.get("enabled"):
        return ""
    health = cp.get("health") if isinstance(cp.get("health"), Mapping) else {}
    nodes = cp.get("nodes_summary") if isinstance(cp.get("nodes_summary"), Mapping) else {}
    svcs = cp.get("services_summary") if isinstance(cp.get("services_summary"), Mapping) else {}
    studies = cp.get("studies_summary") if isinstance(cp.get("studies_summary"), Mapping) else {}
    cmp_data = cp.get("mirror_compare") if isinstance(cp.get("mirror_compare"), Mapping) else {}

    chips = [
        f'<span class="pill pill-cobalt">控制面 v{_esc(health.get("version") or "—")}</span>',
        f'<span class="pill pill-slate">节点在线 {nodes.get("online", "—")}/{nodes.get("total", "—")}</span>',
        f'<span class="pill pill-slate">服务 {svcs.get("total", "—")} 个</span>',
        f'<span class="pill pill-slate">Study {studies.get("total", "—")} 个</span>',
    ]
    if cmp_data:
        chips.append(
            f'<span class="pill pill-teal">双镜像差异：节点 +{cmp_data.get("nodes_added", 0)}/-{cmp_data.get("nodes_removed", 0)} · '
            f'服务 +{cmp_data.get("services_added", 0)}/-{cmp_data.get("services_removed", 0)}</span>'
        )
    return f'<div class="chart-panel"><h3 class="chart-title">本机控制面补充态势</h3><div class="chip-row">{"".join(chips)}</div></div>'


def render_html_report(
    facts: Mapping[str, Any],
    *,
    narrative: Mapping[str, Any] | None = None,
) -> str:
    """Render a complete, single-file offline HTML5 weekly report with inline SVG charts."""
    narr = narrative if isinstance(narrative, Mapping) else {}
    wk = str(facts.get("week_code") or "")
    win = facts.get("window") if isinstance(facts.get("window"), Mapping) else {}
    mirrors = facts.get("mirrors") if isinstance(facts.get("mirrors"), Mapping) else {}
    comp = mirrors.get("compute_output") if isinstance(mirrors.get("compute_output"), Mapping) else {}
    studies = mirrors.get("studies") if isinstance(mirrors.get("studies"), Mapping) else {}
    pub = facts.get("publications") if isinstance(facts.get("publications"), Mapping) else {}
    gh = facts.get("github") if isinstance(facts.get("github"), Mapping) else {}
    cp = facts.get("local_control") if isinstance(facts.get("local_control"), Mapping) else {}
    wow = facts.get("delta_vs_previous") if isinstance(facts.get("delta_vs_previous"), Mapping) else {}
    history = facts.get("history_series") if isinstance(facts.get("history_series"), list) else []

    succ = opt_float(mirrors.get("success_rate"))
    succ_txt = f"{succ * 100:.1f}" if succ is not None else "—"
    cycle = gh.get("issue_to_pr_cycle_hours") if isinstance(gh.get("issue_to_pr_cycle_hours"), Mapping) else {}
    wow_succ = opt_float(wow.get("success_rate_delta"))
    wow_succ_pill = (
        f'<span class="pill {"pill-teal" if wow_succ >= 0 else "pill-crimson"}">环比 {wow_succ * 100:+.1f} pp</span>'
        if wow_succ is not None
        else '<span class="pill pill-slate">环比 —</span>'
    )
    scope_cn = _SCOPE_LABELS.get(str(comp.get("pool_scope") or "unavailable"), "观测口径")
    archives = mirrors.get("archives") if isinstance(mirrors.get("archives"), list) else []
    archive_note = f"离线镜像 {len(archives)} 份 · Run {mirrors.get('run_count', 0)} 条 · 环境快照覆盖 {mirrors.get('env_snapshot_coverage', 0)} 条"
    gate_counts = pub.get("gate_counts") if isinstance(pub.get("gate_counts"), Mapping) else {}

    # Sparkline series from history_series
    gp_spark = render_kpi_sparkline_svg([opt_float(p.get("peak_goodput_tok_s_per_card")) for p in history], color="#1D4ED8", label="Goodput 趋势")
    pub_spark = render_kpi_sparkline_svg([opt_float(p.get("publication_count")) for p in history], color="#0F766E", label="封板修订趋势")
    succ_spark = render_kpi_sparkline_svg([opt_float(p.get("success_rate")) for p in history], color="#0284C7", label="完成率趋势")
    pr_spark = render_kpi_sparkline_svg([opt_float(p.get("merged_pr_count")) for p in history], color="#334155", label="PR 交付趋势")

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>算力平台运行与推理调优周报（{_esc(wk)}）</title>
  <style>{_CSS}</style>
</head>
<body>
  <a href="#main-content" class="skip-link visually-hidden">跳转到正文</a>
  <header class="top-bar">
    <div class="top-bar-inner">
      <div class="brand-mark">InferBench · {_esc(wk)}</div>
      <nav class="section-nav" aria-label="报告章节">
        <a href="#overview">总览</a>
        <a href="#trends">跨周趋势</a>
        <a href="#abn-studies">A/B/N 对照</a>
        <a href="#publications">调优封板</a>
        <a href="#cluster">算力与健康</a>
        <a href="#engineering">工程杠杆</a>
      </nav>
      <button type="button" id="btn-print-report" class="btn-action">打印 / 导出 PDF</button>
    </div>
  </header>

  <main id="main-content" class="page-main">
    <section id="overview" class="report-hero">
      <div class="hero-head">
        <div class="hero-title-group">
          <h1>算力平台运行与推理调优周报</h1>
          <span class="pill pill-cobalt">{_esc(wk)}</span>
          <span class="pill pill-slate">{_esc(scope_cn)}</span>
        </div>
        <p class="meta-line">{_esc(_format_local_window(win))} · 离线镜像 {len(archives)} 份</p>
      </div>
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-top"><span class="kpi-label">独占单卡 Goodput 峰值</span>{gp_spark}</div>
          <div class="kpi-value">{_esc(_fmt(opt_float(comp.get("peak_goodput_tok_s_per_card")), digits=1))}<span class="kpi-unit">tok/s/card</span></div>
          <div class="kpi-foot">{_wow_pill(wow, "peak_goodput_tok_s_per_card_delta")}<span>单卡峰值 {_esc(_fmt(opt_float(comp.get("peak_tok_s_per_card")), digits=1))}</span></div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span class="kpi-label">调优封板与多臂对照</span>{pub_spark}</div>
          <div class="kpi-value">{pub.get("publication_count", 0)}<span class="kpi-unit">份封板 / {studies.get("study_count", 0)} 实验</span></div>
          <div class="kpi-foot">{_wow_pill(wow, "publication_count_delta")}<span>通过 {opt_int(gate_counts.get("PASS")) or 0} · 预警 {opt_int(gate_counts.get("WARN")) or 0}</span></div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span class="kpi-label">线上运行达成率</span>{succ_spark}</div>
          <div class="kpi-value">{_esc(succ_txt)}<span class="kpi-unit">%</span></div>
          <div class="kpi-foot">{wow_succ_pill}<span>{mirrors.get("run_count", 0)} 条运行 · {_esc(_fmt(opt_float(comp.get("bench_card_hours_measured")), digits=1))} card·h</span></div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span class="kpi-label">平台交付与闭环效率</span>{pr_spark}</div>
          <div class="kpi-value">{gh.get("merged_pr_count", 0)}<span class="kpi-unit">PR 合并</span></div>
          <div class="kpi-foot">{_wow_pill(wow, "merged_pr_count_delta")}<span>闭环中位 {_esc(_fmt(opt_float(cycle.get("median")), digits=1, suffix="h"))}</span></div>
        </div>
      </div>
      {_render_briefing_notes(narr)}
    </section>

    <section id="trends" class="report-section">
      <div class="section-header">
        <h2>跨多周耦合趋势</h2>
        <span class="section-sub">覆盖 {len(history)} 周连续窗口 · 同屏对照强关联指标</span>
      </div>
      <div class="grid-2">
        <figure class="chart-panel">
          <h3 class="chart-title">算力产出 × SLO 损耗带 × 拐点速率</h3>
          {render_multiweek_productivity_svg(history)}
          <figcaption><span class="cap-insight">{_esc(_productivity_takeaway(history))}</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
        <figure class="chart-panel">
          <h3 class="chart-title">HBM/KV 水位 × 达成率 × 异常联动</h3>
          {render_multiweek_stability_svg(history)}
          <figcaption><span class="cap-insight">{_esc(_stability_takeaway(history))}</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
      </div>
      <figure class="chart-panel">
        <h3 class="chart-title">工程杠杆构成 × 闭环周期 × 封板产出</h3>
        {render_multiweek_engineering_svg(history)}
        <figcaption><span class="cap-insight">{_esc(_engineering_takeaway(history))}</span><span>来源：GitHub + 证据仓封板</span></figcaption>
      </figure>
      {_render_history_table(history)}
    </section>

    {_render_studies_section(studies)}

    {_render_publications_section(pub, narr)}

    <section id="cluster" class="report-section">
      <div class="section-header">
        <h2>智算资源供给、实例效率与线上健康度</h2>
        <span class="section-sub">{_esc(archive_note)}</span>
      </div>
      <div class="grid-asymmetric">
        <figure class="chart-panel">
          <h3 class="chart-title">异构卡池在线率与 Agent 版本一致性</h3>
          {render_vendor_supply_svg(mirrors)}
          <figcaption><span>在线卡与离线损耗同条对照</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
        <figure class="chart-panel">
          <h3 class="chart-title">独占实例单卡产出与显存/KV 水位</h3>
          {render_instance_efficiency_svg(mirrors)}
          <figcaption><span>仅统计 card_ownership=exclusive，括号为 Goodput 转化率</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
      </div>
      <div class="grid-asymmetric">
        <figure class="chart-panel">
          <h3 class="chart-title">执行健康度、质量异常与错误归因</h3>
          {render_health_and_errors_svg(mirrors)}
          <figcaption><span>按 layer 与错误码聚合失败根因</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
        <figure class="chart-panel">
          <h3 class="chart-title">节点遥测压力热力矩阵</h3>
          {render_node_rollup_heatmap_svg(mirrors)}
          <figcaption><span>优先采用 15m 滚动桶，缺失保持 —</span><span>来源：离线镜像实测</span></figcaption>
        </figure>
      </div>
      {_render_local_control_strip(cp)}
    </section>

    {_render_engineering_and_next_section(gh, narr)}
  </main>

  <footer class="site-footer">
    <span>统计窗口（UTC）：<code>{_esc(win.get("start_utc") or "—")}</code> ~ <code>{_esc(win.get("end_utc") or "—")}</code> · 契约：<code>{_esc(facts.get("schema_version") or "inferbench.weekly_facts.v2")}</code></span>
    <span>生成时间（UTC）：<code>{_esc(facts.get("generated_at") or "—")}</code> · 单文件离线自包含，无外部资源依赖</span>
  </footer>

  <div id="chart-tooltip" class="chart-tooltip" role="status" aria-live="polite" hidden></div>
  <script>{_JS}</script>
</body>
</html>
"""
    return html_doc
