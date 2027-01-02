"use strict";
// Visual experiment composer: auto-node, dual scenario/atom mode, probe chips & live blueprint.

let modelProbeBusy = false;
let dryRunBusy = false;
let probeCache = { models: [], endpoints: [] };
let scenarioMode = "recipe";
let atomSearchQuery = "";
let composeIntensity = "standard";
let editingOverrideAtomId = null;
const CHECK_SVG = iconSvg("ic-check", "ui-icon--xs");
const INTENSITY_SCALES = { single_stream: 0.5, quick: 0.5, standard: 1.0, heavy: 2.0 };
const SOAK_DUR_LABELS = { 300: "5 分钟", 1800: "30 分钟", 7200: "2 小时", 21600: "6 小时", 43200: "12 小时", 86400: "24 小时" };
state.atomOverrides = state.atomOverrides || {};

function initComposeUi() {
  ui.journeyStepEls = Array.from(document.querySelectorAll("[data-journey-step]"));
  ui.journeyNodeNote = $("journey-node-note");
  ui.journeyScenarioNote = $("journey-scenario-note");
  ui.journeyStrategyNote = $("journey-strategy-note");
  ui.composeForm = $("compose-form");
  ui.composeServiceBanner = $("compose-service-banner");
  ui.composeNodeCards = $("compose-node-cards");
  ui.qpNode = $("qp-node");
  ui.qpModel = $("qp-model");
  ui.qpName = $("qp-name");
  ui.qpTarget = $("qp-target");
  ui.probeChips = $("probe-chips");
  ui.btnProbeModels = $("btn-probe-models");
  ui.scenarioModeTabs = $("scenario-mode-tabs");
  ui.scenarioRecipePane = $("scenario-recipe-pane");
  ui.scenarioAtomsPane = $("scenario-atoms-pane");
  ui.recipeAtomsPreview = $("recipe-atoms-preview");
  ui.recipeCardsGrid = $("recipe-cards-grid");
  ui.qpRecipe = $("qp-recipe");
  ui.atomCategoryTabs = $("atom-category-tabs");
  ui.atomSearch = $("atom-search");
  ui.btnAtomsSelectCat = $("btn-atoms-select-cat");
  ui.btnAtomsClear = $("btn-atoms-clear");
  ui.atomSummary = $("atom-summary");
  ui.atomCardsGrid = $("atom-cards-grid");
  ui.loadModeGroup = $("load-mode-group");
  ui.loadModeHint = $("load-mode-hint");
  ui.engineGroup = $("engine-group");
  ui.engineModeHint = $("engine-mode-hint");
  ui.qpEngine = $("qp-engine");
  ui.intensityGroup = $("intensity-group");
  ui.soakDurationBar = $("soak-duration-bar");
  ui.soakDurationChips = $("soak-duration-chips");
  if (typeof initRouterSessionUi === "function") initRouterSessionUi();
  [
    ["policyDisclosure", "policy-disclosure"], ["policySummaryChip", "policy-summary-chip"], ["failurePolicyGroup", "failure-policy-group"],
    ["polStageRetries", "pol-stage-retries"], ["polReqRetries", "pol-req-retries"], ["polCbThresh", "pol-cb-thresh"], ["polWarmup", "pol-warmup"],
    ["polHbmAbort", "pol-hbm-abort"], ["polRetractedAbort", "pol-retracted-abort"], ["polWorkers", "pol-workers"],
    ["polCacheCleanupMode", "pol-cache-cleanup-mode"], ["polCacheCleanupFailure", "pol-cache-cleanup-failure"],
    ["polCacheCleanupCooldown", "pol-cache-cleanup-cooldown"], ["polCacheCleanupVerify", "pol-cache-cleanup-verify"],
    ["criteriaDisclosure", "criteria-disclosure"], ["criteriaSummaryChip", "criteria-summary-chip"], ["criteriaPresetChips", "criteria-preset-chips"],
    ["criteriaMore", "criteria-more"], ["criteriaFieldsWrap", "criteria-fields-wrap"], ["criteriaIgnoreHint", "criteria-ignore-hint"],
    ["btnCriteriaReset", "btn-criteria-reset"], ["critIgnore", "crit-ignore"], ["critHbmLimit", "crit-hbm-limit"], ["critRamLimit", "crit-ram-limit"],
    ["critTpotLimit", "crit-tpot-limit"], ["critTtftLimit", "crit-ttft-limit"], ["critMinTps", "crit-min-tps"], ["critErrorMax", "crit-error-max"],
    ["critRetractedMax", "crit-retracted-max"], ["critTtft120Max", "crit-ttft120-max"], ["catalogEnginesHint", "catalog-engines-hint"],
    ["btnQuickPlan", "btn-quick-plan"], ["btnDryRunCompose", "btn-dry-run-compose"], ["composeStatus", "compose-status"],
    ["draftCallout", "draft-callout"], ["draftCalloutId", "draft-callout-id"], ["draftCalloutTitle", "draft-callout-title"],
    ["draftCalloutDetail", "draft-callout-detail"], ["btnDraftConfirm", "btn-draft-confirm"], ["btnDraftDetail", "btn-draft-detail"],
    ["btnDraftReview", "btn-draft-review"], ["blueprintSummary", "blueprint-summary"], ["blueprintRecipe", "blueprint-recipe"],
    ["blueprintStats", "blueprint-stats"], ["bpStatStages", "bp-stat-stages"], ["bpStatDuration", "bp-stat-duration"], ["bpStatMode", "bp-stat-mode"],
    ["blueprintWarnings", "blueprint-warnings"], ["blueprintPolicyChip", "blueprint-policy-chip"],
    ["atomTuneDialog", "atom-tune-dialog"], ["atomOverridePanel", "atom-override-panel"], ["blueprintPreview", "blueprint-preview"],
  ].forEach(([k, id]) => { ui[k] = $(id); });
}

