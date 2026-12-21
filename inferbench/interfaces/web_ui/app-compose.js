"use strict";
// Visual experiment composer: auto-node, dual scenario/atom mode, probe chips & live blueprint.

let modelProbeBusy = false;
let dryRunBusy = false;
let probeCache = { models: [], endpoints: [] };
let scenarioMode = "recipe";
const CHECK_SVG = iconSvg("ic-check", "ui-icon--xs");

function initComposeUi() {
  ui.journeyStepEls = Array.from(document.querySelectorAll("[data-journey-step]"));
  ui.journeyNodeNote = $("journey-node-note");
  ui.journeyScenarioNote = $("journey-scenario-note");
  ui.journeyStrategyNote = $("journey-strategy-note");
  ui.composeForm = $("compose-form");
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
  ui.btnAtomsSelectCat = $("btn-atoms-select-cat");
  ui.btnAtomsClear = $("btn-atoms-clear");
  ui.atomSummary = $("atom-summary");
  ui.atomCardsGrid = $("atom-cards-grid");
  ui.loadModeGroup = $("load-mode-group");
  ui.loadModeHint = $("load-mode-hint");
  ui.engineGroup = $("engine-group");
  ui.qpEngine = $("qp-engine");
  ui.catalogEnginesHint = $("catalog-engines-hint");
  ui.btnQuickPlan = $("btn-quick-plan");
  ui.btnDryRunCompose = $("btn-dry-run-compose");
  ui.composeStatus = $("compose-status");
  ui.draftCallout = $("draft-callout");
  ui.draftCalloutId = $("draft-callout-id");
  ui.draftCalloutTitle = $("draft-callout-title");
  ui.draftCalloutDetail = $("draft-callout-detail");
  ui.btnDraftConfirm = $("btn-draft-confirm");
  ui.btnDraftDetail = $("btn-draft-detail");
  ui.btnDraftReview = $("btn-draft-review");
  ui.blueprintSummary = $("blueprint-summary");
  ui.blueprintStats = $("blueprint-stats");
  ui.bpStatStages = $("bp-stat-stages");
  ui.bpStatDuration = $("bp-stat-duration");
  ui.bpStatMode = $("bp-stat-mode");
  ui.blueprintWarnings = $("blueprint-warnings");
  ui.blueprintPreview = $("blueprint-preview");
}

function getSelectedAtomSet() { return new Set(state.selectedAtoms || []); }
function getCheckedAtomIds() { return Array.isArray(state.selectedAtoms) ? state.selectedAtoms.slice() : []; }
function getSelectedRecipe() {
  const rid = ui.qpRecipe ? ui.qpRecipe.value : "";
  return rid ? ((catalogCache.recipes || []).find((r) => r.recipe_id === rid) || null) : null;
}
function updateAtomSummary() { if (ui.atomSummary) ui.atomSummary.textContent = getCheckedAtomIds().length + " 项"; }
function resetFlowForChoiceChange() {
  state.flow = freshFlow();
  state.lastDraftId = null;
  state.serverBlueprint = null;
  if (ui.draftCallout) ui.draftCallout.hidden = true;
}

function setScenarioMode(mode) {
  scenarioMode = mode === "atoms" ? "atoms" : "recipe";
  if (ui.scenarioModeTabs) {
    ui.scenarioModeTabs.querySelectorAll("[data-scenario-mode]").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.getAttribute("data-scenario-mode") === scenarioMode ? "true" : "false");
    });
  }
  if (ui.scenarioRecipePane) ui.scenarioRecipePane.hidden = scenarioMode !== "recipe";
  if (ui.scenarioAtomsPane) ui.scenarioAtomsPane.hidden = scenarioMode !== "atoms";
  if (scenarioMode === "recipe") renderRecipeAtomsPreview();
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
    html += '<option value="' + esc(n.node_id) + '"' + (st === "online" ? "" : " disabled") + '>' + esc(n.node_id) + ' · ' + esc(NODE_LABELS[st] || st) + '</option>';
  }
  if (ui.qpNode.innerHTML !== html) ui.qpNode.innerHTML = html;
  ui.qpNode.value = state.selectedNode;
  ui.qpNode.disabled = onlineIds.size === 0;
  renderComposeNodeCards();
}

