"use strict";
// Navigation router, single-primary dynamic header, live health probe and merged overview cockpit.

const VIEW_META = {
  overview: { title: "总览", subtitle: "实时态势与算力容量。" },
  compose: { title: "单次压测", subtitle: "编排单次基准压测、原子阶段与发压策略。" },
  studies: { title: "A/B/N 对照", subtitle: "多臂对照设计、门禁流转、记分卡与采纳闭环。" },
  runs: { title: "实验记录", subtitle: "筛选复核草稿、遥测详情与批量勾选导出。" },
  nodes: { title: "算力节点", subtitle: "节点状态、实时观测与 SSH/离线接入。" },
  services: { title: "推理服务", subtitle: "逻辑推理服务目录、拓扑归属与快速发压入口。" },
  topology: { title: "集群拓扑", subtitle: "跨节点引擎架构、PD/DP 分离与端点流向。" },
  activity: { title: "实时动态", subtitle: "状态变更事件流与控制面诊断。" },
  offline: { title: "离线分析", subtitle: "打包导出全量运行快照、导入离线镜像包，并按批次复盘实验与分实例指标。" }
};

function initWorkspaceUi() {
  ui.healthPill = $("health-pill");
  ui.healthPillText = $("health-pill-text");
  ui.healthPillLive = $("health-pill-live");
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
  ui.navItems = Array.from(document.querySelectorAll(".nav-item, .mobile-tab"));
  ui.pageTitle = $("page-title");
  ui.pageSubtitle = $("page-subtitle");
  ui.topbarViewCrumb = $("topbar-view-crumb");
  ui.btnHeaderPrimary = $("btn-header-primary");
  ui.btnOpenCreateStudy = $("btn-open-create-study");
  ui.btnOpenAddNode = $("btn-open-add-node");
  ui.btnSyncServices = $("btn-sync-services");
  ui.btnOpenAddService = $("btn-open-add-service");
  ui.btnRefreshTopology = $("btn-refresh-topology");
  ui.btnEventsPause = $("btn-events-pause");
  ui.btnEventsClear = $("btn-events-clear");
  ui.sseStatusPill = $("sse-status-pill");
  ui.sidebarNav = $("sidebar-nav");
  ui.navStudiesBadge = $("nav-studies-badge");
  ui.navRunsBadge = $("nav-runs-badge");
  ui.navNodesBadge = $("nav-nodes-badge");
  ui.navOfflinePill = $("nav-offline-pill");
  ui.sidebarRuntimeCard = $("sidebar-runtime-card");
  ui.sidebarRuntimeTitle = $("sidebar-runtime-title");
  ui.sidebarRuntimeSub = $("sidebar-runtime-sub");
  ui.sidebarTooltip = $("sidebar-tooltip");
  ui.btnSidebarToggle = $("btn-sidebar-toggle");
  ui.brandVersion = $("brand-version");
  ui.lastUpdated = $("last-updated");
  ui.overviewHero = $("overview-hero");
  ui.overviewHeroBadge = $("overview-hero-badge");
  ui.overviewHeroMeta = $("overview-hero-meta");
  ui.overviewHeroTitle = $("overview-hero-title");
  ui.overviewHeroSub = $("overview-hero-sub");
  ui.overviewCapacityLabel = $("overview-capacity-label");
  ui.overviewCapacityFill = $("overview-capacity-fill");
  ui.overviewCapacityRing = $("overview-capacity-ring");
  ui.overviewHeroPercent = $("overview-hero-percent");
  ui.overviewHeroRingCaption = $("overview-hero-ring-caption");
  ui.overviewHeroActions = $("overview-hero-actions");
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
  const raw = String(window.location.hash || "").replace(/^#/, "").split("?")[0];
  return Object.prototype.hasOwnProperty.call(VIEW_META, raw) ? raw : "overview";
}

function syncHeaderControls(target) {
  const view = target || (typeof state !== "undefined" && state.view) || "overview";
  const admin = typeof isAdmin === "function" ? isAdmin() : true;
  const hasRuns = typeof state !== "undefined" && Array.isArray(state.experiments) && state.experiments.length > 0;
  const hasStudy = typeof studyUi !== "undefined" && Boolean(studyUi.currentStudy);
  if (ui.btnHeaderPrimary) ui.btnHeaderPrimary.hidden = !(view === "runs" && hasRuns);
  if (ui.btnOpenCreateStudy) ui.btnOpenCreateStudy.hidden = !(view === "studies" && hasStudy);
  if (ui.btnOpenAddNode) ui.btnOpenAddNode.hidden = view !== "nodes" || !admin;
  if (ui.btnSyncServices) ui.btnSyncServices.hidden = view !== "services";
  if (ui.btnOpenAddService) ui.btnOpenAddService.hidden = view !== "services" || !admin;
  if (ui.btnRefreshTopology) ui.btnRefreshTopology.hidden = view !== "topology" || !admin;
  if (ui.btnEventsPause) ui.btnEventsPause.hidden = view !== "activity";
  if (ui.btnEventsClear) ui.btnEventsClear.hidden = view !== "activity";
  if (ui.sseStatusPill) ui.sseStatusPill.hidden = view !== "activity";
  const composeAddNode = $("btn-compose-add-node"); if (composeAddNode) composeAddNode.hidden = !admin;
}

function setView(viewName, options) {
  const opts = options || {};
  const target = Object.prototype.hasOwnProperty.call(VIEW_META, viewName) ? viewName : "overview";
  const meta = VIEW_META[target];
  state.view = target;
  ui.viewPanels.forEach((p) => { p.hidden = p.getAttribute("data-view-panel") !== target; });
  const ph = document.querySelector(".page-header"); if (ph) ph.dataset.view = target;
  ui.navItems.forEach((item) => {
    const active = item.getAttribute("data-view-target") === target;
    item.classList.toggle("is-active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  if (ui.pageTitle) ui.pageTitle.textContent = meta.title;
  if (ui.topbarViewCrumb) ui.topbarViewCrumb.textContent = meta.title;
  if (ui.pageSubtitle) {
    if (target === "nodes" && state.nodes.length) {
      const online = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
      const cards = state.nodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
      ui.pageSubtitle.textContent = online + " / " + state.nodes.length + " 在线 · " + cards + " 卡";
    } else {
      ui.pageSubtitle.textContent = meta.subtitle;
    }
  }
  syncHeaderControls(target);
  document.title = meta.title + " · InferBench";
  if (target === "services" && typeof loadServices === "function") void loadServices();
  if (target === "topology" && typeof loadGlobalTopology === "function") void loadGlobalTopology();
  if (target === "activity" && typeof clearActivityUnread === "function") clearActivityUnread();
  if (target === "studies" && typeof loadStudies === "function") void loadStudies();
  if (target === "offline" && typeof applyOfflineRouteParams === "function" && !opts.skipOfflineSync) applyOfflineRouteParams();
  if (!opts.skipHistory) {
    const nextUrl = window.location.pathname + window.location.search + (target === "overview" ? "" : "#" + target);
    window.history.replaceState(null, "", nextUrl);
  }
  if (!opts.preserveScroll) window.scrollTo({ top: 0, behavior: "auto" });
}

function syncSidebarRuntime(mode, title, sub) {
  document.documentElement.dataset.runtimeMode = mode === "offline" ? "offline" : "online";
  if (ui.navOfflinePill) ui.navOfflinePill.hidden = mode !== "offline";
  if (!ui.sidebarRuntimeCard) return;
  ui.sidebarRuntimeCard.hidden = !state.connected && mode === "idle";
  ui.sidebarRuntimeCard.dataset.mode = mode;
  if (ui.sidebarRuntimeTitle) ui.sidebarRuntimeTitle.textContent = title;
  if (ui.sidebarRuntimeSub) ui.sidebarRuntimeSub.textContent = sub;
  ui.sidebarRuntimeCard.setAttribute("data-tooltip", title + (sub ? " · " + sub : ""));
}

function setHealthStatusText(text) {
  if (ui.healthPillText) ui.healthPillText.textContent = text;
  if (ui.healthPillLive && ui.healthPillLive.textContent !== text) ui.healthPillLive.textContent = text;
}

function renderHealthFromState() {
  if (!state.connected) { setHealthIdle("未连接"); return; }
  const h = state.health || {};
  const isOk = String(h.status || "").toLowerCase() === "ok";
  const isOffline = String(h.runtime_mode || "online").toLowerCase() === "offline";
  const nodeCount = h.node_count !== undefined ? h.node_count : state.nodes.length;
  const onlineNodes = state.nodes.length
    ? state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length
    : nodeCount;
  const verLabel = h.version ? ("v" + h.version) : "v—";
  const mirrorLabel = h.active_mirror_batch
    ? (h.active_mirror_batch.bundle_label || h.active_mirror_batch.batch_id)
    : "待导入镜像";
  ui.healthPill.className = "status-pill " + (isOk ? "status-pill--ok" : "status-pill--fail");
  setHealthStatusText(isOffline
    ? ("离线分析 · " + mirrorLabel)
    : (isOk ? ("在线 · " + nodeCount + " 节点") : ("降级 · " + (h.status || "未知"))));
  if (isOffline) {
    syncSidebarRuntime("offline", "离线镜像模式", mirrorLabel);
  } else if (isOk) {
    syncSidebarRuntime("online", "在线集群", nodeCount ? (onlineNodes + " / " + nodeCount + " 节点在线") : "控制面就绪");
  } else {
    syncSidebarRuntime("degraded", "控制面降级", String(h.status || "状态异常"));
  }
  if (typeof renderMirrorBanner === "function") renderMirrorBanner();
  if (ui.btnOpenConnect) {
    setBtnLabel(ui.btnOpenConnect, "凭据");
    ui.btnOpenConnect.title = "更换访问令牌";
    ui.btnOpenConnect.className = "btn btn--toolbar";
  }

  if (ui.brandVersion) {
    ui.brandVersion.hidden = !h.version;
    ui.brandVersion.textContent = verLabel;
    ui.brandVersion.title = "控制面 " + verLabel + " · 协议 " + (h.protocol_version || "—");
  }
  ui.diagnosticsStatus.textContent = isOk ? "正常" : "降级";
  ui.diagnosticsVersion.textContent = verLabel;
  ui.diagnosticsProtocol.textContent = String(h.protocol_version || "—");
  ui.diagnosticsCounts.textContent = nodeCount + " 节点 / " + state.experiments.length + " 实验";
  if (ui.overviewHeroMeta) {
    ui.overviewHeroMeta.hidden = false;
    ui.overviewHeroMeta.textContent = "v" + (h.version || "—") + " · 协议 " + (h.protocol_version || "—");
  }
}

function setHealthIdle(text) {
  ui.healthPill.className = "status-pill status-pill--idle";
  setHealthStatusText(text);
  syncSidebarRuntime("idle", text, "等待接入控制面");
  if (ui.btnOpenConnect) {
    setBtnLabel(ui.btnOpenConnect, "连接");
    ui.btnOpenConnect.title = "连接控制面";
    ui.btnOpenConnect.className = "btn btn--toolbar btn--connect";
  }

  if (ui.brandVersion) {
    ui.brandVersion.hidden = true;
    ui.brandVersion.textContent = "";
    ui.brandVersion.title = "控制面版本";
  }
  ui.diagnosticsStatus.textContent = text;
  if (ui.overviewHeroMeta) ui.overviewHeroMeta.hidden = true;
}

function setHealthFailure(message, maintenance) {
  const lbl = maintenance ? "升级重启中" : "连接异常";
  ui.healthPill.className = "status-pill " + (maintenance ? "status-pill--warn" : "status-pill--fail");
  setHealthStatusText(lbl);
  ui.healthPill.title = message;
  syncSidebarRuntime(maintenance ? "idle" : "degraded", lbl, message || "控制面不可达");
  ui.diagnosticsStatus.textContent = lbl;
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

  const runningExp = exps.find((e) => ["RUNNING", "CONFIRMED"].includes(String(e.status || "").toUpperCase()));
  const draftExp = exps.find((e) => String(e.status || "").toUpperCase() === "DRAFT");
  const admin = typeof isAdmin === "function" ? isAdmin() : true;
  const canCtrl = (exp) => (typeof canControlExperiment === "function" ? canControlExperiment(exp) : admin);

  const isOfflineMode = String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
  const activeBatch = state.health && state.health.active_mirror_batch;
  const overviewPanel = $("view-overview");
  if (overviewPanel) overviewPanel.classList.toggle("is-offline-mode", isOfflineMode);
  if (isOfflineMode) {
    ui.overviewHero.setAttribute("data-mood", activeBatch ? "ready" : "empty");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-package", "ui-icon--xs") + "<span>离线镜像分析</span>";
    ui.overviewHeroTitle.textContent = activeBatch
      ? ("当前镜像批次：" + (activeBatch.bundle_label || activeBatch.batch_id))
      : "导入首份集群运行镜像包";
    ui.overviewHeroSub.textContent = activeBatch
      ? ("来源 " + (activeBatch.source_cluster_id || "未知集群") + " · 快照 " + formatDateTime(activeBatch.snapshot_at) + " · 共 " + exps.length + " 项实验与 " + nodes.length + " 台镜像节点。")
      : "当前以离线分析模式运行，请上传导出的 .tar.gz 镜像包以恢复集群态势、实验记录与分实例指标。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-hero-action="offline-import">' + iconSvg("ic-upload", "ui-icon--xs") + '<span class="btn-label">导入新镜像</span></button>' +
      '<button class="btn btn--secondary" type="button" data-hero-action="offline-history">' + iconSvg("ic-clock", "ui-icon--xs") + '<span class="btn-label">切换批次与指标</span></button>';
  } else if (!nodes.length) {
    ui.overviewHero.setAttribute("data-mood", "empty");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-alert", "ui-icon--xs") + "<span>待接入</span>";
    ui.overviewHeroTitle.textContent = admin ? "接入首台算力节点" : "等待管理员接入算力节点";
    ui.overviewHeroSub.textContent = admin
      ? "支持 SSH 一键部署或生成离线自举命令，上线即可开始评测。"
      : "当前集群尚未接入在线算力节点，请联系管理员部署节点后再发起实验。";
    ui.overviewHeroActions.innerHTML = admin
      ? '<button class="btn btn--primary" type="button" data-hero-action="add-ssh">' + iconSvg("ic-terminal", "ui-icon--xs") + '<span class="btn-label">SSH 一键部署</span></button>' +
        '<button class="btn btn--secondary" type="button" data-hero-action="add-bootstrap">' + iconSvg("ic-download", "ui-icon--xs") + '<span class="btn-label">离线自举命令</span></button>'
      : '';
  } else if (runningExp) {
    ui.overviewHero.setAttribute("data-mood", "running");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-bolt", "ui-icon--xs") + "<span>正在运行</span>";
    ui.overviewHeroTitle.textContent = counts.running > 1 ? (counts.running + " 项评测正在运行") : (runningExp.name || runningExp.experiment_id);
    ui.overviewHeroSub.textContent = onlineCount + " 台在线，共 " + onlineCards + " 卡提供算力。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-overview-detail="' + esc(runningExp.experiment_id) + '">' + iconSvg("ic-radar", "ui-icon--xs") + '<span class="btn-label">查看实时进度</span></button>' +
      '<button class="btn btn--secondary" type="button" data-view-target="activity">' + iconSvg("ic-nav-activity", "ui-icon--xs") + '<span class="btn-label">实时动态</span></button>';
  } else if (draftExp) {
    const ownDrafts = exps.filter((e) => String(e.status || "").toUpperCase() === "DRAFT" && canCtrl(e));
    ui.overviewHero.setAttribute("data-mood", "draft");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-clock", "ui-icon--xs") + "<span>待确认</span>";
    ui.overviewHeroTitle.textContent = counts.draft + " 份草稿待确认";
    ui.overviewHeroSub.textContent = (draftExp.name || draftExp.experiment_id) + " · 确认前不会产生压测流量。";
    const primaryAct = ownDrafts.length === 1
      ? '<button class="btn btn--primary" type="button" data-overview-confirm="' + esc(ownDrafts[0].experiment_id) + '">' + iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">立即复核启动</span></button>'
      : (ownDrafts.length > 1
        ? '<button class="btn btn--primary" type="button" data-hero-action="view-drafts">' + iconSvg("ic-nav-runs", "ui-icon--xs") + '<span class="btn-label">前往复核草稿</span></button>'
        : '<button class="btn btn--primary" type="button" data-overview-detail="' + esc(draftExp.experiment_id) + '">' + iconSvg("ic-nav-runs", "ui-icon--xs") + '<span class="btn-label">查看草稿计划</span></button>');
    const secondaryAct = ownDrafts.length > 0
      ? '<button class="btn btn--secondary" type="button" data-overview-detail="' + esc((ownDrafts[0] || draftExp).experiment_id) + '">查看计划</button>'
      : '<button class="btn btn--secondary" type="button" data-view-target="compose">单次压测</button>';
    ui.overviewHeroActions.innerHTML = primaryAct + secondaryAct;
  } else if (onlineCount === 0) {
    ui.overviewHero.setAttribute("data-mood", "offline");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-alert", "ui-icon--xs") + "<span>离线</span>";
    ui.overviewHeroTitle.textContent = "算力节点均离线";
    ui.overviewHeroSub.textContent = admin
      ? "检查目标机 Agent 心跳或推送重装。"
      : "当前算力节点暂不可用，请联系管理员检查节点 Agent 心跳。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-view-target="nodes">' + iconSvg("ic-radar", "ui-icon--xs") + '<span class="btn-label">' + (admin ? "排查节点" : "查看节点") + '</span></button>' +
      (admin ? '<button class="btn btn--secondary" type="button" data-hero-action="add-ssh">' + iconSvg("ic-plus", "ui-icon--xs") + '<span class="btn-label">添加节点</span></button>' : '');
  } else {
    ui.overviewHero.setAttribute("data-mood", "ready");
    ui.overviewHeroBadge.innerHTML = iconSvg("ic-check", "ui-icon--xs") + "<span>就绪</span>";
    ui.overviewHeroTitle.textContent = "算力已就绪";
    ui.overviewHeroSub.textContent = onlineCount + " 台在线，共 " + onlineCards + " 卡可用。";
    ui.overviewHeroActions.innerHTML =
      '<button class="btn btn--primary" type="button" data-view-target="compose">' + iconSvg("ic-plus", "ui-icon--xs") + '<span class="btn-label">单次压测</span></button>' +
      '<button class="btn btn--secondary" type="button" data-view-target="studies">' + iconSvg("ic-nav-studies", "ui-icon--xs") + '<span class="btn-label">A/B/N 对照</span></button>';
  }

  if (isOfflineMode) {
    const mirrorPct = activeBatch && nodes.length ? 100 : 0;
    ui.overviewCapacityLabel.textContent = totalCards ? (totalCards + " 卡（镜像快照）") : "离线快照";
    ui.overviewCapacityFill.style.width = mirrorPct + "%";
    ui.overviewCapacityRing.style.setProperty("--ring", mirrorPct + "%");
    ui.overviewCapacityRing.style.setProperty("--ring-ratio", String(mirrorPct / 100));
    ui.overviewHeroPercent.textContent = activeBatch ? (nodes.length + " 台") : "离线";
    if (ui.overviewHeroRingCaption) {
      ui.overviewHeroRingCaption.textContent = activeBatch ? (nodes.length + " 台镜像节点 · " + exps.length + " 项实验") : "等待导入镜像包";
    }
  } else {
    ui.overviewCapacityLabel.textContent = totalCards ? (onlineCards + " / " + totalCards + " 卡") : "—";
    ui.overviewCapacityFill.style.width = capPct + "%";
    ui.overviewCapacityRing.style.setProperty("--ring", onlinePct + "%");
    ui.overviewCapacityRing.style.setProperty("--ring-ratio", String(Math.max(0, Math.min(1, onlinePct / 100))));
    ui.overviewHeroPercent.textContent = onlinePct + "%";
    if (ui.overviewHeroRingCaption) {
      ui.overviewHeroRingCaption.textContent = nodes.length ? (onlineCount + " / " + nodes.length + " 节点在线") : "暂未接入节点";
    }
  }

  if (ui.navRunsBadge) {
    const active = counts.draft + counts.running;
    ui.navRunsBadge.hidden = active === 0;
    ui.navRunsBadge.textContent = String(active);
  }
  if (ui.navNodesBadge) {
    ui.navNodesBadge.hidden = nodes.length === 0;
    ui.navNodesBadge.textContent = onlineCount + "/" + nodes.length;
  }

  const recent = sortExperiments(exps).slice(0, 5);
  ui.overviewRecent.innerHTML = recent.length ? recent.map((exp) => {
    const id = String(exp.experiment_id || "");
    const st = String(exp.status || "UNKNOWN");
    const stUpper = st.toUpperCase();
    const quickBtn = stUpper === "DRAFT" && canCtrl(exp)
      ? '<button class="btn btn--accent btn--small" type="button" data-overview-confirm="' + esc(id) + '">启动</button>' : '<span></span>';
    return '<div class="overview-run" data-status="' + esc(stUpper) + '">' +
      '<button class="overview-run-main" type="button" data-overview-detail="' + esc(id) + '">' +
        '<span class="overview-run-name" title="' + esc(exp.name || "未命名实验") + '">' + esc(exp.name || "未命名实验") + '</span>' +
        '<span class="overview-run-id" title="' + esc(id) + '">' + esc(id) + '</span>' +
      '</button>' +
      expBadge(st) +
      '<span class="overview-run-time">' + esc(formatDateTime(exp.created_at)) + '</span>' +
      quickBtn +
      '<span class="overview-run-chevron" aria-hidden="true">' + iconSvg("ic-chevron-right", "ui-icon--xs") + '</span>' +
    '</div>';
  }).join("") : (
    '<div class="overview-empty-card">' + overviewEmptySvg("runs") +
      '<strong>暂无实验记录</strong><span>从上方场景模板或编排台发起首份基准评测。</span></div>'
  );

  ui.overviewFleetNote.textContent = nodes.length ? (onlineCount + " / " + nodes.length + " 在线 · " + onlineCards + " 卡可用") : "";
  ui.overviewFleet.innerHTML = nodes.length ? nodes.slice(0, 4).map((n) => {
    const st = String(n.status || "unknown").toLowerCase();
    const caps = n.capabilities && typeof n.capabilities === "object" ? n.capabilities : {};
    const cards = Number.isFinite(Number(n.card_count)) ? Math.max(0, Number(n.card_count)) : 0;
    const detail = [vendorLabel(n.vendor), caps.card_model, n.card_count !== undefined ? n.card_count + " 卡" : ""].filter(Boolean).join(" · ");
    const pipsCount = Math.min(8, Math.max(0, cards));
    const nh = typeof ibEvaluateNodeHealth === "function" ? ibEvaluateNodeHealth(n) : null;
    const hCls = nh ? (nh.level === "danger" ? " is-health-danger" : (nh.level === "warn" ? " is-health-warn" : (nh.level === "ok" ? " is-health-ok" : ""))) : "";
    const hTag = nh && (nh.level === "danger" || nh.level === "warn") ? ('<em class="' + (nh.level === "danger" ? "is-danger" : "is-warn") + '">' + (nh.level === "danger" ? "告警" : "预警") + '</em>') : "";
    const hTip = nh && nh.reasons.length ? (' title="' + esc(nh.reasons.join(" · ")) + '"') : "";
    const pips = (pipsCount > 0 || hTag)
      ? '<span class="overview-node-pips" aria-hidden="true">' + Array.from({ length: pipsCount }, () => '<i></i>').join("") + (cards > 8 ? '<em>+' + (cards - 8) + '</em>' : '') + hTag + '</span>'
      : '';
    return '<button class="overview-node' + hCls + (st === "online" ? "" : " is-offline") + '" type="button" data-overview-node="' + esc(n.node_id) + '"' + hTip + '>' +
      '<span class="overview-node-head"><span class="overview-node-id" title="' + esc(n.node_id) + '">' + esc(n.node_id) + '</span>' + nodeBadge(st) + '</span>' +
      '<span class="overview-node-meta" title="' + esc(detail) + '">' + esc(detail) + '</span>' +
      pips +
    '</button>';
  }).join("") : (
    '<div class="overview-empty-card overview-empty-card--wide">' +
      overviewEmptySvg("nodes") +
      '<strong>暂未接入算力节点</strong>' +
      '<span>' + (admin ? '前往节点页通过 SSH 一键部署或离线自举接入。' : '请联系管理员接入在线算力节点。') + '</span>' +
      (admin ? '<button class="btn btn--secondary btn--small" type="button" data-view-target="nodes">' + iconSvg("ic-server", "ui-icon--xs") + '<span class="btn-label">管理节点</span></button>' : '') +
    '</div>'
  );
}

function renderAll() {
  renderHealthFromState();
  renderNodeSelect();
  renderMetrics();
  renderFleet();
  if (typeof renderUpgradeUi === "function") renderUpgradeUi();
  renderLedger();
  if (typeof renderActivityTimeline === "function" && state.view === "activity") renderActivityTimeline();
  if (ui.lastUpdated) {
    const ts = state.lastUpdated ? formatClock(state.lastUpdated) : "";
    ui.lastUpdated.textContent = ts || "—";
    ui.lastUpdated.title = ts ? ("最近同步于 " + ts) : "尚未同步";
  }
  if (state.view === "nodes" && state.nodes.length) {
    const online = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
    const cards = state.nodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
    ui.pageSubtitle.textContent = online + " / " + state.nodes.length + " 在线 · " + cards + " 卡";
  }
  renderOverview();
  renderOverviewRecipes();
  if (typeof fetchAndRenderClusterOverviewStrip === "function") void fetchAndRenderClusterOverviewStrip();
  syncJourney();
}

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
    ui.probeStatusTitle.textContent = ok ? "控制面在线" : ("状态：" + (h.status || "降级"));
    ui.probeVersion.textContent = "v" + (h.version || "—");
    ui.probeProtocol.textContent = String(h.protocol_version || "—");
    ui.probeNodes.textContent = h.node_count !== undefined ? String(h.node_count) : "—";
    ui.probeHint.textContent = "实时探活 · " + formatClock(new Date());
  } catch (err) {
    ui.probeIndicator.setAttribute("data-state", "fail");
    ui.probeStatusTitle.textContent = "暂无法访问控制面";
    ui.probeVersion.textContent = "—";
    ui.probeProtocol.textContent = "—";
    ui.probeNodes.textContent = "—";
    ui.probeHint.textContent = "请确认服务正在运行且网络可达后重试。";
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
  delete document.documentElement.dataset.boot;
  hideConnectError();
  document.body.classList.add("is-connect-view");
  ui.connectScreen.hidden = false;
  ui.mainContent.hidden = true;
  ui.btnConnectBack.hidden = !state.connected;
  ui.tokenInput.value = getToken();
  if (ui.connectProgress) ui.connectProgress.textContent = state.connected ? "已登录，可更换令牌" : "输入令牌即可登录";
  if (ui.connectProgressDot) ui.connectProgressDot.className = "connect-progress-dot" + (state.connected ? " is-ok" : "");
  void probePublicHealth();
  window.requestAnimationFrame(() => { ui.tokenInput.focus(); ui.tokenInput.select(); });
}

async function attemptConnect(rawToken, auto) {
  if (ui.btnSaveToken.disabled) return false;
  const token = String(rawToken || "").trim();
  hideConnectError();
  if (!token) {
    delete document.documentElement.dataset.boot;
    showConnectError("请输入访问令牌后再验证。");
    ui.tokenInput.focus();
    return false;
  }
  ui.btnSaveToken.disabled = true;
  setBtnLabel(ui.btnSaveToken, "验证中…");
  if (ui.connectProgress) ui.connectProgress.textContent = auto ? "正在恢复会话…" : "正在验证令牌…";
  if (ui.connectProgressDot) ui.connectProgressDot.className = "connect-progress-dot is-busy";
  try {
    const [health, nodes, me, exps] = await Promise.all([
      fetchJson("/v1/health", {}, token),
      fetchJson("/v1/nodes", {}, token),
      fetchJson("/v1/me", {}, token).catch(() => null),
      fetchJson("/v1/experiments", {}, token).catch(() => [])
    ]);
    setToken(token);
    state.connected = true;
    state.health = health;
    state.nodes = Array.isArray(nodes) ? nodes : [];
    state.experiments = Array.isArray(exps) ? exps : [];
    state.lastUpdated = new Date();
    if (typeof setCurrentPrincipal === "function") setCurrentPrincipal(me || { name: state.currentUser || "user", role: "user", is_admin: false });
    ui.btnRefresh.disabled = false;
    ui.btnConnectBack.hidden = true;
    if (ui.connectProgressDot) ui.connectProgressDot.className = "connect-progress-dot is-ok";
    const rawHashView = String(window.location.hash || "").replace(/^#/, "").split("?")[0];
    const hasHash = Object.prototype.hasOwnProperty.call(VIEW_META, rawHashView);
    const isOfflineMode = String((health && health.runtime_mode) || "online").toLowerCase() === "offline";
    let offlineLandingTab = "";
    if (!hasHash) {
      if (isOfflineMode) {
        state.view = "offline";
        offlineLandingTab = health && health.active_mirror_batch ? "history" : "import";
      } else if (!auto) {
        const hasOnline = state.nodes.some((n) => String(n.status || "").toLowerCase() === "online");
        state.view = hasOnline || !(typeof isAdmin === "function" && isAdmin()) ? "overview" : "nodes";
      }
    }
    renderAll();
    if (offlineLandingTab && typeof navigateToOffline === "function") {
      navigateToOffline({ tab: offlineLandingTab });
    } else {
      setView(state.view, { skipHistory: hasHash, preserveScroll: true });
    }
    document.body.classList.remove("is-connect-view");
    ui.connectScreen.hidden = true;
    ui.mainContent.hidden = false;
    delete document.documentElement.dataset.boot;
    if (typeof loadServices === "function") void loadServices();
    if (typeof loadGlobalTopology === "function") void loadGlobalTopology();
    void loadAtomCatalog();
    if (typeof applyHashDeepLink === "function" && hasHash) applyHashDeepLink();
    if (typeof initPlatformUpgradeMonitor === "function") void initPlatformUpgradeMonitor();
    connectSSE();
    return true;
  } catch (err) {
    delete document.documentElement.dataset.boot;
    document.body.classList.add("is-connect-view");
    ui.connectScreen.hidden = false;
    ui.mainContent.hidden = true;
    if (ui.connectProgressDot) ui.connectProgressDot.className = "connect-progress-dot is-fail";
    if (ui.connectProgress) ui.connectProgress.textContent = state.connected ? "新令牌无效，保留原连接" : "验证失败";
    if (!state.connected) {
      setHealthIdle("未连接");
      ui.btnRefresh.disabled = true;
      if (auto) void probePublicHealth();
    }
    showConnectError(friendlyError(err));
    return false;
  } finally {
    ui.btnSaveToken.disabled = false;
    setBtnLabel(ui.btnSaveToken, "验证并进入工作区");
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
      if (typeof loadServices === "function") void loadServices();
      if (typeof loadGlobalTopology === "function") void loadGlobalTopology();
      if (ui.detailPanel && ui.detailPanel.open && state.activeDetailExpId && ["RUNNING", "CONFIRMED"].includes(state.activeDetailStatus)) {
        void loadExperimentDetail(state.activeDetailExpId, { silent: true });
      }
      return true;
    } catch (err) {
      if (typeof isPlatformUpgradeActive === "function" && isPlatformUpgradeActive()) {
        setHealthFailure("平台升级重启中，自动重连…", true);
        return false;
      }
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
  ui.btnRefresh.classList.add("is-spinning");
  try {
    const ok = await refreshAll();
    if (ok) { await loadAtomCatalog(); showToast("已同步最新状态", "ok"); }
  } finally {
    manualRefreshBusy = false;
    ui.btnRefresh.disabled = !state.connected;
    ui.btnRefresh.classList.remove("is-spinning");
  }
}

function wireWorkspaceEvents() {
  initWorkspaceUi();
  if (ui.btnReprobeHealth) ui.btnReprobeHealth.addEventListener("click", () => { void probePublicHealth(); });
  ui.connectForm.addEventListener("submit", (ev) => { ev.preventDefault(); void attemptConnect(ui.tokenInput.value, false); });
  ui.tokenInput.addEventListener("input", () => { if (!ui.connectError.hidden) hideConnectError(); });
  ui.btnOpenConnect.addEventListener("click", openConnectScreen);
  ui.btnActivityConnect.addEventListener("click", openConnectScreen);
  ui.btnConnectBack.addEventListener("click", () => { document.body.classList.remove("is-connect-view"); ui.connectScreen.hidden = true; ui.mainContent.hidden = false; setView(state.view, { skipHistory: true }); });
  ui.btnRefresh.addEventListener("click", () => { void handleManualRefresh(); });
  ui.healthPill.addEventListener("click", () => { if (state.connected) setView("activity"); else openConnectScreen(); });
  const hideSidebarTooltip = () => {
    if (!ui.sidebarTooltip) return;
    ui.sidebarTooltip.classList.remove("is-visible");
    ui.sidebarTooltip.hidden = true;
  };
  const showSidebarTooltip = (el) => {
    if (!ui.sidebarTooltip || document.documentElement.dataset.sidebar !== "collapsed") return;
    const text = el.getAttribute("data-tooltip");
    if (!text) return;
    const badge = el.querySelector(".nav-badge:not([hidden])");
    const meta = badge && badge.textContent ? badge.textContent.trim() : "";
    ui.sidebarTooltip.textContent = "";
    const labelNode = document.createElement("span");
    labelNode.textContent = text;
    ui.sidebarTooltip.appendChild(labelNode);
    if (meta) {
      const metaNode = document.createElement("span");
      metaNode.className = "sidebar-tooltip-meta";
      metaNode.textContent = meta;
      ui.sidebarTooltip.appendChild(metaNode);
    }
    const rect = el.getBoundingClientRect();
    ui.sidebarTooltip.style.top = Math.round(rect.top + rect.height / 2) + "px";
    ui.sidebarTooltip.hidden = false;
    window.requestAnimationFrame(() => {
      if (ui.sidebarTooltip && !ui.sidebarTooltip.hidden) ui.sidebarTooltip.classList.add("is-visible");
    });
  };

  if (ui.btnSidebarToggle) {
    const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || "");
    const shortcutHint = isMac ? "⌘B" : "Ctrl+B";
    const syncSidebarToggle = (collapsed) => {
      document.documentElement.dataset.sidebar = collapsed ? "collapsed" : "expanded";
      ui.btnSidebarToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      const label = collapsed ? "展开左侧菜单" : "收起左侧菜单";
      ui.btnSidebarToggle.setAttribute("aria-label", label);
      ui.btnSidebarToggle.title = label + " (" + shortcutHint + ")";
      if (!collapsed) hideSidebarTooltip();
    };
    const toggleSidebar = () => {
      const next = document.documentElement.dataset.sidebar !== "collapsed";
      syncSidebarToggle(next);
      try { window.localStorage.setItem("inferbench.sidebarCollapsed", next ? "1" : "0"); } catch (_e) {}
    };
    let savedCollapsed = false;
    try { savedCollapsed = window.localStorage.getItem("inferbench.sidebarCollapsed") === "1"; } catch (_e) {}
    syncSidebarToggle(savedCollapsed);
    ui.btnSidebarToggle.addEventListener("click", toggleSidebar);
    document.addEventListener("keydown", (ev) => {
      if (!(ev.metaKey || ev.ctrlKey) || ev.altKey || ev.shiftKey || ev.key.toLowerCase() !== "b") return;
      const t = ev.target;
      if (t instanceof Element && (t.matches("input, textarea, select") || t.isContentEditable)) return;
      if (!state.connected) return;
      ev.preventDefault();
      toggleSidebar();
    });
  }

  if (ui.sidebarRuntimeCard) {
    ui.sidebarRuntimeCard.addEventListener("click", () => {
      if (!state.connected) { openConnectScreen(); return; }
      const mode = ui.sidebarRuntimeCard.dataset.mode;
      setView(mode === "offline" ? "offline" : "activity");
    });
  }

  const sidebarRoot = document.querySelector(".sidebar");
  if (sidebarRoot) {
    sidebarRoot.addEventListener("mouseover", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("[data-tooltip]") : null;
      if (target) showSidebarTooltip(target);
      else hideSidebarTooltip();
    });
    sidebarRoot.addEventListener("mouseleave", hideSidebarTooltip);
    sidebarRoot.addEventListener("focusin", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("[data-tooltip]") : null;
      if (target) showSidebarTooltip(target);
    });
    sidebarRoot.addEventListener("focusout", hideSidebarTooltip);
    const sidebarScroll = sidebarRoot.querySelector(".sidebar-scroll");
    if (sidebarScroll) sidebarScroll.addEventListener("scroll", hideSidebarTooltip, { passive: true });
  }

  if (ui.sidebarNav) {
    ui.sidebarNav.addEventListener("keydown", (ev) => {
      if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(ev.key)) return;
      const items = Array.from(ui.sidebarNav.querySelectorAll(".nav-item:not([hidden])"));
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement);
      if (idx === -1) return;
      ev.preventDefault();
      let nextIdx = idx;
      if (ev.key === "ArrowDown") nextIdx = (idx + 1) % items.length;
      else if (ev.key === "ArrowUp") nextIdx = (idx - 1 + items.length) % items.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = items.length - 1;
      items[nextIdx].focus();
    });
  }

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
    else if (act === "view-drafts") { state.filter = "draft"; renderLedger(); setView("runs"); }
    else if (act === "offline-import" && typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
    else if (act === "offline-history" && typeof navigateToOffline === "function") navigateToOffline({ tab: "history" });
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
    if (!state.selectedNode) {
      const preferred = pickPreferredOnlineNode();
      if (preferred) selectNode(preferred, { stayInView: true });
    }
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
    if (!state.connected) return;
    setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
    if (typeof applyHashDeepLink === "function") applyHashDeepLink();
  });
}