function renderNodeSelect() {
  if (!ui.qpNode) return;
  const nodes = state.nodes.filter((n) => n && n.node_id);
  const onlineIds = new Set(nodes.filter((n) => String(n.status || "").toLowerCase() === "online").map((n) => String(n.node_id)));
  if (state.selectedNode && !onlineIds.has(state.selectedNode)) state.selectedNode = "";
  if (!state.selectedNode && onlineIds.size && typeof pickPreferredOnlineNode === "function") {
    state.selectedNode = pickPreferredOnlineNode();
  }
  let html = '<option value="">' + (onlineIds.size ? "选择在线节点…" : "暂无在线节点") + '</option>';
  for (const n of nodes) {
    const st = String(n.status || "unknown").toLowerCase();
    const usage = n.lease_holder ? ('实验中 · ' + n.lease_holder) : (Array.isArray(n.planned_by) && n.planned_by.length ? ('规划中 · ' + n.planned_by.join("、")) : "空闲");
    html += '<option value="' + esc(n.node_id) + '"' + (st === "online" ? "" : " disabled") + '>' + esc(n.node_id) + ' · ' + esc(NODE_LABELS[st] || st) + ' · ' + esc(usage) + '</option>';
  }
  if (ui.qpNode.innerHTML !== html) ui.qpNode.innerHTML = html;
  ui.qpNode.value = state.selectedNode;
  ui.qpNode.disabled = onlineIds.size === 0;
  renderComposeNodeCards();
}

function renderComposeNodeCards() {
  if (!ui.composeNodeCards) return;
  const nodes = state.nodes.filter((n) => n && n.node_id);
  const ctxBar = $("compose-context-bar");
  const drawer = $("compose-node-picker-drawer");
  const activeNode = nodes.find((n) => String(n.node_id) === String(state.selectedNode)) || null;
  const activeSvc = typeof getActiveComposeService === "function" ? getActiveComposeService() : null;
  if (drawer && !activeNode && !activeSvc) drawer.hidden = false;
  if (ctxBar && typeof renderComposeContextBarHtml === "function") {
    ctxBar.innerHTML = renderComposeContextBarHtml(activeNode, activeSvc, ui.qpModel ? ui.qpModel.value.trim() : "", ui.qpTarget ? ui.qpTarget.value.trim() : "", Boolean(drawer && !drawer.hidden));
  }
  if (!nodes.length) {
    ui.composeNodeCards.innerHTML = '<div class="bp-empty">暂无节点，点击右上角「添加节点」接入。</div>';
    return;
  }
  const cardsHtml = nodes.map((node) => {
    const st = String(node.status || "unknown").toLowerCase();
    const isOnline = st === "online";
    const selected = String(state.selectedNode) === String(node.node_id) && isOnline;
    const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
    const portsInfo = Array.isArray(caps.listening_ports) && caps.listening_ports.length
      ? (typeof formatBoundedList === "function" ? formatBoundedList(caps.listening_ports, { maxVisible: 3, sep: "," }) : { text: caps.listening_ports.join(","), fullText: caps.listening_ports.join(",") })
      : { text: "", fullText: "" };
    const ports = portsInfo.text ? "端口 " + portsInfo.text : "默认 8000";
    const portsFull = portsInfo.fullText ? "端口 " + portsInfo.fullText : "默认 8000";
    const spec = vendorLabel(node.vendor) + " · " + (node.arch || "—") + " · " + (node.card_count !== undefined ? node.card_count + " 卡" : "—");
    const plannedInfo = Array.isArray(node.planned_by) && node.planned_by.length
      ? (typeof formatBoundedList === "function" ? formatBoundedList(node.planned_by, { maxVisible: 2, sep: "、" }) : { text: node.planned_by.join("、"), fullText: node.planned_by.join("、") })
      : null;
    const usage = node.lease_holder ? ('实验中 · ' + node.lease_holder) : (plannedInfo ? ('规划中 · ' + plannedInfo.text) : "空闲可规划");
    const usageFull = node.lease_holder ? ('实验中 · ' + node.lease_holder) : (plannedInfo ? ('规划中 · ' + plannedInfo.fullText) : "空闲可规划");
    return '<button class="node-pick-card' + (selected ? " is-selected" : "") + (isOnline ? "" : " is-disabled") + '" type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-node="' + esc(node.node_id) + '"' + (isOnline ? "" : " disabled") + '>' +
      '<span class="node-pick-top"><span class="node-pick-id" title="' + esc(node.node_id) + '">' + esc(node.node_id) + '</span>' + nodeBadge(st) + '</span>' +
      '<span class="node-pick-spec" title="' + esc(spec) + '">' + esc(spec) + '</span><span class="node-pick-ports" title="' + esc(portsFull + ' · ' + usageFull) + '">' + esc(ports) + ' · ' + esc(usage) + '</span></button>';
  }).join("");
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.composeNodeCards, cardsHtml);
  else ui.composeNodeCards.innerHTML = cardsHtml;
}

function renderRecipeAtomsPreview() {
  if (!ui.recipeAtomsPreview) return;
  const ids = getCheckedAtomIds();
  if (!ids.length) { ui.recipeAtomsPreview.hidden = true; return; }
  ui.recipeAtomsPreview.hidden = false;
  if (typeof renderRecipePipelineSvg === "function") {
    ui.recipeAtomsPreview.innerHTML = renderRecipePipelineSvg(ids, catalogCache);
  } else {
    const labels = ids.map((id) => (typeof InferBenchStageDisplay !== "undefined" ? InferBenchStageDisplay.resolveAtomTitle(id, catalogCache) : cleanCatalogTitle(((catalogCache.atoms || []).find((a) => a.atom_id === id) || {}).title || id)));
    ui.recipeAtomsPreview.innerHTML = '<span class="bar-label">已包含</span>' + labels.map((lbl) => '<span class="recipe-atom-pill">' + esc(lbl) + '</span>').join("") + '<button class="btn-text-action" type="button" id="btn-jump-atoms"><span>微调原子</span>' + iconSvg("ic-chevron-right", "ui-icon--xs") + '</button>';
  }
  const btn = $("btn-jump-atoms");
  if (btn) btn.addEventListener("click", () => setScenarioMode("atoms"));
}

function renderRecipeCards() {
  if (!ui.recipeCardsGrid) return;
  const activeRid = ui.qpRecipe ? ui.qpRecipe.value : "";
  ui.recipeCardsGrid.innerHTML = (catalogCache.recipes || []).map((r) => {
    const selected = activeRid === r.recipe_id;
    const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
    const dots = typeof renderRecipeMiniDotsSvg === "function" ? renderRecipeMiniDotsSvg(count) : "";
    return '<button class="recipe-card' + (selected ? " is-selected" : "") + '" type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-recipe="' + esc(r.recipe_id) + '" title="' + esc(r.title || "") + '">' +
      '<div class="recipe-card-head"><strong>' + esc(cleanCatalogTitle(r.title || r.recipe_id)) + '</strong><span class="recipe-card-count">' + count + ' 项</span></div>' +
      dots + (r.target_use_case ? '<span class="recipe-card-use">' + esc(r.target_use_case) + '</span>' : "") +
    '</button>';
  }).join("");
  renderRecipeAtomsPreview();
}

