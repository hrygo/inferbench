"use strict";
// Visual experiment composer, model probe chips, live execution blueprint and cloning.

let modelProbeBusy = false;
let dryRunBusy = false;
let probeCache = { models: [], endpoints: [] };
let lastComposedSpec = null;

function initComposeUi() {
  ui.journeyStepEls = Array.from(document.querySelectorAll("[data-journey-step]"));
  ui.journeySteps = $("journey-steps");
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
  ui.btnComposeAddNode = $("btn-compose-add-node");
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

function getSelectedAtomSet() {
  return new Set(state.selectedAtoms || []);
}

function setSelectedAtoms(ids) {
  state.selectedAtoms = Array.from(new Set((ids || []).filter(Boolean)));
  updateAtomSummary();
  renderAtomCards();
}

function getCheckedAtomIds() {
  return Array.isArray(state.selectedAtoms) ? state.selectedAtoms.slice() : [];
}

function getSelectedRecipe() {
  const rid = ui.qpRecipe ? ui.qpRecipe.value : "";
  if (!rid) return null;
  return (catalogCache.recipes || []).find((r) => r.recipe_id === rid) || null;
}

function updateAtomSummary() {
  if (ui.atomSummary) ui.atomSummary.textContent = getCheckedAtomIds().length + " 项已选";
}

function resetFlowForChoiceChange() {
  state.flow = freshFlow();
  state.lastDraftId = null;
  state.serverBlueprint = null;
  if (ui.draftCallout) ui.draftCallout.hidden = true;
}

function renderNodeSelect() {
  if (!ui.qpNode) return;
  const nodes = state.nodes.filter((n) => n && n.node_id);
  const onlineIds = new Set(nodes.filter((n) => String(n.status || "").toLowerCase() === "online").map((n) => String(n.node_id)));
  if (state.selectedNode && !onlineIds.has(state.selectedNode)) state.selectedNode = "";
  let html = '<option value="">' + (onlineIds.size ? "选择在线节点…" : "暂无在线节点") + '</option>';
  for (const node of nodes) {
    const nid = String(node.node_id);
    const st = String(node.status || "unknown").toLowerCase();
    html += '<option value="' + esc(nid) + '"' + (st === "online" ? "" : " disabled") + '>' + esc(nid) + ' · ' + esc(NODE_LABELS[st] || st) + '</option>';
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
    ui.composeNodeCards.innerHTML = '<div class="bp-empty">暂无已注册算力节点。点击右上角「添加节点」接入后即可选择。</div>';
    return;
  }
  ui.composeNodeCards.innerHTML = nodes.map((node) => {
    const nid = String(node.node_id);
    const st = String(node.status || "unknown").toLowerCase();
    const isOnline = st === "online";
    const selected = state.selectedNode === nid && isOnline;
    const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
    const ports = Array.isArray(caps.listening_ports) && caps.listening_ports.length ? "端口 " + caps.listening_ports.join(", ") : "默认端口 8000";
    const spec = vendorLabel(node.vendor) + " · " + (node.arch || "—") + " · " + (node.card_count !== undefined && node.card_count !== null ? node.card_count + " 卡" : "—");
    return '<button class="node-pick-card' + (selected ? " is-selected" : "") + (isOnline ? "" : " is-disabled") + '"' +
      ' type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-node="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>' +
      '<span class="node-pick-top"><span class="node-pick-id">' + esc(nid) + '</span>' + nodeBadge(st) + '</span>' +
      '<span class="node-pick-spec">' + esc(spec) + '</span>' +
      '<span class="node-pick-ports">' + esc(ports) + '</span>' +
    '</button>';
  }).join("");
}

function renderRecipeCards() {
  if (!ui.recipeCardsGrid) return;
  const recipes = catalogCache.recipes || [];
  const activeRid = ui.qpRecipe ? ui.qpRecipe.value : "";
  const cards = recipes.map((r) => {
    const selected = activeRid === r.recipe_id;
    const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
    return '<button class="recipe-card' + (selected ? " is-selected" : "") + '" type="button" role="radio" aria-checked="' + (selected ? "true" : "false") + '" data-pick-recipe="' + esc(r.recipe_id) + '">' +
      '<div class="recipe-card-head"><strong>' + esc(r.title || r.recipe_id) + '</strong><span class="recipe-card-count">' + count + ' 原子</span></div>' +
      '<p>' + esc(r.description || "") + '</p>' +
      (r.target_use_case ? '<span class="recipe-card-use">' + esc(r.target_use_case) + '</span>' : "") +
    '</button>';
  });
  const customSelected = !activeRid && getCheckedAtomIds().length > 0;
  cards.push(
    '<button class="recipe-card' + (customSelected ? " is-selected" : "") + '" type="button" role="radio" aria-checked="' + (customSelected ? "true" : "false") + '" data-pick-recipe="">' +
      '<div class="recipe-card-head"><strong>自定义组合</strong><span class="recipe-card-count">自由勾选</span></div>' +
      '<p>跳过预设模板，在下方按调优维度自由挑选并组合任意原子实验。</p>' +
      '<span class="recipe-card-use">精确控制阶段矩阵</span>' +
    '</button>'
  );
  ui.recipeCardsGrid.innerHTML = cards.join("");
}

function renderAtomCategories() {
  if (!ui.atomCategoryTabs) return;
  const cats = catalogCache.categories || {};
  const atoms = catalogCache.atoms || [];
  const counts = { all: atoms.length };
  for (const a of atoms) counts[a.category] = (counts[a.category] || 0) + 1;
  const tabs = [{ key: "all", label: "全部 (" + counts.all + ")" }];
  for (const key of Object.keys(cats)) {
    if (!counts[key]) continue;
    tabs.push({ key, label: cats[key].split("与")[0].split("、")[0] + " (" + counts[key] + ")" });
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
  if (!filtered.length) {
    ui.atomCardsGrid.innerHTML = '<p class="empty-note">当前分类没有可用的原子实验。</p>';
    return;
  }
  ui.atomCardsGrid.innerHTML = filtered.map((atom) => {
    const aid = String(atom.atom_id || "");
    const checked = selected.has(aid);
    const stageCount = Array.isArray(atom.stage_templates) ? atom.stage_templates.length : 1;
    const pref = Array.isArray(atom.preferred_engines) && atom.preferred_engines.length ? atom.preferred_engines[0] : (atom.fallback_engine || "httpx");
    const catLabel = (catalogCache.categories && catalogCache.categories[atom.category]) || atom.category || "";
    return '<label class="atom-card">' +
      '<input class="atom-checkbox" type="checkbox" name="atom_ids" value="' + esc(aid) + '"' + (checked ? " checked" : "") + ' />' +
      '<span class="atom-body">' +
        '<span class="atom-top"><span class="atom-title">' + esc(atom.title || aid) + '</span></span>' +
        '<span class="atom-purpose">' + esc(atom.purpose || "") + '</span>' +
        '<span class="atom-meta-row">' +
          '<span class="meta-chip">' + esc(catLabel) + '</span>' +
          '<span class="meta-chip">' + stageCount + ' 阶段</span>' +
          '<span class="meta-chip meta-chip--accent">' + esc(pref) + '</span>' +
        '</span>' +
      '</span>' +
    '</label>';
  }).join("");
}

function syncStrategyControls() {
  const mode = state.loadMode || "remote";
  const engine = state.engine || "auto";
  if (ui.loadModeGroup) {
    ui.loadModeGroup.querySelectorAll('input[name="load_mode"]').forEach((r) => { r.checked = r.value === mode; });
  }
  if (ui.loadModeHint) {
    ui.loadModeHint.textContent = mode === "local_agent"
      ? "由目标节点本机 Agent 发起环回压测，避免网络抖动，适合单机极限吞吐标定。"
      : "由控制面向目标端点发起压测，适合跨机对比与零侵入测试。";
  }
  const avail = new Set(catalogCache.control_available_engines || ["httpx"]);
  if (ui.engineGroup) {
    ui.engineGroup.querySelectorAll('input[name="engine_choice"]').forEach((r) => {
      r.checked = r.value === engine;
      const span = r.nextElementSibling;
      if (!span || r.value === "auto") return;
      const isAvail = mode === "local_agent" || avail.has(r.value);
      span.innerHTML = esc(r.value) + ' <i class="' + (isAvail ? "seg-avail" : "seg-unavail") + '" title="' + (isAvail ? "已就绪" : "当前未在控制面检测到") + '"></i>';
    });
  }
  if (ui.qpEngine) ui.qpEngine.value = engine;
}

function resolveClientEngine(atom) {
  if (atom.atom_id === "env_probe_and_liveness") return "httpx";
  if (state.engine && state.engine !== "auto") return state.engine;
  const avail = new Set(catalogCache.control_available_engines || ["httpx"]);
  const prefs = Array.isArray(atom.preferred_engines) ? atom.preferred_engines : [];
  for (const cand of prefs) {
    if (cand === "httpx") return "httpx";
    if (avail.has(cand)) return cand;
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

function renderExecutionBlueprint() {
  if (!ui.blueprintPreview) return;
  const node = state.nodes.find((n) => String(n.node_id) === String(state.selectedNode));
  const selectedIds = getCheckedAtomIds();
  const atomMap = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, a]));

  if (state.serverBlueprint && Array.isArray(state.serverBlueprint.stages)) {
    const stages = state.serverBlueprint.stages;
    const totalSec = stages.reduce((s, st) => s + Number(st.estimated_duration_sec || 0), 0);
    ui.blueprintStats.hidden = false;
    ui.bpStatStages.textContent = String(stages.length);
    ui.bpStatDuration.textContent = formatDuration(totalSec);
    ui.bpStatMode.textContent = state.loadMode === "local_agent" ? "本地" : "远端";
    ui.blueprintSummary.textContent = "已通过服务端校验（真实解析结果）";
    ui.blueprintWarnings.hidden = true;
    ui.blueprintPreview.innerHTML = stages.map((st, idx) => {
      const urls = Array.isArray(st.target_urls) && st.target_urls.length ? st.target_urls.join(", ") : derivePreviewEndpoint(node);
      return '<li class="bp-item"><span class="bp-seq">' + pad2(st.seq_no || idx + 1) + '</span>' +
        '<div class="bp-body"><div class="bp-title-row"><strong>' + esc(st.stage_name || st.profile) + '</strong><span class="bp-dur">' + esc(formatDuration(st.estimated_duration_sec)) + '</span></div>' +
        '<div class="bp-meta">' + esc(st.engine || "httpx") + ' · ' + esc(st.profile || "") + ' · c=' + esc(st.concurrency) + ' n=' + esc(st.num_requests) + '</div>' +
        '<div class="bp-meta">' + esc(urls) + '</div></div></li>';
    }).join("");
    return;
  }

  const warnings = [];
  if (!state.selectedNode) warnings.push("尚未选择在线目标节点");
  const stages = [];
  let seq = 1;
  let totalSec = 0;
  for (const aid of selectedIds) {
    const atom = atomMap.get(aid);
    if (!atom) continue;
    const eng = resolveClientEngine(atom);
    const tmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, estimated_duration_sec: 30 }];
    for (const tmpl of tmpls) {
      totalSec += Number(tmpl.estimated_duration_sec || 0);
      stages.push({ seq: seq++, name: tmpl.stage_suffix || atom.title, profile: tmpl.profile, engine: eng, c: tmpl.concurrency, n: tmpl.num_requests, dur: tmpl.estimated_duration_sec });
    }
  }
  const ep = derivePreviewEndpoint(node);
  if (stages.length === 0) {
    ui.blueprintStats.hidden = true;
    ui.blueprintWarnings.hidden = true;
    ui.blueprintSummary.textContent = "选择节点与场景后实时生成阶段流水线";
    ui.blueprintPreview.innerHTML = '<li class="bp-empty">尚未选择任何场景模板或原子实验。</li>';
    return;
  }
  ui.blueprintStats.hidden = false;
  ui.bpStatStages.textContent = String(stages.length);
  ui.bpStatDuration.textContent = formatDuration(totalSec);
  ui.bpStatMode.textContent = state.loadMode === "local_agent" ? "本地" : "远端";
  ui.blueprintSummary.textContent = (node ? node.node_id : "未选节点") + " · " + (ui.qpModel.value.trim() || "未填模型");
  if (warnings.length) {
    ui.blueprintWarnings.hidden = false;
    ui.blueprintWarnings.textContent = "提示：" + warnings.join("；") + "。";
  } else {
    ui.blueprintWarnings.hidden = true;
  }
  ui.blueprintPreview.innerHTML = stages.map((st) =>
    '<li class="bp-item"><span class="bp-seq">' + pad2(st.seq) + '</span>' +
    '<div class="bp-body"><div class="bp-title-row"><strong>' + esc(st.name) + '</strong><span class="bp-dur">' + esc(formatDuration(st.dur)) + '</span></div>' +
    '<div class="bp-meta">' + esc(st.engine) + ' · ' + esc(st.profile) + ' · c=' + esc(st.c) + ' n=' + esc(st.n) + '</div>' +
    '<div class="bp-meta">' + esc(ep) + '</div></div></li>'
  ).join("");
}

