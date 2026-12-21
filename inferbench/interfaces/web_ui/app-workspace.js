  "use strict";
  // Workspace rendering, ledger and connection management. Loaded before app.js.

  const VIEW_META = {
    overview: {
      eyebrow: "控制面",
      title: "概览",
      subtitle: "运行状态、近期实验与算力容量。"
    },
    compose: {
      eyebrow: "评测工作台",
      title: "新建实验",
      subtitle: "组合节点、场景与推理端点，生成一份不会自动执行的计划草稿。"
    },
    runs: {
      eyebrow: "执行历史",
      title: "实验记录",
      subtitle: "复核草稿、跟踪运行并查看分阶段指标与门禁结论。"
    },
    nodes: {
      eyebrow: "算力接入",
      title: "算力节点",
      subtitle: "管理 Agent 心跳、节点预检与手动注册。"
    },
    activity: {
      eyebrow: "实时事件",
      title: "活动",
      subtitle: "查看控制面事件流与当前连接诊断信息。"
    }
  };

  function initUi() {
    ui.healthPill = $("health-pill");
    ui.btnRefresh = $("btn-refresh");
    ui.btnOpenConnect = $("btn-open-connect");
    ui.connectScreen = $("connect-screen");
    ui.connectForm = $("connect-form");
    ui.tokenInput = $("token-input");
    ui.btnSaveToken = $("btn-save-token");
    ui.connectError = $("connect-error");
    ui.connectProgress = $("connect-progress");
    ui.btnConnectBack = $("btn-connect-back");
    ui.mainContent = $("main-content");
    ui.viewPanels = Array.from(document.querySelectorAll("[data-view-panel]"));
    ui.viewButtons = Array.from(document.querySelectorAll("[data-view-target]"));
    ui.navItems = Array.from(document.querySelectorAll(".nav-item, .mobile-tab"));
    ui.pageEyebrow = $("page-eyebrow");
    ui.pageTitle = $("page-title");
    ui.pageSubtitle = $("page-subtitle");
    ui.btnHeaderPrimary = $("btn-header-primary");
    ui.navRunsBadge = $("nav-runs-badge");
    ui.navNodesBadge = $("nav-nodes-badge");
    ui.overviewHeroTitle = $("overview-hero-title");
    ui.overviewHeroSub = $("overview-hero-sub");
    ui.overviewCapacityLabel = $("overview-capacity-label");
    ui.overviewCapacityFill = $("overview-capacity-fill");
    ui.overviewCapacityRing = $("overview-capacity-ring");
    ui.overviewHeroPercent = $("overview-hero-percent");
    ui.overviewRecent = $("overview-recent");
    ui.overviewFleet = $("overview-fleet");
    ui.overviewFleetNote = $("overview-fleet-note");
    ui.sidebarHealthTitle = $("sidebar-health-title");
    ui.sidebarHealthCopy = $("sidebar-health-copy");
    ui.diagnosticsStatus = $("diagnostics-status");
    ui.diagnosticsVersion = $("diagnostics-version");
    ui.diagnosticsProtocol = $("diagnostics-protocol");
    ui.diagnosticsCounts = $("diagnostics-counts");
    ui.btnActivityConnect = $("btn-activity-connect");
    ui.journeyStepEls = Array.from(document.querySelectorAll("[data-journey-step]"));
    ui.journeySteps = $("journey-steps");
    ui.journeyNodeNote = $("journey-node-note");
    ui.journeyScenarioNote = $("journey-scenario-note");
    ui.metricNodes = $("metric-nodes");
    ui.metricNodesSub = $("metric-nodes-sub");
    ui.metricExperiments = $("metric-experiments");
    ui.metricExperimentsSub = $("metric-experiments-sub");
    ui.metricDrafts = $("metric-drafts");
    ui.metricDraftsSub = $("metric-drafts-sub");
    ui.metricRunning = $("metric-running");
    ui.metricRunningSub = $("metric-running-sub");
    ui.lastUpdated = $("last-updated");
    ui.fleetSummary = $("fleet-summary");
    ui.btnOpenAddNode = $("btn-open-add-node");
    ui.btnComposeAddNode = $("btn-compose-add-node");
    ui.nodesTbody = $("nodes-tbody");
    ui.nodeActionStatus = $("node-action-status");
    ui.catalogEnginesHint = $("catalog-engines-hint");
    ui.composeForm = $("compose-form");
    ui.composeStatus = $("compose-status");
    ui.qpNode = $("qp-node");
    ui.qpRecipe = $("qp-recipe");
    ui.qpEngine = $("qp-engine");
    ui.qpModel = $("qp-model");
    ui.qpTarget = $("qp-target");
    ui.atomTray = $("atom-tray");
    ui.atomSummary = $("atom-summary");
    ui.atomCardsGrid = $("atom-cards-grid");
    ui.btnQuickPlan = $("btn-quick-plan");
    ui.draftCallout = $("draft-callout");
    ui.draftCalloutTitle = $("draft-callout-title");
    ui.draftCalloutDetail = $("draft-callout-detail");
    ui.btnDraftReview = $("btn-draft-review");
    ui.btnDraftConfirm = $("btn-draft-confirm");
    ui.expSearch = $("exp-search");
    ui.expFilters = $("exp-filters");
    ui.exportStatus = $("export-status");
    ui.btnExportAll = $("btn-export-all");
    ui.expsTbody = $("exps-tbody");
    ui.ledgerTable = document.querySelector(".ledger-table");
    ui.expEmpty = $("exp-empty");
    ui.ledgerCount = $("ledger-count");
    ui.btnShowMore = $("btn-show-more");
    ui.eventsLog = $("events-log");
    ui.eventsCount = $("events-count");
    ui.detailPanel = $("exp-detail-panel");
    ui.detailTitle = $("exp-detail-title");
    ui.detailMeta = $("exp-detail-meta");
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
    ui.addNodeDialog = $("add-node-dialog");
    ui.addNodeForm = $("add-node-form");
    ui.nodeIdInput = $("node-id-input");
    ui.nodeIpInput = $("node-ip-input");
    ui.nodePortInput = $("node-port-input");
    ui.nodeCardsInput = $("node-cards-input");
    ui.nodeVendorInput = $("node-vendor-input");
    ui.nodeArchInput = $("node-arch-input");
    ui.nodeHostnameInput = $("node-hostname-input");
    ui.nodeListenPortsInput = $("node-listen-ports-input");
    ui.nodeAutoSelect = $("node-auto-select");
    ui.addNodeError = $("add-node-error");
    ui.btnAddNodeCancel = $("btn-add-node-cancel");
    ui.btnAddNodeSubmit = $("btn-add-node-submit");
    ui.toastRegion = $("toast-region");
  }

  function renderNodeCard(node) {
    const nid = String(node.node_id || "");
    const st = String(node.status || "unknown").toLowerCase();
    const isOnline = st === "online";
    const selected = state.selectedNode === nid && isOnline;
    const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
    const cardClass = "node-card" + (selected ? " is-selected" : "") + (isOnline ? "" : " is-offline");
    const cardCount = node.card_count === null || node.card_count === undefined ? "—" : node.card_count;
    const endPoint = (node.host_ip || "—") + (node.agent_port !== null && node.agent_port !== undefined ? ":" + node.agent_port : "");
    const modelText = caps.card_model ? " · " + caps.card_model : "";
    const specHtml = esc(vendorLabel(node.vendor)) + " · " + esc(node.arch || "—") + esc(modelText) + " · " + esc(cardCount) + " 卡";

    return '<article class="' + cardClass + '" role="listitem" data-node-card="' + esc(nid) + '">' +
      '<div class="node-head">' +
        '<span class="node-id">' + esc(nid) + '</span>' +
        nodeBadge(st) +
      '</div>' +
      '<p class="node-spec">' + specHtml + '</p>' +
      '<dl class="node-facts">' +
        '<div><dt>地址</dt><dd title="' + esc(endPoint) + '">' + esc(endPoint) + '</dd></div>' +
        '<div><dt>时钟漂移</dt><dd>' + esc(formatSkew(node.clock_skew_ms)) + '</dd></div>' +
        '<div><dt>最后心跳</dt><dd title="' + esc(formatFullTime(node.last_seen_at)) + '">' + esc(formatRelative(node.last_seen_at)) + '</dd></div>' +
      '</dl>' +
      '<div class="node-actions">' +
        '<button class="node-select" type="button" data-use-node="' + esc(nid) + '" aria-pressed="' + (selected ? "true" : "false") + '" aria-label="选择节点 ' + esc(nid) + ' 用于编排"' + (isOnline ? "" : " disabled") + '>' + (selected ? "已选节点" : "用于编排") + '</button>' +
        '<button class="node-preflight" type="button" data-deploy-node="' + esc(nid) + '" aria-label="向节点 ' + esc(nid) + ' 推送或重装 Agent">' + (isOnline ? "重装 Agent" : "推送/安装 Agent") + '</button>' +
        '<button class="node-preflight" type="button" data-preflight="' + esc(nid) + '" aria-label="对节点 ' + esc(nid) + ' 运行 S0 预检"' + (isOnline ? "" : " disabled") + '>S0 预检</button>' +
        '<button class="node-preflight" type="button" data-delete-node="' + esc(nid) + '" aria-label="从控制面移除节点 ' + esc(nid) + '">移除</button>' +
      '</div>' +
    '</article>';
  }

  function renderNodeSelect() {
    const nodes = state.nodes.filter((node) => node && node.node_id);
    const onlineIds = new Set(nodes.filter((node) => String(node.status || "").toLowerCase() === "online").map((node) => String(node.node_id)));
    if (state.selectedNode && !onlineIds.has(state.selectedNode)) state.selectedNode = "";

    let html = '<option value="">' + (onlineIds.size ? "选择在线节点…" : "暂无在线节点") + '</option>';
    for (const node of nodes) {
      const nid = String(node.node_id);
      const st = String(node.status || "unknown").toLowerCase();
      const isOnline = st === "online";
      html += '<option value="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>' + esc(nid) + ' · ' + esc(NODE_LABELS[st] || st) + '</option>';
    }
    if (ui.qpNode.innerHTML !== html) ui.qpNode.innerHTML = html;
    ui.qpNode.value = state.selectedNode;
    ui.qpNode.disabled = onlineIds.size === 0;
  }

  function renderFleet() {
    const nodes = state.nodes;
    let onlineCount = 0;
    let totalCards = 0;
    for (const node of nodes) {
      if (String(node.status || "").toLowerCase() === "online") onlineCount += 1;
      const count = Number(node.card_count);
      if (Number.isFinite(count)) totalCards += count;
    }
    ui.fleetSummary.textContent = nodes.length
      ? onlineCount + " / " + nodes.length + " 在线 · " + totalCards + " 卡"
      : "尚无节点注册";
    if (!nodes.length) {
      ui.nodesTbody.innerHTML = '<p class="empty-note">尚未接入算力节点。可点击右上角「添加节点」录入或推送 Agent，也可以直接启动节点 Agent 等待自动心跳。</p>';
      return;
    }
    ui.nodesTbody.innerHTML = nodes.map(renderNodeCard).join("");
  }

  function renderMetrics() {
    const nodes = state.nodes;
    const experiments = state.experiments;
    const onlineCount = nodes.filter((node) => String(node.status || "").toLowerCase() === "online").length;
    const counts = countExperiments();
    ui.metricNodes.textContent = onlineCount + " / " + nodes.length;
    ui.metricNodesSub.textContent = nodes.length
      ? (onlineCount === nodes.length ? "全部在线" : (nodes.length - onlineCount) + " 台未在线")
      : "尚未注册节点";
    ui.metricExperiments.textContent = String(experiments.length);
    ui.metricExperimentsSub.textContent = "已完成 " + counts.completed + " · 失败 " + counts.failed + (counts.aborted ? " · 中止 " + counts.aborted : "");
    ui.metricDrafts.textContent = String(counts.draft);
    ui.metricDraftsSub.textContent = counts.draft ? "等待确认后执行" : "当前没有待确认草稿";
    ui.metricRunning.textContent = String(counts.running);
    ui.metricRunningSub.textContent = counts.running ? "已确认 / 执行中" : "当前没有运行任务";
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

  function getCheckedAtomIds() {
    return Array.from(ui.atomCardsGrid.querySelectorAll(".atom-checkbox:checked")).map((cb) => cb.value);
  }

  function getSelectedRecipe() {
    const rid = ui.qpRecipe.value;
    if (!rid) return null;
    return (catalogCache.recipes || []).find((recipe) => recipe.recipe_id === rid) || null;
  }

  function updateAtomSummary() {
    const count = getCheckedAtomIds().length;
    ui.atomSummary.textContent = count + " 项已选";
  }

  function syncJourney() {
    const selectedNode = state.selectedNode;
    const recipe = getSelectedRecipe();
    const checkedCount = getCheckedAtomIds().length;
    const scenarioChosen = Boolean(ui.qpRecipe.value) || checkedCount > 0;
    const doneFlags = [
      Boolean(selectedNode),
      scenarioChosen,
      state.flow.draftCreated,
      state.flow.confirmed,
      state.flow.detailViewed || state.flow.exported
    ];

    let activeAssigned = false;
    for (let i = 0; i < ui.journeyStepEls.length; i += 1) {
      const step = ui.journeyStepEls[i];
      const done = Boolean(doneFlags[i]);
      const active = !done && !activeAssigned;
      if (active) activeAssigned = true;
      step.classList.toggle("is-done", done);
      step.classList.toggle("is-active", active);
      if (active) step.setAttribute("aria-current", "step");
      else step.removeAttribute("aria-current");
    }
    if (!activeAssigned && ui.journeyStepEls.length) {
      const last = ui.journeyStepEls[ui.journeyStepEls.length - 1];
      last.classList.add("is-active");
      last.setAttribute("aria-current", "step");
    }

    const onlineCount = state.nodes.filter((node) => String(node.status || "").toLowerCase() === "online").length;
    if (selectedNode) ui.journeyNodeNote.textContent = "已选 " + selectedNode;
    else if (onlineCount) ui.journeyNodeNote.textContent = onlineCount + " 个节点在线，任选其一";
    else ui.journeyNodeNote.textContent = "等待在线节点";

    if (recipe) {
      const atomCount = Array.isArray(recipe.atom_ids) ? recipe.atom_ids.length : 0;
      ui.journeyScenarioNote.textContent = recipe.title + (atomCount ? " · " + atomCount + " 原子" : "");
    } else if (checkedCount) {
      ui.journeyScenarioNote.textContent = "自定义 · " + checkedCount + " 项原子";
    } else {
      const totalAtoms = catalogCache.atoms.length;
      const totalRecipes = catalogCache.recipes.length;
      ui.journeyScenarioNote.textContent = totalAtoms || totalRecipes
        ? totalRecipes + " 个模板 · " + totalAtoms + " 项原子"
        : "场景模板或原子实验";
    }

    if (ui.journeySteps && ui.journeySteps.scrollWidth > ui.journeySteps.clientWidth + 1) {
      const activeStep = ui.journeyStepEls.find((el) => el.classList.contains("is-active"));
      if (activeStep) {
        const containerRect = ui.journeySteps.getBoundingClientRect();
        const activeRect = activeStep.getBoundingClientRect();
        const centered = ui.journeySteps.scrollLeft + (activeRect.left - containerRect.left) - (containerRect.width - activeRect.width) / 2;
        const maxScroll = ui.journeySteps.scrollWidth - ui.journeySteps.clientWidth;
        ui.journeySteps.scrollLeft = Math.max(0, Math.min(centered, maxScroll));
      }
    }
  }

  function renderOverview() {
    if (!ui.overviewHeroTitle) return;
    const nodes = state.nodes;
    const experiments = state.experiments;
    const counts = countExperiments();
    const onlineNodes = nodes.filter((node) => String(node.status || "").toLowerCase() === "online");
    const onlineCount = onlineNodes.length;
    const offlineCount = Math.max(0, nodes.length - onlineCount);
    const totalCards = nodes.reduce((sum, node) => {
      const value = Number(node.card_count);
      return sum + (Number.isFinite(value) ? value : 0);
    }, 0);
    const onlineCards = onlineNodes.reduce((sum, node) => {
      const value = Number(node.card_count);
      return sum + (Number.isFinite(value) ? value : 0);
    }, 0);
    const capacityPercent = totalCards > 0 ? Math.round((onlineCards / totalCards) * 100) : 0;
    const onlinePercent = nodes.length > 0 ? Math.round((onlineCount / nodes.length) * 100) : 0;

    if (!nodes.length) {
      ui.overviewHeroTitle.textContent = "等待节点接入";
      ui.overviewHeroSub.textContent = "添加目标节点或启动节点 Agent 后，这里会呈现可用算力与待处理任务。";
    } else if (counts.running > 0) {
      ui.overviewHeroTitle.textContent = counts.running + " 项评测正在运行";
      ui.overviewHeroSub.textContent = onlineCount + " 个节点在线，当前仍有 " + (counts.draft + counts.running) + " 项任务处于活跃状态。";
    } else if (onlineCount > 0) {
      ui.overviewHeroTitle.textContent = onlineCount + " 个节点已就绪";
      ui.overviewHeroSub.textContent = offlineCount
        ? "其余 " + offlineCount + " 个节点未在线；现有在线算力可以直接用于下一轮评测。"
        : "全部节点在线，可以开始配置新一轮推理评测。";
    } else {
      ui.overviewHeroTitle.textContent = "节点均未在线";
      ui.overviewHeroSub.textContent = "等待 Agent 心跳恢复，或打开节点页检查配置与手动注册。";
    }

    ui.overviewCapacityLabel.textContent = totalCards
      ? onlineCards + " / " + totalCards + " 卡可用"
      : "尚未上报算力";
    ui.overviewCapacityFill.style.width = capacityPercent + "%";
    ui.overviewCapacityRing.style.setProperty("--ring", onlinePercent + "%");
    ui.overviewHeroPercent.textContent = onlinePercent + "%";

    if (ui.navRunsBadge) {
      const activeCount = counts.draft + counts.running;
      ui.navRunsBadge.hidden = activeCount === 0;
      ui.navRunsBadge.textContent = String(activeCount);
    }
    if (ui.navNodesBadge) {
      ui.navNodesBadge.hidden = nodes.length === 0;
      ui.navNodesBadge.textContent = onlineCount + "/" + nodes.length;
    }

    const sortedExperiments = experiments.slice().sort((a, b) => {
      const ta = asDate(a.created_at);
      const tb = asDate(b.created_at);
      return (tb ? tb.getTime() : 0) - (ta ? ta.getTime() : 0);
    });
    if (ui.overviewRecent) {
      if (!sortedExperiments.length) {
        ui.overviewRecent.innerHTML = '<p class="empty-note">还没有实验记录。打开「新建实验」生成第一份草稿。</p>';
      } else {
        ui.overviewRecent.innerHTML = sortedExperiments.slice(0, 5).map((exp) => {
          const expId = String(exp.experiment_id || "");
          const name = String(exp.name || "未命名实验");
          const status = String(exp.status || "UNKNOWN");
          return '<button class="overview-run" type="button" data-overview-detail="' + esc(expId) + '" aria-label="查看实验 ' + esc(name) + '">' +
            '<span class="overview-run-copy"><span class="overview-run-name">' + esc(name) + '</span><span class="overview-run-id">' + esc(expId) + '</span></span>' +
            expBadge(status) +
            '<span class="overview-run-time">' + esc(formatDateTime(exp.created_at)) + '</span>' +
          '</button>';
        }).join("");
      }
    }

    if (ui.overviewFleetNote) {
      ui.overviewFleetNote.textContent = nodes.length
        ? onlineCount + " / " + nodes.length + " 在线 · " + onlineCards + " 卡可用"
        : "尚无节点注册";
    }
    if (ui.overviewFleet) {
      if (!nodes.length) {
        ui.overviewFleet.innerHTML = '<p class="empty-note">尚未接入算力节点。前往「算力节点」添加节点，或启动节点 Agent 等待心跳上线。</p>';
      } else {
        ui.overviewFleet.innerHTML = nodes.slice(0, 4).map((node) => {
          const nodeId = String(node.node_id || "未知节点");
          const status = String(node.status || "unknown").toLowerCase();
          const cards = Number(node.card_count);
          const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
          const model = caps.card_model ? " · " + caps.card_model : "";
          const meta = vendorLabel(node.vendor) + " · " + (Number.isFinite(cards) ? cards + " 卡" : "卡数未知") + model;
          return '<button class="overview-node' + (status === "online" ? "" : " is-offline") + '" type="button" data-view-target="nodes" aria-label="打开节点 ' + esc(nodeId) + '">' +
            '<span class="overview-node-head"><span class="overview-node-id">' + esc(nodeId) + '</span>' + nodeBadge(status) + '</span>' +
            '<span class="overview-node-meta">' + esc(meta) + '</span>' +
          '</button>';
        }).join("");
      }
    }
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
    for (const panel of ui.viewPanels) {
      panel.hidden = panel.getAttribute("data-view-panel") !== target;
    }
    for (const item of ui.navItems) {
      const active = item.getAttribute("data-view-target") === target;
      item.classList.toggle("is-active", active);
      if (active) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    }
    if (ui.pageEyebrow) ui.pageEyebrow.textContent = meta.eyebrow;
    if (ui.pageTitle) ui.pageTitle.textContent = meta.title;
    if (ui.pageSubtitle) ui.pageSubtitle.textContent = meta.subtitle;
    if (ui.btnHeaderPrimary) ui.btnHeaderPrimary.hidden = target === "compose";
    document.title = meta.title + " · InferBench";
    if (!opts.skipHistory) {
      const nextUrl = window.location.pathname + window.location.search + (target === "overview" ? "" : "#" + target);
      window.history.replaceState(null, "", nextUrl);
    }
    if (!opts.preserveScroll) window.scrollTo({ top: 0, behavior: "auto" });
  }

  function resetFlowForChoiceChange() {
    state.flow = freshFlow();
    state.lastDraftId = null;
    ui.draftCallout.hidden = true;
  }

  function selectNode(nodeId) {
    const node = state.nodes.find((item) => String(item.node_id) === String(nodeId));
    if (!node || String(node.status || "").toLowerCase() !== "online") return;
    if (state.selectedNode !== node.node_id) {
      resetFlowForChoiceChange();
      state.selectedNode = node.node_id;
      renderFleet();
      syncJourney();
      setFeedback(ui.composeStatus, "已选目标节点 " + node.node_id + "。下一步：选择场景模板，或勾选原子实验。", null);
    }
    ui.qpNode.value = state.selectedNode;
    setView("compose", { preserveScroll: true });
    scrollToElement($("compose"));
    ui.qpRecipe.focus({ preventScroll: true });
  }

  function renderLedger() {
    const counts = countExperiments();
    const filterButtons = ui.expFilters.querySelectorAll("button[data-exp-filter]");
    for (const btn of filterButtons) {
      const key = btn.getAttribute("data-exp-filter");
      const countSpan = btn.querySelector("[data-filter-count]");
      if (countSpan) countSpan.textContent = String(counts[key] === undefined ? 0 : counts[key]);
      btn.setAttribute("aria-pressed", key === state.filter ? "true" : "false");
      if (key === "aborted") btn.hidden = counts.aborted === 0;
    }

    const needle = state.query.toLowerCase();
    const sorted = state.experiments.slice().sort((a, b) => {
      const ta = asDate(a.created_at);
      const tb = asDate(b.created_at);
      return (tb ? tb.getTime() : 0) - (ta ? ta.getTime() : 0);
    });
    const filtered = sorted.filter((exp) => {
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
      const statusUp = status.toUpperCase();
      const actions = [];
      if (statusUp === "DRAFT") {
        actions.push('<button class="btn btn--accent btn--small" type="button" data-confirm="' + esc(expId) + '" data-ver="' + esc(exp.resource_version) + '" aria-label="确认启动 ' + esc(name) + '">确认启动</button>');
      } else if (statusUp === "CONFIRMED" || statusUp === "RUNNING") {
        actions.push('<button class="btn btn--ghost btn--small" type="button" data-abort="' + esc(expId) + '" aria-label="中止 ' + esc(name) + '">中止</button>');
      }
      actions.push('<button class="btn btn--ghost btn--small" type="button" data-detail="' + esc(expId) + '" aria-label="查看 ' + esc(name) + ' 的详情">详情</button>');

      return '<tr data-experiment-id="' + esc(expId) + '" data-status="' + esc(status) + '">' +
        '<td><div class="exp-main"><span class="exp-name">' + esc(name) + '</span>' +
          '<span class="exp-id"><code>' + esc(expId) + '</code><span>v' + esc(exp.resource_version) + '</span>' + (exp.created_by ? '<span>' + esc(actorLabel(exp.created_by)) + '</span>' : "") + '</span>' +
        '</div></td>' +
        '<td>' + expBadge(status) + '</td>' +
        '<td class="exp-time" title="' + esc(formatFullTime(exp.created_at)) + '">' + esc(formatDateTime(exp.created_at)) + '</td>' +
        '<td><div class="exp-actions">' + actions.join("") + '</div></td>' +
      '</tr>';
    }).join("");

    const total = state.experiments.length;
    const filteredEmpty = filtered.length === 0;
    ui.expEmpty.hidden = !filteredEmpty;
    ui.ledgerTable.hidden = filteredEmpty;
    if (filteredEmpty) {
      const strong = ui.expEmpty.querySelector("strong");
      const hint = ui.expEmpty.lastElementChild;
      if (strong) strong.textContent = total ? "没有匹配的实验。" : "还没有实验。";
      if (hint) hint.textContent = total ? "调整搜索或筛选；也可以前往「新建实验」生成一份新草稿。" : "前往「新建实验」选择节点与场景，生成第一份实验草稿。";
    }

    if (!total) {
      ui.ledgerCount.textContent = "暂无实验记录";
    } else if (filteredEmpty) {
      ui.ledgerCount.textContent = "0 / " + total + " 条";
    } else {
      const from = 1;
      const to = Math.min(state.visibleLimit, filtered.length);
      const filteredSuffix = filtered.length !== total ? "（筛选自 " + total + " 条）" : "";
      ui.ledgerCount.textContent = "显示 " + from + "–" + to + " / " + filtered.length + " 条" + filteredSuffix;
    }

    const remaining = filtered.length - state.visibleLimit;
    ui.btnShowMore.hidden = remaining <= 0;
    if (remaining > 0) ui.btnShowMore.textContent = "再显示 " + Math.min(PAGE_SIZE, remaining) + " 条";
  }

  function renderLastUpdated() {
    ui.lastUpdated.textContent = state.lastUpdated ? "上次刷新 " + formatClock(state.lastUpdated) : "—";
  }

  function renderAll() {
    renderHealthFromState();
    renderNodeSelect();
    renderMetrics();
    renderFleet();
    renderLedger();
    renderLastUpdated();
    renderOverview();
    syncJourney();
  }


  function showConnectError(message) {
    ui.connectError.textContent = message;
    ui.connectError.hidden = false;
  }

  function hideConnectError() {
    ui.connectError.hidden = true;
    ui.connectError.textContent = "";
  }

  function openConnectScreen() {
    hideConnectError();
    ui.connectScreen.hidden = false;
    ui.mainContent.hidden = true;
    ui.btnConnectBack.hidden = !state.connected;
    ui.tokenInput.value = getToken();
    ui.connectProgress.textContent = state.connected ? "已连接。可输入新 Cluster Token 重新验证。" : "等待凭据";
    window.requestAnimationFrame(() => {
      ui.tokenInput.focus();
      ui.tokenInput.select();
    });
  }

  function closeConnectScreen() {
    hideConnectError();
    ui.connectScreen.hidden = true;
    ui.mainContent.hidden = false;
    ui.btnConnectBack.hidden = true;
    setView(state.view, { skipHistory: true, preserveScroll: true });
    if (state.connected) ui.btnOpenConnect.focus();
  }

  async function attemptConnect(rawToken, auto) {
    if (ui.btnSaveToken.disabled) return false;
    const token = String(rawToken || "").trim();
    hideConnectError();
    if (!token) {
      showConnectError("请输入 Cluster Token 后再连接。");
      ui.connectProgress.textContent = "等待凭据";
      ui.tokenInput.focus();
      return false;
    }

    const priorToken = getToken();
    ui.btnSaveToken.disabled = true;
    ui.btnSaveToken.setAttribute("aria-busy", "true");
    ui.btnSaveToken.textContent = "连接中…";
    ui.connectProgress.textContent = auto ? "正在恢复连接…" : "正在验证 Cluster Token…";
    if (!state.connected) setHealthIdle("连接中…");

    try {
      // /v1/health is intentionally public, so validate the token against an
      // authenticated endpoint before revealing the workspace.
      const results = await Promise.all([
        fetchJson("/v1/health", {}, token),
        fetchJson("/v1/nodes", {}, token)
      ]);
      const health = results[0];
      if (priorToken && priorToken !== token) {
        state.selectedNode = "";
        state.flow = freshFlow();
        state.lastDraftId = null;
        ui.draftCallout.hidden = true;
        state.nodes = [];
        state.experiments = [];
        state.query = "";
        state.filter = "all";
        state.visibleLimit = PAGE_SIZE;
        ui.expSearch.value = "";
      }
      setToken(token);
      state.connected = true;
      state.health = health;
      ui.btnRefresh.disabled = false;
      ui.connectProgress.textContent = "已连接";
      ui.connectScreen.hidden = true;
      ui.mainContent.hidden = false;
      ui.btnConnectBack.hidden = true;
      renderHealthFromState();
      await refreshAll();
      const hasHash = Object.prototype.hasOwnProperty.call(VIEW_META, String(window.location.hash || "").replace(/^#/, ""));
      if (!hasHash && !auto) {
        const onlineCount = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
        const hasRunning = state.experiments.some((e) => { const s = String(e.status || "").toUpperCase(); return s === "RUNNING" || s === "CONFIRMED"; });
        state.view = onlineCount === 0 ? "nodes" : (hasRunning ? "runs" : "overview");
      }
      setView(state.view, { skipHistory: hasHash, preserveScroll: true });
      await loadAtomCatalog();
      connectSSE();
      return true;
    } catch (err) {
      const message = friendlyError(err);
      if (state.connected) {
        ui.connectProgress.textContent = "新凭据未通过验证；原连接仍有效。";
      } else {
        setHealthIdle("未连接");
        ui.btnRefresh.disabled = true;
        ui.connectProgress.textContent = "连接失败";
      }
      showConnectError(message);
      return false;
    } finally {
      ui.btnSaveToken.disabled = false;
      ui.btnSaveToken.removeAttribute("aria-busy");
      ui.btnSaveToken.textContent = "连接并载入";
    }
  }

  function scheduleRefresh(delay) {
    if (!state.connected) return;
    window.clearTimeout(refreshTimer);
    refreshTimer = window.setTimeout(() => {
      refreshTimer = 0;
      void refreshAll();
    }, delay || 250);
  }

  async function refreshAll() {
    if (!state.connected) return false;
    if (refreshPromise) {
      refreshQueued = true;
      return refreshPromise;
    }
    refreshPromise = (async () => {
      try {
        const results = await Promise.all([
          fetchJson("/v1/health"),
          fetchJson("/v1/nodes"),
          fetchJson("/v1/experiments")
        ]);
        const health = results[0];
        const nodes = results[1];
        const experiments = results[2];
        if (!health || typeof health !== "object") throw new Error("控制面返回了异常的健康状态数据。");
        if (!Array.isArray(nodes) || !Array.isArray(experiments)) throw new Error("控制面返回了异常的节点或实验数据。");
        state.health = health;
        state.nodes = nodes;
        state.experiments = experiments;
        state.lastUpdated = new Date();
        state.lastRefreshErrorAt = 0;
        renderAll();
        return true;
      } catch (err) {
        const message = friendlyError(err);
        if (state.connected) {
          if (err && (err.status === 401 || err.status === 403)) {
            ui.healthPill.className = "status-pill status-pill--fail";
            ui.healthPill.textContent = "登录已失效 · 请点击「连接设置」";
            ui.healthPill.title = message;
          } else {
            setHealthFailure(message);
          }
          if (!state.lastRefreshErrorAt || Date.now() - state.lastRefreshErrorAt > 15000) {
            state.lastRefreshErrorAt = Date.now();
            showToast("刷新失败：" + message, "error");
          }
        }
        return false;
      } finally {
        refreshPromise = null;
        if (refreshQueued) {
          refreshQueued = false;
          scheduleRefresh(200);
        }
      }
    })();
    return refreshPromise;
  }

  async function handleManualRefresh() {
    if (!state.connected || manualRefreshBusy) return;
    manualRefreshBusy = true;
    const original = ui.btnRefresh.textContent;
    ui.btnRefresh.disabled = true;
    ui.btnRefresh.textContent = "刷新中…";
    let ok = false;
    try {
      ok = await refreshAll();
      if (ok) await loadAtomCatalog();
    } finally {
      manualRefreshBusy = false;
      ui.btnRefresh.disabled = !state.connected;
      ui.btnRefresh.textContent = original;
    }
    if (ok) showToast("已刷新节点、实验记录与原子实验目录。", "ok");
  }

  function renderAtomCard(atom) {
    const atomId = String(atom.atom_id || "");
    const title = String(atom.title || atomId);
    const category = String(atom.category || "");
    const purpose = String(atom.purpose || "");
    let engineText = "";
    if (Array.isArray(atom.preferred_engines) && atom.preferred_engines.length) {
      engineText = "优先 " + atom.preferred_engines.join("/");
    }
    if (atom.fallback_engine) {
      engineText += (engineText ? " · " : "") + "回退 " + atom.fallback_engine;
    }
    return '<label class="atom-card">' +
      '<input class="atom-checkbox" type="checkbox" name="atom_ids" value="' + esc(atomId) + '">' +
      '<span class="atom-body">' +
        '<span class="atom-top"><span class="atom-title">' + esc(title) + '</span><span class="atom-cat">' + esc(category) + '</span></span>' +
        '<span class="atom-purpose">' + esc(purpose) + '</span>' +
        (engineText ? '<span class="atom-engines">' + esc(engineText) + '</span>' : "") +
      '</span>' +
    '</label>';
  }
