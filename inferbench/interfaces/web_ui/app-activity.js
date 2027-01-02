"use strict";
// Structured SSE event timeline with entity resolution and dead-link suppression.

const MAX_ACTIVITY_ITEMS = 100;
const EVENT_TYPE_META = {
  experiment_planned: { label: "草稿生成", cat: "experiment" },
  experiment_confirmed: { label: "确认启动", cat: "experiment" },
  experiment_aborted: { label: "实验中止", cat: "experiment" },
  experiment_completed: { label: "实验完成", cat: "experiment" },
  experiment_failed: { label: "实验失败", cat: "experiment" },
  job_reconciled: { label: "任务对账", cat: "experiment" },
  stage_running: { label: "阶段执行", cat: "experiment" },
  stage_progress: { label: "阶段进度", cat: "experiment" },
  stage_completed: { label: "阶段完成", cat: "experiment" },
  stage_failed: { label: "阶段失败", cat: "experiment" },
  cache_cleanup_started: { label: "缓存清理", cat: "experiment" },
  cache_cleanup_completed: { label: "缓存已清空", cat: "experiment" },
  cache_cleanup_warning: { label: "清缓存降级", cat: "experiment" },
  cache_cleanup_failed: { label: "清缓存失败", cat: "experiment" },
  safety_gate_tripped: { label: "红线熔断", cat: "experiment" },
  hbm_high_water: { label: "HBM 高水位", cat: "experiment" },
  retracted_warn: { label: "驱逐告警", cat: "experiment" },
  observability_alert: { label: "观测告警", cat: "node" },
  lease_renew_warning: { label: "租约告警", cat: "node" },
  lease_renewed: { label: "租约恢复", cat: "node" },
  node_registered: { label: "节点注册", cat: "node" },
  node_heartbeat: { label: "节点心跳", cat: "node" },
  node_online: { label: "节点上线", cat: "node" },
  node_offline: { label: "节点离线", cat: "node" },
  node_updated: { label: "节点更新", cat: "node" },
  node_deleted: { label: "节点移除", cat: "node" },
  preflight_collected: { label: "S0 预检", cat: "node" },
  topology_changed: { label: "拓扑变更", cat: "node" },
  service_created: { label: "服务登记", cat: "node" },
  service_updated: { label: "服务更新", cat: "node" },
  service_deleted: { label: "服务移除", cat: "node" },
  service_archived: { label: "服务归档", cat: "node" },
  service_synced: { label: "服务同步", cat: "node" },
  service_rediscovered: { label: "服务重发现", cat: "node" },
  study_created: { label: "创建对照实验", cat: "experiment" },
  study_started: { label: "启动对照实验", cat: "experiment" },
  study_gate_waiting: { label: "切臂门禁待确认", cat: "experiment" },
  study_gate_approved: { label: "切臂门禁已放行", cat: "experiment" },
  study_arm_started: { label: "实验臂启动", cat: "experiment" },
  study_arm_completed: { label: "实验臂完成", cat: "experiment" },
  study_arm_failed: { label: "实验臂失败", cat: "experiment" },
  study_completed: { label: "对照实验完成", cat: "experiment" },
  study_promoted: { label: "对照方案采纳", cat: "experiment" },
  study_rolled_back: { label: "对照方案回滚", cat: "experiment" },
  study_aborted: { label: "对照实验中止", cat: "experiment" },
  study_waiver_approved: { label: "门禁豁免已批", cat: "experiment" },
  node_deploy_started: { label: "Agent 部署", cat: "node" },
  node_deploy_completed: { label: "部署完成", cat: "node" },
  export_created: { label: "快照导出", cat: "export" },
  snapshot_imported: { label: "快照导入", cat: "export" },
  mirror_exported: { label: "镜像导出", cat: "export" },
  mirror_staged: { label: "镜像暂存", cat: "export" },
  mirror_imported: { label: "镜像导入", cat: "export" },
  mirror_deleted: { label: "镜像清理", cat: "export" },
  user_created: { label: "创建用户", cat: "system" },
  user_updated: { label: "更新用户", cat: "system" },
  user_deleted: { label: "删除用户", cat: "system" },
  token_rotated: { label: "轮换令牌", cat: "system" },
  enroll_code_created: { label: "签发注册码", cat: "system" },
  enroll_code_revoked: { label: "作废注册码", cat: "system" },
  sse_reconnected: { label: "事件流重连", cat: "system" },
  installer_package_uploaded: { label: "更新包上传", cat: "system" },
  installer_package_deleted: { label: "删除平台更新包", cat: "system" },
  agent_package_uploaded: { label: "Agent 包上传", cat: "node" },
  platform_upgrade_started: { label: "平台升级启动", cat: "system" },
  platform_upgrade_finalized: { label: "平台升级完成", cat: "system" },
  platform_upgrade_reconciled: { label: "平台升级对账", cat: "system" },
  upgrade_rollout_started: { label: "Agent OTA 启动", cat: "node" },
  upgrade_rollout_paused: { label: "Agent OTA 暂停", cat: "node" },
  upgrade_rollout_updated: { label: "Agent OTA 进度", cat: "node" },
  upgrade_rollout_completed: { label: "Agent OTA 完成", cat: "node" },
  upgrade_node_updated: { label: "节点升级状态", cat: "node" }
};