function syncJourney() {
  if (!ui.journeyStepEls) return;
  const selectedNode = state.selectedNode;
  const recipe = getSelectedRecipe();
  const checkedCount = getCheckedAtomIds().length;
  const scenarioChosen = Boolean(ui.qpRecipe && ui.qpRecipe.value) || checkedCount > 0;
  const doneFlags = [Boolean(selectedNode), scenarioChosen, scenarioChosen, state.flow.draftCreated, state.flow.confirmed];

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
  const onlineCount = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  if (ui.journeyNodeNote) ui.journeyNodeNote.textContent = selectedNode ? ("已选 " + selectedNode) : (onlineCount ? onlineCount + " 台在线" : "等待在线节点");
  if (ui.journeyScenarioNote) {
    if (recipe) ui.journeyScenarioNote.textContent = recipe.title.split("(")[0].trim();
    else if (checkedCount) ui.journeyScenarioNote.textContent = "自定义 · " + checkedCount + " 项";
    else ui.journeyScenarioNote.textContent = "模板或原子组合";
  }
  if (ui.journeyStrategyNote) {
    ui.journeyStrategyNote.textContent = (state.engine === "auto" ? "自动引擎" : state.engine) + " · " + (state.loadMode === "local_agent" ? "本地" : "远端");
  }
  renderExecutionBlueprint();
}