function renderAtomCategories() {
  if (!ui.atomCategoryTabs) return;
  const cats = catalogCache.categories || {};
  const atoms = catalogCache.atoms || [];
  const counts = { all: atoms.length };
  for (const a of atoms) counts[a.category] = (counts[a.category] || 0) + 1;
  const tabs = [{ key: "all", icon: "ic-layers", label: "全部", count: counts.all }];
  for (const k of Object.keys(cats)) {
    if (!counts[k]) continue;
    const meta = typeof resolveAtomDimMeta === "function" ? resolveAtomDimMeta(k, cats[k]) : { icon: "ic-sliders", label: cats[k] };
    tabs.push({ key: k, icon: meta.icon, label: meta.label, count: counts[k] });
  }
  ui.atomCategoryTabs.innerHTML = tabs.map((t) =>
    '<button class="cat-tab" type="button" role="tab" data-atom-cat="' + esc(t.key) + '" aria-selected="' + (state.atomCategory === t.key ? "true" : "false") + '">' +
      iconSvg(t.icon, "ui-icon--xs") + '<span>' + esc(t.label) + '</span><em>' + esc(t.count) + '</em></button>'
  ).join("");
}

function getFilteredAtoms() {
  const atoms = catalogCache.atoms || [];
  const catFiltered = state.atomCategory === "all" ? atoms : atoms.filter((a) => a.category === state.atomCategory);
  const q = atomSearchQuery.trim().toLowerCase();
  if (!q) return catFiltered;
  return catFiltered.filter((a) => {
    const hay = [a.atom_id, a.title, a.purpose, (a.tuning_knobs || []).join(" "), (a.primary_metrics || []).join(" ")].join(" ").toLowerCase();
    return hay.includes(q);
  });
}

function renderAtomCards() {
  if (!ui.atomCardsGrid) return;
  const selected = getSelectedAtomSet();
  const filtered = getFilteredAtoms();
  if (!filtered.length) { ui.atomCardsGrid.innerHTML = '<p class="empty-note">暂无匹配的原子实验，请调整分类或搜索词。</p>'; return; }
  ui.atomCardsGrid.innerHTML = filtered.map((a) => {
    const stageCount = Array.isArray(a.stage_templates) ? a.stage_templates.length : 1;
    const compat = getCompatibleEnginesForAtom(a);
    const engineTag = compat.length > 1 ? (compat[0] + " 等 " + compat.length + " 引擎") : compat[0];
    const metrics = Array.isArray(a.primary_metrics) ? a.primary_metrics.slice(0, 3) : [];
    const wave = typeof renderAtomWaveformSvg === "function" ? renderAtomWaveformSvg(a.atom_id, a.category) : "";
    return '<label class="atom-card' + (selected.has(a.atom_id) ? " is-selected" : "") + '" title="' + esc(a.purpose || "") + '">' +
      '<input class="atom-checkbox" type="checkbox" name="atom_ids" value="' + esc(a.atom_id) + '"' + (selected.has(a.atom_id) ? " checked" : "") + ' />' +
      '<span class="atom-body"><span class="atom-title-row"><span class="atom-title">' + esc(cleanCatalogTitle(a.title || a.atom_id)) + '</span>' +
      '<button type="button" class="atom-quick-tune" data-atom-quick-tune="' + esc(a.atom_id) + '" title="调参" aria-label="调参 ' + esc(a.atom_id) + '">' + iconSvg("ic-tune", "ui-icon--xs") + '</button></span>' +
      wave + '<span class="atom-purpose">' + esc(a.purpose || "") + '</span>' +
      '<span class="atom-meta-row"><span class="meta-chip">' + stageCount + ' 阶段</span><span class="meta-chip meta-chip--accent">' + esc(engineTag) + '</span>' +
      metrics.map((m) => '<span class="meta-chip">' + esc(m) + '</span>').join("") + '</span></span></label>';
  }).join("");
}

function syncStrategyControls() {
  const mode = state.loadMode || "remote";
  const engine = state.engine === "httpx" ? "httpx" : "auto";
  state.engine = engine;
  ui.loadModeGroup.querySelectorAll('input[name="load_mode"]').forEach((r) => { r.checked = r.value === mode; });
  ui.loadModeHint.textContent = mode === "local_agent"
    ? "节点本机环回发压，避免网络抖动，适合极限吞吐标定。"
    : "由控制面向目标端点发起压测，适合跨机对比。";
  ui.engineGroup.querySelectorAll('input[name="engine_choice"]').forEach((r) => { r.checked = r.value === engine; });
  if (ui.intensityGroup) ui.intensityGroup.querySelectorAll('input[name="intensity_choice"]').forEach((r) => { r.checked = r.value === composeIntensity; });
  if (ui.engineModeHint) {
    ui.engineModeHint.textContent = engine === "httpx"
      ? "所有阶段统一使用内置 httpx（全逐请求明细与完整 DP 路由亲和），单原子手动覆写优先级更高。"
      : "各原子按语义能力自动选用最佳就绪引擎；支持多引擎的原子可在右侧蓝图「调参」中单独切换。";
  }
  if (ui.qpEngine) ui.qpEngine.value = engine;
  if (editingOverrideAtomId) renderAtomOverridePanel();
}

function syncJourney() {
  if (!ui.journeyStepEls) return;
  const recipe = getSelectedRecipe();
  const checkedCount = getCheckedAtomIds().length;
  const hasScenario = Boolean(ui.qpRecipe && ui.qpRecipe.value) || checkedCount > 0;
  const activeSvc = typeof getActiveComposeService === "function" ? getActiveComposeService() : null;
  const hasTarget = Boolean(state.selectedNode || state.selectedServiceId);
  const flags = [hasTarget, hasScenario, hasScenario, state.flow.draftCreated, state.flow.confirmed];
  let activeSet = false;
  ui.journeyStepEls.forEach((step, i) => {
    const done = Boolean(flags[i]);
    const active = !done && !activeSet;
    if (active) activeSet = true;
    step.classList.toggle("is-done", done);
    step.classList.toggle("is-active", active);
    const noEl = step.querySelector(".journey-no");
    if (noEl) noEl.innerHTML = done ? CHECK_SVG : esc(noEl.getAttribute("data-step-no") || String(i + 1));
    if (active) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  });
  const onlineCount = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  if (ui.journeyNodeNote) ui.journeyNodeNote.textContent = activeSvc ? ("服务: " + (activeSvc.display_name || activeSvc.service_id)) : (state.selectedServiceId || state.selectedNode || (onlineCount ? onlineCount + " 台在线" : "无在线节点"));
  if (ui.journeyScenarioNote) ui.journeyScenarioNote.textContent = recipe ? cleanCatalogTitle(recipe.title) : (checkedCount ? ("自定义 " + checkedCount + " 项") : "模板或原子");
  syncJourneyStrategyNote();
  if (typeof renderComposeServiceBanner === "function") renderComposeServiceBanner();
  renderExecutionBlueprint();
}

