"use strict";
// Experiment ledger (sortable/filterable), actionable detail drawer, confirm/abort and scoped export.

let lastDetailData = null;

function initRunsUi() {
  ui.expSearch = $("exp-search");
  ui.expFilters = $("exp-filters");
  ui.exportStatus = $("export-status");
  ui.btnExportAll = $("btn-export-all");
  ui.expsTbody = $("exps-tbody");
  ui.ledgerTable = document.querySelector(".ledger-table");
  ui.expEmpty = $("exp-empty");
  ui.ledgerCount = $("ledger-count");
  ui.btnShowMore = $("btn-show-more");
  ui.detailPanel = $("exp-detail-panel");
  ui.detailStatusWrap = $("exp-detail-status-wrap");
  ui.detailVerdictWrap = $("exp-detail-verdict-wrap");
  ui.detailLive = $("exp-detail-live");
  ui.detailTitle = $("exp-detail-title");
  ui.detailMeta = $("exp-detail-meta");
  ui.detailActions = $("exp-detail-actions");
  ui.detailExportStatus = $("exp-detail-export-status");
  ui.detailObserve = $("exp-detail-observe");
  ui.detailKpis = $("exp-detail-kpis");
  ui.detailInsights = $("exp-detail-insights");
  ui.detailStages = $("exp-detail-stages");
  ui.btnCloseDetail = $("btn-close-detail");
  ui.actionDialog = $("action-dialog");
  ui.actionKicker = $("action-kicker");
  ui.actionTitle = $("action-title");
  ui.actionCopy = $("action-copy");
  ui.actionFacts = $("action-facts");
  ui.actionError = $("action-error");
  ui.btnActionCancel = $("btn-action-cancel");
  ui.btnActionSubmit = $("btn-action-submit");
}

function countExperiments() {
  const counts = { all: state.experiments.length, draft: 0, running: 0, completed: 0, failed: 0, aborted: 0 };
  for (const exp of state.experiments) {
    switch (String(exp.status || "").toUpperCase()) {
      case "DRAFT": counts.draft += 1; break;
      case "CONFIRMED":
      case "RUNNING": counts.running += 1; break;
      case "COMPLETED": counts.completed += 1; break;
      case "FAILED": counts.failed += 1; break;
      case "ABORTED": counts.aborted += 1; break;
      default: break;
    }
  }
  return counts;
}

function sortExperiments(list) {
  const dir = state.sortDir === "asc" ? 1 : -1;
  return list.slice().sort((a, b) => {
    if (state.sortBy === "name") {
      return String(a.name || "").localeCompare(String(b.name || ""), "zh-CN") * dir;
    }
    if (state.sortBy === "status") {
      return String(a.status || "").localeCompare(String(b.status || "")) * dir;
    }
    const ta = asDate(a.created_at);
    const tb = asDate(b.created_at);
    return ((ta ? ta.getTime() : 0) - (tb ? tb.getTime() : 0)) * dir;
  });
}

function syncSortHeaders() {
  document.querySelectorAll("th[data-sort-col]").forEach((th) => {
    const col = th.getAttribute("data-sort-col");
    if (col === state.sortBy) th.setAttribute("aria-sort", state.sortDir === "asc" ? "ascending" : "descending");
    else th.setAttribute("aria-sort", "none");
  });
}

