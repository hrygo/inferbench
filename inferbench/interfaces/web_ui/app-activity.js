"use strict";
// Structured SSE event timeline with category filter, pause/resume buffer and entity deep-links.

const MAX_ACTIVITY_ITEMS = 200;
const EVENT_TYPE_META = {
  experiment_planned: { label: "草稿生成", cat: "experiment" },
  experiment_confirmed: { label: "确认启动", cat: "experiment" },
  experiment_aborted: { label: "实验中止", cat: "experiment" },
  experiment_completed: { label: "实验完成", cat: "experiment" },
  experiment_failed: { label: "实验失败", cat: "experiment" },
  job_reconciled: { label: "任务对账", cat: "experiment" },
  stage_running: { label: "阶段执行", cat: "experiment" },
  node_registered: { label: "节点注册", cat: "node" },
  node_deleted: { label: "节点移除", cat: "node" },
  preflight_collected: { label: "S0 预检", cat: "node" },
  node_deploy_started: { label: "Agent 部署中", cat: "node" },
  node_deploy_completed: { label: "Agent 部署完成", cat: "node" },
  export_created: { label: "快照导出", cat: "export" }
};

let activityItems = [];
let activityFilter = "all";
let activityPaused = false;
let activityUnread = 0;

function initActivityUi() {
  ui.eventsTimeline = $("events-timeline");
  ui.eventsLog = $("events-log");
  ui.eventsCount = $("events-count");
  ui.eventFilters = $("event-filters");
  ui.btnEventsPause = $("btn-events-pause");
  ui.btnEventsClear = $("btn-events-clear");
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
}

function clearActivityUnread() {
  activityUnread = 0;
  if (ui.navActivityBadge) { ui.navActivityBadge.hidden = true; ui.navActivityBadge.textContent = "0"; }
}

function classifyEvent(parsed) {
  const type = String((parsed && parsed.type) || "event");
  if (EVENT_TYPE_META[type]) return EVENT_TYPE_META[type];
  if (type.includes("exp") || type.includes("stage") || type.includes("job") || type.includes("run")) return { label: type, cat: "experiment" };
  if (type.includes("node") || type.includes("preflight") || type.includes("deploy")) return { label: type, cat: "node" };
  if (type.includes("export")) return { label: type, cat: "export" };
  return { label: type, cat: "system" };
}

function summarizeEvent(parsed, meta) {
  if (!parsed || typeof parsed !== "object") return String(parsed || "收到事件");
  const bits = [meta.label];
  if (parsed.experiment_id) bits.push(parsed.experiment_id);
  if (parsed.stage_name) bits.push("阶段 " + parsed.stage_name);
  if (parsed.node_id) bits.push("节点 " + parsed.node_id);
  if (parsed.filename) bits.push(parsed.filename);
  if (parsed.status) bits.push("状态 " + parsed.status);
  return bits.join(" · ");
}

function pushActivityEvent(raw) {
  let parsed = null;
  try { parsed = JSON.parse(String(raw || "")); } catch (err) { parsed = { type: "raw", message: String(raw || "") }; }
  const meta = classifyEvent(parsed);
  const item = {
    id: (parsed && parsed.seq) || (Date.now() + "_" + Math.random().toString(16).slice(2, 6)),
    seq: parsed && parsed.seq,
    ts: (parsed && parsed.ts) || new Date().toISOString(),
    type: String((parsed && parsed.type) || "event"),
    label: meta.label,
    cat: meta.cat,
    summary: summarizeEvent(parsed, meta),
    actor: parsed && parsed.actor ? actorLabel(parsed.actor) : "",
    experimentId: parsed && parsed.experiment_id ? String(parsed.experiment_id) : "",
    nodeId: parsed && parsed.node_id ? String(parsed.node_id) : "",
    raw: typeof raw === "string" ? raw : JSON.stringify(parsed, null, 2)
  };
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
  const counts = { all: activityItems.length, experiment: 0, node: 0, export: 0 };
  for (const it of activityItems) {
    if (counts[it.cat] !== undefined) counts[it.cat] += 1;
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
    ui.eventsCount.textContent = activityItems.length + " 条" + (activityPaused ? "（已暂停）" : "");
  }
}

function renderActivityTimeline() {
  if (!ui.eventsTimeline) return;
  updateActivityCounts();
  const visible = activityFilter === "all" ? activityItems : activityItems.filter((it) => it.cat === activityFilter);
  if (!visible.length) {
    ui.eventsTimeline.innerHTML = '<p class="empty-note">' + (activityItems.length ? "当前筛选类别暂无事件。" : "等待控制面推送事件。新建草稿、运行实验、预检节点或导出快照后将在这里实时呈现。") + '</p>';
    return;
  }
  ui.eventsTimeline.innerHTML = visible.map((it) => {
    let pretty = it.raw;
    try { pretty = JSON.stringify(JSON.parse(it.raw), null, 2); } catch (e) { /* keep raw */ }
    const jumps = [];
    if (it.experimentId) jumps.push('<button class="ev-jump-btn" type="button" data-ev-exp="' + esc(it.experimentId) + '">查看实验 ' + esc(it.experimentId) + '</button>');
    if (it.nodeId) jumps.push('<button class="ev-jump-btn" type="button" data-ev-node="' + esc(it.nodeId) + '">定位节点 ' + esc(it.nodeId) + '</button>');
    return '<article class="ev-card" data-cat="' + esc(it.cat) + '">' +
      '<div class="ev-cat-bar" aria-hidden="true"></div>' +
      '<div class="ev-body">' +
        '<div class="ev-top">' +
          '<div class="ev-title-group"><span class="ev-type-badge">' + esc(it.label) + '</span><span class="ev-summary">' + esc(it.summary) + '</span></div>' +
          '<time class="ev-time" title="' + esc(formatFullTime(it.ts)) + '">' + esc(formatClock(it.ts)) + '</time>' +
        '</div>' +
        '<div class="ev-meta">' +
          (it.seq !== undefined ? '<span>#' + esc(it.seq) + '</span>' : "") +
          (it.actor ? '<span>操作者 ' + esc(it.actor) + '</span>' : "") +
          jumps.join("") +
        '</div>' +
        '<details class="ev-raw"><summary>原始载荷</summary><pre translate="no">' + esc(pretty) + '</pre></details>' +
      '</div>' +
    '</article>';
  }).join("");
}

function wireActivityEvents() {
  initActivityUi();
  ui.eventFilters.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("button[data-event-filter]") : null;
    if (!btn) return;
    activityFilter = btn.getAttribute("data-event-filter") || "all";
    renderActivityTimeline();
  });
  ui.btnEventsPause.addEventListener("click", () => {
    activityPaused = !activityPaused;
    ui.btnEventsPause.setAttribute("aria-pressed", activityPaused ? "true" : "false");
    ui.btnEventsPause.textContent = activityPaused ? "恢复滚屏" : "暂停滚屏";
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
    if (nodeBtn) highlightNode(nodeBtn.getAttribute("data-ev-node"));
  });
}