let activityItems = [];
let activityFilter = "all";
let activitySearchQuery = "";
let activityPaused = false;
let activityUnread = 0;

function initActivityUi() {
  ui.eventsTimeline = $("events-timeline");
  ui.eventsLog = $("events-log");
  ui.eventsCount = $("events-count");
  ui.eventFilters = $("event-filters");
  ui.activitySearch = $("activity-search");
  ui.activityHistogram = $("activity-histogram");
  ui.btnEventsPause = $("btn-events-pause");
  ui.btnEventsClear = $("btn-events-clear");
  ui.btnActivityExportJsonl = $("btn-activity-export-jsonl");
  ui.btnActivityExportCsv = $("btn-activity-export-csv");
  ui.btnActivityReconnectSse = $("btn-activity-reconnect-sse");
  ui.sseStatusPill = $("sse-status-pill");
  ui.navSseDot = $("nav-sse-dot");
  ui.navActivityBadge = $("nav-activity-badge");
  ui.diagnosticsSse = $("diagnostics-sse");
}

function setSseStatus(status) {
  eventStatus = status;
  const label = status === "open" ? "实时连接" : (status === "reconnecting" ? "重连中…" : (status === "connecting" ? "连接中…" : "未连接"));
  if (ui.sseStatusPill) {
    ui.sseStatusPill.setAttribute("data-state", status);
    ui.sseStatusPill.textContent = label;
  }
  if (ui.diagnosticsSse) ui.diagnosticsSse.textContent = label;
  if (ui.navSseDot) ui.navSseDot.hidden = status !== "open";
  if (ui.btnActivityReconnectSse) ui.btnActivityReconnectSse.hidden = status !== "reconnecting";
}

function clearActivityUnread() {
  activityUnread = 0;
  if (ui.navActivityBadge) { ui.navActivityBadge.hidden = true; ui.navActivityBadge.textContent = "0"; }
}

function classifyEvent(parsed) {
  const type = String((parsed && parsed.type) || "").trim();
  if (!type || type === "event" || type === "raw") return { label: "系统通知", cat: "system" };
  if (EVENT_TYPE_META[type]) return EVENT_TYPE_META[type];
  if (type.includes("study") || type.includes("exp") || type.includes("stage") || type.includes("job") || type.includes("run")) return { label: type, cat: "experiment" };
  if (type.includes("node") || type.includes("service") || type.includes("preflight") || type.includes("deploy") || type.includes("upgrade_rollout") || type.includes("upgrade_node")) return { label: type, cat: "node" };
  if (type.includes("export") || type.includes("mirror") || type.includes("snapshot")) return { label: type, cat: "export" };
  return { label: type, cat: "system" };
}