function renderLedger() {
  if (!ui.expFilters || !ui.expsTbody) return;
  const counts = countExperiments();
  ui.expFilters.querySelectorAll("button[data-exp-filter]").forEach((btn) => {
    const key = btn.getAttribute("data-exp-filter");
    const cSpan = btn.querySelector("[data-filter-count]");
    if (cSpan) cSpan.textContent = String(counts[key] === undefined ? 0 : counts[key]);
    btn.setAttribute("aria-pressed", key === state.filter ? "true" : "false");
    if (key === "aborted") btn.hidden = counts.aborted === 0;
  });
  syncSortHeaders();

  const needle = state.query.toLowerCase();
  const filtered = sortExperiments(state.experiments).filter((exp) => {
    const status = String(exp.status || "").toUpperCase();
    if (state.filter === "draft" && status !== "DRAFT") return false;
    if (state.filter === "running" && status !== "CONFIRMED" && status !== "RUNNING") return false;
    if (state.filter === "completed" && status !== "COMPLETED") return false;
    if (state.filter === "failed" && status !== "FAILED") return false;
    if (state.filter === "aborted" && status !== "ABORTED") return false;
    if (needle) {
      const hay = (String(exp.name || "") + " " + String(exp.experiment_id || "")).toLowerCase();
      if (!hay.includes(needle)) return false;
    }
    return true;
  });

  const visible = filtered.slice(0, state.visibleLimit);
  ui.expsTbody.innerHTML = visible.map((exp) => {
    const expId = String(exp.experiment_id || "");
    const name = String(exp.name || "未命名实验");
    const status = String(exp.status || "UNKNOWN");
    const up = status.toUpperCase();
    const controllable = typeof canControlExperiment === "function" ? canControlExperiment(exp) : true;
    const actions = [];
    if (up === "DRAFT" && controllable) {
      actions.push('<button class="btn btn--accent btn--small" type="button" data-confirm="' + esc(expId) + '">确认启动</button>');
      actions.push('<button class="btn btn--ghost btn--small" type="button" data-abort="' + esc(expId) + '">放弃</button>');
    } else if ((up === "CONFIRMED" || up === "RUNNING") && controllable) {
      actions.push('<button class="btn btn--danger-ghost btn--small" type="button" data-abort="' + esc(expId) + '">中止</button>');
    } else if (up !== "DRAFT" && up !== "CONFIRMED" && up !== "RUNNING") {
      actions.push('<button class="btn btn--ghost btn--small" type="button" data-clone="' + esc(expId) + '">复用</button>');
    }
    actions.push('<button class="btn btn--secondary btn--small" type="button" data-detail="' + esc(expId) + '">详情</button>');
    const liveEv = (up === "RUNNING" || up === "CONFIRMED") && typeof getLiveExperimentSummary === "function" ? getLiveExperimentSummary(expId) : null;
    const liveNote = liveEv && liveEv.stage_name ? ('<span class="exp-live-note">' + esc(liveEv.stage_name) + (liveEv.current_tps ? (' · ' + esc(formatNumber(liveEv.current_tps, 1)) + ' tok/s') : "") + '</span>') : "";
    return '<tr data-experiment-id="' + esc(expId) + '" data-status="' + esc(status) + '" data-row-detail="' + esc(expId) + '">' +
      '<td><div class="exp-main"><span class="exp-name">' + esc(name) + '</span>' +
        '<span class="exp-id"><code>' + esc(expId) + '</code><span>v' + esc(exp.resource_version) + '</span>' + (exp.owner_name ? '<span>' + esc(exp.owner_name) + '</span>' : (exp.created_by ? '<span>' + esc(actorLabel(exp.created_by)) + '</span>' : "")) + (Array.isArray(exp.target_nodes) && exp.target_nodes.length ? '<span>目标 ' + esc(exp.target_nodes.join(",")) + '</span>' : "") + liveNote + '</span></div></td>' +
      '<td>' + expBadge(status) + '</td>' +
      '<td class="exp-time" title="' + esc(formatFullTime(exp.created_at)) + '">' + esc(formatDateTime(exp.created_at)) + '</td>' +
      '<td><div class="exp-actions">' + actions.join("") + '</div></td>' +
    '</tr>';
  }).join("");

  const total = state.experiments.length;
  const empty = filtered.length === 0;
  ui.expEmpty.hidden = !empty;
  ui.ledgerTable.hidden = empty;
  if (empty) {
    const emptyTitle = ui.expEmpty.querySelector("[data-empty-title]");
    const emptyMessage = ui.expEmpty.querySelector("[data-empty-message]");
    if (emptyTitle) emptyTitle.textContent = total ? "没有匹配的实验" : "暂无实验记录";
    if (emptyMessage) emptyMessage.textContent = total ? "调整搜索或筛选条件即可查看。" : "前往编排台生成第一份实验草稿。";
    const actBox = $("exp-empty-actions");
    if (actBox) {
      actBox.innerHTML = total
        ? '<button class="btn btn--secondary btn--small" type="button" id="btn-reset-exp-filter">重置筛选</button>'
        : '<button class="btn btn--primary btn--small" type="button" data-view-target="compose">新建实验</button>';
      const rb = $("btn-reset-exp-filter");
      if (rb) rb.addEventListener("click", () => { state.filter = "all"; state.query = ""; ui.expSearch.value = ""; renderLedger(); });
    }
  }
  if (!total) ui.ledgerCount.textContent = "暂无实验记录";
  else if (empty) ui.ledgerCount.textContent = "0 / " + total + " 条";
  else {
    const to = Math.min(state.visibleLimit, filtered.length);
    ui.ledgerCount.textContent = "显示 1–" + to + " / " + filtered.length + " 条" + (filtered.length !== total ? "（筛选自 " + total + " 条）" : "");
  }
  const rem = filtered.length - state.visibleLimit;
  ui.btnShowMore.hidden = rem <= 0;
  if (rem > 0) ui.btnShowMore.textContent = "再显示 " + Math.min(PAGE_SIZE, rem) + " 条";
}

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
    (env.hint ? '<div class="error-hint">建议：' + esc(env.hint) + '</div>' : "") +
  '</div>';
}