async function loadAtomCatalog() {
  try {
    const data = await fetchJson("/v1/catalog/atoms");
    if (!data || !Array.isArray(data.atoms) || !Array.isArray(data.recipes)) {
      throw new Error("原子实验目录的返回格式不正确。");
    }
    const prevRecipe = ui.qpRecipe ? ui.qpRecipe.value : "";
    const prevAtoms = getCheckedAtomIds();
    catalogCache = {
      categories: data.categories || {},
      recipes: data.recipes,
      atoms: data.atoms,
      control_available_engines: Array.isArray(data.control_available_engines) ? data.control_available_engines : ["httpx"]
    };
    const engines = catalogCache.control_available_engines;
    if (ui.catalogEnginesHint) {
      ui.catalogEnginesHint.textContent = "控制面已就绪：" + (engines.length ? engines.join("、") : "httpx");
    }
    if (ui.qpRecipe) {
      let html = '<option value="">自定义勾选原子实验</option>';
      for (const r of data.recipes) {
        const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
        html += '<option value="' + esc(r.recipe_id) + '">' + esc(r.title || r.recipe_id) + ' · ' + count + ' 原子</option>';
      }
      ui.qpRecipe.innerHTML = html;
      ui.qpRecipe.value = data.recipes.some((r) => r.recipe_id === prevRecipe) ? prevRecipe : "";
    }
    if (!prevAtoms.length && ui.qpRecipe && ui.qpRecipe.value) {
      const r = data.recipes.find((x) => x.recipe_id === ui.qpRecipe.value);
      state.selectedAtoms = r && Array.isArray(r.atom_ids) ? r.atom_ids.slice() : [];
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
    if (ui.catalogEnginesHint) ui.catalogEnginesHint.textContent = "目录加载失败";
    showToast("原子实验目录加载失败：" + friendlyError(err), "error");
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
    if (ui.probeChips) ui.probeChips.hidden = true;
    renderComposeNodeCards();
    if (typeof renderFleet === "function") renderFleet();
    syncJourney();
    setFeedback(ui.composeStatus, "已选目标节点 " + node.node_id + "，可继续探测模型或选择场景模板。", null);
  }
  if (ui.qpNode) ui.qpNode.value = state.selectedNode;
  if (!opts.stayInView) {
    setView("compose", { preserveScroll: true });
    scrollToElement($("compose-section-node"));
  }
}

function applyRecipe(recipeId) {
  const rid = String(recipeId || "");
  if (ui.qpRecipe) ui.qpRecipe.value = rid;
  const recipe = rid ? (catalogCache.recipes || []).find((r) => r.recipe_id === rid) : null;
  if (recipe && Array.isArray(recipe.atom_ids)) {
    state.selectedAtoms = recipe.atom_ids.slice();
    setFeedback(ui.composeStatus, "已套用场景「" + recipe.title + "」，可在下方原子实验中按需微调。", null);
  } else {
    setFeedback(ui.composeStatus, "已切换到自定义组合，可按分类勾选原子实验。", null);
  }
  resetFlowForChoiceChange();
  renderRecipeCards();
  renderAtomCards();
  updateAtomSummary();
  syncJourney();
}

function renderProbeChips() {
  if (!ui.probeChips) return;
  const models = probeCache.models || [];
  const urls = probeCache.endpoints || [];
  if (!models.length && !urls.length) {
    ui.probeChips.hidden = true;
    return;
  }
  const curModel = ui.qpModel.value.trim();
  const curUrls = new Set(parseTargetUrls(ui.qpTarget.value));
  const rows = [];
  if (models.length) {
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">探测到的模型</span>' +
      models.map((m) => '<button class="probe-chip' + (curModel === m ? " is-active" : "") + '" type="button" data-probe-model="' + esc(m) + '">' + esc(m) + '</button>').join("") + '</div>');
  }
  if (urls.length) {
    rows.push('<div class="probe-chips-row"><span class="probe-chips-label">探测到的端点</span>' +
      urls.map((u) => '<button class="probe-chip' + (curUrls.has(u) ? " is-active" : "") + '" type="button" data-probe-url="' + esc(u) + '">' + esc(u) + '</button>').join("") + '</div>');
  }
  ui.probeChips.innerHTML = rows.join("");
  ui.probeChips.hidden = false;
}