function _activityStageLabel(stageName, atomId) {
  if (!stageName) return "";
  if (typeof InferBenchStageDisplay !== "undefined") {
    return InferBenchStageDisplay.formatStageLabel({ stage_name: stageName, atom_id: atomId || "" });
  }
  return String(stageName);
}

function resolveEventSummary(item) {
  if (item.experimentId) {
    const exp = state.experiments.find((e) => String(e.experiment_id) === item.experimentId);
    const title = exp && exp.name ? String(exp.name) : item.experimentId;
    const stageText = _activityStageLabel(item.stageName, item.atomId);
    return stageText ? (title + " · " + stageText) : title;
  }
  if (item.studyId) return "对照实验 " + item.studyId;
  if (item.serviceId) return "推理服务 " + item.serviceId;
  if (item.nodeId) return "节点 " + item.nodeId + (Number(item.coalescedCount || 1) > 1 ? ("（已合并 " + item.coalescedCount + " 次）") : "");
  if (item.rolloutId) return "批次 " + item.rolloutId;
  if (item.upgradeId) return "平台升级 " + item.upgradeId;
  if (item.filename) return item.filename;
  if (item.message) return String(item.message).slice(0, 120);
  if (item.status) return "状态 " + item.status;
  return item.type && item.type !== "event" && item.type !== "raw" ? item.type : "控制面状态更新";
}

function pushActivityEvent(raw) {
  let parsed = null;
  try { parsed = JSON.parse(String(raw || "")); } catch (err) { parsed = { type: "raw", message: String(raw || "") }; }
  if (parsed && parsed.type === "telemetry_sample") {
    if (typeof ingestTelemetrySampleEvent === "function") ingestTelemetrySampleEvent(parsed);
    return parsed;
  }
  if (parsed && parsed.type === "node_telemetry") {
    if (typeof ingestNodeTelemetryEvent === "function") ingestNodeTelemetryEvent(parsed);
    return parsed;
  }
  if (parsed && parsed.type === "stage_progress") {
    if (typeof ingestLiveProgressEvent === "function") ingestLiveProgressEvent(parsed);
    return parsed;
  }
  const meta = classifyEvent(parsed);
  const item = {
    id: (parsed && parsed.seq !== undefined) ? ((parsed.boot_id ? parsed.boot_id + ":" : "") + parsed.seq) : (Date.now() + "_" + Math.random().toString(16).slice(2, 6)),
    bootId: parsed && parsed.boot_id ? String(parsed.boot_id) : "",
    seq: parsed && parsed.seq,
    ts: (parsed && parsed.ts) || new Date().toISOString(),
    type: String((parsed && parsed.type) || "event"),
    label: meta.label,
    cat: meta.cat,
    actor: parsed && parsed.actor_name ? String(parsed.actor_name) : (parsed && parsed.actor ? actorLabel(parsed.actor) : ""),
    experimentId: parsed && parsed.experiment_id ? String(parsed.experiment_id) : "",
    stageName: parsed && parsed.stage_name ? String(parsed.stage_name) : "",
    atomId: parsed && parsed.atom_id ? String(parsed.atom_id) : "",
    nodeId: parsed && parsed.node_id ? String(parsed.node_id) : "",
    serviceId: parsed && parsed.service_id ? String(parsed.service_id) : "",
    studyId: parsed && parsed.study_id ? String(parsed.study_id) : "",
    message: parsed && (parsed.message || parsed.summary) ? String(parsed.message || parsed.summary) : "",
    coalescedCount: Math.max(1, Number((parsed && parsed.coalesced_count) || 1)),
    rolloutId: parsed && parsed.rollout_id ? String(parsed.rollout_id) : "",
    upgradeId: parsed && parsed.upgrade_id ? String(parsed.upgrade_id) : "",
    filename: parsed && parsed.filename ? String(parsed.filename) : "",
    status: parsed && parsed.status ? String(parsed.status) : "",
    raw: typeof raw === "string" ? raw : JSON.stringify(parsed, null, 2)
  };
  if (item.seq !== undefined && activityItems.some((x) => x.seq === item.seq && (x.bootId || "") === (item.bootId || ""))) return parsed;
  activityItems.unshift(item);
  if (activityItems.length > MAX_ACTIVITY_ITEMS) activityItems.length = MAX_ACTIVITY_ITEMS;
  if (ui.eventsLog) ui.eventsLog.textContent = (item.raw + "\n" + ui.eventsLog.textContent).slice(0, 8000);
  if (state.view !== "activity") {
    activityUnread += 1;
    if (ui.navActivityBadge) {
      ui.navActivityBadge.hidden = false;
      ui.navActivityBadge.textContent = activityUnread > 99 ? "99+" : String(activityUnread);
    }
  }
  if (!activityPaused) renderActivityTimeline();
  else updateActivityCounts();
  return parsed;
}

