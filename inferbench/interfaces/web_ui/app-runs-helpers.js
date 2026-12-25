"use strict";
// Insight classification and rendering helpers for the experiment detail view.

// Resolve a run-detail stage title/label via the shared blueprint helpers (when loaded),
// falling back to the raw stage_name so legacy/custom stages never render blank.
function runStageDisplayForCard(stage, planStage) {
  if (typeof runStageTitleParts === "function") return runStageTitleParts(stage, planStage);
  const raw = String((stage && stage.stage_name) || "未命名阶段");
  return { view: null, title: raw, stageLabel: "", rawName: raw, renamed: false, tooltip: raw };
}

function runStageTitleHtml(display) {
  return esc(display.title) + (display.stageLabel ? '<span class="stage-title-label"> · ' + esc(display.stageLabel) + '</span>' : "");
}

function runStageGoodputCell(g, planStages) {
  const raw = g && g.stage_name ? String(g.stage_name) : "";
  if (!raw) return "—";
  const planList = Array.isArray(planStages) ? planStages : [];
  const planStage = typeof findPlanStage === "function" ? findPlanStage({ stage_name: raw }, planList) : null;
  const display = runStageDisplayForCard({ stage_name: raw }, planStage);
  return '<span title="' + esc(display.tooltip || raw) + '">' + runStageTitleHtml(display) + '</span>';
}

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