async function loadAtomCatalog() {
  try {
    const data = await fetchJson("/v1/catalog/atoms");
    if (!data || !Array.isArray(data.atoms) || !Array.isArray(data.recipes)) throw new Error("目录格式异常");
    const prevRecipe = ui.qpRecipe ? ui.qpRecipe.value : "";
    catalogCache = {
      categories: data.categories || {},
      recipes: data.recipes,
      atoms: data.atoms,
      control_available_engines: Array.isArray(data.control_available_engines) ? data.control_available_engines : ["httpx"],
      atom_engine_matrix: data.atom_engine_matrix && typeof data.atom_engine_matrix === "object" ? data.atom_engine_matrix : {},
      standard_acceptance_criteria: (data.standard_acceptance_criteria && typeof data.standard_acceptance_criteria === "object") ? data.standard_acceptance_criteria : DEFAULT_STANDARD_CRITERIA
    };
    if (!Object.keys(readAcceptanceCriteriaOverrides()).length) {
      applyCriteriaInputs(getStandardCriteria());
    }
    syncCriteriaUi();
    ui.catalogEnginesHint.textContent = "已就绪：" + catalogCache.control_available_engines.join("、");
    ui.qpRecipe.innerHTML = '<option value="">自定义原子</option>' + data.recipes.map((r) =>
      '<option value="' + esc(r.recipe_id) + '">' + esc(cleanCatalogTitle(r.title || r.recipe_id)) + '</option>'
    ).join("");
    ui.qpRecipe.value = data.recipes.some((r) => r.recipe_id === prevRecipe) ? prevRecipe : "";
    if (!getCheckedAtomIds().length && data.recipes.length && !ui.qpRecipe.value) {
      ui.qpRecipe.value = data.recipes[0].recipe_id;
      state.selectedAtoms = (data.recipes[0].atom_ids || []).slice();
    }
    renderRecipeCards();
    renderAtomCategories();
    renderAtomCards();
    updateAtomSummary();
    syncStrategyControls();
    syncJourney();
    if (typeof renderOverviewRecipes === "function") renderOverviewRecipes();
    if (typeof InferBenchStageDisplay !== "undefined") InferBenchStageDisplay.notifyCatalogUpdated(catalogCache);
    if (state.activeDetailExpId && ui.detailPanel && ui.detailPanel.open && typeof loadExperimentDetail === "function") {
      void loadExperimentDetail(state.activeDetailExpId, { silent: true });
    }
    return true;
  } catch (err) {
    ui.catalogEnginesHint.textContent = "目录加载失败";
    showToast("场景目录加载失败：" + friendlyError(err), "error");
    return false;
  }
}

function selectNode(nodeId, options) {
  const opts = options || {};
  const node = state.nodes.find((n) => String(n.node_id) === String(nodeId));
  if (!node || String(node.status || "").toLowerCase() !== "online") return;
  const clearedSvc = !opts.keepService && Boolean(state.selectedServiceId);
  if (clearedSvc) state.selectedServiceId = "";
  if (state.selectedNode !== node.node_id || clearedSvc) {
    resetFlowForChoiceChange();
    state.selectedNode = node.node_id;
    probeCache = { models: [], endpoints: [] };
    ui.probeChips.hidden = true;
    if (typeof collapseOtherNodeCards === "function") collapseOtherNodeCards(node.node_id);
    renderComposeNodeCards();
    if (typeof syncNodeCardSelectionInPlace === "function") syncNodeCardSelectionInPlace(node.node_id);
    else if (typeof renderFleet === "function") renderFleet();
    syncJourney();
  }
  ui.qpNode.value = state.selectedNode;
  if (!opts.stayInView) { setView("compose", { preserveScroll: true }); scrollToElement($("compose-section-node")); }
}

function applyRecipe(recipeId) {
  const rid = String(recipeId || "");
  ui.qpRecipe.value = rid;
  const recipe = rid ? (catalogCache.recipes || []).find((r) => r.recipe_id === rid) : null;
  if (recipe && Array.isArray(recipe.atom_ids)) {
    state.selectedAtoms = recipe.atom_ids.slice();
    if (rid === "soak_24h_unattended" && ui.failurePolicyGroup) {
      const cont = ui.failurePolicyGroup.querySelector('input[name="failure_policy"][value="continue_on_failure"]');
      if (cont) cont.checked = true;
    }
    if (rid === "router_session_kv_ablation" && state.atomOverrides.router_session_affinity_kv) {
      delete state.atomOverrides.router_session_affinity_kv.include_unpinned_control;
    }
    setScenarioMode("recipe");
  } else {
    setScenarioMode("atoms");
  }
  editingOverrideAtomId = null;
  renderAtomOverridePanel();
  resetFlowForChoiceChange();
  renderRecipeCards();
  renderAtomCards();
  updateAtomSummary();
  syncJourney();
}

function renderProbeChips() {
  if (!probeCache.models.length && !probeCache.endpoints.length) { ui.probeChips.hidden = true; return; }
  const curModel = ui.qpModel.value.trim();
  const curUrls = new Set(parseTargetUrls(ui.qpTarget.value));
  const rows = [];
  if (probeCache.models.length) {
    const mHtml = typeof renderArrayChips === "function"
      ? renderArrayChips(probeCache.models, {
          maxVisible: 6,
          wrapClass: "card-chip-list card-chip-list--inline",
          renderItem: (m) => '<button class="probe-chip' + (curModel === m ? " is-active" : "") + '" type="button" data-probe-model="' + esc(m) + '" title="' + esc(m) + '">' + esc(m) + '</button>',
        })
      : probeCache.models.map((m) => '<button class="probe-chip' + (curModel === m ? " is-active" : "") + '" type="button" data-probe-model="' + esc(m) + '" title="' + esc(m) + '">' + esc(m) + '</button>').join("");
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">模型</span>' + mHtml + '</div>');
  }
  if (probeCache.endpoints.length) {
    const uHtml = typeof renderArrayChips === "function"
      ? renderArrayChips(probeCache.endpoints, {
          maxVisible: 6,
          wrapClass: "card-chip-list card-chip-list--inline",
          renderItem: (u) => '<button class="probe-chip' + (curUrls.has(u) ? " is-active" : "") + '" type="button" data-probe-url="' + esc(u) + '" title="' + esc(u) + '">' + esc(u) + '</button>',
        })
      : probeCache.endpoints.map((u) => '<button class="probe-chip' + (curUrls.has(u) ? " is-active" : "") + '" type="button" data-probe-url="' + esc(u) + '" title="' + esc(u) + '">' + esc(u) + '</button>').join("");
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">端点</span>' + uHtml + '</div>');
  }
  ui.probeChips.innerHTML = rows.join("");
  ui.probeChips.hidden = false;
}