async function handleProbeModelsClick() {
  if (modelProbeBusy) return;
  const nodeId = (ui.qpNode && ui.qpNode.value) || state.selectedNode || "";
  if (!nodeId) {
    showToast("请先选择一个在线目标节点，再探测模型与端点。", "error");
    return;
  }
  modelProbeBusy = true;
  ui.btnProbeModels.disabled = true;
  ui.btnProbeModels.textContent = "探测中…";
  try {
    const res = await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/models");
    const urls = [];
    const models = [];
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
    renderProbeChips();
    resetFlowForChoiceChange();
    syncJourney();
    if (models.length || urls.length) {
      const msg = "已从 " + nodeId + " 探测到 " + models.length + " 个模型 / " + urls.length + " 个端点，点选上方标签可切换。";
      setFeedback(ui.composeStatus, msg, "ok");
      showToast(msg, "ok");
    } else {
      const msg = "节点 " + nodeId + " 暂未探测到运行中的推理服务模型。";
      setFeedback(ui.composeStatus, msg, null);
      showToast(msg, "error");
    }
  } catch (err) {
    const msg = "探测模型失败：" + friendlyError(err);
    setFeedback(ui.composeStatus, msg, "error");
    showToast(msg, "error");
  } finally {
    modelProbeBusy = false;
    ui.btnProbeModels.disabled = false;
    ui.btnProbeModels.textContent = "探测模型与端点";
  }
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

function validateComposeInputs(payload) {
  const node = state.nodes.find((n) => String(n.node_id) === payload.node_id);
  if (!payload.node_id || !node || String(node.status || "").toLowerCase() !== "online") {
    return { msg: "请先选择一个在线节点。", focus: ui.qpNode };
  }
  if (!payload.recipe_id && payload.atom_ids.length === 0) {
    return { msg: "请选择场景模板，或至少勾选一个原子实验。", focus: ui.recipeCardsGrid };
  }
  if (!payload.model) {
    return { msg: "请填写待测模型名。", focus: ui.qpModel };
  }
  const bad = invalidTargetUrl(payload.target_urls);
  if (bad) {
    return { msg: "推理服务端点格式不正确：" + bad + "（请以 http:// 或 https:// 开头）。", focus: ui.qpTarget };
  }
  return null;
}

async function handleDryRunCompose() {
  if (dryRunBusy) return;
  const payload = buildComposePayload(false);
  const err = validateComposeInputs(payload);
  if (err) {
    setFeedback(ui.composeStatus, err.msg, "error");
    if (err.focus && err.focus.focus) err.focus.focus();
    return;
  }
  dryRunBusy = true;
  ui.btnDryRunCompose.disabled = true;
  ui.btnDryRunCompose.textContent = "校验中…";
  try {
    const res = await fetchJson("/v1/experiments/compose", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload)
    });
    const spec = res && res.composed_spec ? res.composed_spec : null;
    if (!spec) throw new Error("服务端未返回解析后的编排规格。");
    state.serverBlueprint = spec;
    lastComposedSpec = spec;
    renderExecutionBlueprint();
    setFeedback(ui.composeStatus, "服务端校验通过：共 " + (spec.stages ? spec.stages.length : 0) + " 个阶段，未创建草稿。", "ok");
    showToast("服务端蓝图校验通过", "ok");
  } catch (e) {
    setFeedback(ui.composeStatus, "服务端校验失败：" + friendlyError(e), "error");
    showToast("校验失败：" + friendlyError(e), "error");
  } finally {
    dryRunBusy = false;
    ui.btnDryRunCompose.disabled = false;
    ui.btnDryRunCompose.textContent = "服务端校验";
  }
}

