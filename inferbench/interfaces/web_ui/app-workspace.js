"use strict";
// Navigation router, live connection screen probing, contextual overview cockpit and refresh scheduler.

const VIEW_META = {
  overview: { title: "概览", subtitle: "实时态势、待办复核与算力容量。" },
  compose: { title: "新建实验", subtitle: "可视化选择节点、场景与策略，在右侧实时预览阶段蓝图。" },
  runs: { title: "实验记录", subtitle: "排序、筛选、复核草稿并导出脱敏快照包。" },
  nodes: { title: "算力节点", subtitle: "查看节点能力、运行 S0 预检或通过三模式接入新算力。" },
  activity: { title: "实时活动", subtitle: "结构化事件时间轴与控制面连接诊断。" }
};

function initWorkspaceUi() {
  ui.healthPill = $("health-pill");
  ui.healthPillText = $("health-pill-text");
  ui.btnRefresh = $("btn-refresh");
  ui.btnOpenConnect = $("btn-open-connect");
  ui.connectScreen = $("connect-screen");
  ui.connectForm = $("connect-form");
  ui.tokenInput = $("token-input");
  ui.btnSaveToken = $("btn-save-token");
  ui.connectError = $("connect-error");
  ui.connectProgress = $("connect-progress");
  ui.connectProgressDot = $("connect-progress-dot");
  ui.btnConnectBack = $("btn-connect-back");
  ui.probeIndicator = $("probe-indicator");
  ui.probeStatusTitle = $("probe-status-title");
  ui.probeVersion = $("probe-version");
  ui.probeProtocol = $("probe-protocol");
  ui.probeNodes = $("probe-nodes");
  ui.probeHint = $("probe-hint");
  ui.btnReprobeHealth = $("btn-reprobe-health");
  ui.mainContent = $("main-content");
  ui.viewPanels = Array.from(document.querySelectorAll("[data-view-panel]"));
  ui.viewButtons = Array.from(document.querySelectorAll("[data-view-target]"));
  ui.navItems = Array.from(document.querySelectorAll(".nav-item, .mobile-tab"));
  ui.pageTitle = $("page-title");
  ui.pageSubtitle = $("page-subtitle");
  ui.btnHeaderPrimary = $("btn-header-primary");
  ui.navRunsBadge = $("nav-runs-badge");
  ui.navNodesBadge = $("nav-nodes-badge");
  ui.sidebarHealth = $("sidebar-health");
  ui.sidebarHealthTitle = $("sidebar-health-title");
  ui.sidebarHealthCopy = $("sidebar-health-copy");
  ui.lastUpdated = $("last-updated");
  ui.overviewHero = $("overview-hero");
  ui.overviewHeroBadge = $("overview-hero-badge");
  ui.overviewHeroTitle = $("overview-hero-title");
  ui.overviewHeroSub = $("overview-hero-sub");
  ui.overviewCapacityBlock = $("overview-capacity-block");
  ui.overviewCapacityLabel = $("overview-capacity-label");
  ui.overviewCapacityFill = $("overview-capacity-fill");
  ui.overviewCapacityRing = $("overview-capacity-ring");
  ui.overviewHeroPercent = $("overview-hero-percent");
  ui.overviewHeroActions = $("overview-hero-actions");
  ui.overviewAttention = $("overview-attention");
  ui.overviewRecipes = $("overview-recipes");
  ui.overviewRecent = $("overview-recent");
  ui.overviewFleet = $("overview-fleet");
  ui.overviewFleetNote = $("overview-fleet-note");
  ui.metricNodes = $("metric-nodes");
  ui.metricNodesSub = $("metric-nodes-sub");
  ui.metricExperiments = $("metric-experiments");
  ui.metricExperimentsSub = $("metric-experiments-sub");
  ui.metricDrafts = $("metric-drafts");
  ui.metricDraftsSub = $("metric-drafts-sub");
  ui.metricRunning = $("metric-running");
  ui.metricRunningSub = $("metric-running-sub");
  ui.diagnosticsStatus = $("diagnostics-status");
  ui.diagnosticsVersion = $("diagnostics-version");
  ui.diagnosticsProtocol = $("diagnostics-protocol");
  ui.diagnosticsCounts = $("diagnostics-counts");
  ui.btnActivityConnect = $("btn-activity-connect");
  ui.toastRegion = $("toast-region");
}

