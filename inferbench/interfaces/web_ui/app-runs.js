"use strict";
// Experiment ledger (sortable/filterable), actionable detail drawer, confirm/abort and scoped export.

let lastDetailData = null;
let detailObserveMountKey = "";

function initRunsUi() {
  ui.expSearch = $("exp-search");
  ui.expFilters = $("exp-filters");
  ui.expOriginFilters = $("exp-origin-filters");
  ui.exportStatus = $("export-status");
  ui.btnImportSnapshot = $("btn-import-snapshot");
  ui.snapshotImportFile = $("snapshot-import-file");
  ui.btnExportAll = $("btn-export-all");
  ui.expsTbody = $("exps-tbody");
  ui.ledgerTable = document.querySelector(".ledger-table");
  ui.expEmpty = $("exp-empty");
  ui.ledgerCount = $("ledger-count");
  ui.btnShowMore = $("btn-show-more");
  ui.detailPanel = $("exp-detail-panel");
  ui.detailStatusWrap = $("exp-detail-status-wrap");
  ui.detailOriginWrap = $("exp-detail-origin-wrap");
  ui.detailVerdictWrap = $("exp-detail-verdict-wrap");
  ui.detailLive = $("exp-detail-live");
  ui.detailTitle = $("exp-detail-title");
  ui.detailMeta = $("exp-detail-meta");
  ui.detailActions = $("exp-detail-actions");
  ui.detailExportStatus = $("exp-detail-export-status");
  ui.detailObserve = $("exp-detail-observe");
  ui.detailKpis = $("exp-detail-kpis");
  ui.detailInsights = $("exp-detail-insights");
  ui.detailEnv = $("exp-detail-env");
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

function countExperimentOrigins() {
  let local = 0, imported = 0;
  for (const exp of state.experiments) {
    if (typeof isImportedExperiment === "function" && isImportedExperiment(exp)) imported += 1;
    else local += 1;
  }
  return { all: state.experiments.length, local, imported };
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

function experimentMatchesLedgerFilter(exp) {
  const originFilter = state.originFilter || "all";
  const imported = typeof isImportedExperiment === "function" && isImportedExperiment(exp);
  if ((originFilter === "local" && imported) || (originFilter === "imported" && !imported)) return false;
  const status = String(exp.status || "").toUpperCase();
  if (state.filter === "draft" && status !== "DRAFT") return false;
  if (state.filter === "running" && status !== "CONFIRMED" && status !== "RUNNING") return false;
  if (state.filter === "completed" && status !== "COMPLETED") return false;
  if (state.filter === "failed" && status !== "FAILED") return false;
  if (state.filter === "aborted" && status !== "ABORTED") return false;
  const needle = String(state.query || "").toLowerCase();
  if (needle) {
    const hay = (String(exp.name || "") + " " + String(exp.experiment_id || "")).toLowerCase();
    if (!hay.includes(needle)) return false;
  }
  return true;
}

function liveExperimentNoteText(liveEv) {
  if (!liveEv || !liveEv.stage_name) return "";
  return String(liveEv.stage_name) + (liveEv.current_tps ? (" · " + formatNumber(liveEv.current_tps, 1) + " tok/s") : "");
}

function renderExperimentRowHtml(exp) {
  const expId = String(exp.experiment_id || "");
  const name = String(exp.name || "未命名实验");
  const status = String(exp.status || "UNKNOWN");
  const up = status.toUpperCase();
  const imported = typeof isImportedExperiment === "function" && isImportedExperiment(exp);
  const controllable = !imported && (typeof canControlExperiment === "function" ? canControlExperiment(exp) : true);
  const actions = [];
  if (up === "DRAFT" && controllable) {
    actions.push('<button class="btn btn--accent btn--small" type="button" data-confirm="' + esc(expId) + '">确认启动</button>');
    actions.push('<button class="btn btn--ghost btn--small" type="button" data-abort="' + esc(expId) + '">放弃</button>');
  } else if ((up === "CONFIRMED" || up === "RUNNING") && controllable) {
    actions.push('<button class="btn btn--danger-ghost btn--small" type="button" data-abort="' + esc(expId) + '">中止</button>');
  } else if (imported || (up !== "DRAFT" && up !== "CONFIRMED" && up !== "RUNNING")) {
    actions.push('<button class="btn btn--ghost btn--small" type="button" data-clone="' + esc(expId) + '">复用</button>');
  }
  actions.push('<button class="btn btn--secondary btn--small" type="button" data-detail="' + esc(expId) + '">详情</button>');
  const liveEv = !imported && (up === "RUNNING" || up === "CONFIRMED") && typeof getLiveExperimentSummary === "function" ? getLiveExperimentSummary(expId) : null;
  const liveNoteText = liveExperimentNoteText(liveEv);
  const liveNote = liveNoteText ? ('<span class="exp-live-note">' + esc(liveNoteText) + '</span>') : "";
  const originTag = typeof originBadgeHtml === "function" ? originBadgeHtml(exp) : "";
  const checked = (state.selectedExpIds instanceof Set && state.selectedExpIds.has(expId)) ? " checked" : "";
  return '<tr data-experiment-id="' + esc(expId) + '" data-status="' + esc(status) + '" data-origin="' + (imported ? "imported" : "local") + '" data-row-detail="' + esc(expId) + '">' +
    '<td class="col-select"><label class="ledger-select-hit"><input type="checkbox" class="ledger-select-cb" data-select-exp="' + esc(expId) + '" aria-label="选择实验 ' + esc(name) + '"' + checked + ' /></label></td>' +
    '<td><div class="exp-main"><span class="exp-name-row"><span class="exp-name">' + esc(name) + '</span>' + originTag + '</span>' +
      '<span class="exp-id"><code>' + esc(expId) + '</code><span>v' + esc(exp.resource_version) + '</span>' + (exp.owner_name ? '<span>' + esc(exp.owner_name) + '</span>' : (exp.created_by ? '<span>' + esc(actorLabel(exp.created_by)) + '</span>' : "")) + (Array.isArray(exp.target_nodes) && exp.target_nodes.length ? '<span>目标 ' + esc(exp.target_nodes.join(",")) + '</span>' : "") + liveNote + '</span></div></td>' +
    '<td>' + expBadge(status) + '</td>' +
    '<td class="exp-time" title="' + esc(formatFullTime(exp.created_at)) + '">' + esc(formatDateTime(exp.created_at)) + '</td>' +
    '<td><div class="exp-actions">' + actions.join("") + '</div></td>' +
  '</tr>';
}

function findLedgerRow(expId) {
  if (!ui.expsTbody || typeof ui.expsTbody.querySelectorAll !== "function") return null;
  const rows = ui.expsTbody.querySelectorAll("tr[data-experiment-id]");
  for (let i = 0; i < rows.length; i += 1) {
    if (String(rows[i].getAttribute("data-experiment-id") || "") === String(expId)) return rows[i];
  }
  return null;
}

// Coalesced live progress: patch only the matching row progress summary, never
// rebuild <tbody>. Unchanged rows and their controls stay untouched.
function patchLedgerLiveNote(expId) {
  const key = String(expId || "");
  const row = findLedgerRow(key);
  if (!row) return false;
  const exp = state.experiments.find((e) => String(e.experiment_id) === key) || {};
  const up = String(exp.status || row.getAttribute("data-status") || "").toUpperCase();
  const liveEv = (up === "RUNNING" || up === "CONFIRMED") && typeof getLiveExperimentSummary === "function" ? getLiveExperimentSummary(key) : null;
  const text = liveExperimentNoteText(liveEv);
  const note = row.querySelector(".exp-live-note");
  if (!text) {
    if (note && typeof note.remove === "function") note.remove();
    else if (note && note.parentNode) note.parentNode.removeChild(note);
    return true;
  }
  if (note) {
    if (note.textContent !== text) note.textContent = text;
    return true;
  }
  const host = row.querySelector(".exp-id");
  if (!host || typeof document === "undefined" || !document.createElement) return false;
  const span = document.createElement("span");
  span.className = "exp-live-note";
  span.textContent = text;
  host.appendChild(span);
  return true;
}

function patchLedgerExperimentRow(expId) {
  const key = String(expId || "");
  const exp = state.experiments.find((e) => String(e.experiment_id) === key);
  if (!exp) return false;
  const row = findLedgerRow(key);
  if (!row) { renderLedger(); return false; }
  if (String(row.getAttribute("data-status") || "") !== String(exp.status || "UNKNOWN") || !experimentMatchesLedgerFilter(exp)) {
    renderLedger();
    return false;
  }
  const html = renderExperimentRowHtml(exp);
  if (typeof morphDomElementFromHtml === "function") morphDomElementFromHtml(row, html);
  else row.outerHTML = html;
  return true;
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
  if (ui.expOriginFilters) {
    const oCounts = countExperimentOrigins(), activeOrigin = state.originFilter || "all";
    ui.expOriginFilters.querySelectorAll("button[data-origin-filter]").forEach((btn) => {
      const key = btn.getAttribute("data-origin-filter");
      const cSpan = btn.querySelector("[data-origin-count]");
      if (cSpan) cSpan.textContent = String(oCounts[key] === undefined ? 0 : oCounts[key]);
      btn.setAttribute("aria-pressed", key === activeOrigin ? "true" : "false");
    });
  }
  syncSortHeaders();

  const filtered = sortExperiments(state.experiments).filter(experimentMatchesLedgerFilter);
  const visible = filtered.slice(0, state.visibleLimit);
  ui.expsTbody.innerHTML = visible.map(renderExperimentRowHtml).join("");
  if (typeof syncLedgerSelectionUi === "function") syncLedgerSelectionUi();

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
        : '<button class="btn btn--primary btn--small" type="button" data-view-target="compose">新建实验</button><button class="btn btn--secondary btn--small" type="button" id="btn-empty-import-snapshot">导入快照</button>';
      const rb = $("btn-reset-exp-filter");
      if (rb) rb.addEventListener("click", () => { state.filter = "all"; state.originFilter = "all"; state.query = ""; ui.expSearch.value = ""; renderLedger(); });
      const ib = $("btn-empty-import-snapshot");
      if (ib && ui.snapshotImportFile) ib.addEventListener("click", () => { ui.snapshotImportFile.click(); });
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

function findPlanStage(stage, planStages) {
  const list = Array.isArray(planStages) ? planStages : [];
  const seq = stage && stage.seq_no;
  if (seq !== null && seq !== undefined && seq !== "") {
    const bySeq = list.find((p) => p && p.seq_no !== null && p.seq_no !== undefined && String(p.seq_no) === String(seq));
    if (bySeq) return bySeq;
  }
  const name = stage && stage.stage_name !== undefined ? String(stage.stage_name || "") : "";
  if (!name) return null;
  return list.find((p) => p && String(p.stage_name || "") === name) || null;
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

  const imported = typeof isImportedExperiment === "function" && isImportedExperiment(exp);
  state.activeDetailExpId = expId;
  state.activeDetailStatus = statusUp;
  ui.detailLive.hidden = imported || !(statusUp === "RUNNING" || statusUp === "CONFIRMED");
  renderDetailSlot(ui.detailStatusWrap, expBadge(exp.status));
  if (ui.detailOriginWrap) renderDetailSlot(ui.detailOriginWrap, typeof originBadgeHtml === "function" ? originBadgeHtml(exp) : "");
  renderDetailSlot(ui.detailVerdictWrap, verdict ? ('<span class="badge badge--' + gateTone(verdict) + '">总门禁 ' + esc(verdict) + '</span>') : "");
  const detailTitleText = exp.name || expId || "实验运行详情";
  if (ui.detailTitle.textContent !== detailTitleText) ui.detailTitle.textContent = detailTitleText;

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
  if (imported && typeof formatImportProvenance === "function") {
    const prov = formatImportProvenance(exp);
    if (prov) metaBits.push('<span class="detail-origin-provenance">' + esc(prov) + '</span>');
  }
  renderDetailSlot(ui.detailMeta, metaBits.join(""));

  // Contextual Action Bar inside Drawer
  const controllable = !imported && (typeof canControlExperiment === "function" ? canControlExperiment(exp) : true);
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
  if (imported) {
    btns.push('<span class="detail-readonly-note">外部导入快照（离线只读分析，不可在本机直接启动）</span>');
  } else if (!controllable && (statusUp === "DRAFT" || statusUp === "RUNNING" || statusUp === "CONFIRMED")) {
    const ownerLabel = exp.owner_name || actorLabel(exp.created_by) || "创建人";
    btns.push('<span class="detail-readonly-note">仅创建人（' + esc(ownerLabel) + '）或管理员可启停</span>');
  }
  renderDetailSlot(ui.detailActions, btns.join(""));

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
    renderDetailSlot(ui.detailKpis, kpiItems.map((it) =>
      '<div class="detail-kpi' + (it.empty ? " is-empty" : "") + '">' +
        '<span class="detail-kpi-label">' + esc(it.label) + '</span>' +
        '<strong><span class="kpi-num">' + esc(it.num) + '</span>' + (it.unit ? ('<small class="kpi-unit">' + esc(it.unit) + '</small>') : "") + '</strong>' +
        '<small class="kpi-sub">' + esc(it.sub) + '</small>' +
      '</div>'
    ).join(""));
  } else if (!latestRun && planStages.length) {
    ui.detailKpis.hidden = false;
    renderDetailSlot(ui.detailKpis, [
      ["计划阶段", planStages.length + " 个", "编排阶段数", planStages.length + " 个"],
      ["预计耗时", formatDuration(plan.estimated_duration_sec), "估算运行时长", formatDuration(plan.estimated_duration_sec)],
      ["目标节点", targetNodesInfo.text, "执行节点", targetNodesInfo.fullText]
    ].map(([k, v, sub, tip]) =>
      '<div class="detail-kpi"><span class="detail-kpi-label">' + esc(k) + '</span><strong title="' + esc(tip) + '"><span class="kpi-num">' + esc(v) + '</span></strong><small class="kpi-sub">' + esc(sub) + '</small></div>'
    ).join(""));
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
  renderDetailSlot(ui.detailInsights, latestRun ? (lineageBanner + renderInsightsSection(summary.atomic_insights, latestRun, summary.error)) : "");
  if (ui.detailEnv) {
    const linkedHtml = typeof renderLinkedOfflineMirrorBar === "function" ? renderLinkedOfflineMirrorBar(exp) : "";
    const envHtml = (typeof renderEnvironmentSnapshotPanel === "function" ? renderEnvironmentSnapshotPanel(data.environment_snapshot) : "") || "";
    const combinedEnv = linkedHtml + envHtml;
    ui.detailEnv.hidden = !combinedEnv;
    renderDetailSlot(ui.detailEnv, combinedEnv);
  }

  if (typeof renderDetailObserve === "function") renderDetailObserve(expId, statusUp, latestRun, summary, stages, planStages, liveSnap);

  const summaryErrorHtml = summary.error ? renderErrorCallout("运行失败", summary.error) : "";
  let stageCards = [];
  let stageToolbarSummary = "";
  let fallbackStagesHtml = "";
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
      stageToolbarSummary = bits.join(" · ");
    }
    stageCards = stages.map((st, idx) => {
      const key = detailStageKey(st, idx);
      return { key, html: renderStageCard(st, findPlanStage(st, planStages), maxVals, { collapsible, key }) };
    });
  } else {
    const fallbackBlocks = summaryErrorHtml ? [summaryErrorHtml] : [];
    if (!latestRun && planStages.length) {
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
      fallbackBlocks.push('<div class="panel"><h3 class="stage-title" style="margin-bottom:8px;">' + esc(planTitle) + '</h3><ol class="blueprint-list">' + headPlan + '</ol>' + restPlanHtml + '</div>');
    } else if (!latestRun) {
      fallbackBlocks.push('<p class="empty-note">该实验尚未运行。</p>');
    } else if (!summary.error) {
      fallbackBlocks.push('<p class="empty-note">本次运行暂未返回阶段结果。</p>');
    }
    fallbackStagesHtml = fallbackBlocks.join("");
  }
  if (typeof patchDetailStages === "function") {
    patchDetailStages(ui.detailStages, stageCards.length
      ? { expId, cards: stageCards, toolbarSummary: stageToolbarSummary, summaryErrorHtml }
      : { expId, cards: [], fallbackHtml: fallbackStagesHtml });
  } else {
    const toolbarHtml = stageToolbarSummary
      ? '<div class="stage-toolbar"><span class="stage-toolbar-summary">' + esc(stageToolbarSummary) + '</span><button class="btn btn--ghost btn--small" type="button" data-stages-toggle-all="1">全部展开</button></div>'
      : "";
    const legacyHtml = stageCards.length
      ? summaryErrorHtml + toolbarHtml + stageCards.map((card) => card.html).join("")
      : fallbackStagesHtml;
    if (ui.detailStages.__ibHtml !== legacyHtml) { ui.detailStages.innerHTML = legacyHtml; ui.detailStages.__ibHtml = legacyHtml; }
  }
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
    detailObserveMountKey = "";
    if (ui.detailOriginWrap) { ui.detailOriginWrap.innerHTML = ""; ui.detailOriginWrap.__ibMorphHtml = ""; }
    ui.detailInsights.innerHTML = "";
    if (ui.detailEnv) { ui.detailEnv.hidden = true; ui.detailEnv.innerHTML = ""; ui.detailEnv.__ibMorphHtml = ""; }
    ui.detailStages.innerHTML = '<p class="empty-note">正在读取计划与运行结果…</p>';
    // Direct skeleton writes bypass morphDomHtml; invalidate caches so reopened
    // drawers always replace the placeholder with the fetched detail.
    if (ui.detailMeta) ui.detailMeta.__ibMorphHtml = "";
    if (ui.detailActions) ui.detailActions.__ibMorphHtml = "";
    if (ui.detailInsights) ui.detailInsights.__ibMorphHtml = "";
    if (ui.detailStages) { ui.detailStages.__ibStagesHtml = ""; ui.detailStages.__ibMorphHtml = ""; ui.detailStages.setAttribute("data-detail-exp", ""); }
  }
  try {
    const data = options && options.data ? options.data : await fetchJson("/v1/experiments/" + encodeURIComponent(expId));
    if (seq !== detailSeq || !ui.detailPanel.open) return;
    renderDetail(data);
    state.flow.detailViewed = true;
  } catch (err) {
    if (seq !== detailSeq || silent) return;
    ui.detailTitle.textContent = "实验详情加载失败";
    ui.detailStages.innerHTML = renderErrorCallout("加载失败", friendlyError(err));
    ui.detailStages.__ibStagesHtml = "";
    ui.detailStages.__ibMorphHtml = "";
    ui.detailStages.setAttribute("data-detail-exp", "");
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
  if (epPol.hbm_abort_pct !== undefined && epPol.hbm_abort_pct !== null && Number(epPol.hbm_abort_pct) > 0) policyBits.push("HBM 动态熔断 " + epPol.hbm_abort_pct + "%");
  if (epPol.retracted_delta_abort_max !== undefined && epPol.retracted_delta_abort_max !== null) policyBits.push("驱逐实时熔断 >" + epPol.retracted_delta_abort_max);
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
  if (ui.expOriginFilters) {
    ui.expOriginFilters.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("button[data-origin-filter]") : null;
      if (!btn) return;
      state.originFilter = btn.getAttribute("data-origin-filter") || "all";
      state.visibleLimit = PAGE_SIZE;
      renderLedger();
    });
  }
  document.querySelectorAll("button[data-sort-by]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const col = btn.getAttribute("data-sort-by");
      if (state.sortBy === col) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      else { state.sortBy = col; state.sortDir = col === "created_at" ? "desc" : "asc"; }
      renderLedger();
    });
  });
  ui.btnShowMore.addEventListener("click", () => { state.visibleLimit += PAGE_SIZE; renderLedger(); });
  if (ui.detailEnv) {
    ui.detailEnv.addEventListener("click", async (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-open-linked-mirror]") : null;
      if (!btn) return;
      const sid = btn.getAttribute("data-open-linked-mirror") || "";
      const view = btn.getAttribute("data-linked-view") || "offline-nodes";
      if (!sid) return;
      if (ui.detailPanel && ui.detailPanel.open) ui.detailPanel.close();
      let list = (state.offline && Array.isArray(state.offline.snapshots)) ? state.offline.snapshots : [];
      if (!list.some((s) => String(s.snapshot_id) === sid) && typeof loadOfflineSnapshots === "function") {
        list = await loadOfflineSnapshots();
      }
      if (!list.some((s) => String(s.snapshot_id) === sid)) {
        if (typeof showToast === "function") showToast("关联的离线镜像已不存在（可能已被删除）。", "error");
        if (typeof setView === "function") setView("offline-snapshots");
        return;
      }
      if (view === "offline-nodes" && lastDetailData) {
        const planStages = (lastDetailData.plan && Array.isArray(lastDetailData.plan.stages)) ? lastDetailData.plan.stages : [];
        const expNodes = (lastDetailData.experiment && Array.isArray(lastDetailData.experiment.target_nodes)) ? lastDetailData.experiment.target_nodes : [];
        const firstNode = String(
          expNodes[0] ||
          (planStages[0] && (planStages[0].node_id || (Array.isArray(planStages[0].target_nodes) && planStages[0].target_nodes[0]))) ||
          ""
        );
        if (firstNode) {
          if (typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(firstNode);
          if (state.offline) state.offline.pendingNodeId = firstNode;
        }
      }
      if (typeof selectOfflineSnapshot === "function") await selectOfflineSnapshot(sid);
      if (typeof setView === "function") setView(view);
    });
  }
  ui.btnExportAll.addEventListener("click", () => {
    if (typeof openBatchExportDialog === "function") openBatchExportDialog();
    else void handleExport(null, ui.exportStatus, ui.btnExportAll);
  });
  if (ui.btnImportSnapshot && ui.snapshotImportFile) {
    ui.btnImportSnapshot.addEventListener("click", () => { ui.snapshotImportFile.click(); });
    ui.snapshotImportFile.addEventListener("change", () => {
      const file = ui.snapshotImportFile.files && ui.snapshotImportFile.files[0];
      ui.snapshotImportFile.value = "";
      if (file && typeof handleSnapshotImportFile === "function") void handleSnapshotImportFile(file, ui.exportStatus, ui.btnImportSnapshot);
    });
  }
  ui.expsTbody.addEventListener("click", async (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el || el.closest(".col-select, [data-select-exp]")) return;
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
  ui.detailPanel.addEventListener("close", () => { detailSeq += 1; state.activeDetailExpId = ""; state.activeDetailStatus = ""; detailObserveMountKey = ""; ui.detailPanel.removeAttribute("aria-busy"); });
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