async function handleComposeSubmit(ev) {
  ev.preventDefault();
  if (ui.btnQuickPlan.disabled) return;
  const payload = buildComposePayload(true);
  const validationErr = validateComposeInputs(payload);
  if (validationErr) {
    setFeedback(ui.composeStatus, validationErr.msg, "error");
    if (validationErr.focus && validationErr.focus.focus) validationErr.focus.focus();
    return;
  }
  state.selectedNode = payload.node_id;
  ui.btnQuickPlan.disabled = true;
  ui.btnQuickPlan.setAttribute("aria-busy", "true");
  ui.btnQuickPlan.textContent = "生成草稿中…";
  setFeedback(ui.composeStatus, "正在按复用优先策略生成计划草稿…", null);
  try {
    const res = await fetchJson("/v1/experiments/compose", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload)
    });
    const exp = res && res.experiment ? res.experiment : null;
    const plan = res && res.plan ? res.plan : null;
    if (!exp || !exp.experiment_id) throw new Error("控制面未返回草稿标识。");
    state.flow = freshFlow();
    state.flow.draftCreated = true;
    state.lastDraftId = exp.experiment_id;
    state.serverBlueprint = plan || (res && res.composed_spec) || null;
    setLastTargetsText(ui.qpTarget.value.trim());
    const stageCount = plan && Array.isArray(plan.stages) ? plan.stages.length : 0;
    ui.draftCalloutId.textContent = exp.experiment_id;
    ui.draftCalloutTitle.textContent = exp.name || "未命名草稿";
    ui.draftCalloutDetail.textContent = stageCount + " 个阶段 · 预计 " + formatDuration(plan ? plan.estimated_duration_sec : null) + " · 节点 " + payload.node_id + " · 确认前不会产生压测流量";
    ui.draftCallout.hidden = false;
    setFeedback(ui.composeStatus, "草稿已生成。复核无误后可点击上方「复核并启动」。", "ok");
    showToast("草稿已生成：" + (exp.name || exp.experiment_id), "ok");
    if (!state.experiments.some((item) => item.experiment_id === exp.experiment_id)) {
      state.experiments = [exp].concat(state.experiments);
      if (typeof renderMetrics === "function") renderMetrics();
      if (typeof renderLedger === "function") renderLedger();
      if (typeof renderOverview === "function") renderOverview();
    }
    syncJourney();
    await refreshAll();
    scrollToElement(ui.draftCallout);
    ui.btnDraftConfirm.focus({ preventScroll: true });
  } catch (err) {
    const msg = friendlyError(err);
    setFeedback(ui.composeStatus, "生成草稿失败：" + msg, "error");
    showToast("生成草稿失败：" + msg, "error");
  } finally {
    ui.btnQuickPlan.disabled = false;
    ui.btnQuickPlan.removeAttribute("aria-busy");
    ui.btnQuickPlan.textContent = "生成实验草稿";
  }
}