function renderComposeNodeCards() {
  if (!ui.composeNodeCards) return;
  const nodes = state.nodes.filter((n) => n && n.node_id);
  if (!nodes.length) {
    ui.composeNodeCards.innerHTML = '<div class="bp-empty">暂无节点，点击右上角「添加节点」接入。</div>';
    return;
  }
  ui.composeNodeCards.innerHTML = nodes.map((node) => {
    const st = String(node.status || "unknown").toLowerCase();
    const isOnline = st === "online";
    const selected = state.selectedNode === node.node_id && isOnline;
    const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
    const ports = Array.isArray(caps.listening_ports) && caps.listening_ports.length ? "端口 " + caps.listening_ports.join(",") : "默认 8000";
    const spec = vendorLabel(node.vendor) + " · " + (node.arch || "—") + " · " + (node.card_count !== undefined ? node.card_count + " 卡" : "—");
    return '<button class="node-pick-card' + (selected ? " is-selected" : "") + (isOnline ? "" : " is-disabled") + '" type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-node="' + esc(node.node_id) + '"' + (isOnline ? "" : " disabled") + '>' +
      '<span class="node-pick-top"><span class="node-pick-id">' + esc(node.node_id) + '</span>' + nodeBadge(st) + '</span>' +
      '<span class="node-pick-spec">' + esc(spec) + '</span><span class="node-pick-ports">' + esc(ports) + '</span></button>';
  }).join("");
}

function renderRecipeAtomsPreview() {
  if (!ui.recipeAtomsPreview) return;
  const ids = getCheckedAtomIds();
  if (!ids.length) { ui.recipeAtomsPreview.hidden = true; return; }
  const map = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, cleanCatalogTitle(a.title || a.atom_id)]));
  ui.recipeAtomsPreview.hidden = false;
  ui.recipeAtomsPreview.innerHTML =
    '<span class="bar-label">已包含</span>' +
    ids.map((id) => '<span class="recipe-atom-pill">' + esc(map.get(id) || id) + '</span>').join("") +
    '<button class="btn-text-action" type="button" id="btn-jump-atoms"><span>微调原子</span>' + iconSvg("ic-chevron-right", "ui-icon--xs") + '</button>';
  const btn = $("btn-jump-atoms");
  if (btn) btn.addEventListener("click", () => setScenarioMode("atoms"));
}