function isLoopbackHost(host) {
  const h = String(host || "").trim().toLowerCase();
  return !h || h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]" || h === "0.0.0.0";
}

function resolveProbeEndpointUrl(ep, epHost) {
  if (!ep || ep.ok !== true) return "";
  const models = Array.isArray(ep.models)
    ? ep.models.filter((m) => (typeof m === "string" ? m.trim() : Boolean(m && (m.id || m.model || m.name))))
    : [];
  if (!models.length) return "";
  const rawBase = String(ep.base_url || "").trim().replace(/\/+$/, "");
  if (rawBase) {
    try {
      const parsed = new URL(rawBase);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        const suffix = parsed.pathname && parsed.pathname !== "/" ? parsed.pathname.replace(/\/+$/, "") : "/v1";
        const path = suffix.endsWith("/v1") ? suffix : (suffix + "/v1");
        if (!isLoopbackHost(parsed.hostname)) return parsed.origin + path;
        const port = parsed.port || (ep.port ? String(ep.port) : "");
        if (port) return parsed.protocol + "//" + epHost + ":" + port + "/v1";
      }
    } catch (_err) { /* fall through to port synthesis */ }
  }
  return ep.port ? ("http://" + epHost + ":" + ep.port + "/v1") : "";
}

async function handleProbeModelsClick() {
  if (modelProbeBusy) return;
  const nodeId = ui.qpNode.value || state.selectedNode || "";
  if (!nodeId) { showToast("请先选择在线节点", "error"); return; }
  modelProbeBusy = true; ui.btnProbeModels.disabled = true; setBtnLabel(ui.btnProbeModels, "探测中…");
  try {
    const res = await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/models");
    const urls = []; const models = [];
    const nodeObj = state.nodes.find((n) => String(n.node_id) === String(nodeId));
    const epHost = (state.loadMode || "remote") === "local_agent" ? "127.0.0.1" : ((nodeObj && nodeObj.host_ip) || "127.0.0.1");
    for (const ep of (Array.isArray(res && res.endpoints) ? res.endpoints : [])) {
      const resolvedUrl = resolveProbeEndpointUrl(ep, epHost);
      if (!resolvedUrl) continue;
      if (!urls.includes(resolvedUrl)) urls.push(resolvedUrl);
      for (const m of (Array.isArray(ep && ep.models) ? ep.models : [])) {
        const mid = typeof m === "string" ? m : (m && (m.id || m.model || m.name));
        if (mid && !models.includes(String(mid))) models.push(String(mid));
      }
    }
    for (const m of (Array.isArray(res && res.models) ? res.models : [])) {
      const mid = typeof m === "string" ? m : (m && (m.id || m.model || m.name));
      if (mid && !models.includes(String(mid))) models.push(String(mid));
    }
    probeCache = { models, endpoints: urls };
    if (models.length) ui.qpModel.value = models[0];
    if (urls.length) ui.qpTarget.value = urls.join(", ");
    renderProbeChips(); resetFlowForChoiceChange(); syncJourney();
    showToast(models.length || urls.length ? ("探测到 " + models.length + " 个模型 / " + urls.length + " 个端点") : "未探测到存活推理服务", models.length || urls.length ? "ok" : "error");
  } catch (err) { showToast("探测失败：" + friendlyError(err), "error"); }
  finally { modelProbeBusy = false; ui.btnProbeModels.disabled = false; setBtnLabel(ui.btnProbeModels, "探测模型与端点"); }
}

function buildComposePayload(createDraft) {
  const serviceId = String(state.selectedServiceId || "").trim();
  const payload = {
    node_id: serviceId ? "" : ui.qpNode.value.trim(),
    recipe_id: ui.qpRecipe.value.trim() || null,
    atom_ids: getCheckedAtomIds(),
    model: ui.qpModel.value.trim(),
    load_mode: state.loadMode || "remote",
    engine: state.engine || "auto",
    name: ui.qpName ? (ui.qpName.value.trim() || null) : null,
    target_urls: parseTargetUrls(ui.qpTarget.value),
    intensity: composeIntensity || "standard",
    overrides: state.atomOverrides || {},
    execution_policy: readExecutionPolicy(),
    acceptance_criteria: readAcceptanceCriteriaOverrides(),
    create_draft: Boolean(createDraft)
  };
  if (serviceId) payload.service_id = serviceId;
  if (typeof applyRouterSessionRoutingOverrides === "function") applyRouterSessionRoutingOverrides(payload);
  return payload;
}