function cloneExperimentToCompose(data) {
  const exp = (data && data.experiment) || {};
  const plan = (data && data.plan) || {};
  const stages = Array.isArray(plan.stages) ? plan.stages : [];
  const first = stages[0] || {};
  resetFlowForChoiceChange();
  if (first.node_id) {
    const found = state.nodes.find((n) => String(n.node_id) === String(first.node_id) && String(n.status).toLowerCase() === "online");
    if (found) state.selectedNode = found.node_id;
  }
  if (first.model) ui.qpModel.value = String(first.model);
  if (ui.qpName) ui.qpName.value = (exp.name ? exp.name + "-copy" : "");
  if (Array.isArray(first.target_urls) && first.target_urls.length) ui.qpTarget.value = first.target_urls.join(", ");
  if (first.load_mode === "local_agent" || first.load_mode === "remote") state.loadMode = first.load_mode;
  if (first.engine) state.engine = first.engine;
  const atomIds = [];
  for (const st of stages) {
    const aid = st && st.extra_params && st.extra_params.atom_id;
    if (aid && !atomIds.includes(String(aid))) atomIds.push(String(aid));
  }
  if (atomIds.length) {
    if (ui.qpRecipe) ui.qpRecipe.value = "";
    state.selectedAtoms = atomIds;
  }
  renderNodeSelect();
  renderRecipeCards();
  renderAtomCards();
  updateAtomSummary();
  syncStrategyControls();
  syncJourney();
  if (ui.detailPanel && ui.detailPanel.open) void closeDialogSmooth(ui.detailPanel);
  setView("compose");
  setFeedback(ui.composeStatus, "已复用「" + (exp.name || exp.experiment_id) + "」的配置，核对后可重新生成草稿。", "ok");
  showToast("已带入实验配置到编排台", "ok");
}

