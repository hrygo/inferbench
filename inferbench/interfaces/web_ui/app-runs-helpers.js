"use strict";
// Insight classification and rendering helpers for the experiment detail view.

function classifyInsight(key, rawValue) {
  const n = Number(rawValue);
  if (!Number.isFinite(n)) return { tone: "", tag: "" };
  if (key === "cold_vs_warm_speedup") {
    if (n < 0.98) return { tone: "warn", tag: "未见加速" };
    if (n >= 1.05) return { tone: "good", tag: "加速有效" };
  }
  if (key === "tool_call_valid_rate") {
    if (n >= 0.99) return { tone: "good", tag: "达标" };
    if (n < 0.95) return { tone: "warn", tag: "偏低" };
  }
  return { tone: "", tag: "" };
}

function renderInsightChip(label, valueText, desc, status) {
  const toneClass = status && status.tone ? (" is-" + status.tone) : "";
  const tagHtml = status && status.tag ? ('<em class="insight-chip-tag">' + esc(status.tag) + '</em>') : "";
  const descHtml = desc ? ('<small class="insight-chip-desc" title="' + esc(desc) + '">' + esc(desc) + '</small>') : "";
  return '<div class="insight-chip' + toneClass + '">' +
    '<div class="insight-chip-head"><span title="' + esc(label) + '">' + esc(label) + '</span>' + tagHtml + '</div>' +
    '<strong title="' + esc(valueText) + '">' + esc(valueText) + '</strong>' +
    descHtml +
    '</div>';
}

function renderInsightsSection(insights, latestRun, summaryErr) {
  if (!insights || typeof insights !== "object") return '<p class="insight-empty">暂无专项洞察指标。</p>';
  const chips = [];
  const seen = new Set();
  for (const [key, label, kind, desc] of INSIGHT_DEFS) {
    if (insights[key] === null || insights[key] === undefined || insights[key] === "") continue;
    seen.add(key);
    chips.push(renderInsightChip(label, formatInsightValue(insights[key], kind), desc, classifyInsight(key, insights[key])));
  }
  let goodputHtml = "";
  if (Array.isArray(insights.goodput_stages) && insights.goodput_stages.length) {
    seen.add("goodput_stages");
    goodputHtml = '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr><th>阶段</th><th>Goodput RPS</th><th>达标率</th><th>并发</th></tr></thead><tbody>' +
      insights.goodput_stages.map((g) =>
        '<tr><td>' + esc(g.stage_name || "—") + '</td><td>' + esc(formatNumber(g.goodput_rps, 2)) + '</td>' +
        '<td>' + esc(g.slo_pass_rate !== undefined ? (Number(g.slo_pass_rate) * 100).toFixed(1) + "%" : "—") + '</td>' +
        '<td>' + esc(g.concurrency !== undefined ? g.concurrency : "—") + '</td></tr>'
      ).join("") + '</tbody></table></div>';
  }
  for (const key of Object.keys(insights)) {
    if (seen.has(key) || insights[key] === null || insights[key] === undefined || insights[key] === "") continue;
    chips.push(renderInsightChip(key, formatInsightValue(insights[key], ""), "", null));
  }
  if (!chips.length && !goodputHtml) {
    if (!latestRun) return '<p class="insight-empty">实验尚未运行，确认启动后将在这里汇总专项洞察指标。</p>';
    if (summaryErr) return '<p class="insight-empty">运行在产出专项洞察前失败，请查看下方诊断信息。</p>';
    return '<p class="insight-empty">本次运行暂无额外专项洞察指标。</p>';
  }
  const headHtml = chips.length
    ? '<div class="detail-section-head"><h3>专项洞察指标</h3><span>' + esc(chips.length) + ' 项</span></div>'
    : "";
  const gridMod = chips.length >= 1 && chips.length <= 6 ? (" insight-grid--" + chips.length) : "";
  return headHtml + (chips.length ? '<div class="insight-grid' + gridMod + '">' + chips.join("") + '</div>' : "") + goodputHtml;
}