function resolveInitialView() {
  const raw = String(window.location.hash || "").replace(/^#/, "");
  return Object.prototype.hasOwnProperty.call(VIEW_META, raw) ? raw : "overview";
}

function setView(viewName, options) {
  const opts = options || {};
  const target = Object.prototype.hasOwnProperty.call(VIEW_META, viewName) ? viewName : "overview";
  const meta = VIEW_META[target];
  state.view = target;
  ui.viewPanels.forEach((p) => { p.hidden = p.getAttribute("data-view-panel") !== target; });
  ui.navItems.forEach((item) => {
    const active = item.getAttribute("data-view-target") === target;
    item.classList.toggle("is-active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  if (ui.pageTitle) ui.pageTitle.textContent = meta.title;
  if (ui.pageSubtitle) ui.pageSubtitle.textContent = meta.subtitle;
  if (ui.btnHeaderPrimary) ui.btnHeaderPrimary.hidden = target === "compose";
  document.title = meta.title + " · InferBench";
  if (target === "activity" && typeof clearActivityUnread === "function") clearActivityUnread();
  if (!opts.skipHistory) {
    const nextUrl = window.location.pathname + window.location.search + (target === "overview" ? "" : "#" + target);
    window.history.replaceState(null, "", nextUrl);
  }
  if (!opts.preserveScroll) window.scrollTo({ top: 0, behavior: "auto" });
}

function renderHealthFromState() {
  if (!state.connected) {
    setHealthIdle("未连接");
    return;
  }
  const h = state.health || {};
  const isOk = String(h.status || "").toLowerCase() === "ok";
  const nodeCount = h.node_count !== undefined ? h.node_count : state.nodes.length;
  ui.healthPill.className = "status-pill " + (isOk ? "status-pill--ok" : "status-pill--fail");
  ui.healthPillText.textContent = isOk ? ("已连接 · v" + (h.version || "?") + " · " + nodeCount + " 节点") : ("降级 · " + (h.status || "unknown"));
  if (ui.sidebarHealth) ui.sidebarHealth.setAttribute("data-state", isOk ? "ok" : "fail");
  ui.sidebarHealthTitle.textContent = isOk ? "控制面已连接" : "控制面已降级";
  ui.sidebarHealthCopy.textContent = isOk ? ("协议 " + (h.protocol_version || "?") + " · " + nodeCount + " 节点") : String(h.status || "unknown");
  ui.diagnosticsStatus.textContent = isOk ? "正常" : "降级";
  ui.diagnosticsVersion.textContent = "v" + (h.version || "—");
  ui.diagnosticsProtocol.textContent = String(h.protocol_version || "—");
  ui.diagnosticsCounts.textContent = nodeCount + " 节点 / " + state.experiments.length + " 实验";
}

function setHealthIdle(text) {
  ui.healthPill.className = "status-pill status-pill--idle";
  ui.healthPillText.textContent = text;
  if (ui.sidebarHealth) ui.sidebarHealth.setAttribute("data-state", "idle");
  ui.sidebarHealthTitle.textContent = text === "未连接" ? "等待连接" : text;
  ui.sidebarHealthCopy.textContent = "Cluster Token";
  ui.diagnosticsStatus.textContent = text;
}

function setHealthFailure(message) {
  ui.healthPill.className = "status-pill status-pill--fail";
  ui.healthPillText.textContent = "连接异常";
  ui.healthPill.title = message;
  if (ui.sidebarHealth) ui.sidebarHealth.setAttribute("data-state", "fail");
  ui.sidebarHealthTitle.textContent = "连接异常";
  ui.sidebarHealthCopy.textContent = shortError(message);
  ui.diagnosticsStatus.textContent = "连接异常";
}

function renderMetrics() {
  const nodes = state.nodes;
  const onlineCount = nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  const counts = countExperiments();
  const finished = counts.completed + counts.failed;
  const passRate = finished > 0 ? Math.round((counts.completed / finished) * 100) + "% 完成率" : "尚无终态记录";
  ui.metricNodes.textContent = onlineCount + " / " + nodes.length;
  ui.metricNodesSub.textContent = nodes.length ? (onlineCount === nodes.length ? "全部在线" : (nodes.length - onlineCount) + " 台未在线") : "等待接入节点";
  ui.metricExperiments.textContent = String(state.experiments.length);
  ui.metricExperimentsSub.textContent = counts.all ? ("已完成 " + counts.completed + " · " + passRate) : "暂无实验记录";
  ui.metricDrafts.textContent = String(counts.draft);
  ui.metricDraftsSub.textContent = counts.draft ? "等待人工复核启动" : "没有待确认草稿";
  ui.metricRunning.textContent = String(counts.running);
  ui.metricRunningSub.textContent = counts.running ? "实时执行中" : "当前空闲";
}

function renderOverviewRecipes() {
  if (!ui.overviewRecipes) return;
  const recipes = (catalogCache.recipes || []).slice(0, 4);
  if (!recipes.length) {
    ui.overviewRecipes.innerHTML = '<p class="empty-note">连接后将在这里展示快捷场景模板。</p>';
    return;
  }
  ui.overviewRecipes.innerHTML = recipes.map((r) => {
    const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
    return '<button class="quick-recipe-card" type="button" data-quick-recipe="' + esc(r.recipe_id) + '">' +
      '<div><strong>' + esc(String(r.title || r.recipe_id).split("(")[0].trim()) + '</strong><p>' + esc(r.target_use_case || r.description || "") + '</p></div>' +
      '<div class="quick-recipe-meta"><span>' + count + ' 个原子实验</span><span>立即编排</span></div>' +
    '</button>';
  }).join("");
}

function renderOverview() {
  if (!ui.overviewHero) return;
  const nodes = state.nodes;
  const exps = state.experiments;
  const counts = countExperiments();
  const onlineNodes = nodes.filter((n) => String(n.status || "").toLowerCase() === "online");
  const onlineCount = onlineNodes.length;
  const totalCards = nodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
  const onlineCards = onlineNodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
  const capPct = totalCards > 0 ? Math.round((onlineCards / totalCards) * 100) : 0;
  const onlinePct = nodes.length > 0 ? Math.round((onlineCount / nodes.length) * 100) : 0;

  // Situation-driven Hero state
  if (!nodes.length) {
    ui.overviewHero.setAttribute("data-mood", "empty");
    ui.overviewHeroBadge.textContent = "待接入算力";
    ui.overviewHeroTitle.textContent = "先接入第一台算力节点";
    ui.overviewHeroSub.textContent = "支持 SSH 一键推送部署、手动注册或生成离线自举命令。节点上线后即可发起评测。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-hero-action="add-ssh">SSH 接入节点</button>' +
      '<button class="btn btn--secondary" type="button" data-hero-action="add-bootstrap">离线自举命令</button>';
  } else if (counts.running > 0) {
    ui.overviewHero.setAttribute("data-mood", "running");
    ui.overviewHeroBadge.textContent = "正在执行";
    ui.overviewHeroTitle.textContent = counts.running + " 项评测正在运行";
    ui.overviewHeroSub.textContent = onlineCount + " 台节点在线提供 " + onlineCards + " 卡算力；可实时跟踪阶段进度与门禁结论。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-hero-action="view-running">查看运行中任务</button>' +
      '<button class="btn btn--secondary" type="button" data-view-target="activity">打开实时事件流</button>';
  } else if (counts.draft > 0) {
    ui.overviewHero.setAttribute("data-mood", "draft");
    ui.overviewHeroBadge.textContent = "等待复核";
    ui.overviewHeroTitle.textContent = counts.draft + " 份草稿等待确认启动";
    ui.overviewHeroSub.textContent = "所有草稿在人工复核前均不会产生压测流量；确认后将自动按阶段流水线执行。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-hero-action="view-drafts">前往复核草稿</button>' +
      '<button class="btn btn--secondary" type="button" data-view-target="compose">继续新建实验</button>';
  } else if (onlineCount === 0) {
    ui.overviewHero.setAttribute("data-mood", "offline");
    ui.overviewHeroBadge.textContent = "节点离线";
    ui.overviewHeroTitle.textContent = "已注册节点当前均未在线";
    ui.overviewHeroSub.textContent = "请检查目标机 Agent 服务心跳，或在节点页重装/推送 Agent。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-view-target="nodes">排查算力节点</button>' +
      '<button class="btn btn--secondary" type="button" data-hero-action="add-ssh">添加新节点</button>';
  } else {
    ui.overviewHero.setAttribute("data-mood", "ready");
    ui.overviewHeroBadge.textContent = "集群就绪";
    ui.overviewHeroTitle.textContent = onlineCount + " 台节点在线 · " + onlineCards + " 卡可用";
    ui.overviewHeroSub.textContent = "集群当前空闲，可直接选用下方场景模板或进入可视化编排台发起新一轮评测。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-view-target="compose">新建实验</button>' +
      '<button class="btn btn--secondary" type="button" data-view-target="nodes">管理节点</button>';
  }

  ui.overviewCapacityLabel.textContent = totalCards ? (onlineCards + " / " + totalCards + " 卡可用") : "尚未上报卡数";
  ui.overviewCapacityFill.style.width = capPct + "%";
  ui.overviewCapacityRing.style.setProperty("--ring", onlinePct + "%");
  ui.overviewHeroPercent.textContent = onlinePct + "%";

  // Contextual attention bar
  const runningExp = exps.find((e) => ["RUNNING", "CONFIRMED"].includes(String(e.status || "").toUpperCase()));
  const draftExp = exps.find((e) => String(e.status || "").toUpperCase() === "DRAFT");
  if (runningExp) {
    ui.overviewAttention.hidden = false;
    ui.overviewAttention.setAttribute("data-tone", "running");
    ui.overviewAttention.innerHTML =
      '<div class="overview-callout-copy"><strong>正在运行：' + esc(runningExp.name || runningExp.experiment_id) + '</strong><span>点击右侧按钮实时查看阶段指标与遥测进度。</span></div>' +
      '<div class="overview-callout-actions"><button class="btn btn--primary btn--small" type="button" data-overview-detail="' + esc(runningExp.experiment_id) + '">打开实时详情</button></div>';
  } else if (draftExp) {
    ui.overviewAttention.hidden = false;
    ui.overviewAttention.setAttribute("data-tone", "draft");
    ui.overviewAttention.innerHTML =
      '<div class="overview-callout-copy"><strong>待复核草稿：' + esc(draftExp.name || draftExp.experiment_id) + '</strong><span>草稿未确认前不会产生任何流量。</span></div>' +
      '<div class="overview-callout-actions">' +
        '<button class="btn btn--secondary btn--small" type="button" data-overview-detail="' + esc(draftExp.experiment_id) + '">查看计划</button>' +
        '<button class="btn btn--primary btn--small" type="button" data-overview-confirm="' + esc(draftExp.experiment_id) + '">复核并启动</button>' +
      '</div>';
  } else {
    ui.overviewAttention.hidden = true;
  }

  // Nav badges
  if (ui.navRunsBadge) {
    const active = counts.draft + counts.running;
    ui.navRunsBadge.hidden = active === 0;
    ui.navRunsBadge.textContent = String(active);
  }
  if (ui.navNodesBadge) {
    ui.navNodesBadge.hidden = nodes.length === 0;
    ui.navNodesBadge.textContent = onlineCount + "/" + nodes.length;
  }

  // Recent experiments
  const recent = sortExperiments(exps).slice(0, 5);
  ui.overviewRecent.innerHTML = recent.length ? recent.map((exp) => {
    const id = String(exp.experiment_id || "");
    const st = String(exp.status || "UNKNOWN");
    const quickBtn = st.toUpperCase() === "DRAFT"
      ? '<button class="btn btn--accent btn--small" type="button" data-overview-confirm="' + esc(id) + '">确认</button>' : "";
    return '<div class="overview-run">' +
      '<button class="overview-run-main" type="button" data-overview-detail="' + esc(id) + '">' +
        '<span class="overview-run-name">' + esc(exp.name || "未命名实验") + '</span>' +
        '<span class="overview-run-id">' + esc(id) + '</span>' +
      '</button>' +
      expBadge(st) +
      '<span class="overview-run-time">' + esc(formatDateTime(exp.created_at)) + '</span>' +
      quickBtn +
    '</div>';
  }).join("") : '<p class="empty-note">还没有实验记录。前往「新建实验」生成第一份草稿。</p>';

  // Fleet snapshot
  ui.overviewFleetNote.textContent = nodes.length ? (onlineCount + " / " + nodes.length + " 在线 · " + onlineCards + " 卡可用") : "尚无节点注册";
  ui.overviewFleet.innerHTML = nodes.length ? nodes.slice(0, 4).map((n) => {
    const st = String(n.status || "unknown").toLowerCase();
    return '<button class="overview-node' + (st === "online" ? "" : " is-offline") + '" type="button" data-overview-node="' + esc(n.node_id) + '">' +
      '<span class="overview-node-head"><span class="overview-node-id">' + esc(n.node_id) + '</span>' + nodeBadge(st) + '</span>' +
      '<span class="overview-node-meta">' + esc(vendorLabel(n.vendor) + " · " + (n.card_count !== undefined ? n.card_count + " 卡" : "—")) + '</span>' +
    '</button>';
  }).join("") : '<p class="empty-note">尚未接入算力节点。</p>';
}

function renderAll() {
  renderHealthFromState();
  renderNodeSelect();
  renderMetrics();
  renderFleet();
  renderLedger();
  ui.lastUpdated.textContent = state.lastUpdated ? ("上次同步 " + formatClock(state.lastUpdated)) : "—";
  renderOverview();
  renderOverviewRecipes();
  syncJourney();
}

// Public /v1/health live probe for Connect Screen (no fake topology!)
async function probePublicHealth() {
  if (!ui.probeIndicator) return;
  ui.probeIndicator.setAttribute("data-state", "probing");
  ui.probeStatusTitle.textContent = "正在探测控制面…";
  try {
    const resp = await fetch("/v1/health", { cache: "no-store" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const h = await resp.json();
    const ok = String(h.status || "").toLowerCase() === "ok";
    ui.probeIndicator.setAttribute("data-state", ok ? "ok" : "fail");
    ui.probeStatusTitle.textContent = ok ? "控制面在线，可验证连接" : ("控制面状态：" + (h.status || "degraded"));
    ui.probeVersion.textContent = "v" + (h.version || "—");
    ui.probeProtocol.textContent = String(h.protocol_version || "—");
    ui.probeNodes.textContent = h.node_count !== undefined ? String(h.node_count) : "—";
    ui.probeHint.textContent = "实时状态来自公开健康端点 /v1/health · " + formatClock(new Date());
  } catch (err) {
    ui.probeIndicator.setAttribute("data-state", "fail");
    ui.probeStatusTitle.textContent = "暂无法访问控制面";
    ui.probeVersion.textContent = "—";
    ui.probeProtocol.textContent = "—";
    ui.probeNodes.textContent = "—";
    ui.probeHint.textContent = "请确认控制面服务正在运行且网络可达，然后点击右上角重试。";
  }
}

function showConnectError(msg) {
  ui.connectError.textContent = msg;
  ui.connectError.hidden = false;
  ui.tokenInput.setAttribute("aria-invalid", "true");
}

function hideConnectError() {
  ui.connectError.hidden = true;
  ui.connectError.textContent = "";
  ui.tokenInput.setAttribute("aria-invalid", "false");
}

function openConnectScreen() {
  hideConnectError();
  ui.connectScreen.hidden = false;
  ui.mainContent.hidden = true;
  ui.btnConnectBack.hidden = !state.connected;
  ui.tokenInput.value = getToken();
  ui.connectProgress.textContent = state.connected ? "已连接，可更换令牌重新验证" : "等待凭据";
  ui.connectProgressDot.className = "connect-progress-dot" + (state.connected ? " is-ok" : "");
  void probePublicHealth();
  window.requestAnimationFrame(() => { ui.tokenInput.focus(); ui.tokenInput.select(); });
}

async function attemptConnect(rawToken, auto) {
  if (ui.btnSaveToken.disabled) return false;
  const token = String(rawToken || "").trim();
  hideConnectError();
  if (!token) {
    showConnectError("请输入 Cluster Token 后再连接。");
    ui.tokenInput.focus();
    return false;
  }
  ui.btnSaveToken.disabled = true;
  ui.btnSaveToken.textContent = "验证中…";
  ui.connectProgress.textContent = auto ? "正在恢复会话连接…" : "正在验证令牌权限…";
  ui.connectProgressDot.className = "connect-progress-dot is-busy";
  try {
    const [health] = await Promise.all([
      fetchJson("/v1/health", {}, token),
      fetchJson("/v1/nodes", {}, token)
    ]);
    setToken(token);
    state.connected = true;
    state.health = health;
    ui.btnRefresh.disabled = false;
    ui.connectScreen.hidden = true;
    ui.mainContent.hidden = false;
    ui.btnConnectBack.hidden = true;
    ui.connectProgressDot.className = "connect-progress-dot is-ok";
    await refreshAll();
    const hasHash = Object.prototype.hasOwnProperty.call(VIEW_META, String(window.location.hash || "").replace(/^#/, ""));
    if (!hasHash && !auto) {
      const online = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
      state.view = online === 0 ? "nodes" : "overview";
    }
    setView(state.view, { skipHistory: hasHash, preserveScroll: true });
    await loadAtomCatalog();
    connectSSE();
    return true;
  } catch (err) {
    ui.connectProgressDot.className = "connect-progress-dot is-fail";
    ui.connectProgress.textContent = state.connected ? "新令牌未通过验证，原连接保留" : "连接失败";
    if (!state.connected) { setHealthIdle("未连接"); ui.btnRefresh.disabled = true; }
    showConnectError(friendlyError(err));
    return false;
  } finally {
    ui.btnSaveToken.disabled = false;
    ui.btnSaveToken.textContent = "连接并载入";
  }
}

function scheduleRefresh(delay) {
  if (!state.connected) return;
  window.clearTimeout(refreshTimer);
  refreshTimer = window.setTimeout(() => { refreshTimer = 0; void refreshAll(); }, delay || 250);
}

async function refreshAll() {
  if (!state.connected) return false;
  if (refreshPromise) { refreshQueued = true; return refreshPromise; }
  refreshPromise = (async () => {
    try {
      const [health, nodes, exps] = await Promise.all([
        fetchJson("/v1/health"),
        fetchJson("/v1/nodes"),
        fetchJson("/v1/experiments")
      ]);
      state.health = health;
      state.nodes = Array.isArray(nodes) ? nodes : [];
      state.experiments = Array.isArray(exps) ? exps : [];
      state.lastUpdated = new Date();
      renderAll();
      // Auto-refresh open detail drawer when viewing a running experiment
      if (ui.detailPanel && ui.detailPanel.open && state.activeDetailExpId && ["RUNNING", "CONFIRMED"].includes(state.activeDetailStatus)) {
        void loadExperimentDetail(state.activeDetailExpId, { silent: true });
      }
      return true;
    } catch (err) {
      setHealthFailure(friendlyError(err));
      if (!state.lastRefreshErrorAt || Date.now() - state.lastRefreshErrorAt > 15000) {
        state.lastRefreshErrorAt = Date.now();
        showToast("刷新失败：" + friendlyError(err), "error");
      }
      return false;
    } finally {
      refreshPromise = null;
      if (refreshQueued) { refreshQueued = false; scheduleRefresh(200); }
    }
  })();
  return refreshPromise;
}

async function handleManualRefresh() {
  if (!state.connected || manualRefreshBusy) return;
  manualRefreshBusy = true;
  ui.btnRefresh.disabled = true;
  ui.btnRefresh.textContent = "刷新中…";
  try {
    const ok = await refreshAll();
    if (ok) { await loadAtomCatalog(); showToast("已同步节点、实验与评测目录。", "ok"); }
  } finally {
    manualRefreshBusy = false;
    ui.btnRefresh.disabled = !state.connected;
    ui.btnRefresh.textContent = "刷新";
  }
}

function wireWorkspaceEvents() {
  initWorkspaceUi();
  ui.btnReprobeHealth.addEventListener("click", () => { void probePublicHealth(); });
  ui.connectForm.addEventListener("submit", (ev) => { ev.preventDefault(); void attemptConnect(ui.tokenInput.value, false); });
  ui.tokenInput.addEventListener("input", () => { if (!ui.connectError.hidden) hideConnectError(); });
  ui.btnOpenConnect.addEventListener("click", openConnectScreen);
  ui.btnActivityConnect.addEventListener("click", openConnectScreen);
  ui.btnConnectBack.addEventListener("click", () => { ui.connectScreen.hidden = true; ui.mainContent.hidden = false; setView(state.view, { skipHistory: true }); });
  ui.btnRefresh.addEventListener("click", () => { void handleManualRefresh(); });
  ui.healthPill.addEventListener("click", () => { if (state.connected) setView("activity"); else openConnectScreen(); });

  // Event delegation for any [data-view-target] button including dynamic hero buttons
  document.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-view-target]") : null;
    if (!btn || !state.connected) return;
    ev.preventDefault();
    setView(btn.getAttribute("data-view-target") || "overview");
  });

  ui.overviewHeroActions.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-hero-action]") : null;
    if (!btn) return;
    const act = btn.getAttribute("data-hero-action");
    if (act === "add-ssh") openAddNodeDialog(null, "ssh");
    else if (act === "add-bootstrap") openAddNodeDialog(null, "bootstrap");
    else if (act === "view-running") { state.filter = "running"; renderLedger(); setView("runs"); }
    else if (act === "view-drafts") { state.filter = "draft"; renderLedger(); setView("runs"); }
  });

  document.querySelectorAll(".readout-cell[data-kpi-target]").forEach((cell) => {
    cell.addEventListener("click", () => {
      if (!state.connected) return;
      const target = cell.getAttribute("data-kpi-target");
      const filter = cell.getAttribute("data-kpi-filter");
      if (target === "runs" && filter) { state.filter = filter; state.query = ""; ui.expSearch.value = ""; renderLedger(); }
      setView(target);
    });
  });

  ui.overviewRecipes.addEventListener("click", (ev) => {
    const card = ev.target instanceof Element ? ev.target.closest("[data-quick-recipe]") : null;
    if (!card) return;
    applyRecipe(card.getAttribute("data-quick-recipe"));
    setView("compose");
  });

  document.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const det = el.closest("[data-overview-detail]");
    if (det) { void loadExperimentDetail(det.getAttribute("data-overview-detail")); return; }
    const cf = el.closest("[data-overview-confirm]");
    if (cf) { void runActionTrigger(cf, "confirm", cf.getAttribute("data-overview-confirm")); return; }
    const nd = el.closest("[data-overview-node]");
    if (nd) highlightNode(nd.getAttribute("data-overview-node"));
  });

  window.addEventListener("hashchange", () => {
    if (state.connected) setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
  });
}