function renderStageCard(stage, summary, maxVals, opts) {
  const options = opts || {};
  const st = String(stage.status || "UNKNOWN");
  const stUp = st.toUpperCase();
  const seqNo = stage.seq_no === null || stage.seq_no === undefined ? "—" : pad2(stage.seq_no);
  const metrics = stage.metrics && typeof stage.metrics === "object" ? stage.metrics : {};
  const engine = stage.engine || metrics.engine || summary.engine || "—";
  const profile = stage.profile || metrics.profile || summary.profile || "—";
  const gateVerdict = String(stage.gate_verdict || "").toUpperCase();
  const gateClass = stage.gate_verdict ? gateTone(stage.gate_verdict) : "";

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
    return '<div class="stage-metric"><dt>' + esc(label) + '</dt><dd>' + esc(formatStageMetric(key, val)) + '</dd>' + bar + '</div>';
  }).join("");

  const teleBits = [];
  if (metrics.hbm_peak_pct !== undefined && metrics.hbm_peak_pct !== null) teleBits.push("HBM 峰值 " + formatNumber(metrics.hbm_peak_pct, 1) + "%");
  if (metrics.ram_peak_pct !== undefined && metrics.ram_peak_pct !== null) teleBits.push("RAM 峰值 " + formatNumber(metrics.ram_peak_pct, 1) + "%");
  if (metrics.wall_sec !== undefined && metrics.wall_sec !== null) teleBits.push("耗时 " + formatDuration(metrics.wall_sec));

  const gateHtml = stage.gate_verdict
    ? '<span class="badge badge--' + gateClass + '">门禁 ' + esc(stage.gate_verdict) + '</span>' : "";
  const gateChecksHtml = typeof renderStageGateChecks === "function" ? renderStageGateChecks(metrics.gate_checks) : "";
  const bodyHtml =
    '<p class="stage-sub">' + esc(stage.node_id || "—") + ' · ' + esc(engine) + ' / ' + esc(profile) + (teleBits.length ? ' · ' + esc(teleBits.join(" · ")) : "") + '</p>' +
    gateChecksHtml +
    renderErrorCallout("阶段错误", stage.error) +
    '<dl class="stage-metric-grid">' + metricHtml + '</dl>';

  if (!options.collapsible) {
    return '<article class="stage-card" data-gate="' + esc(gateClass) + '">' +
      '<div class="stage-head">' +
        '<div>' +
          '<div class="stage-title-row"><span class="stage-seq">' + esc(seqNo) + '</span><h3 class="stage-title">' + esc(stage.stage_name || "未命名阶段") + '</h3></div>' +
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

  return '<details class="stage-card stage-disclosure" data-gate="' + esc(gateClass) + '"' + (autoOpen ? " open" : "") + '>' +
    '<summary class="stage-disclosure-summary">' +
      '<div class="stage-disclosure-main">' +
        '<span class="stage-seq">' + esc(seqNo) + '</span>' +
        '<strong class="stage-title" title="' + esc(stage.stage_name || "未命名阶段") + '">' + esc(stage.stage_name || "未命名阶段") + '</strong>' +
      '</div>' +
      (quickBits.length ? '<span class="stage-quick-metrics">' + esc(quickBits.join(" · ")) + '</span>' : "") +
      '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
    '</summary>' +
    '<div class="stage-disclosure-body">' + bodyHtml + '</div>' +
  '</details>';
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

function renderDetail(data) {
  lastDetailData = data;
  const exp = data.experiment || {};
  const plan = data.plan || {};
  const runs = Array.isArray(data.runs) ? data.runs : [];
  const latestRun = runs.length ? runs[runs.length - 1] : null;
  const summary = latestRun && latestRun.summary && typeof latestRun.summary === "object" ? latestRun.summary : {};
  const liveStages = Array.isArray(data.stages) ? data.stages : [];
  const stages = Array.isArray(summary.stages) && summary.stages.length ? summary.stages : liveStages;
  const liveSnap = data.live || null;
  const planStages = Array.isArray(plan.stages) ? plan.stages : [];
  const stageCount = planStages.length || stages.length;
  const expId = String(exp.experiment_id || "");
  const statusUp = String(exp.status || "").toUpperCase();
  const verdict = String(summary.overall_verdict || "").toUpperCase();

  state.activeDetailExpId = expId;
  state.activeDetailStatus = statusUp;
  ui.detailLive.hidden = !(statusUp === "RUNNING" || statusUp === "CONFIRMED");
  ui.detailStatusWrap.innerHTML = expBadge(exp.status);
  ui.detailVerdictWrap.innerHTML = verdict ? ('<span class="badge badge--' + gateTone(verdict) + '">总门禁 ' + esc(verdict) + '</span>') : "";
  ui.detailTitle.textContent = exp.name || expId || "实验运行详情";

  const firstPlanStage = planStages[0] || {};
  const serviceId = String(firstPlanStage.service_id || "");
  const svcObj = serviceId && typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items)
    ? SVC_STATE.items.find((s) => String(s.service_id) === serviceId) : null;
  const svcLabel = svcObj ? String(svcObj.display_name || svcObj.service_id) : serviceId;
  const uniqTargetNodes = Array.from(new Set(planStages.flatMap((s) => {
    const tns = Array.isArray(s.target_nodes) ? s.target_nodes : [];
    return tns.concat(s.node_id ? [s.node_id] : []);
  }).filter(Boolean)));

  const targetNodesInfo = typeof formatBoundedList === "function"
    ? formatBoundedList(uniqTargetNodes, { maxVisible: 3, sep: ", " })
    : { text: uniqTargetNodes.join(", ") || "—", fullText: uniqTargetNodes.join(", ") || "—" };
  const metaBits = [];
  if (expId) metaBits.push('<button class="detail-copy-id" type="button" data-copy-id="' + esc(expId) + '" title="点击复制实验 ID">' + iconSvg("ic-copy", "ui-icon--xs") + '<span>' + esc(expId) + '</span></button>');
  if (svcLabel) metaBits.push('<span title="推理服务 ' + esc(svcLabel) + '">推理服务 ' + esc(svcLabel) + '</span>');
  if (uniqTargetNodes.length > 1) metaBits.push('<span title="成员节点 ' + esc(targetNodesInfo.fullText) + '">成员节点 ' + esc(targetNodesInfo.text) + '</span>');
  metaBits.push('<span>创建 ' + esc(formatFullTime(exp.created_at)) + '</span>');
  metaBits.push('<span>计划 v' + esc(plan.plan_version === undefined ? "—" : plan.plan_version) + ' · ' + esc(stageCount) + ' 阶段</span>');
  metaBits.push('<span>创建人 ' + esc(exp.owner_name || actorLabel(exp.created_by)) + '</span>');
  ui.detailMeta.innerHTML = metaBits.join("");

  // Contextual Action Bar inside Drawer
  const controllable = typeof canControlExperiment === "function" ? canControlExperiment(exp) : true;
  const btns = [];
  if (statusUp === "DRAFT" && controllable) {
    btns.push('<button class="btn btn--primary btn--small" type="button" data-drawer-confirm="' + esc(expId) + '">' + iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">确认并启动</span></button>');
    btns.push('<button class="btn btn--ghost btn--small" type="button" data-drawer-abort="' + esc(expId) + '"><span class="btn-label">放弃草稿</span></button>');
  } else if ((statusUp === "RUNNING" || statusUp === "CONFIRMED") && controllable) {
    btns.push('<button class="btn btn--danger btn--small" type="button" data-drawer-abort="' + esc(expId) + '">' + iconSvg("ic-stop", "ui-icon--xs") + '<span class="btn-label">中止实验</span></button>');
  }
  btns.push('<button class="btn btn--secondary btn--small" type="button" data-drawer-clone="1">' + iconSvg("ic-clone", "ui-icon--xs") + '<span class="btn-label">复用配置新建</span></button>');
  if (latestRun) {
    btns.push('<button class="btn btn--secondary btn--small" type="button" data-drawer-export="' + esc(expId) + '">' + iconSvg("ic-download", "ui-icon--xs") + '<span class="btn-label">导出本实验快照</span></button>');
  }
  if (!controllable && (statusUp === "DRAFT" || statusUp === "RUNNING" || statusUp === "CONFIRMED")) {
    const ownerLabel = exp.owner_name || actorLabel(exp.created_by) || "创建人";
    btns.push('<span class="detail-readonly-note">仅创建人（' + esc(ownerLabel) + '）或管理员可启停</span>');
  }
  ui.detailActions.innerHTML = btns.join("");

  // Run Summary KPI Strip (or compact Plan Overview for DRAFT)
  if (latestRun && summary.total_requests !== undefined) {
    ui.detailKpis.hidden = false;
    const totalReq = Number(summary.total_requests) || 0;
    const okReq = summary.ok_count !== undefined ? Number(summary.ok_count) : 0;
    const okRate = totalReq > 0 ? ((okReq / totalReq) * 100).toFixed(1) + "%" : "—";
    const kpiItems = [
      {
        label: "TTFT P95",
        num: summary.ttft_p95_ms !== null && summary.ttft_p95_ms !== undefined ? formatNumber(summary.ttft_p95_ms, 1) : "—",
        unit: summary.ttft_p95_ms !== null && summary.ttft_p95_ms !== undefined ? "ms" : "",
        sub: "首字延迟",
        empty: summary.ttft_p95_ms === null || summary.ttft_p95_ms === undefined
      },
      {
        label: "TPOT P95",
        num: summary.tpot_p95_ms !== null && summary.tpot_p95_ms !== undefined ? formatNumber(summary.tpot_p95_ms, 1) : "—",
        unit: summary.tpot_p95_ms !== null && summary.tpot_p95_ms !== undefined ? "ms" : "",
        sub: "每字生成延迟",
        empty: summary.tpot_p95_ms === null || summary.tpot_p95_ms === undefined
      },
      {
        label: "聚合 TPS",
        num: summary.agg_output_tps !== null && summary.agg_output_tps !== undefined ? formatNumber(summary.agg_output_tps, 1) : "—",
        unit: summary.agg_output_tps !== null && summary.agg_output_tps !== undefined ? "tok/s" : "",
        sub: "总输出吞吐",
        empty: summary.agg_output_tps === null || summary.agg_output_tps === undefined
      },
      {
        label: "HBM 峰值",
        num: summary.hbm_peak_pct !== null && summary.hbm_peak_pct !== undefined ? formatNumber(summary.hbm_peak_pct, 1) : "—",
        unit: summary.hbm_peak_pct !== null && summary.hbm_peak_pct !== undefined ? "%" : "",
        sub: summary.hbm_peak_pct !== null && summary.hbm_peak_pct !== undefined ? "显存占用" : "未采集",
        empty: summary.hbm_peak_pct === null || summary.hbm_peak_pct === undefined
      },
      {
        label: "成功请求",
        num: okReq + " / " + summary.total_requests,
        unit: "",
        sub: totalReq > 0 ? ("成功率 " + okRate) : "无请求",
        empty: false
      },
      {
        label: "总耗时",
        num: formatDuration(summary.wall_sec),
        unit: "",
        sub: "端到端时长",
        empty: summary.wall_sec === null || summary.wall_sec === undefined
      }
    ];
    ui.detailKpis.innerHTML = kpiItems.map((it) =>
      '<div class="detail-kpi' + (it.empty ? " is-empty" : "") + '">' +
        '<span class="detail-kpi-label">' + esc(it.label) + '</span>' +
        '<strong><span class="kpi-num">' + esc(it.num) + '</span>' + (it.unit ? ('<small class="kpi-unit">' + esc(it.unit) + '</small>') : "") + '</strong>' +
        '<small class="kpi-sub">' + esc(it.sub) + '</small>' +
      '</div>'
    ).join("");
  } else if (!latestRun && planStages.length) {
    ui.detailKpis.hidden = false;
    ui.detailKpis.innerHTML = [
      ["计划阶段", planStages.length + " 个", "编排阶段数", planStages.length + " 个"],
      ["预计耗时", formatDuration(plan.estimated_duration_sec), "估算运行时长", formatDuration(plan.estimated_duration_sec)],
      ["目标节点", targetNodesInfo.text, "执行节点", targetNodesInfo.fullText]
    ].map(([k, v, sub, tip]) =>
      '<div class="detail-kpi"><span class="detail-kpi-label">' + esc(k) + '</span><strong title="' + esc(tip) + '"><span class="kpi-num">' + esc(v) + '</span></strong><small class="kpi-sub">' + esc(sub) + '</small></div>'
    ).join("");
  } else {
    ui.detailKpis.hidden = true;
  }

  const SEMANTIC_SCOPE_ZH = { generic: "通用推理接口", sglang: "SGLang 专有指标", vllm: "vLLM 专有指标", mindie: "MindIE 专有指标" };
  const TELEMETRY_LEVEL_ZH = { aggregate: "聚合遥测", mixed: "混合遥测", full: "逐卡完整遥测", none: "无硬件遥测" };
  let lineageBanner = "";
  if (summary.semantic_scope === "generic" || summary.telemetry_level === "aggregate" || summary.telemetry_level === "mixed" || (summary.unsupported_metrics && Object.keys(summary.unsupported_metrics).length)) {
    const rawScope = String(summary.semantic_scope || "generic");
    const rawLevel = String(summary.telemetry_level || "aggregate");
    const unsupKeys = summary.unsupported_metrics && typeof summary.unsupported_metrics === "object" ? Object.keys(summary.unsupported_metrics) : [];
    lineageBanner = '<div class="detail-lineage-bar" title="' + esc(rawScope + " / " + rawLevel) + '"><span>证据级别</span><strong>' +
      esc((SEMANTIC_SCOPE_ZH[rawScope] || rawScope) + " · " + (TELEMETRY_LEVEL_ZH[rawLevel] || rawLevel)) +
      (unsupKeys.length ? (" · 未采集指标 " + unsupKeys.length + " 项") : "") +
      '</strong></div>';
  }
  if (summary.ignore_acceptance_criteria || summary.acceptance_criteria_mode === "custom") {
    const critText = summary.ignore_acceptance_criteria
      ? (summary.acceptance_criteria_mode === "custom" ? "自定义阈值 · 已忽略（不中断后续阶段）" : "标准阈值 · 已忽略（不中断后续阶段）")
      : "已启用本次自定义验收阈值";
    lineageBanner += '<div class="detail-lineage-bar"><span>验收策略</span><strong' + (summary.ignore_acceptance_criteria ? ' style="color:var(--warn);"' : "") + '>' + esc(critText) + '</strong></div>';
  }
  ui.detailInsights.innerHTML = latestRun ? (lineageBanner + renderInsightsSection(summary.atomic_insights, latestRun, summary.error)) : "";

  if (ui.detailObserve && typeof renderLiveMissionControl === "function") {
    const insights = summary.atomic_insights && typeof summary.atomic_insights === "object" ? summary.atomic_insights : {};
    const obsParts = [];
    if (statusUp === "RUNNING" || statusUp === "CONFIRMED") {
      obsParts.push('<div data-live-mission-slot="1">' + renderLiveMissionControl(liveSnap, stages, planStages) + '</div>');
    }
    const chartFallback = { soakWindows: insights.soak_windows, stages };
    if (latestRun && latestRun.run_id) {
      obsParts.push('<div data-telemetry-slot="1">' + renderTelemetryCharts([], chartFallback) + '</div>');
    }
    if (typeof renderSoakDriftSection === "function") {
      const driftHtml = renderSoakDriftSection(insights.soak_windows, insights.soak_drift);
      if (driftHtml) obsParts.push(driftHtml);
    }
    ui.detailObserve.hidden = obsParts.length === 0;
    ui.detailObserve.innerHTML = obsParts.join("");
    if (latestRun && latestRun.run_id && typeof fetchAndRenderRunTelemetry === "function") {
      void fetchAndRenderRunTelemetry(latestRun.run_id, expId, ui.detailObserve, chartFallback);
    }
  }

  const blocks = [];
  if (summary.error) blocks.push(renderErrorCallout("运行失败", summary.error));
  if (stages.length) {
    const maxVals = {
      ttft: Math.max(0, ...stages.map((s) => Number(s.metrics && s.metrics.ttft_p95_ms) || 0)),
      tps: Math.max(0, ...stages.map((s) => Number(s.metrics && s.metrics.agg_output_tps) || 0))
    };
    const collapsible = stages.length > 2;
    if (collapsible) {
      const failCnt = stages.filter((s) => Boolean(s.error) || String(s.status || "").toUpperCase() === "FAILED" || String(s.gate_verdict || "").toUpperCase() === "FAIL").length;
      const warnCnt = stages.filter((s) => String(s.gate_verdict || "").toUpperCase() === "WARN").length;
      const runCnt = stages.filter((s) => String(s.status || "").toUpperCase() === "RUNNING").length;
      const passCnt = Math.max(0, stages.length - failCnt - warnCnt - runCnt);
      const bits = [
        "共 " + stages.length + " 个阶段",
        passCnt ? ("通过 " + passCnt) : "",
        warnCnt ? ("告警 " + warnCnt) : "",
        failCnt ? ("异常 " + failCnt) : "",
        runCnt ? ("运行中 " + runCnt) : ""
      ].filter(Boolean);
      blocks.push(
        '<div class="stage-toolbar">' +
          '<span class="stage-toolbar-summary">' + esc(bits.join(" · ")) + '</span>' +
          '<button class="btn btn--ghost btn--small" type="button" data-stages-toggle-all="1">全部展开</button>' +
        '</div>'
      );
    }
    stages.forEach((st) => blocks.push(renderStageCard(st, summary, maxVals, { collapsible })));
  } else if (!latestRun && planStages.length) {
    const planGroups = groupBlueprintStages(planStages, blueprintAtomMap());
    const planOpts = { editable: false, includeNode: true, seenAtoms: new Set() };
    const maxGroups = 8;
    const headGroups = planGroups.slice(0, maxGroups);
    const restGroups = planGroups.slice(maxGroups);
    const headPlan = renderBlueprintGroupItems(headGroups, planOpts);
    const restStages = restGroups.reduce((sum, g) => sum + g.entries.length, 0);
    const restPlanHtml = restGroups.length
      ? '<details class="ui-disclosure-more"><summary>展开其余 ' + esc(restGroups.length) + ' 个案例（' + esc(restStages) + ' 个阶段，共 ' + esc(planStages.length) + ' 个阶段）</summary><ol class="blueprint-list blueprint-list--nested">' + renderBlueprintGroupItems(restGroups, planOpts) + '</ol></details>'
      : "";
    const planTitle = planGroups.length < planStages.length
      ? '待执行计划（' + planGroups.length + ' 个案例 · ' + planStages.length + ' 个阶段）'
      : '待执行计划（' + planStages.length + ' 个阶段）';
    blocks.push('<div class="panel"><h3 class="stage-title" style="margin-bottom:8px;">' + esc(planTitle) + '</h3><ol class="blueprint-list">' + headPlan + '</ol>' + restPlanHtml + '</div>');
  } else if (!latestRun) {
    blocks.push('<p class="empty-note">该实验尚未运行。</p>');
  } else if (!summary.error) {
    blocks.push('<p class="empty-note">本次运行暂未返回阶段结果。</p>');
  }
  ui.detailStages.innerHTML = blocks.join("");
}

async function loadExperimentDetail(expId, options) {
  if (!expId) return;
  const silent = Boolean(options && options.silent);
  const seq = ++detailSeq;
  if (!silent) {
    ui.detailExportStatus.hidden = true;
    ui.detailExportStatus.textContent = "";
    if (!ui.detailPanel.open) ui.detailPanel.showModal();
    ui.detailPanel.setAttribute("aria-busy", "true");
    ui.detailTitle.textContent = "正在读取实验详情…";
    ui.detailMeta.textContent = String(expId);
    ui.detailActions.innerHTML = "";
    ui.detailKpis.hidden = true;
    if (ui.detailObserve) { ui.detailObserve.hidden = true; ui.detailObserve.innerHTML = ""; }
    ui.detailInsights.innerHTML = "";
    ui.detailStages.innerHTML = '<p class="empty-note">正在读取计划与运行结果…</p>';
  }
  try {
    const data = await fetchJson("/v1/experiments/" + encodeURIComponent(expId));
    if (seq !== detailSeq || !ui.detailPanel.open) return;
    renderDetail(data);
    state.flow.detailViewed = true;
  } catch (err) {
    if (seq !== detailSeq || silent) return;
    ui.detailTitle.textContent = "实验详情加载失败";
    ui.detailStages.innerHTML = renderErrorCallout("加载失败", friendlyError(err));
    showToast("实验详情加载失败：" + friendlyError(err), "error");
  } finally {
    if (seq === detailSeq) ui.detailPanel.removeAttribute("aria-busy");
  }
}

async function openActionDialog(kind, expId) {
  if (!expId || (kind !== "confirm" && kind !== "abort") || ui.actionDialog.open || actionBusy) return;
  const seq = ++actionSeq;
  let data;
  try {
    data = await fetchJson("/v1/experiments/" + encodeURIComponent(expId));
  } catch (err) {
    if (seq === actionSeq) showToast("读取实验状态失败：" + friendlyError(err), "error");
    return;
  }
  if (seq !== actionSeq || actionBusy || ui.actionDialog.open) return;
  const exp = data.experiment || {};
  const plan = data.plan || {};
  const current = String(exp.status || "").toUpperCase();
  if (kind === "confirm" && current !== "DRAFT") {
    showToast("实验当前状态为「" + expStatusLabel(current) + "」，无法重复确认。", "error");
    await refreshAll();
    return;
  }
  if (kind === "abort" && current !== "DRAFT" && current !== "CONFIRMED" && current !== "RUNNING") {
    showToast("实验当前状态为「" + expStatusLabel(current) + "」，无需中止。", "error");
    await refreshAll();
    return;
  }
  const isConfirm = kind === "confirm";
  const droppingDraft = kind === "abort" && current === "DRAFT";
  const stages = Array.isArray(plan.stages) ? plan.stages : [];
  const uniq = (arr) => Array.from(new Set(arr.filter(Boolean))).join("、");
  ui.actionKicker.textContent = isConfirm ? "待确认操作 · 启动实验" : (droppingDraft ? "确认操作 · 放弃草稿" : "危险操作 · 中止实验");
  ui.actionKicker.className = isConfirm ? "dialog-kicker" : "dialog-kicker dialog-kicker--danger";
  ui.actionDialog.dataset.tone = isConfirm ? "accent" : "danger";
  const headIcon = $("action-head-icon");
  if (headIcon) headIcon.setAttribute("href", isConfirm ? "#ic-play" : "#ic-alert");
  ui.actionTitle.textContent = isConfirm ? "确认启动这个实验？" : (droppingDraft ? "放弃这个实验草稿？" : "确认中止这个实验？");
  ui.actionCopy.textContent = isConfirm
    ? "确认后节点将按计划阶段执行压测；启动前不产生任何流量。"
    : (droppingDraft
      ? "放弃后仅释放规划占用，不会启动任何压测，也不会向节点发送流量。"
      : "中止会请求节点停止后续阶段，已产出的阶段指标会保留在记录中。");
  const allTargetNodes = stages.flatMap((s) => (Array.isArray(s.target_nodes) ? s.target_nodes : []).concat(s.node_id ? [s.node_id] : []));
  const dlgSvcId = stages[0] && stages[0].service_id ? String(stages[0].service_id) : "";
  const dlgSvcObj = dlgSvcId && typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items)
    ? SVC_STATE.items.find((s) => String(s.service_id) === dlgSvcId) : null;
  const firstExtra = stages[0] && stages[0].extra_params && typeof stages[0].extra_params === "object" ? stages[0].extra_params : {};
  const epPol = firstExtra.execution_policy && typeof firstExtra.execution_policy === "object" ? firstExtra.execution_policy : {};
  const epCrit = firstExtra.acceptance_criteria && typeof firstExtra.acceptance_criteria === "object" ? firstExtra.acceptance_criteria : {};
  const critKeys = Object.keys(epCrit);
  const ignoreCrit = Boolean(epPol.ignore_acceptance_criteria);
  const policyBits = [];
  if (epPol.failure_policy === "continue_on_failure") policyBits.push("跳过失败继续");
  if (epPol.max_stage_retries !== undefined && Number(epPol.max_stage_retries) !== 2) policyBits.push("阶段重试 " + epPol.max_stage_retries + " 次");
  if (epPol.hbm_abort_pct !== undefined && Number(epPol.hbm_abort_pct) !== 95) policyBits.push("HBM 熔断 " + epPol.hbm_abort_pct + "%");
  if (epPol.worker_processes !== undefined && Number(epPol.worker_processes) > 1) policyBits.push(epPol.worker_processes + " 进程发压");
  const criteriaSummary = ignoreCrit
    ? (critKeys.length ? ("自定义 " + critKeys.length + " 项 · 已忽略（不中断后续阶段）") : "已忽略验收（不达标不中断后续阶段）")
    : (critKeys.length ? ("自定义 " + critKeys.length + " 项阈值") : "标准验收");
  const facts = [
    ["实验", exp.name || expId],
    ["实验 ID", exp.experiment_id || expId],
    ...(dlgSvcId ? [["逻辑服务", dlgSvcObj ? String(dlgSvcObj.display_name || dlgSvcObj.service_id) : dlgSvcId]] : []),
    ["阶段数", stages.length ? stages.length + " 个" : "—"],
    ["目标节点", uniq(allTargetNodes) || (dlgSvcId ? "外部网关（免锁）" : "—")],
    ["模型", uniq(stages.map((s) => s.model)) || "—"],
    ["预计时长", formatDuration(plan.estimated_duration_sec)],
    ...(isConfirm && policyBits.length ? [["保障策略", policyBits.join(" · "), epPol.failure_policy === "continue_on_failure"]] : []),
    ...(isConfirm ? [["验收标准", criteriaSummary, ignoreCrit]] : []),
    ["资源版本", "v" + (exp.resource_version !== undefined ? exp.resource_version : "—")]
  ];
  ui.actionFacts.innerHTML = facts.map(([k, v, warn]) => '<dt>' + esc(k) + '</dt><dd' + (warn ? ' class="is-warn"' : "") + ' title="' + esc(v) + '">' + esc(v) + '</dd>').join("");
  ui.actionError.hidden = true;
  ui.btnActionSubmit.className = isConfirm ? "btn btn--primary btn--small" : "btn btn--danger btn--small";
  ui.btnActionSubmit.textContent = isConfirm ? "确认并启动" : (droppingDraft ? "确认放弃" : "确认中止");
  ui.btnActionCancel.textContent = isConfirm ? "先不启动" : (droppingDraft ? "保留草稿" : "保留运行");
  ui.btnActionSubmit.disabled = false;
  ui.btnActionCancel.disabled = false;
  actionContext = { kind, expId: exp.experiment_id || expId, version: String(exp.resource_version || "1"), idempotencyKey: "ui_" + expId + "_" + Date.now(), name: exp.name || expId, droppingDraft };
  ui.actionDialog.showModal();
  if (isConfirm) ui.btnActionSubmit.focus();
  else ui.btnActionCancel.focus();
}