function renderRecipeCards() {
  if (!ui.recipeCardsGrid) return;
  const activeRid = ui.qpRecipe ? ui.qpRecipe.value : "";
  ui.recipeCardsGrid.innerHTML = (catalogCache.recipes || []).map((r) => {
    const selected = activeRid === r.recipe_id;
    const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
    return '<button class="recipe-card' + (selected ? " is-selected" : "") + '" type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-recipe="' + esc(r.recipe_id) + '" title="' + esc(r.title || "") + '">' +
      '<div class="recipe-card-head"><strong>' + esc(cleanCatalogTitle(r.title || r.recipe_id)) + '</strong><span class="recipe-card-count">' + count + ' 项</span></div>' +
      (r.target_use_case ? '<span class="recipe-card-use">' + esc(r.target_use_case) + '</span>' : "") +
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
  const tabs = [{ key: "all", label: "全部 " + counts.all }];
  for (const k of Object.keys(cats)) {
    if (counts[k]) tabs.push({ key: k, label: cats[k].split("与")[0].split("、")[0] + " " + counts[k] });
  }
  ui.atomCategoryTabs.innerHTML = tabs.map((t) =>
    '<button class="cat-tab" type="button" role="tab" data-atom-cat="' + esc(t.key) + '" aria-selected="' + (state.atomCategory === t.key ? "true" : "false") + '">' + esc(t.label) + '</button>'
  ).join("");
}

function renderAtomCards() {
  if (!ui.atomCardsGrid) return;
  const atoms = catalogCache.atoms || [];
  const selected = getSelectedAtomSet();
  const filtered = state.atomCategory === "all" ? atoms : atoms.filter((a) => a.category === state.atomCategory);
  if (!filtered.length) { ui.atomCardsGrid.innerHTML = '<p class="empty-note">当前分类暂无原子实验。</p>'; return; }
  ui.atomCardsGrid.innerHTML = filtered.map((a) => {
    const stageCount = Array.isArray(a.stage_templates) ? a.stage_templates.length : 1;
    const pref = Array.isArray(a.preferred_engines) && a.preferred_engines.length ? a.preferred_engines[0] : (a.fallback_engine || "httpx");
    return '<label class="atom-card" title="' + esc(a.purpose || "") + '">' +
      '<input class="atom-checkbox" type="checkbox" name="atom_ids" value="' + esc(a.atom_id) + '"' + (selected.has(a.atom_id) ? " checked" : "") + ' />' +
      '<span class="atom-body">' +
        '<span class="atom-title">' + esc(cleanCatalogTitle(a.title || a.atom_id)) + '</span>' +
        '<span class="atom-purpose">' + esc(a.purpose || "") + '</span>' +
        '<span class="atom-meta-row"><span class="meta-chip">' + stageCount + ' 阶段</span><span class="meta-chip meta-chip--accent">' + esc(pref) + '</span></span>' +
      '</span></label>';
  }).join("");
}

function syncStrategyControls() {
  const mode = state.loadMode || "remote";
  const engine = state.engine || "auto";
  ui.loadModeGroup.querySelectorAll('input[name="load_mode"]').forEach((r) => { r.checked = r.value === mode; });
  ui.loadModeHint.textContent = mode === "local_agent"
    ? "节点本机环回发压，避免网络抖动，适合极限吞吐标定。"
    : "由控制面向目标端点发起压测，适合跨机对比。";
  const avail = new Set(catalogCache.control_available_engines || ["httpx"]);
  ui.engineGroup.querySelectorAll('input[name="engine_choice"]').forEach((r) => {
    r.checked = r.value === engine;
    const span = r.nextElementSibling;
    if (!span || r.value === "auto") return;
    const ok = mode === "local_agent" || avail.has(r.value);
    span.innerHTML = esc(r.value) + ' <i class="' + (ok ? "seg-avail" : "seg-unavail") + '"></i>';
  });
  if (ui.qpEngine) ui.qpEngine.value = engine;
}

function resolveClientEngine(atom) {
  if (atom.atom_id === "env_probe_and_liveness") return "httpx";
  if (state.engine && state.engine !== "auto") return state.engine;
  const avail = new Set(catalogCache.control_available_engines || ["httpx"]);
  for (const c of (Array.isArray(atom.preferred_engines) ? atom.preferred_engines : [])) {
    if (c === "httpx" || avail.has(c)) return c;
  }
  return atom.fallback_engine || "httpx";
}

function derivePreviewEndpoint(node) {
  const manual = parseTargetUrls(ui.qpTarget ? ui.qpTarget.value : "");
  if (manual.length) return manual.join(", ");
  if (!node) return "按节点推导";
  const host = state.loadMode === "local_agent" ? "127.0.0.1" : (node.host_ip || "127.0.0.1");
  const ports = node.capabilities && Array.isArray(node.capabilities.listening_ports) && node.capabilities.listening_ports.length
    ? node.capabilities.listening_ports : [8000];
  return ports.map((p) => "http://" + host + ":" + p).join(", ");
}

function renderBlueprintList(stages, node) {
  return stages.map((st, idx) => {
    const urls = Array.isArray(st.target_urls) && st.target_urls.length ? st.target_urls.join(", ") : derivePreviewEndpoint(node);
    return '<li class="bp-item"><span class="bp-seq">' + pad2(st.seq_no || idx + 1) + '</span>' +
      '<div class="bp-body"><div class="bp-title-row"><strong>' + esc(st.stage_name || st.name || st.profile) + '</strong><span class="bp-dur">' + esc(formatDuration(st.estimated_duration_sec || st.dur)) + '</span></div>' +
      '<div class="bp-meta">' + esc(st.engine || "httpx") + ' · ' + esc(st.profile || "") + ' · c=' + esc(st.concurrency ?? st.c) + ' n=' + esc(st.num_requests ?? st.n) + '</div>' +
      '<div class="bp-meta">' + esc(urls) + '</div></div></li>';
  }).join("");
}

function renderExecutionBlueprint() {
  if (!ui.blueprintPreview) return;
  const node = state.nodes.find((n) => String(n.node_id) === String(state.selectedNode));
  if (state.serverBlueprint && Array.isArray(state.serverBlueprint.stages)) {
    const stages = state.serverBlueprint.stages;
    ui.blueprintStats.hidden = false;
    ui.bpStatStages.textContent = String(stages.length);
    ui.bpStatDuration.textContent = formatDuration(stages.reduce((s, st) => s + Number(st.estimated_duration_sec || 0), 0));
    ui.bpStatMode.textContent = state.loadMode === "local_agent" ? "本地" : "远端";
    ui.blueprintSummary.textContent = "已通过服务端校验";
    ui.blueprintWarnings.hidden = true;
    ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node);
    return;
  }
  const atomMap = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, a]));
  const stages = [];
  let seq = 1;
  let totalSec = 0;
  for (const aid of getCheckedAtomIds()) {
    const atom = atomMap.get(aid);
    if (!atom) continue;
    const eng = resolveClientEngine(atom);
    const tmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, estimated_duration_sec: 30 }];
    for (const tmpl of tmpls) {
      totalSec += Number(tmpl.estimated_duration_sec || 0);
      stages.push({ seq_no: seq++, name: tmpl.stage_suffix || aid, profile: tmpl.profile, engine: eng, c: tmpl.concurrency, n: tmpl.num_requests, dur: tmpl.estimated_duration_sec });
    }
  }
  if (!stages.length) {
    ui.blueprintStats.hidden = true;
    ui.blueprintWarnings.hidden = true;
    ui.blueprintSummary.textContent = "选择节点与场景预览阶段流水线";
    ui.blueprintPreview.innerHTML = '<li class="bp-empty">尚未选择场景或原子实验。</li>';
    return;
  }
  ui.blueprintStats.hidden = false;
  ui.bpStatStages.textContent = String(stages.length);
  ui.bpStatDuration.textContent = formatDuration(totalSec);
  ui.bpStatMode.textContent = state.loadMode === "local_agent" ? "本地" : "远端";
  ui.blueprintSummary.textContent = (node ? node.node_id : "未选节点") + " · " + (ui.qpModel.value.trim() || "未填模型");
  ui.blueprintWarnings.hidden = Boolean(state.selectedNode);
  if (!state.selectedNode) ui.blueprintWarnings.textContent = "请先选择一个在线节点。";
  ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node);
}