function renderInsightsSection(insights, latestRun, summaryErr, planStages) {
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
        '<tr><td>' + runStageGoodputCell(g, planStages) + '</td><td>' + esc(formatNumber(g.goodput_rps, 2)) + '</td>' +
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

function detailStageKey(stage, index) {
  const s = stage || {};
  const seq = s.seq_no === null || s.seq_no === undefined ? "" : String(s.seq_no);
  const name = String(s.stage_name || "");
  return (seq || ("i" + String(index || 0))) + "|" + name;
}

function renderDetailSlot(el, html) {
  if (!el) return false;
  const next = String(html === undefined || html === null ? "" : html);
  if (typeof morphDomHtml === "function") return morphDomHtml(el, next);
  if (el.__ibHtml === next) return false;
  el.innerHTML = next;
  el.__ibHtml = next;
  return true;
}

// Also invoked by app-node-observe.js inside event/async render callbacks after all scripts load.
function renderErrorCallout(prefix, errVal) {
  const env = parseErrorEnvelope(errVal);
  if (!env) return "";
  const tags = [];
  if (env.layer) tags.push('<span class="error-tag">' + esc(env.layer) + '</span>');
  if (env.code) tags.push('<span class="error-tag">' + esc(env.code) + '</span>');
  if (env.retryable) tags.push('<span class="error-tag">可重试</span>');
  return '<div class="stage-error error-envelope-card" role="alert">' +
    '<div class="error-envelope-head"><strong>' + esc(prefix) + '</strong>' + tags.join("") + '</div>' +
    '<div>' + esc(env.message) + '</div>' +
    (env.hint ? ('<div class="error-hint">建议：' + esc(env.hint) + '</div>') : "") +
  '</div>';
}

function renderStageCard(stage, planStage, maxVals, opts) {
  const options = opts || {};
  const st = String(stage.status || "UNKNOWN");
  const stUp = st.toUpperCase();
  const seqNo = stage.seq_no === null || stage.seq_no === undefined ? "—" : pad2(stage.seq_no);
  const metrics = stage.metrics && typeof stage.metrics === "object" ? stage.metrics : {};
  const engine = stage.engine || metrics.engine || (planStage && planStage.engine) || "—";
  const profile = stage.profile || metrics.profile || (planStage && planStage.profile) || "—";
  const gateVerdict = String(stage.gate_verdict || "").toUpperCase();
  const gateClass = stage.gate_verdict ? gateTone(stage.gate_verdict) : "";
  const stageKey = options.key || detailStageKey(stage);
  const display = runStageDisplayForCard(stage, planStage);
  const titleHtml = runStageTitleHtml(display);
  const titleTooltip = display.tooltip || String(stage.stage_name || "未命名阶段");
  const rawSubPrefix = display.renamed && display.rawName ? esc(display.rawName) + ' · ' : "";

  const metricHtml = STAGE_METRICS.map(([key, label]) => {
    const val = metrics[key];
    let bar = "";
    const n = Number(val);
    if (Number.isFinite(n) && n >= 0) {
      if (key === "cache_hit_rate") {
        bar = '<div class="metric-bar metric-bar--ok"><i style="width:' + Math.min(100, Math.round(n * 100)) + '%"></i></div>';
      } else if (key === "ttft_p95_ms" && maxVals.ttft > 0) {
        bar = '<div class="metric-bar metric-bar--warn"><i style="width:' + Math.min(100, Math.round((n / maxVals.ttft) * 100)) + '%"></i></div>';
      } else if (key === "agg_output_tps" && maxVals.tps > 0) {
        bar = '<div class="metric-bar"><i style="width:' + Math.min(100, Math.round((n / maxVals.tps) * 100)) + '%"></i></div>';
      }
    }
    return '<div class="stage-metric" data-metric-key="' + esc(key) + '"><dt>' + esc(label) + '</dt><dd>' + esc(formatStageMetric(key, val)) + '</dd>' + bar + '</div>';
  }).join("");

  const teleBits = [];
  if (metrics.hbm_peak_pct !== undefined && metrics.hbm_peak_pct !== null) teleBits.push("HBM 峰值 " + formatNumber(metrics.hbm_peak_pct, 1) + "%");
  if (metrics.ram_peak_pct !== undefined && metrics.ram_peak_pct !== null) teleBits.push("RAM 峰值 " + formatNumber(metrics.ram_peak_pct, 1) + "%");
  if (metrics.wall_sec !== undefined && metrics.wall_sec !== null) teleBits.push("耗时 " + formatDuration(metrics.wall_sec));

  const gateHtml = stage.gate_verdict
    ? '<span class="badge badge--' + gateClass + '">门禁 ' + esc(stage.gate_verdict) + '</span>' : "";
  const gateChecksHtml = typeof renderStageGateChecks === "function" ? renderStageGateChecks(metrics.gate_checks) : "";
  const bodyHtml =
    '<p class="stage-sub">' + rawSubPrefix + esc(stage.node_id || "—") + ' · ' + esc(engine) + ' / ' + esc(profile) + (teleBits.length ? ' · ' + esc(teleBits.join(" · ")) : "") + '</p>' +
    gateChecksHtml +
    renderErrorCallout("阶段错误", stage.error) +
    '<dl class="stage-metric-grid">' + metricHtml + '</dl>';

  if (!options.collapsible) {
    return '<article class="stage-card" data-gate="' + esc(gateClass) + '" data-stage-key="' + esc(stageKey) + '">' +
      '<div class="stage-head">' +
        '<div>' +
          '<div class="stage-title-row"><span class="stage-seq">' + esc(seqNo) + '</span><h3 class="stage-title" title="' + esc(titleTooltip) + '">' + titleHtml + '</h3></div>' +
        '</div>' +
        '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
      '</div>' +
      bodyHtml +
    '</article>';
  }

  const autoOpen = Boolean(stage.error) || stUp === "FAILED" || stUp === "RUNNING" || gateVerdict === "FAIL" || gateVerdict === "WARN";
  const quickBits = [];
  if (metrics.ttft_p95_ms !== undefined && metrics.ttft_p95_ms !== null) quickBits.push("TTFT " + formatNumber(metrics.ttft_p95_ms, 0) + "ms");
  if (metrics.tpot_p95_ms !== undefined && metrics.tpot_p95_ms !== null) quickBits.push("TPOT " + formatNumber(metrics.tpot_p95_ms, 1) + "ms");
  if (metrics.agg_output_tps !== undefined && metrics.agg_output_tps !== null) quickBits.push("TPS " + formatNumber(metrics.agg_output_tps, 1));

  return '<details class="stage-card stage-disclosure" data-gate="' + esc(gateClass) + '" data-stage-key="' + esc(stageKey) + '"' + (autoOpen ? " open" : "") + '>' +
    '<summary class="stage-disclosure-summary">' +
      '<div class="stage-disclosure-main">' +
        '<span class="stage-seq">' + esc(seqNo) + '</span>' +
        '<strong class="stage-title" title="' + esc(titleTooltip) + '">' + titleHtml + '</strong>' +
      '</div>' +
      (quickBits.length ? '<span class="stage-quick-metrics">' + esc(quickBits.join(" · ")) + '</span>' : "") +
      '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
    '</summary>' +
    '<div class="stage-disclosure-body">' + bodyHtml + '</div>' +
  '</details>';
}