async function runActionTrigger(btn, kind, expId) {
  if (!btn || btn.disabled) return;
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "读取中…";
  try { await openActionDialog(kind, expId); } finally {
    if (btn.isConnected) { btn.disabled = false; btn.textContent = orig; }
  }
}

async function submitAction() {
  if (!actionContext || actionBusy) return;
  const ctx = actionContext;
  actionBusy = true;
  ui.btnActionSubmit.disabled = true;
  ui.btnActionCancel.disabled = true;
  ui.btnActionSubmit.textContent = ctx.kind === "confirm" ? "正在启动…" : (ctx.droppingDraft ? "正在放弃…" : "正在中止…");
  ui.actionError.hidden = true;
  try {
    if (ctx.kind === "confirm") {
      await fetchJson("/v1/experiments/" + encodeURIComponent(ctx.expId) + "/confirm", {
        method: "POST",
        headers: { "If-Match": ctx.version, "Idempotency-Key": ctx.idempotencyKey, "X-Actor": "human" }
      });
      state.flow.draftCreated = true;
      state.flow.confirmed = true;
      if (ui.draftCallout) ui.draftCallout.hidden = true;
      showToast("已确认启动：" + ctx.name, "ok");
    } else {
      await fetchJson("/v1/experiments/" + encodeURIComponent(ctx.expId) + "/abort", {
        method: "POST", headers: { "X-Actor": "human" }
      });
      showToast((ctx.droppingDraft ? "已放弃：" : "已中止：") + ctx.name, "ok");
    }
    actionBusy = false;
    await closeDialogSmooth(ui.actionDialog);
    if (ctx.kind === "confirm") { state.filter = "running"; setView("runs"); }
    await refreshAll();
    if (ui.detailPanel.open && state.activeDetailExpId === ctx.expId) void loadExperimentDetail(ctx.expId, { silent: true });
  } catch (err) {
    actionBusy = false;
    const msg = friendlyError(err);
    ui.actionError.textContent = "操作失败：" + msg;
    ui.actionError.hidden = false;
    ui.btnActionSubmit.disabled = false;
    ui.btnActionCancel.disabled = false;
    ui.btnActionSubmit.textContent = ctx.kind === "confirm" ? "确认并启动" : (ctx.droppingDraft ? "确认放弃" : "确认中止");
    showToast("操作失败：" + msg, "error");
  }
}

