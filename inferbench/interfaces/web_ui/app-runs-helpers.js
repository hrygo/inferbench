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
  if (key === "router_session_warm_cache_hit_rate") {
    if (n >= 0.7) return { tone: "good", tag: "达标" };
    if (n >= 0.4) return { tone: "warn", tag: "偏低" };
    return { tone: "bad", tag: "异常" };
  }
  if (key === "router_session_warm_hit_consistency") {
    if (n >= 0.9) return { tone: "good", tag: "稳定" };
    if (n >= 0.5) return { tone: "warn", tag: "疑似漂移" };
    return { tone: "bad", tag: "未命中" };
  }
  if (key === "router_affinity_ttft_speedup") {
    if (n >= 1.5) return { tone: "good", tag: "粘性有效" };
    if (n >= 1.1) return { tone: "warn", tag: "增益偏弱" };
    return { tone: "bad", tag: "未见加速" };
  }
  if (key === "router_affinity_cache_hit_gain") {
    if (n >= 0.3) return { tone: "good", tag: "显著" };
    if (n >= 0.1) return { tone: "warn", tag: "一般" };
    return { tone: "bad", tag: "Header 未生效" };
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

const EXTRA_INSIGHT_DEFS = [
  ["single_stream_prefill_tps_max", "单流首字吞吐", "tps", "单并发 Prefill 峰值速率"],
  ["router_session_warm_cache_hit_rate", "热轮次 KV 命中率", "rate", "Sticky Turn≥1 缓存命中率"],
  ["router_session_warm_hit_consistency", "粘性命中一致性", "rate", "未发生漂移的 Warm 轮占比"],
  ["router_affinity_ttft_speedup", "粘性路由 TTFT 加速", "x", "Unpinned / Sticky Warm TTFT 比值"],
  ["router_affinity_cache_hit_gain", "粘性命中率净增益", "signed_rate", "Sticky 相对对照命中率提升"]
];

function renderInsightsSection(insights, latestRun, summaryErr, planStages) {
  if (!insights || typeof insights !== "object") return '<p class="insight-empty">暂无专项洞察指标。</p>';
  const chips = [];
  const seen = new Set();
  const defs = Array.isArray(INSIGHT_DEFS) ? INSIGHT_DEFS.concat(EXTRA_INSIGHT_DEFS) : EXTRA_INSIGHT_DEFS;
  for (const [key, label, kind, desc] of defs) {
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
  if (insights.cold_vs_warm_excluded_reason || Array.isArray(insights.cold_vs_warm_excluded_stages)) {
    seen.add("cold_vs_warm_excluded_reason");
    seen.add("cold_vs_warm_excluded_stages");
    seen.add("cold_vs_warm_excluded_detail");
    if (!seen.has("cold_vs_warm_speedup")) {
      const exStages = Array.isArray(insights.cold_vs_warm_excluded_stages) ? insights.cold_vs_warm_excluded_stages.join(", ") : "";
      const exReason = String(insights.cold_vs_warm_excluded_reason || "COLD_STATE_UNVERIFIED");
      const exDesc = (exStages ? ("阶段 " + exStages + " · ") : "") + "已保留原始样本，未计入冷态加速比（" + exReason + "）";
      chips.push(renderInsightChip("冷热前缀加速比", "已排除冷态对比", exDesc, { tone: "warn", tag: "冷态未验证" }));
    }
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

const COLD_VERIFY_STATUS_LABELS = {
  verified: "冷态已验证",
  unverifiable: "冷态未验证",
  failed: "冷态校验失败",
  not_requested: "未请求冷态校验"
};

function renderCacheCleanupBar(rec, opts) {
  if (!rec || typeof rec !== "object") return "";
  const options = opts && typeof opts === "object" ? opts : {};
  const flushSt = String(rec.flush_status || rec.status || "ok").toLowerCase();
  const rawSt = String(rec.status || flushSt).toLowerCase();
  const coldSt = rec.cold_verification_status ? String(rec.cold_verification_status).toLowerCase() : "";
  const tone = (rawSt === "failed" || coldSt === "failed")
    ? "failed"
    : (flushSt === "unsupported" ? "draft" : (coldSt === "unverifiable" ? "warn" : "completed"));
  const flushLabel = flushSt === "ok"
    ? "接口调用成功"
    : (flushSt === "unsupported" ? "引擎不支持（已降级）" : (flushSt === "skipped" ? "已跳过" : "接口调用失败"));
  const coldLabel = coldSt ? (COLD_VERIFY_STATUS_LABELS[coldSt] || coldSt) : "";
  const headline = coldLabel ? (flushLabel + " · " + coldLabel) : flushLabel;
  const beforeDisp = rec.before_stage && typeof InferBenchStageDisplay !== "undefined"
    ? InferBenchStageDisplay.resolveStage(String(rec.before_stage))
    : null;
  const beforeStageText = rec.before_stage ? (beforeDisp ? beforeDisp.fullLabel : String(rec.before_stage)) : "";
  const beforeStageHtml = rec.before_stage
    ? (' · 阶段 <span title="' + esc((beforeDisp && beforeDisp.tooltip) || String(rec.before_stage)) + '">' + esc(beforeStageText) + '</span> 前')
    : "";
  const eps = Array.isArray(rec.results) ? rec.results : [];
  const epBits = eps.slice(0, 4).map((e) => {
    const before = e.evictable_tokens_before;
    const after = e.evictable_tokens_after;
    const hiBefore = e.hicache_host_tokens_before;
    const hiAfter = e.hicache_host_tokens_after;
    let tok = e.http_status ? (" · HTTP " + e.http_status) : "";
    if (before !== null && before !== undefined && after !== null && after !== undefined) {
      tok += " · evictable " + before + "→" + after;
    }
    if (hiBefore !== null && hiBefore !== undefined && hiAfter !== null && hiAfter !== undefined) {
      tok += " · hicache " + hiBefore + "→" + hiAfter;
    }
    const epColdSt = String(e.cold_verification_status || coldSt || "").toLowerCase();
    if (e.verification_reason && epColdSt && epColdSt !== "verified" && epColdSt !== "not_requested") {
      tok += " (" + e.verification_reason + ")";
    }
    return String(e.engine || "engine") + " " + String(e.endpoint_path || "") + tok;
  });
  const reasonBit = (!epBits.length && rec.verification_reason) ? (" · " + String(rec.verification_reason)) : "";
  const cd = Number(rec.cooldown_applied_sec || 0) > 0 ? (" · 冷却 " + formatDuration(rec.cooldown_applied_sec)) : "";
  const badgeText = (coldSt ? (flushSt.toUpperCase() + " / " + coldSt.toUpperCase()) : rawSt.toUpperCase()) + " · " + formatDuration(rec.total_duration_sec);
  const keyAttr = options.stageKey ? (' data-stage-key="' + esc(options.stageKey) + '"') : "";
  return '<div class="cleanup-bar cleanup-bar--' + esc(tone) + '"' + keyAttr + '>' +
    '<div class="cleanup-bar-head"><strong>' + (typeof iconSvg === "function" ? iconSvg("ic-bolt-clean", "ui-icon--xs") : "") + ' 臂间/阶段间缓存清理 · ' + esc(headline) + beforeStageHtml + '</strong>' +
    '<span class="badge badge--' + esc(tone) + '">' + esc(badgeText) + '</span></div>' +
    '<div class="cleanup-bar-sub">' + esc((epBits.length ? epBits.join(" | ") : ((rec.reason || rec.trigger || "") + reasonBit)) + cd) + '</div>' +
  '</div>';
}

function renderColdVerificationStageNote(cv) {
  if (!cv || typeof cv !== "object") return "";
  const st = String(cv.status || "unverifiable").toLowerCase();
  const pol = String(cv.policy || "off").toLowerCase();
  if (pol === "off" && st === "verified") return "";
  if (cv.cold_ab_eligible === false) {
    const reason = cv.reason ? ("（" + String(cv.reason) + "）") : "";
    return '<div class="cleanup-bar cleanup-bar--warn" role="status">' +
      '<div class="cleanup-bar-head"><strong>冷态样本未验证 · 已从冷态 A/B 与加速比聚合中排除</strong>' +
      '<span class="badge badge--warn">' + esc(st.toUpperCase()) + '</span></div>' +
      '<div class="cleanup-bar-sub">' + esc("清缓存接口: " + String(cv.flush_status || "unknown") + " · 冷态结论: " + (COLD_VERIFY_STATUS_LABELS[st] || st) + reason + " · 原始阶段指标与 Trace 已保留供排障") + '</div>' +
    '</div>';
  }
  if (st === "verified" && (pol === "lenient" || pol === "strict")) {
    return '<div class="cleanup-bar cleanup-bar--completed">' +
      '<div class="cleanup-bar-head"><strong>冷态已验证 · 可参与冷态 A/B 对比</strong>' +
      '<span class="badge badge--completed">VERIFIED</span></div>' +
      '<div class="cleanup-bar-sub">' + esc("验证依据: " + String(cv.basis || "prometheus_evictable_zero") + (cv.reason ? (" · " + String(cv.reason)) : "")) + '</div>' +
    '</div>';
  }
  return "";
}

function buildRunDetailStageCards(stages, planStages, maxVals, summary, collapsible) {
  const autoCleanups = summary && Array.isArray(summary.cache_cleanups)
    ? summary.cache_cleanups.filter((c) => c && c.trigger !== "stage_atom")
    : [];
  const shownCleanups = new Set();
  const cards = [];
  (Array.isArray(stages) ? stages : []).forEach((st, idx) => {
    const sname = String(st.stage_name || "");
    autoCleanups.forEach((c, cIdx) => {
      if (!shownCleanups.has(cIdx) && String(c.before_stage || "") === sname) {
        shownCleanups.add(cIdx);
        const cKey = "cleanup:" + cIdx;
        cards.push({ key: cKey, html: renderCacheCleanupBar(c, { stageKey: cKey }) });
      }
    });
    const key = detailStageKey(st, idx);
    cards.push({ key, html: renderStageCard(st, findPlanStage(st, planStages), maxVals, { collapsible, key }) });
  });
  autoCleanups.forEach((c, cIdx) => {
    if (!shownCleanups.has(cIdx)) {
      shownCleanups.add(cIdx);
      const cKey = "cleanup:" + cIdx;
      cards.push({ key: cKey, html: renderCacheCleanupBar(c, { stageKey: cKey }) });
    }
  });
  return cards;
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
  if (Number(metrics.concurrency) === 1 && metrics.single_stream_tps !== undefined && metrics.single_stream_tps !== null && Number.isFinite(Number(metrics.single_stream_tps))) {
    teleBits.push("单流解码 " + formatNumber(metrics.single_stream_tps, 1) + " tok/s");
    const ssSum = metrics.extra && typeof metrics.extra === "object" ? metrics.extra.single_stream_summary : null;
    if (ssSum && ssSum.prefill_tps_p50 !== undefined && ssSum.prefill_tps_p50 !== null && Number.isFinite(Number(ssSum.prefill_tps_p50))) {
      teleBits.push("Prefill " + formatNumber(ssSum.prefill_tps_p50, 1) + " tok/s");
    }
  }
  if (metrics.hbm_peak_pct !== undefined && metrics.hbm_peak_pct !== null) teleBits.push("HBM 峰值 " + formatNumber(metrics.hbm_peak_pct, 1) + "%");
  if (metrics.ram_peak_pct !== undefined && metrics.ram_peak_pct !== null) teleBits.push("RAM 峰值 " + formatNumber(metrics.ram_peak_pct, 1) + "%");
  if (metrics.wall_sec !== undefined && metrics.wall_sec !== null) teleBits.push("耗时 " + formatDuration(metrics.wall_sec));

  const gateHtml = stage.gate_verdict
    ? '<span class="badge badge--' + gateClass + '">门禁 ' + esc(stage.gate_verdict) + '</span>' : "";
  const gateChecksHtml = typeof renderStageGateChecks === "function" ? renderStageGateChecks(metrics.gate_checks) : "";
  const stageCleanup = metrics.extra && typeof metrics.extra === "object" ? metrics.extra.cache_cleanup : null;
  const stageColdVerify = metrics.extra && typeof metrics.extra === "object" ? metrics.extra.cold_verification : null;
  const cleanupHtml = (stageCleanup ? renderCacheCleanupBar(stageCleanup) : "") + (stageColdVerify ? renderColdVerificationStageNote(stageColdVerify) : "");
  const bodyHtml =
    '<p class="stage-sub">' + rawSubPrefix + esc(stage.node_id || "—") + ' · ' + esc(engine) + ' / ' + esc(profile) + (teleBits.length ? ' · ' + esc(teleBits.join(" · ")) : "") + '</p>' +
    cleanupHtml +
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
  if (Number(metrics.concurrency) === 1 && metrics.single_stream_tps !== undefined && metrics.single_stream_tps !== null && Number.isFinite(Number(metrics.single_stream_tps))) {
    quickBits.push("单流解码 " + formatNumber(metrics.single_stream_tps, 1) + " tok/s");
  }
  if (metrics.ttft_p95_ms !== undefined && metrics.ttft_p95_ms !== null) quickBits.push("TTFT " + formatNumber(metrics.ttft_p95_ms, 0) + "ms");
  if (metrics.tpot_p95_ms !== undefined && metrics.tpot_p95_ms !== null) quickBits.push("TPOT " + formatNumber(metrics.tpot_p95_ms, 1) + "ms");
  if (metrics.agg_output_tps !== undefined && metrics.agg_output_tps !== null) quickBits.push("TPS " + formatNumber(metrics.agg_output_tps, 1));

  return '<details class="stage-card stage-disclosure" data-gate="' + esc(gateClass) + '" data-stage-key="' + esc(stageKey) + '"' + (autoOpen ? " open" : "") + '>' +
    '<summary class="stage-disclosure-summary">' +
      '<div class="stage-disclosure-main">' +
        '<span class="stage-seq">' + esc(seqNo) + '</span>' +
        '<strong class="stage-title" title="' + esc(titleTooltip) + '">' + titleHtml + '</strong>' +
      '</div>' +
      '<div class="stage-disclosure-tail">' +
        (quickBits.length ? '<span class="stage-quick-metrics">' + esc(quickBits.join(" · ")) + '</span>' : "") +
        '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
      '</div>' +
    '</summary>' +
    '<div class="stage-disclosure-body">' + bodyHtml + '</div>' +
  '</details>';
}

function handleSnapshotImportFile(file, targetEl, triggerBtn) {
  if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
  if (file && typeof stageMirrorFile === "function") return stageMirrorFile(file);
  return Promise.resolve(null);
}

function isImportedExperiment(exp) {
  return Boolean(exp && String(exp.origin || "local").toLowerCase() === "imported");
}

function formatImportProvenance(exp) {
  if (!isImportedExperiment(exp)) return "";
  const meta = exp && exp.import_meta && typeof exp.import_meta === "object" ? exp.import_meta : {};
  const parts = [];
  if (meta.source_filename) parts.push("文件 " + String(meta.source_filename));
  if (meta.imported_at) parts.push("导入于 " + (typeof formatFullTime === "function" ? formatFullTime(meta.imported_at) : String(meta.imported_at)));
  if (!parts.length && meta.source_export_id) parts.push("导出批次 " + String(meta.source_export_id));
  return parts.join(" · ");
}

function originBadgeHtml(exp) {
  if (isImportedExperiment(exp)) {
    const tip = formatImportProvenance(exp) || "外部快照导入（离线只读分析）";
    return '<span class="badge badge--origin-imported" title="' + esc(tip) + '">导入</span>';
  }
  return '<span class="badge badge--origin-local" title="本机控制面创建并执行的实验">本机</span>';
}

function renderEnvKvEntries(obj, maxItems) {
  if (!obj || typeof obj !== "object") return "";
  const keys = Object.keys(obj).filter((k) => obj[k] !== null && obj[k] !== undefined && obj[k] !== "");
  if (!keys.length) return "";
  const limit = Number(maxItems) > 0 ? Number(maxItems) : keys.length;
  const shown = keys.slice(0, limit);
  const rest = keys.length - shown.length;
  const itemsHtml = shown.map((k) => {
    const val = typeof obj[k] === "object" ? JSON.stringify(obj[k]) : String(obj[k]);
    return '<div class="detail-env-kv"><code>' + esc(k) + '</code><span>' + esc(val) + '</span></div>';
  }).join("");
  return itemsHtml + (rest > 0 ? '<div class="detail-env-kv detail-env-kv--more"><span>另有 ' + esc(rest) + ' 项…</span></div>' : "");
}

function renderEnvironmentSnapshotPanel(envSnap) {
  if (!envSnap || typeof envSnap !== "object") return "";
  const nodes = Array.isArray(envSnap.nodes) ? envSnap.nodes : [];
  const topos = Array.isArray(envSnap.topologies) ? envSnap.topologies : [];
  const services = Array.isArray(envSnap.services) ? envSnap.services : [];
  const instances = Array.isArray(envSnap.service_instances) ? envSnap.service_instances : [];
  if (!nodes.length && !topos.length && !services.length && !instances.length) return "";

  const timing = String(envSnap.capture_timing || "at_run_start");
  const timingLabel = timing === "at_export" ? "导出时补齐" : "运行前采集";
  const capturedText = envSnap.captured_at && typeof formatFullTime === "function" ? formatFullTime(envSnap.captured_at) : String(envSnap.captured_at || "");
  const envCount = Number(envSnap.summary && envSnap.summary.env_var_count) || 0;
  const summaryBits = [
    nodes.length ? (nodes.length + " 节点") : "",
    services.length ? (services.length + " 逻辑服务") : "",
    instances.length ? (instances.length + " 推理实例") : "",
    envCount ? (envCount + " 环境变量") : ""
  ].filter(Boolean).join(" · ");

  let bodyHtml = "";

  if (nodes.length) {
    const nodeCards = nodes.map((n) => {
      const specs = [
        n.vendor ? String(n.vendor).toUpperCase() : "",
        n.card_count ? (n.card_count + " 卡" + (n.card_model ? (" " + n.card_model) : "")) : "",
        n.hbm_per_card_gib ? (n.hbm_per_card_gib + " GiB/卡") : "",
        n.arch || "",
        n.host_ip || ""
      ].filter(Boolean).join(" · ");
      return '<div class="detail-env-item"><div class="detail-env-item-head"><strong>' + esc(n.node_id || n.hostname || "未知节点") + '</strong>' +
        (n.agent_version ? '<span class="detail-env-pill">Agent ' + esc(n.agent_version) + '</span>' : "") +
        '</div><p class="detail-env-sub">' + esc(specs || "无硬件规格") + '</p></div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>算力节点与硬件</h4><div class="detail-env-grid">' + nodeCards + '</div></div>';
  }

  if (services.length) {
    const svcCards = services.map((s) => {
      const models = Array.isArray(s.models) && s.models.length ? s.models.join(", ") : "";
      const meta = [
        s.architecture || s.target_kind || "",
        s.effective_dp_size > 1 ? ("DP=" + s.effective_dp_size) : "",
        s.dp_routing_owner ? ("路由 " + s.dp_routing_owner) : "",
        models
      ].filter(Boolean).join(" · ");
      const entries = Array.isArray(s.entry_urls) && s.entry_urls.length ? s.entry_urls.join(", ") : "";
      return '<div class="detail-env-item"><div class="detail-env-item-head"><strong>' + esc(s.display_name || s.service_id || "未命名服务") + '</strong>' +
        (s.source ? '<span class="detail-env-pill">' + esc(s.source) + '</span>' : "") +
        '</div><p class="detail-env-sub">' + esc(meta || "—") + '</p>' +
        (entries ? '<code class="detail-env-cmd">' + esc(entries) + '</code>' : "") +
        '</div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>逻辑服务拓扑</h4><div class="detail-env-grid">' + svcCards + '</div></div>';
  }

  if (instances.length) {
    const instCards = instances.map((inst) => {
      const par = inst.parallelism && typeof inst.parallelism === "object" ? inst.parallelism : {};
      const parBits = Object.keys(par).filter((k) => par[k] !== null && par[k] !== undefined && par[k] !== "").map((k) => k.toUpperCase() + "=" + par[k]);
      const devs = Array.isArray(inst.physical_device_indices) && inst.physical_device_indices.length
        ? ("卡 [" + inst.physical_device_indices.join(",") + "]") : "";
      const ports = Array.isArray(inst.listen_ports) && inst.listen_ports.length ? ("端口 " + inst.listen_ports.join(",")) : "";
      const subBits = [
        inst.node_id || "",
        inst.role || "",
        inst.deployment_pattern || "",
        parBits.join(" "),
        devs,
        ports
      ].filter(Boolean).join(" · ");
      const cmdline = Array.isArray(inst.launch_cmdline) && inst.launch_cmdline.length ? inst.launch_cmdline.join(" ") : "";
      const flagsHtml = renderEnvKvEntries(inst.key_flags, 16);
      const envHtml = renderEnvKvEntries(inst.safe_env, 24);
      const k8sTag = inst.k8s_pod_name ? ((inst.k8s_namespace ? inst.k8s_namespace + "/" : "") + inst.k8s_pod_name) : "";
      return '<div class="detail-env-item detail-env-item--full">' +
        '<div class="detail-env-item-head">' +
          '<strong>' + esc((inst.engine || "engine") + (inst.engine_version ? (" " + inst.engine_version) : "")) + '</strong>' +
          (k8sTag ? '<span class="detail-env-pill" title="' + esc(k8sTag) + '">' + esc(k8sTag) + '</span>' : "") +
        '</div>' +
        '<p class="detail-env-sub">' + esc(subBits || "—") + '</p>' +
        (cmdline ? '<div class="detail-env-block"><span class="detail-env-block-label">启动命令（已脱敏）</span><pre class="detail-env-cmd" translate="no">' + esc(cmdline) + '</pre></div>' : "") +
        (flagsHtml ? '<div class="detail-env-block"><span class="detail-env-block-label">关键启动参数</span><div class="detail-env-kv-list">' + flagsHtml + '</div></div>' : "") +
        (envHtml ? '<div class="detail-env-block"><span class="detail-env-block-label">推理环境变量（白名单脱敏）</span><div class="detail-env-kv-list">' + envHtml + '</div></div>' : "") +
      '</div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>推理服务实例、启动参数与环境变量</h4><div class="detail-env-stack">' + instCards + '</div></div>';
  }

  return '<details class="detail-env-card">' +
    '<summary class="detail-env-summary">' +
      '<div class="detail-env-summary-main">' +
        '<strong>运行环境与服务配置快照</strong>' +
        '<span class="detail-env-pill">' + esc(timingLabel) + '</span>' +
      '</div>' +
      '<span class="detail-env-summary-meta" title="' + esc(capturedText) + '">' + esc(summaryBits || "查看详情") + '</span>' +
    '</summary>' +
    '<div class="detail-env-body">' +
      (capturedText ? '<p class="detail-env-caption">采集时间：' + esc(capturedText) + ' · 结构版本 ' + esc(envSnap.schema_version || "inferbench.env_snapshot.v1") + '</p>' : "") +
      bodyHtml +
    '</div>' +
  '</details>';
}

async function downloadExport(exportId, filename, btn) {
  const dlUrl = "/v1/mirrors/exports/" + encodeURIComponent(exportId) + "/download";
  const dlName = filename || "inferbench-mirror.tar.gz";
  const hdrs = typeof authHeaders === "function" ? authHeaders() : {};
  if (!hdrs || Object.keys(hdrs).length === 0) {
    const a = document.createElement("a");
    a.href = dlUrl; a.download = dlName;
    document.body.appendChild(a); a.click(); a.remove();
    showToast("已开始下载：" + dlName, "ok");
    return;
  }
  if (btn) { btn.disabled = true; btn.textContent = "下载中…"; }
  try {
    const resp = await fetch(dlUrl, { headers: hdrs });
    if (!resp.ok) throw new Error("下载失败（HTTP " + resp.status + "）");
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = dlName;
    document.body.appendChild(a); a.click(); a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    showToast("已开始下载：" + dlName, "ok");
  } catch (err) {
    showToast("下载失败：" + friendlyError(err), "error");
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = "下载镜像包"; }
  }
}

async function pollExportUntilReady(initialRes, statusEl) {
  let cur = initialRes;
  const deadline = Date.now() + 600000;
  while (cur && (cur.status === "running" || cur.status === "pending") && Date.now() < deadline) {
    const label = cur.stage_label || cur.stage || "正在后台打包全维镜像";
    if (statusEl) setFeedback(statusEl, label + "…（" + (cur.progress_pct || 0) + "%）", null);
    await new Promise((r) => window.setTimeout(r, 500));
    cur = await fetchJson("/v1/mirrors/exports/" + encodeURIComponent(cur.export_id));
  }
  if (cur && cur.status === "failed") throw new Error(cur.error || "后台导出任务失败。");
  if (cur && (cur.status === "running" || cur.status === "pending")) throw new Error("导出任务耗时较长，请稍后重试。");
  return cur;
}

async function handleExport(scopeOrIds, targetEl, triggerBtn) {
  const statusEl = targetEl || ui.exportStatus;
  const origHtml = triggerBtn ? triggerBtn.innerHTML : "";
  if (triggerBtn) { triggerBtn.disabled = true; triggerBtn.textContent = "生成中…"; }
  if (statusEl) { statusEl.hidden = false; statusEl.dataset.tone = "info"; setFeedback(statusEl, "正在生成脱敏镜像包…", null); }
  try {
    let payload;
    if (scopeOrIds && !Array.isArray(scopeOrIds) && typeof scopeOrIds === "object") {
      payload = Object.assign({ mode: scopeOrIds.study_ids ? "studies" : "experiments", auto_redact: true }, scopeOrIds);
    } else if (Array.isArray(scopeOrIds) && scopeOrIds.length) {
      payload = { mode: "experiments", experiment_ids: scopeOrIds, auto_redact: true };
    } else {
      payload = { mode: "recent_or_all", recent_days: 7, auto_redact: true };
    }
    const initRes = await fetchJson("/v1/mirrors/export?async=true", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload)
    });
    if (!initRes || !initRes.export_id) throw new Error("控制面未返回导出标识。");
    const res = (initRes.status === "running" || initRes.status === "pending") ? await pollExportUntilReady(initRes, statusEl) : initRes;
    state.flow.exported = true;
    const fname = res.filename || res.export_id;
    const countNote = (typeof res.experiment_count === "number")
      ? ('（' + res.experiment_count + ' 个实验 · ' + (res.run_count || 0) + ' 条运行）')
      : "";
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.classList.remove("is-error");
      statusEl.classList.add("is-ok");
      statusEl.dataset.tone = "ok";
      statusEl.innerHTML = '快照已生成：<code>' + esc(fname) + '</code>' + esc(countNote) + ' <button class="btn btn--primary btn--small" type="button" data-dl-id="' + esc(res.export_id) + '" data-dl-name="' + esc(fname) + '">下载快照包</button>';
      const dlBtn = statusEl.querySelector("[data-dl-id]");
      if (dlBtn) dlBtn.addEventListener("click", () => { void downloadExport(res.export_id, fname, dlBtn); });
      if (typeof statusEl.scrollIntoView === "function") statusEl.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    showToast("快照包已生成" + countNote + "，点击上方「下载快照包」保存。", "ok");
    return res;
  } catch (err) {
    if (statusEl) { statusEl.hidden = false; statusEl.dataset.tone = "error"; setFeedback(statusEl, "导出失败：" + friendlyError(err), "error"); }
    showToast("导出失败：" + friendlyError(err), "error");
    return null;
  } finally {
    if (triggerBtn && triggerBtn.isConnected) {
      triggerBtn.disabled = false;
      triggerBtn.innerHTML = origHtml || ((Array.isArray(scopeOrIds) && scopeOrIds.length) ? "导出本实验快照" : "导出快照");
    }
  }
}