function wireComposeEvents() {
  initComposeUi();
  ui.composeNodeCards.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-pick-node]") : null;
    if (btn) selectNode(btn.getAttribute("data-pick-node"), { stayInView: true });
  });
  ui.qpNode.addEventListener("change", () => {
    if (!ui.qpNode.value) {
      state.selectedNode = "";
      resetFlowForChoiceChange();
      renderComposeNodeCards();
      syncJourney();
    } else {
      selectNode(ui.qpNode.value, { stayInView: true });
    }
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
    renderAtomCategories();
    renderAtomCards();
  });
  ui.atomCardsGrid.addEventListener("change", (ev) => {
    const cb = ev.target;
    if (!cb || !cb.classList || !cb.classList.contains("atom-checkbox")) return;
    const set = getSelectedAtomSet();
    if (cb.checked) set.add(cb.value);
    else set.delete(cb.value);
    state.selectedAtoms = Array.from(set);
    if (ui.qpRecipe) ui.qpRecipe.value = "";
    resetFlowForChoiceChange();
    updateAtomSummary();
    renderRecipeCards();
    syncJourney();
  });
  ui.btnAtomsSelectCat.addEventListener("click", () => {
    const atoms = catalogCache.atoms || [];
    const target = state.atomCategory === "all" ? atoms : atoms.filter((a) => a.category === state.atomCategory);
    const set = getSelectedAtomSet();
    target.forEach((a) => set.add(a.atom_id));
    state.selectedAtoms = Array.from(set);
    if (ui.qpRecipe) ui.qpRecipe.value = "";
    resetFlowForChoiceChange();
    updateAtomSummary();
    renderRecipeCards();
    renderAtomCards();
    syncJourney();
  });
  ui.btnAtomsClear.addEventListener("click", () => {
    state.selectedAtoms = [];
    if (ui.qpRecipe) ui.qpRecipe.value = "";
    resetFlowForChoiceChange();
    updateAtomSummary();
    renderRecipeCards();
    renderAtomCards();
    syncJourney();
  });
  ui.loadModeGroup.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "load_mode") {
      state.loadMode = ev.target.value;
      resetFlowForChoiceChange();
      syncStrategyControls();
      syncJourney();
    }
  });
  ui.engineGroup.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "engine_choice") {
      state.engine = ev.target.value;
      resetFlowForChoiceChange();
      syncStrategyControls();
      syncJourney();
    }
  });
  ui.probeChips.addEventListener("click", (ev) => {
    const mBtn = ev.target instanceof Element ? ev.target.closest("[data-probe-model]") : null;
    if (mBtn) {
      ui.qpModel.value = mBtn.getAttribute("data-probe-model") || "";
      renderProbeChips();
      resetFlowForChoiceChange();
      syncJourney();
      return;
    }
    const uBtn = ev.target instanceof Element ? ev.target.closest("[data-probe-url]") : null;
    if (uBtn) {
      const url = uBtn.getAttribute("data-probe-url") || "";
      const list = parseTargetUrls(ui.qpTarget.value);
      const next = list.includes(url) ? list.filter((x) => x !== url) : list.concat([url]);
      ui.qpTarget.value = next.join(", ");
      renderProbeChips();
      resetFlowForChoiceChange();
      syncJourney();
    }
  });
  ui.qpModel.addEventListener("input", () => { state.serverBlueprint = null; renderExecutionBlueprint(); });
  ui.qpTarget.addEventListener("input", () => { state.serverBlueprint = null; renderExecutionBlueprint(); });
  ui.qpTarget.addEventListener("blur", () => {
    const urls = parseTargetUrls(ui.qpTarget.value);
    const bad = invalidTargetUrl(urls);
    ui.qpTarget.setAttribute("aria-invalid", bad ? "true" : "false");
    if (bad) setFeedback(ui.composeStatus, "推理服务端点格式不正确：" + bad, "error");
  });
  ui.btnProbeModels.addEventListener("click", () => { void handleProbeModelsClick(); });
  ui.btnDryRunCompose.addEventListener("click", () => { void handleDryRunCompose(); });
  ui.composeForm.addEventListener("submit", (ev) => { void handleComposeSubmit(ev); });
  ui.btnDraftConfirm.addEventListener("click", () => {
    if (state.lastDraftId) void runActionTrigger(ui.btnDraftConfirm, "confirm", state.lastDraftId);
  });
  ui.btnDraftDetail.addEventListener("click", () => {
    if (state.lastDraftId) void loadExperimentDetail(state.lastDraftId);
  });
  ui.btnDraftReview.addEventListener("click", () => {
    state.filter = "draft";
    state.query = "";
    state.visibleLimit = PAGE_SIZE;
    ui.expSearch.value = "";
    renderLedger();
    setView("runs");
  });
  ui.journeyStepEls.forEach((stepEl) => {
    stepEl.addEventListener("click", () => {
      const k = stepEl.getAttribute("data-journey-step");
      if (k === "node") scrollToElement($("compose-section-node"));
      else if (k === "scenario") scrollToElement($("compose-section-scenario"));
      else if (k === "strategy") scrollToElement($("compose-section-strategy"));
      else if (k === "draft") { ui.btnQuickPlan.focus(); }
      else if (k === "confirm") {
        if (state.lastDraftId && !ui.draftCallout.hidden) ui.btnDraftConfirm.focus();
        else { state.filter = "draft"; renderLedger(); setView("runs"); }
      }
    });
  });
}