async function downloadExport(exportId, filename, btn) {
  if (btn) { btn.disabled = true; btn.textContent = "下载中…"; }
  try {
    const resp = await fetch("/v1/exports/" + encodeURIComponent(exportId) + "/download", { headers: authHeaders() });
    if (!resp.ok) throw new Error("下载失败（HTTP " + resp.status + "）");
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = filename || "inferbench-export.tar.gz";
    document.body.appendChild(a); a.click(); a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    showToast("已开始下载：" + a.download, "ok");
  } catch (err) {
    showToast("下载失败：" + friendlyError(err), "error");
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = "下载快照包"; }
  }
}

async function handleExport(expIds, targetEl, triggerBtn) {
  const statusEl = targetEl || ui.exportStatus;
  if (triggerBtn) { triggerBtn.disabled = true; triggerBtn.textContent = "生成中…"; }
  if (statusEl) { statusEl.hidden = false; setFeedback(statusEl, "正在生成脱敏快照包…", null); }
  try {
    const payload = { include_handback_compat: true };
    if (Array.isArray(expIds) && expIds.length) payload.experiment_ids = expIds;
    const res = await fetchJson("/v1/exports", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload)
    });
    if (!res || !res.export_id) throw new Error("控制面未返回导出标识。");
    state.flow.exported = true;
    const fname = res.filename || res.export_id;
    statusEl.classList.remove("is-error");
    statusEl.classList.add("is-ok");
    statusEl.innerHTML = '快照已生成：<code>' + esc(fname) + '</code> <button class="btn btn--primary btn--small" type="button" data-dl-id="' + esc(res.export_id) + '" data-dl-name="' + esc(fname) + '">下载快照包</button>';
    const dlBtn = statusEl.querySelector("[data-dl-id]");
    if (dlBtn) dlBtn.addEventListener("click", () => { void downloadExport(res.export_id, fname, dlBtn); });
    showToast("快照包已生成，可下载保存。", "ok");
  } catch (err) {
    setFeedback(statusEl, "导出失败：" + friendlyError(err), "error");
    showToast("导出失败：" + friendlyError(err), "error");
  } finally {
    if (triggerBtn && triggerBtn.isConnected) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = (expIds && expIds.length) ? "导出本实验快照" : "导出快照";
    }
  }
}