function validateComposeInputs(p) {
  if (p.service_id) {
    const svc = (Array.isArray(SVC_STATE.items) ? SVC_STATE.items : []).find((s) => String(s.service_id) === String(p.service_id));
    if (!svc || String(svc.status || "").toLowerCase() === "archived") return { msg: "所选逻辑服务已不存在或已归档，请重新选择。", focus: ui.qpNode };
  } else {
    const node = state.nodes.find((n) => String(n.node_id) === p.node_id);
    if (!p.node_id || !node || String(node.status || "").toLowerCase() !== "online") return { msg: "请选择一个在线节点。", focus: ui.qpNode };
  }
  if (!p.recipe_id && !p.atom_ids.length) return { msg: "请选择场景模板或勾选原子实验。", focus: ui.recipeCardsGrid };
  if (!p.model) return { msg: "请填写待测模型名。", focus: ui.qpModel };
  const bad = invalidTargetUrl(p.target_urls);
  if (bad) return { msg: "端点格式无效：" + bad, focus: ui.qpTarget };
  const rsaErr = typeof validateRouterSessionComposeInput === "function" ? validateRouterSessionComposeInput() : null;
  if (rsaErr) return rsaErr;
  const policyChecks = [
    [ui.polStageRetries, "阶段重试次数", 0, 5],
    [ui.polReqRetries, "瞬态请求重试", 0, 5],
    [ui.polCbThresh, "连续失败熔断阈值", 3, 100],
    [ui.polWarmup, "预热请求数", 0, 16],
    [ui.polHbmAbort, "HBM 动态红线熔断 (%)", 70, 99.9],
    [ui.polRetractedAbort, "驱逐实时熔断上限", 0, 100000]
  ];
  for (const [el, label, minV, maxV] of policyChecks) {
    if (!el) continue;
    const raw = String(el.value ?? "").trim();
    if (raw === "") continue;
    const num = Number(raw);
    if (!Number.isFinite(num) || num < minV || num > maxV) {
      if (ui.policyDisclosure) ui.policyDisclosure.open = true;
      return { msg: "「" + label + "」需在 " + minV + " ~ " + maxV + " 之间。", focus: el };
    }
  }
  const criteriaChecks = [
    [ui.critHbmLimit, "HBM 动态占用上限 (%)", 10, 100, false],
    [ui.critTpotLimit, "TPOT P95 上限 (ms)", 1, 10000, false],
    [ui.critErrorMax, "允许最大错误数", 0, 100000, false],
    [ui.critRamLimit, "RAM 动态占用上限 (%)", 10, 100, true],
    [ui.critTtftLimit, "TTFT P95 上限 (ms)", 1, 600000, true],
    [ui.critMinTps, "最低输出吞吐 (tok/s)", 0.1, 1000000, true],
    [ui.critRetractedMax, "允许最大回退数", 0, 100000, true],
    [ui.critTtft120Max, "TTFT>120s 最大请求数", 0, 100000, true]
  ];
  for (const [el, label, minV, maxV, isSecondary] of criteriaChecks) {
    if (!el) continue;
    const raw = String(el.value ?? "").trim();
    if (raw === "") continue;
    const num = Number(raw);
    if (!Number.isFinite(num) || num < minV || num > maxV) {
      if (ui.criteriaDisclosure) ui.criteriaDisclosure.open = true;
      if (isSecondary && ui.criteriaMore) ui.criteriaMore.open = true;
      return { msg: "「" + label + "」需在 " + minV + " ~ " + maxV + " 之间。", focus: el };
    }
  }
  return null;
}