function updateActivityCounts() {
  const counts = { all: activityItems.length, experiment: 0, node: 0, export: 0, system: 0 };
  for (const it of activityItems) {
    const k = counts[it.cat] !== undefined ? it.cat : "system";
    counts[k] += 1;
  }
  if (ui.eventFilters) {
    ui.eventFilters.querySelectorAll("button[data-event-filter]").forEach((btn) => {
      const k = btn.getAttribute("data-event-filter");
      const sp = btn.querySelector("[data-ev-count]");
      if (sp) sp.textContent = String(counts[k] || 0);
      btn.setAttribute("aria-pressed", k === activityFilter ? "true" : "false");
    });
  }
  if (ui.eventsCount) {
    ui.eventsCount.textContent = activityItems.length + " / " + MAX_ACTIVITY_ITEMS + " 条" + (activityPaused ? "（已暂停）" : "");
  }
  return counts;
}

const ACTIVITY_STAGE_TYPES = new Set(["stage_running", "stage_progress", "stage_completed", "stage_failed"]);
const ACTIVITY_INITIAL_GROUPS = 15;

function groupActivityEvents(items) {
  const list = Array.isArray(items) ? items : [];
  const groups = [];
  for (const it of list) {
    const isStageBurst = Boolean(it.experimentId && ACTIVITY_STAGE_TYPES.has(it.type));
    const isHbFold = Boolean(it.nodeId && (it.type === "node_heartbeat" || it.type === "node_registered"));
    const groupKey = isStageBurst
      ? ("exp-stage::" + it.experimentId)
      : (isHbFold ? ("hb::" + it.type + "::" + it.nodeId) : (it.cat + "::" + it.type + "::" + (it.experimentId || it.studyId || it.serviceId || it.nodeId || it.filename || "")));
    const prev = groups.length ? groups[groups.length - 1] : null;
    const withinWindow = prev && prev.items.length ? Math.abs(new Date(prev.items[prev.items.length - 1].ts).getTime() - new Date(it.ts).getTime()) <= 5 * 60 * 1000 : false;
    const hits = Math.max(1, Number(it.coalescedCount || 1));
    if (prev && prev.key === groupKey && (isStageBurst || isHbFold || withinWindow)) {
      prev.items.push(it);
      prev.totalHits += hits;
    } else {
      groups.push({ key: groupKey, isStageBurst, isHbFold, totalHits: hits, items: [it] });
    }
  }
  return groups;
}