function syncJourney() {
  if (!ui.journeyStepEls) return;
  const recipe = getSelectedRecipe();
  const checkedCount = getCheckedAtomIds().length;
  const hasScenario = Boolean(ui.qpRecipe && ui.qpRecipe.value) || checkedCount > 0;
  const flags = [Boolean(state.selectedNode), hasScenario, hasScenario, state.flow.draftCreated, state.flow.confirmed];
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
  if (ui.journeyNodeNote) ui.journeyNodeNote.textContent = state.selectedNode || (onlineCount ? onlineCount + " 台在线" : "无在线节点");
  if (ui.journeyScenarioNote) ui.journeyScenarioNote.textContent = recipe ? cleanCatalogTitle(recipe.title) : (checkedCount ? ("自定义 " + checkedCount + " 项") : "模板或原子");
  if (ui.journeyStrategyNote) ui.journeyStrategyNote.textContent = (state.engine === "auto" ? "自动" : state.engine) + " · " + (state.loadMode === "local_agent" ? "本地" : "远端");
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
      control_available_engines: Array.isArray(data.control_available_engines) ? data.control_available_engines : ["httpx"]
    };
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
  if (state.selectedNode !== node.node_id) {
    resetFlowForChoiceChange();
    state.selectedNode = node.node_id;
    probeCache = { models: [], endpoints: [] };
    ui.probeChips.hidden = true;
    renderComposeNodeCards();
    if (typeof renderFleet === "function") renderFleet();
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
    setScenarioMode("recipe");
  } else {
    setScenarioMode("atoms");
  }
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
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">模型</span>' +
      probeCache.models.map((m) => '<button class="probe-chip' + (curModel === m ? " is-active" : "") + '" type="button" data-probe-model="' + esc(m) + '">' + esc(m) + '</button>').join("") + '</div>');
  }
  if (probeCache.endpoints.length) {
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">端点</span>' +
      probeCache.endpoints.map((u) => '<button class="probe-chip' + (curUrls.has(u) ? " is-active" : "") + '" type="button" data-probe-url="' + esc(u) + '">' + esc(u) + '</button>').join("") + '</div>');
  }
  ui.probeChips.innerHTML = rows.join("");
  ui.probeChips.hidden = false;
}