async function handleDryRunCompose() {
  if (dryRunBusy) return;
  const payload = buildComposePayload(false);
  const err = validateComposeInputs(payload);
  if (err) { setFeedback(ui.composeStatus, err.msg, "error"); return; }
  dryRunBusy = true; ui.btnDryRunCompose.disabled = true; setBtnLabel(ui.btnDryRunCompose, "校验中…");
  try {
    const res = await fetchJson("/v1/experiments/compose", { method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" }, body: JSON.stringify(payload) });
    if (!res || !res.composed_spec) throw new Error("服务端未返回编排规格");
    state.serverBlueprint = res.composed_spec;
    renderExecutionBlueprint();
    setFeedback(ui.composeStatus, "服务端校验通过，共 " + res.composed_spec.stages.length + " 个阶段。", "ok");
    showToast("蓝图校验通过", "ok");
  } catch (e) { setFeedback(ui.composeStatus, "校验失败：" + friendlyError(e), "error"); }
  finally { dryRunBusy = false; ui.btnDryRunCompose.disabled = false; setBtnLabel(ui.btnDryRunCompose, "校验"); }
}

async function handleComposeSubmit(ev) {
  ev.preventDefault();
  if (ui.btnQuickPlan.disabled) return;
  const payload = buildComposePayload(true);
  const vErr = validateComposeInputs(payload);
  if (vErr) { setFeedback(ui.composeStatus, vErr.msg, "error"); if (vErr.focus && vErr.focus.focus) vErr.focus.focus(); return; }
  ui.btnQuickPlan.disabled = true; setBtnLabel(ui.btnQuickPlan, "生成中…");
  try {
    const res = await fetchJson("/v1/experiments/compose", { method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" }, body: JSON.stringify(payload) });
    const exp = res && res.experiment;
    const plan = res && res.plan;
    if (!exp || !exp.experiment_id) throw new Error("未返回草稿标识");
    state.flow = freshFlow(); state.flow.draftCreated = true; state.lastDraftId = exp.experiment_id;
    state.serverBlueprint = plan || res.composed_spec || null;
    setLastTargetsText(ui.qpTarget.value.trim());
    ui.draftCalloutId.textContent = exp.experiment_id;
    ui.draftCalloutTitle.textContent = exp.name || "未命名草稿";
    ui.draftCalloutDetail.textContent = (plan && plan.stages ? plan.stages.length : 0) + " 阶段 · 预计 " + formatDuration(plan ? plan.estimated_duration_sec : null) + " · " + (payload.service_id || payload.node_id);
    ui.draftCallout.hidden = false;
    setFeedback(ui.composeStatus, "草稿已生成，复核后可启动。", "ok");
    showToast("草稿已生成", "ok");
    if (!state.experiments.some((x) => x.experiment_id === exp.experiment_id)) state.experiments = [exp].concat(state.experiments);
    renderAll();
    await refreshAll();
    ui.btnDraftConfirm.focus({ preventScroll: true });
  } catch (err) { setFeedback(ui.composeStatus, "生成失败：" + friendlyError(err), "error"); showToast("生成失败：" + friendlyError(err), "error"); }
  finally { ui.btnQuickPlan.disabled = false; setBtnLabel(ui.btnQuickPlan, "生成实验草稿"); }
}

function cloneExperimentToCompose(data, opts) {
  const options = opts && typeof opts === "object" ? opts : {};
  const exp = (data && data.experiment) || {};
  const stages = (data && data.plan && Array.isArray(data.plan.stages)) ? data.plan.stages : [];
  const first = stages[0] || {};
  resetFlowForChoiceChange();
  state.selectedServiceId = String(first.service_id || "");
  if (first.node_id && state.nodes.some((n) => n.node_id === first.node_id && String(n.status).toLowerCase() === "online")) state.selectedNode = first.node_id;
  else if (state.selectedServiceId && !first.node_id) state.selectedNode = "";
  if (first.model) ui.qpModel.value = String(first.model);
  if (ui.qpName) ui.qpName.value = exp.name ? exp.name + "-copy" : "";
  if (Array.isArray(first.target_urls) && first.target_urls.length) ui.qpTarget.value = first.target_urls.join(", ");
  if (first.load_mode === "local_agent" || first.load_mode === "remote") state.loadMode = first.load_mode;
  state.atomOverrides = {};
  const atomMap = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, a]));
  const epPol = first.extra_params && first.extra_params.execution_policy && typeof first.extra_params.execution_policy === "object"
    ? first.extra_params.execution_policy : {};
  applyExecutionPolicyInputs(epPol);
  if (first.extra_params && first.extra_params.acceptance_criteria && typeof first.extra_params.acceptance_criteria === "object") {
    applyCriteriaInputs(first.extra_params.acceptance_criteria);
  } else {
    applyCriteriaInputs(getStandardCriteria());
  }
  if (ui.critIgnore) {
    ui.critIgnore.checked = Boolean(epPol.ignore_acceptance_criteria);
  }
  if (ui.criteriaMore) {
    const clonedOvKeys = Object.keys(readAcceptanceCriteriaOverrides());
    ui.criteriaMore.open = clonedOvKeys.some((k) => CRITERIA_SECONDARY_KEYS.has(k));
  }
  syncPolicyUi();
  const atomIds = Array.from(new Set(stages.map((s) => s && s.extra_params && s.extra_params.atom_id).filter(Boolean).map(String)));
  const nonProbe = stages.filter((s) => s && s.profile !== "env_probe" && s.profile !== "cache_cleanup");
  composeIntensity = resolveClonedComposeIntensity(data, nonProbe);
  const allHttpx = nonProbe.length > 0 && nonProbe.every((s) => s.engine === "httpx");
  const anyAutoDiff = nonProbe.some((s) => {
    const a = atomMap.get(s.extra_params && s.extra_params.atom_id);
    return a && resolveAutoEngineForAtom(a) !== "httpx";
  });
  state.engine = allHttpx && anyAutoDiff ? "httpx" : "auto";
  if (state.engine === "auto") {
    for (const s of nonProbe) {
      const aid = s.extra_params && s.extra_params.atom_id;
      const a = aid ? atomMap.get(aid) : null;
      if (a && s.engine && getCompatibleEnginesForAtom(a).includes(s.engine) && s.engine !== resolveAutoEngineForAtom(a)) {
        state.atomOverrides[aid] = Object.assign({}, state.atomOverrides[aid], { engine: s.engine });
      }
    }
  }
  if (typeof restoreOverridesFromClonedStages === "function") restoreOverridesFromClonedStages(stages, atomMap);
  if (options.maxConcurrencyCap && typeof applyMaxConcurrencyCapToOverrides === "function") {
    const capRes = applyMaxConcurrencyCapToOverrides(stages, atomMap, options.maxConcurrencyCap);
    Object.assign(state.atomOverrides, capRes.overrides || {});
    if (typeof setActiveHandoff === "function") setActiveHandoff("compose", { from: "runs", clone: exp.experiment_id || "", max_concurrency_cap: options.maxConcurrencyCap });
  }
  if (atomIds.length) { ui.qpRecipe.value = ""; state.selectedAtoms = atomIds; setScenarioMode("atoms"); }
  renderNodeSelect(); renderRecipeCards(); renderAtomCards(); updateAtomSummary(); syncStrategyControls(); syncJourney();
  if (ui.detailPanel && ui.detailPanel.open) void closeDialogSmooth(ui.detailPanel);
  setView("compose");
  setFeedback(ui.composeStatus, "已复用配置，核对后可重新生成草稿。", "ok");
  showToast("已带入实验配置", "ok");
}

function wireComposeEvents() {
  initComposeUi();
  if (ui.composeServiceBanner) ui.composeServiceBanner.addEventListener("click", (ev) => {
    if (ev.target instanceof Element && ev.target.closest("#btn-clear-compose-service")) {
      state.selectedServiceId = ""; resetFlowForChoiceChange(); renderNodeSelect(); syncJourney(); showToast("已切回单节点模式", "ok");
    }
  });
  const ctxBar = $("compose-context-bar");
  if (ctxBar) ctxBar.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    if (el.closest("#btn-toggle-node-picker")) {
      const dr = $("compose-node-picker-drawer");
      if (dr) dr.hidden = !dr.hidden;
      renderComposeNodeCards();
    } else if (el.closest("[data-ctx-probe]") && ui.btnProbeModels) ui.btnProbeModels.click();
  });
  ui.atomCardsGrid.addEventListener("click", (ev) => {
    const q = ev.target instanceof Element ? ev.target.closest("[data-atom-quick-tune]") : null;
    if (q) { ev.preventDefault(); ev.stopPropagation(); openAtomTuneDialog(q.getAttribute("data-atom-quick-tune"), 0); }
  });
  ui.composeNodeCards.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-pick-node]") : null;
    if (btn) selectNode(btn.getAttribute("data-pick-node"), { stayInView: true });
  });
  ui.qpNode.addEventListener("change", () => { state.selectedServiceId = ""; if (ui.qpNode.value) selectNode(ui.qpNode.value, { stayInView: true }); });
  ui.scenarioModeTabs.addEventListener("click", (ev) => {
    const tab = ev.target instanceof Element ? ev.target.closest("[data-scenario-mode]") : null;
    if (tab) setScenarioMode(tab.getAttribute("data-scenario-mode"));
  });
  ui.recipeCardsGrid.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-pick-recipe]") : null;
    if (btn) applyRecipe(btn.getAttribute("data-pick-recipe"));
  });
  ui.qpRecipe.addEventListener("change", () => applyRecipe(ui.qpRecipe.value));
  ui.atomCategoryTabs.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-atom-cat]") : null;
    if (!btn) return;
    state.atomCategory = btn.getAttribute("data-atom-cat") || "all";
    renderAtomCategories(); renderAtomCards();
  });
  ui.atomCardsGrid.addEventListener("change", (ev) => {
    const cb = ev.target;
    if (!cb || !cb.classList || !cb.classList.contains("atom-checkbox")) return;
    const set = getSelectedAtomSet();
    if (cb.checked) set.add(cb.value); else set.delete(cb.value);
    state.selectedAtoms = Array.from(set);
    ui.qpRecipe.value = "";
    resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); syncJourney();
  });
  if (ui.atomSearch) ui.atomSearch.addEventListener("input", () => { atomSearchQuery = ui.atomSearch.value; renderAtomCards(); });
  ui.btnAtomsSelectCat.addEventListener("click", () => {
    const set = getSelectedAtomSet();
    getFilteredAtoms().forEach((a) => set.add(a.atom_id));
    state.selectedAtoms = Array.from(set); ui.qpRecipe.value = "";
    resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
  });
  ui.btnAtomsClear.addEventListener("click", () => {
    state.selectedAtoms = []; state.atomOverrides = {}; editingOverrideAtomId = null; ui.qpRecipe.value = "";
    renderAtomOverridePanel(); resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
  });
  if (ui.intensityGroup) ui.intensityGroup.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "intensity_choice") { composeIntensity = ev.target.value; resetFlowForChoiceChange(); syncJourney(); }
  });
  if (ui.soakDurationChips) ui.soakDurationChips.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-soak-dur]") : null;
    if (!btn) return;
    const dur = Number(btn.getAttribute("data-soak-dur"));
    state.atomOverrides.soak_endurance_stability = Object.assign({}, state.atomOverrides.soak_endurance_stability, { extra_params: Object.assign({}, (state.atomOverrides.soak_endurance_stability || {}).extra_params, { duration_sec: dur }) });
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
  });
  if (typeof wireRouterSessionEvents === "function") wireRouterSessionEvents();
  if (ui.policyDisclosure) {
    ui.policyDisclosure.addEventListener("change", () => { resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint(); });
    ui.policyDisclosure.addEventListener("input", () => { resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint(); });
  }
  if (ui.criteriaDisclosure) {
    ui.criteriaDisclosure.addEventListener("input", () => { resetFlowForChoiceChange(); syncCriteriaUi(); syncPolicyUi(); });
    ui.criteriaDisclosure.addEventListener("change", () => { resetFlowForChoiceChange(); syncCriteriaUi(); syncPolicyUi(); });
  }
  if (ui.criteriaPresetChips) ui.criteriaPresetChips.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-criteria-preset]") : null;
    if (!btn) return;
    const preset = btn.getAttribute("data-criteria-preset") || "standard";
    const presetVals = CRITERIA_PRESETS[preset] || {};
    applyCriteriaInputs(presetVals);
    if (ui.criteriaMore && Object.keys(presetVals).some((k) => CRITERIA_SECONDARY_KEYS.has(k))) {
      ui.criteriaMore.open = true;
    }
    resetFlowForChoiceChange();
    syncPolicyUi();
  });
  if (ui.btnCriteriaReset) ui.btnCriteriaReset.addEventListener("click", () => {
    applyCriteriaInputs(getStandardCriteria());
    if (ui.critIgnore) ui.critIgnore.checked = false;
    resetFlowForChoiceChange();
    syncCriteriaUi();
    syncPolicyUi();
  });
  ui.blueprintPreview.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const mv = el.closest("[data-bp-move]");
    if (mv) {
      const aid = mv.getAttribute("data-bp-atom"), dir = Number(mv.getAttribute("data-bp-move"));
      const arr = getCheckedAtomIds(), i = arr.indexOf(aid), j = i + dir;
      if (i >= 0 && j >= 0 && j < arr.length) { [arr[i], arr[j]] = [arr[j], arr[i]]; state.selectedAtoms = arr; ui.qpRecipe.value = ""; resetFlowForChoiceChange(); renderRecipeCards(); syncJourney(); }
      return;
    }
    const tnStage = el.closest("[data-bp-tune-stage]");
    if (tnStage) { openAtomTuneDialog(tnStage.getAttribute("data-bp-tune-stage"), Number(tnStage.getAttribute("data-bp-stage-idx"))); return; }
    const tn = el.closest("[data-bp-tune]");
    if (tn) { openAtomTuneDialog(tn.getAttribute("data-bp-tune"), -1); return; }
    const rm = el.closest("[data-bp-remove]");
    if (rm) {
      const aid = rm.getAttribute("data-bp-remove");
      state.selectedAtoms = getCheckedAtomIds().filter((x) => x !== aid);
      if (typeof clearAtomOverridesFor === "function") clearAtomOverridesFor(aid); else delete state.atomOverrides[aid];
      if (editingOverrideAtomId === aid && typeof closeAtomTuneDialog === "function") closeAtomTuneDialog();
      ui.qpRecipe.value = ""; resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
    }
  });
  if (ui.atomTuneDialog) ui.atomTuneDialog.addEventListener("close", () => { editingOverrideAtomId = null; if (typeof tuneDraftState !== "undefined") tuneDraftState = null; });
  ui.loadModeGroup.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "load_mode") { state.loadMode = ev.target.value; resetFlowForChoiceChange(); syncStrategyControls(); syncJourney(); }
  });
  ui.engineGroup.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "engine_choice") { state.engine = ev.target.value; resetFlowForChoiceChange(); syncStrategyControls(); syncJourney(); }
  });
  ui.probeChips.addEventListener("click", (ev) => {
    const m = ev.target instanceof Element ? ev.target.closest("[data-probe-model]") : null;
    if (m) { ui.qpModel.value = m.getAttribute("data-probe-model"); renderProbeChips(); resetFlowForChoiceChange(); syncJourney(); return; }
    const u = ev.target instanceof Element ? ev.target.closest("[data-probe-url]") : null;
    if (u) {
      const url = u.getAttribute("data-probe-url");
      const list = parseTargetUrls(ui.qpTarget.value);
      ui.qpTarget.value = (list.includes(url) ? list.filter((x) => x !== url) : list.concat([url])).join(", ");
      renderProbeChips(); resetFlowForChoiceChange(); syncJourney();
    }
  });
  ui.qpModel.addEventListener("input", () => { state.serverBlueprint = null; renderExecutionBlueprint(); });
  ui.qpTarget.addEventListener("input", () => { state.serverBlueprint = null; renderExecutionBlueprint(); });
  ui.btnProbeModels.addEventListener("click", () => { void handleProbeModelsClick(); });
  ui.btnDryRunCompose.addEventListener("click", () => { void handleDryRunCompose(); });
  ui.composeForm.addEventListener("submit", (ev) => { void handleComposeSubmit(ev); });
  ui.btnDraftConfirm.addEventListener("click", () => { if (state.lastDraftId) void runActionTrigger(ui.btnDraftConfirm, "confirm", state.lastDraftId); });
  ui.btnDraftDetail.addEventListener("click", () => { if (state.lastDraftId) void loadExperimentDetail(state.lastDraftId); });
  ui.btnDraftReview.addEventListener("click", () => { state.filter = "draft"; state.query = ""; ui.expSearch.value = ""; renderLedger(); setView("runs"); });
  ui.journeyStepEls.forEach((stepEl) => {
    stepEl.addEventListener("click", () => {
      const k = stepEl.getAttribute("data-journey-step");
      if (k === "node") scrollToElement($("compose-section-node"));
      else if (k === "scenario") scrollToElement($("compose-section-scenario"));
      else if (k === "strategy") scrollToElement($("compose-section-criteria") || $("compose-section-strategy"));
      else if (k === "draft") ui.btnQuickPlan.focus();
      else if (k === "confirm") { if (state.lastDraftId && !ui.draftCallout.hidden) ui.btnDraftConfirm.focus(); else { state.filter = "draft"; renderLedger(); setView("runs"); } }
    });
  });
}