function _renderActivityJumps(it, liveExpIds, liveNodeIds) {
  const jumps = [];
  if (it.experimentId && liveExpIds.has(it.experimentId)) {
    jumps.push('<button class="ev-jump-btn" type="button" data-ev-exp="' + esc(it.experimentId) + '">查看实验</button>');
  }
  if (it.nodeId) {
    if (it.type === "node_deleted" || !liveNodeIds.has(it.nodeId)) {
      jumps.push('<span class="ev-removed-tag">已移除</span>');
    } else {
      jumps.push('<button class="ev-jump-btn" type="button" data-ev-node="' + esc(it.nodeId) + '">定位节点</button>');
    }
  }
  if (typeof isAdmin === "function" && isAdmin()) {
    if (it.rolloutId) {
      jumps.push('<button class="ev-jump-btn" type="button" data-ev-rollout="' + esc(it.rolloutId) + '">查看 OTA 进度</button>');
    }
    if (it.upgradeId || it.type === "installer_package_uploaded" || it.type === "installer_package_deleted") {
      jumps.push('<button class="ev-jump-btn" type="button" data-ev-platform-upgrade="1">查看平台升级</button>');
    }
  }
  return jumps.join("");
}

function _renderActivityGroupCard(group, liveExpIds, liveNodeIds) {
  const head = group.items[0];
  const tail = group.items[group.items.length - 1];
  const count = group.items.length;
  const jumpsHtml = _renderActivityJumps(head, liveExpIds, liveNodeIds);

  if (count === 1) {
    let pretty = head.raw;
    try { pretty = JSON.stringify(JSON.parse(head.raw), null, 2); } catch (e) { /* keep raw */ }
    const cHits = Math.max(1, Number(head.coalescedCount || 1));
    const cPill = cHits > 1 ? ('<span class="ev-group-pill">已聚合 ×' + esc(cHits) + '</span>') : "";
    return '<article class="ev-card" data-cat="' + esc(head.cat) + '">' +
      '<div class="ev-cat-bar" aria-hidden="true"></div>' +
      '<div class="ev-body">' +
        '<div class="ev-top">' +
          '<div class="ev-title-group"><span class="ev-type-badge">' + esc(head.label) + '</span><span class="ev-summary">' + esc(resolveEventSummary(head)) + '</span>' + cPill + '</div>' +
          '<time class="ev-time" title="' + esc(formatFullTime(head.ts)) + '">' + esc(formatClock(head.ts)) + '</time>' +
        '</div>' +
        '<div class="ev-meta">' +
          (head.seq !== undefined ? '<span>#' + esc(head.seq) + '</span>' : "") +
          (head.actor ? '<span>' + esc(head.actor) + '触发</span>' : "") +
          jumpsHtml +
        '</div>' +
        '<details class="ev-raw"><summary>查看 JSON</summary><pre translate="no">' + esc(pretty) + '</pre></details>' +
      '</div>' +
    '</article>';
  }

  const badgeLabel = group.isStageBurst ? "阶段流水" : head.label;
  const exp = head.experimentId ? state.experiments.find((e) => String(e.experiment_id) === head.experimentId) : null;
  const titleText = group.isStageBurst
    ? ((exp && exp.name ? String(exp.name) : head.experimentId) + " · 最近 " + (_activityStageLabel(head.stageName, head.atomId) || head.label))
    : resolveEventSummary(head);
  const timeRange = formatClock(tail.ts) === formatClock(head.ts)
    ? formatClock(head.ts)
    : (formatClock(tail.ts) + " – " + formatClock(head.ts));

  const subRows = group.items.map((it) => {
    let pretty = it.raw;
    try { pretty = JSON.stringify(JSON.parse(it.raw), null, 2); } catch (e) { /* keep raw */ }
    return '<li class="ev-sub-row">' +
      '<div class="ev-sub-head">' +
        '<span class="ev-type-badge">' + esc(it.label) + '</span>' +
        '<span class="ev-sub-text">' + esc(_activityStageLabel(it.stageName, it.atomId) || resolveEventSummary(it)) + '</span>' +
        '<time class="ev-time">' + esc(formatClock(it.ts)) + '</time>' +
      '</div>' +
      '<details class="ev-raw"><summary>JSON' + (it.seq !== undefined ? (' #' + esc(it.seq)) : "") + '</summary><pre translate="no">' + esc(pretty) + '</pre></details>' +
    '</li>';
  }).join("");

  return '<article class="ev-card ev-card--group" data-cat="' + esc(head.cat) + '">' +
    '<div class="ev-cat-bar" aria-hidden="true"></div>' +
    '<div class="ev-body">' +
      '<div class="ev-top">' +
        '<div class="ev-title-group">' +
          '<span class="ev-type-badge">' + esc(badgeLabel) + '</span>' +
          '<span class="ev-summary">' + esc(titleText) + '</span>' +
          '<span class="ev-group-pill">已聚合 ×' + esc(group.totalHits || count) + '</span>' +
        '</div>' +
        '<time class="ev-time" title="' + esc(formatFullTime(head.ts)) + '">' + esc(timeRange) + '</time>' +
      '</div>' +
      '<div class="ev-meta">' +
        (head.actor ? '<span>' + esc(head.actor) + '触发</span>' : "") +
        '<span>已归并 ' + esc(count) + ' 条连续事件</span>' +
        jumpsHtml +
      '</div>' +
      '<details class="ev-group-details"><summary>展开本组 ' + esc(count) + ' 条事件明细</summary><ul class="ev-sub-list">' + subRows + '</ul></details>' +
    '</div>' +
  '</article>';
}