function wireRunsEvents() {
  initRunsUi();
  bindDialogLightDismiss(ui.detailPanel, () => true);
  bindDialogLightDismiss(ui.actionDialog, () => !actionBusy);
  ui.expSearch.addEventListener("input", () => { state.query = ui.expSearch.value.trim(); state.visibleLimit = PAGE_SIZE; renderLedger(); });
  ui.expFilters.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("button[data-exp-filter]") : null;
    if (!btn) return;
    state.filter = btn.getAttribute("data-exp-filter") || "all";
    state.visibleLimit = PAGE_SIZE;
    renderLedger();
  });
  document.querySelectorAll("button[data-sort-by]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const col = btn.getAttribute("data-sort-by");
      if (state.sortBy === col) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      else { state.sortBy = col; state.sortDir = col === "created_at" ? "desc" : "asc"; }
      renderLedger();
    });
  });
  ui.btnShowMore.addEventListener("click", () => { state.visibleLimit += PAGE_SIZE; renderLedger(); });
  ui.btnExportAll.addEventListener("click", () => { void handleExport(null, ui.exportStatus, ui.btnExportAll); });
  ui.expsTbody.addEventListener("click", async (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const cBtn = el.closest("[data-confirm]");
    if (cBtn) { await runActionTrigger(cBtn, "confirm", cBtn.getAttribute("data-confirm")); return; }
    const aBtn = el.closest("[data-abort]");
    if (aBtn) { await runActionTrigger(aBtn, "abort", aBtn.getAttribute("data-abort")); return; }
    const clBtn = el.closest("[data-clone]");
    if (clBtn) {
      const id = clBtn.getAttribute("data-clone");
      try { cloneExperimentToCompose(await fetchJson("/v1/experiments/" + encodeURIComponent(id))); }
      catch (e) { showToast("复用配置失败：" + friendlyError(e), "error"); }
      return;
    }
    const dBtn = el.closest("[data-detail]");
    if (dBtn) { void loadExperimentDetail(dBtn.getAttribute("data-detail")); return; }
    const row = el.closest("tr[data-row-detail]");
    if (row) void loadExperimentDetail(row.getAttribute("data-row-detail"));
  });
  ui.btnCloseDetail.addEventListener("click", () => { void closeDialogSmooth(ui.detailPanel); });
  ui.detailPanel.addEventListener("close", () => { detailSeq += 1; state.activeDetailExpId = ""; state.activeDetailStatus = ""; ui.detailPanel.removeAttribute("aria-busy"); });
  ui.detailMeta.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-copy-id]") : null;
    if (btn) copyTextWithToast(btn.getAttribute("data-copy-id"), "实验 ID");
  });
  ui.detailActions.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const c = el.closest("[data-drawer-confirm]");
    if (c) { void runActionTrigger(c, "confirm", c.getAttribute("data-drawer-confirm")); return; }
    const a = el.closest("[data-drawer-abort]");
    if (a) { void runActionTrigger(a, "abort", a.getAttribute("data-drawer-abort")); return; }
    const cl = el.closest("[data-drawer-clone]");
    if (cl && lastDetailData) { cloneExperimentToCompose(lastDetailData); return; }
    const ex = el.closest("[data-drawer-export]");
    if (ex) void handleExport([ex.getAttribute("data-drawer-export")], ui.detailExportStatus, ex);
  });
  ui.detailStages.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-stages-toggle-all]") : null;
    if (!btn) return;
    const nodes = Array.from(ui.detailStages.querySelectorAll("details.stage-disclosure"));
    if (!nodes.length) return;
    const allOpen = nodes.every((d) => d.open);
    nodes.forEach((d) => { d.open = !allOpen; });
    btn.textContent = allOpen ? "全部展开" : "全部收起";
  });
  ui.btnActionCancel.addEventListener("click", () => { if (!actionBusy) void closeDialogSmooth(ui.actionDialog); });
  ui.btnActionSubmit.addEventListener("click", () => { void submitAction(); });
  ui.actionDialog.addEventListener("close", () => { if (!actionBusy) { actionSeq += 1; actionContext = null; ui.actionError.hidden = true; } });
}