async function handleProbeModelsClick() {
  if (modelProbeBusy) return;
  const nodeId = ui.qpNode.value || state.selectedNode || "";
  if (!nodeId) { showToast("请先选择在线节点", "error"); return; }
  modelProbeBusy = true; ui.btnProbeModels.disabled = true; setBtnLabel(ui.btnProbeModels, "探测中…");
  try {
    const res = await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/models");
    const urls = []; const models = [];
    for (const ep of (Array.isArray(res && res.endpoints) ? res.endpoints : [])) {
      if (ep && ep.base_url && !urls.includes(String(ep.base_url))) urls.push(String(ep.base_url));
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
  return {
    node_id: ui.qpNode.value.trim(),
    recipe_id: ui.qpRecipe.value.trim() || null,
    atom_ids: getCheckedAtomIds(),
    model: ui.qpModel.value.trim(),
    load_mode: state.loadMode || "remote",
    engine: state.engine || "auto",
    name: ui.qpName ? (ui.qpName.value.trim() || null) : null,
    target_urls: parseTargetUrls(ui.qpTarget.value),
    create_draft: Boolean(createDraft)
  };
}

function validateComposeInputs(p) {
  const node = state.nodes.find((n) => String(n.node_id) === p.node_id);
  if (!p.node_id || !node || String(node.status || "").toLowerCase() !== "online") return { msg: "请选择一个在线节点。", focus: ui.qpNode };
  if (!p.recipe_id && !p.atom_ids.length) return { msg: "请选择场景模板或勾选原子实验。", focus: ui.recipeCardsGrid };
  if (!p.model) return { msg: "请填写待测模型名。", focus: ui.qpModel };
  const bad = invalidTargetUrl(p.target_urls);
  if (bad) return { msg: "端点格式无效：" + bad, focus: ui.qpTarget };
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
    ui.draftCalloutDetail.textContent = (plan && plan.stages ? plan.stages.length : 0) + " 阶段 · 预计 " + formatDuration(plan ? plan.estimated_duration_sec : null) + " · " + payload.node_id;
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

function cloneExperimentToCompose(data) {
  const exp = (data && data.experiment) || {};
  const stages = (data && data.plan && Array.isArray(data.plan.stages)) ? data.plan.stages : [];
  const first = stages[0] || {};
  resetFlowForChoiceChange();
  if (first.node_id && state.nodes.some((n) => n.node_id === first.node_id && String(n.status).toLowerCase() === "online")) state.selectedNode = first.node_id;
  if (first.model) ui.qpModel.value = String(first.model);
  if (ui.qpName) ui.qpName.value = exp.name ? exp.name + "-copy" : "";
  if (Array.isArray(first.target_urls) && first.target_urls.length) ui.qpTarget.value = first.target_urls.join(", ");
  if (first.load_mode === "local_agent" || first.load_mode === "remote") state.loadMode = first.load_mode;
  if (first.engine) state.engine = first.engine;
  const atomIds = Array.from(new Set(stages.map((s) => s && s.extra_params && s.extra_params.atom_id).filter(Boolean).map(String)));
  if (atomIds.length) { ui.qpRecipe.value = ""; state.selectedAtoms = atomIds; setScenarioMode("atoms"); }
  renderNodeSelect(); renderRecipeCards(); renderAtomCards(); updateAtomSummary(); syncStrategyControls(); syncJourney();
  if (ui.detailPanel && ui.detailPanel.open) void closeDialogSmooth(ui.detailPanel);
  setView("compose");
  setFeedback(ui.composeStatus, "已复用配置，核对后可重新生成草稿。", "ok");
  showToast("已带入实验配置", "ok");
}

function wireComposeEvents() {
  initComposeUi();
  ui.composeNodeCards.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-pick-node]") : null;
    if (btn) selectNode(btn.getAttribute("data-pick-node"), { stayInView: true });
  });
  ui.qpNode.addEventListener("change", () => { if (ui.qpNode.value) selectNode(ui.qpNode.value, { stayInView: true }); });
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
  ui.btnAtomsSelectCat.addEventListener("click", () => {
    const set = getSelectedAtomSet();
    (state.atomCategory === "all" ? catalogCache.atoms : catalogCache.atoms.filter((a) => a.category === state.atomCategory)).forEach((a) => set.add(a.atom_id));
    state.selectedAtoms = Array.from(set); ui.qpRecipe.value = "";
    resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
  });
  ui.btnAtomsClear.addEventListener("click", () => {
    state.selectedAtoms = []; ui.qpRecipe.value = "";
    resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
  });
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
      else if (k === "strategy") scrollToElement($("compose-section-strategy"));
      else if (k === "draft") ui.btnQuickPlan.focus();
      else if (k === "confirm") { if (state.lastDraftId && !ui.draftCallout.hidden) ui.btnDraftConfirm.focus(); else { state.filter = "draft"; renderLedger(); setView("runs"); } }
    });
  });
}