function _filteredActivityItems() {
  const q = String(activitySearchQuery || "").trim().toLowerCase();
  return activityItems.filter((it) => {
    if (activityFilter !== "all" && it.cat !== activityFilter) return false;
    if (!q) return true;
    const hay = [it.label, resolveEventSummary(it), it.nodeId, it.experimentId, it.serviceId, it.studyId, it.actor, it.type].join(" ").toLowerCase();
    return hay.includes(q);
  });
}

function renderActivityTimeline() {
  if (!ui.eventsTimeline) return;
  updateActivityCounts();
  if (ui.activityHistogram) {
    const hHtml = typeof renderActivityDensityHistogramSvg === "function" ? renderActivityDensityHistogramSvg(activityItems) : "";
    if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.activityHistogram, hHtml);
    else ui.activityHistogram.innerHTML = hHtml;
  }
  const visible = _filteredActivityItems();
  if (!visible.length) {
    const hasFilter = activityItems.length > 0 && (activityFilter !== "all" || Boolean(activitySearchQuery.trim()));
    ui.eventsTimeline.innerHTML = hasFilter
      ? '<div class="empty-state"><strong>当前筛选无匹配事件</strong><span>尝试调整分类或关键词。</span><div class="empty-actions"><button type="button" class="btn btn--secondary btn--small" id="btn-reset-activity-filter">清空筛选条件</button></div></div>'
      : '<p class="empty-note">' + (activityItems.length ? "当前筛选类别暂无事件。" : "等待控制面推送事件。") + '</p>';
    const rb = $("btn-reset-activity-filter");
    if (rb) rb.addEventListener("click", () => {
      activityFilter = "all"; activitySearchQuery = "";
      if (ui.activitySearch) ui.activitySearch.value = "";
      renderActivityTimeline();
    });
    return;
  }
  const liveNodeIds = new Set(state.nodes.map((n) => String(n.node_id)));
  const liveExpIds = new Set(state.experiments.map((e) => String(e.experiment_id)));
  const groups = groupActivityEvents(visible);
  const headGroups = groups.slice(0, ACTIVITY_INITIAL_GROUPS);
  const olderGroups = groups.slice(ACTIVITY_INITIAL_GROUPS);
  const headHtml = headGroups.map((g) => _renderActivityGroupCard(g, liveExpIds, liveNodeIds)).join("");
  const olderEventsCount = olderGroups.reduce((s, g) => s + g.items.length, 0);
  const olderHtml = olderGroups.length
    ? '<details class="ui-disclosure-more"><summary>展开更早的 ' + esc(olderGroups.length) + ' 组事件（共 ' + esc(olderEventsCount) + ' 条）</summary><div class="ev-older-stack">' +
        olderGroups.map((g) => _renderActivityGroupCard(g, liveExpIds, liveNodeIds)).join("") +
      '</div></details>'
    : "";
  const eventsHtml = headHtml + olderHtml;
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.eventsTimeline, eventsHtml);
  else ui.eventsTimeline.innerHTML = eventsHtml;
}

function wireActivityEvents() {
  initActivityUi();
  ui.eventFilters.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("button[data-event-filter]") : null;
    if (!btn) return;
    activityFilter = btn.getAttribute("data-event-filter") || "all";
    renderActivityTimeline();
  });
  if (ui.activitySearch) {
    ui.activitySearch.addEventListener("input", () => {
      activitySearchQuery = ui.activitySearch.value || "";
      renderActivityTimeline();
    });
  }
  if (ui.btnActivityExportJsonl) {
    ui.btnActivityExportJsonl.addEventListener("click", () => {
      if (typeof downloadRedactedActivityFile === "function") downloadRedactedActivityFile(_filteredActivityItems(), "jsonl");
    });
  }
  if (ui.btnActivityExportCsv) {
    ui.btnActivityExportCsv.addEventListener("click", () => {
      if (typeof downloadRedactedActivityFile === "function") downloadRedactedActivityFile(_filteredActivityItems(), "csv");
    });
  }
  if (ui.btnActivityReconnectSse) {
    ui.btnActivityReconnectSse.addEventListener("click", () => {
      if (typeof connectSSE === "function") void connectSSE();
    });
  }
  ui.btnEventsPause.addEventListener("click", () => {
    activityPaused = !activityPaused;
    ui.btnEventsPause.setAttribute("aria-pressed", activityPaused ? "true" : "false");
    setBtnLabel(ui.btnEventsPause, activityPaused ? "恢复" : "暂停");
    const useEl = ui.btnEventsPause.querySelector("use");
    if (useEl) useEl.setAttribute("href", activityPaused ? "#ic-play" : "#ic-pause");
    if (!activityPaused) renderActivityTimeline();
    else updateActivityCounts();
  });
  ui.btnEventsClear.addEventListener("click", () => {
    activityItems = [];
    if (ui.eventsLog) ui.eventsLog.textContent = "";
    renderActivityTimeline();
  });
  ui.eventsTimeline.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const expBtn = el.closest("[data-ev-exp]");
    if (expBtn) { void loadExperimentDetail(expBtn.getAttribute("data-ev-exp")); return; }
    const nodeBtn = el.closest("[data-ev-node]");
    if (nodeBtn) { highlightNode(nodeBtn.getAttribute("data-ev-node")); return; }
    const rolloutBtn = el.closest("[data-ev-rollout]");
    if (rolloutBtn && typeof isAdmin === "function" && isAdmin() && typeof openUpgradeProgressById === "function") { void openUpgradeProgressById(rolloutBtn.getAttribute("data-ev-rollout")); return; }
    if (el.closest("[data-ev-platform-upgrade]") && typeof isAdmin === "function" && isAdmin() && typeof openPlatformUpgradeModal === "function") { void openPlatformUpgradeModal(); }
  });
  if (typeof InferBenchStageDisplay !== "undefined") {
    InferBenchStageDisplay.onCatalogReady(() => {
      if (state.view === "activity" && activityItems.length) renderActivityTimeline();
    });
  }
}

if (typeof globalThis !== "undefined") {
  globalThis.__activityTest = {
    classifyEvent,
    resolveEventSummary,
    pushActivityEvent,
    updateActivityCounts,
    groupActivityEvents,
    setFilter: (f) => { activityFilter = f; },
    setSearch: (q) => { activitySearchQuery = q; },
    getItems: () => activityItems,
    clearItems: () => { activityItems = []; },
    getFiltered: _filteredActivityItems,
  };
}
