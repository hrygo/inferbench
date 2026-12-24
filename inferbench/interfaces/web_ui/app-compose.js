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
const INTENSITY_SCALES = { quick: 0.5, standard: 1.0, heavy: 2.0 };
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
  ui.qpEngine = $("qp-engine");
  ui.intensityGroup = $("intensity-group");
  ui.soakDurationBar = $("soak-duration-bar");
  ui.soakDurationChips = $("soak-duration-chips");
  ui.policyDisclosure = $("policy-disclosure");
  ui.policySummaryChip = $("policy-summary-chip");
  ui.failurePolicyGroup = $("failure-policy-group");
  ui.polStageRetries = $("pol-stage-retries");
  ui.polReqRetries = $("pol-req-retries");
  ui.polCbThresh = $("pol-cb-thresh");
  ui.polWarmup = $("pol-warmup");
  ui.polHbmAbort = $("pol-hbm-abort");
  ui.polWorkers = $("pol-workers");
  ui.criteriaDisclosure = $("criteria-disclosure");
  ui.criteriaSummaryChip = $("criteria-summary-chip");
  ui.criteriaPresetChips = $("criteria-preset-chips");
  ui.criteriaMore = $("criteria-more");
  ui.criteriaFieldsWrap = $("criteria-fields-wrap");
  ui.criteriaIgnoreHint = $("criteria-ignore-hint");
  ui.btnCriteriaReset = $("btn-criteria-reset");
  ui.critIgnore = $("crit-ignore");
  ui.critHbmLimit = $("crit-hbm-limit");
  ui.critRamLimit = $("crit-ram-limit");
  ui.critTpotLimit = $("crit-tpot-limit");
  ui.critTtftLimit = $("crit-ttft-limit");
  ui.critMinTps = $("crit-min-tps");
  ui.critErrorMax = $("crit-error-max");
  ui.critRetractedMax = $("crit-retracted-max");
  ui.critTtft120Max = $("crit-ttft120-max");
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
  ui.blueprintPolicyChip = $("blueprint-policy-chip");
  ui.atomOverridePanel = $("atom-override-panel");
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
  const map = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, cleanCatalogTitle(a.title || a.atom_id)]));
  const labels = ids.map((id) => map.get(id) || id);
  const pillsHtml = typeof renderArrayChips === "function"
    ? renderArrayChips(labels, { maxVisible: 6, chipClass: "recipe-atom-pill", wrapClass: "card-chip-list card-chip-list--inline" })
    : labels.map((lbl) => '<span class="recipe-atom-pill" title="' + esc(lbl) + '">' + esc(lbl) + '</span>').join("");
  ui.recipeAtomsPreview.hidden = false;
  ui.recipeAtomsPreview.innerHTML =
    '<span class="bar-label">已包含</span>' +
    pillsHtml +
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
  const renderCard = (a) => {
    const stageCount = Array.isArray(a.stage_templates) ? a.stage_templates.length : 1;
    const pref = Array.isArray(a.preferred_engines) && a.preferred_engines.length ? a.preferred_engines[0] : (a.fallback_engine || "httpx");
    const metrics = Array.isArray(a.primary_metrics) ? a.primary_metrics.slice(0, 2) : [];
    return '<label class="atom-card" title="' + esc(a.purpose || "") + '">' +
      '<input class="atom-checkbox" type="checkbox" name="atom_ids" value="' + esc(a.atom_id) + '"' + (selected.has(a.atom_id) ? " checked" : "") + ' />' +
      '<span class="atom-body">' +
        '<span class="atom-title">' + esc(cleanCatalogTitle(a.title || a.atom_id)) + '</span>' +
        '<span class="atom-purpose">' + esc(a.purpose || "") + '</span>' +
        '<span class="atom-meta-row"><span class="meta-chip">' + stageCount + ' 阶段</span><span class="meta-chip meta-chip--accent">' + esc(pref) + '</span>' +
        metrics.map((m) => '<span class="meta-chip">' + esc(m) + '</span>').join("") + '</span>' +
      '</span></label>';
  };
  const searching = Boolean(atomSearchQuery.trim());
  if (searching || filtered.length <= 8) {
    ui.atomCardsGrid.innerHTML = filtered.map(renderCard).join("");
    return;
  }
  const head = filtered.slice(0, 8);
  const rest = filtered.slice(8);
  ui.atomCardsGrid.innerHTML =
    head.map(renderCard).join("") +
    '<details class="ui-disclosure-more atom-more-disclosure"><summary>展开其余 ' + esc(rest.length) + ' 项原子实验</summary>' +
      '<div class="atom-grid">' + rest.map(renderCard).join("") + '</div>' +
    '</details>';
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

const DEFAULT_EXECUTION_POLICY = {
  failure_policy: "fail_fast",
  max_stage_retries: 2,
  transient_retry_max: 2,
  circuit_breaker_threshold: 15,
  warmup_requests: 2,
  hbm_abort_pct: 95,
  worker_processes: 1
};

function parseBoundedInt(el, defVal, minVal, maxVal) {
  if (!el) return defVal;
  const raw = String(el.value ?? "").trim();
  if (raw === "") return defVal;
  const num = Number(raw);
  if (!Number.isFinite(num)) return defVal;
  return Math.max(minVal, Math.min(maxVal, Math.round(num)));
}

function applyExecutionPolicyInputs(pol) {
  const src = Object.assign({}, DEFAULT_EXECUTION_POLICY, pol && typeof pol === "object" ? pol : {});
  if (ui.failurePolicyGroup) {
    const fp = src.failure_policy === "continue_on_failure" ? "continue_on_failure" : "fail_fast";
    ui.failurePolicyGroup.querySelectorAll('input[name="failure_policy"]').forEach((r) => { r.checked = r.value === fp; });
  }
  if (ui.polStageRetries) ui.polStageRetries.value = src.max_stage_retries ?? DEFAULT_EXECUTION_POLICY.max_stage_retries;
  if (ui.polReqRetries) ui.polReqRetries.value = src.transient_retry_max ?? DEFAULT_EXECUTION_POLICY.transient_retry_max;
  if (ui.polCbThresh) ui.polCbThresh.value = src.circuit_breaker_threshold ?? DEFAULT_EXECUTION_POLICY.circuit_breaker_threshold;
  if (ui.polWarmup) ui.polWarmup.value = src.warmup_requests ?? DEFAULT_EXECUTION_POLICY.warmup_requests;
  if (ui.polHbmAbort) ui.polHbmAbort.value = src.hbm_abort_pct ?? DEFAULT_EXECUTION_POLICY.hbm_abort_pct;
  if (ui.polWorkers) {
    const w = String(src.worker_processes ?? DEFAULT_EXECUTION_POLICY.worker_processes);
    ui.polWorkers.value = Array.from(ui.polWorkers.options).some((o) => o.value === w) ? w : String(DEFAULT_EXECUTION_POLICY.worker_processes);
  }
}

function readExecutionPolicy() {
  const checkedFp = ui.failurePolicyGroup ? ui.failurePolicyGroup.querySelector('input[name="failure_policy"]:checked') : null;
  const pol = {
    failure_policy: checkedFp ? checkedFp.value : DEFAULT_EXECUTION_POLICY.failure_policy,
    max_stage_retries: parseBoundedInt(ui.polStageRetries, DEFAULT_EXECUTION_POLICY.max_stage_retries, 0, 5),
    transient_retry_max: parseBoundedInt(ui.polReqRetries, DEFAULT_EXECUTION_POLICY.transient_retry_max, 0, 5),
    circuit_breaker_threshold: parseBoundedInt(ui.polCbThresh, DEFAULT_EXECUTION_POLICY.circuit_breaker_threshold, 3, 100),
    warmup_requests: parseBoundedInt(ui.polWarmup, DEFAULT_EXECUTION_POLICY.warmup_requests, 0, 16),
    hbm_abort_pct: parseBoundedInt(ui.polHbmAbort, DEFAULT_EXECUTION_POLICY.hbm_abort_pct, 70, 99),
    worker_processes: parseBoundedInt(ui.polWorkers, DEFAULT_EXECUTION_POLICY.worker_processes, 1, 8)
  };
  const soakOv = state.atomOverrides && state.atomOverrides.soak_endurance_stability;
  if (soakOv && soakOv.extra_params && soakOv.extra_params.duration_sec) {
    pol.soak_duration_sec = Number(soakOv.extra_params.duration_sec);
  }
  if (ui.critIgnore && ui.critIgnore.checked) {
    pol.ignore_acceptance_criteria = true;
  }
  return pol;
}

const DEFAULT_STANDARD_CRITERIA = {
  error_count_max: 0,
  retracted_delta_max: 0,
  ttft_gt_120s_max: 0,
  hbm_peak_pct_limit: 92,
  ram_peak_pct_limit: 85,
  tpot_p95_ms_limit: 45,
  ttft_p95_ms_limit: null,
  min_agg_output_tps: null
};

function getStandardCriteria() {
  const srv = catalogCache && catalogCache.standard_acceptance_criteria;
  return Object.assign({}, DEFAULT_STANDARD_CRITERIA, srv && typeof srv === "object" ? srv : {});
}

function applyCriteriaInputs(values) {
  const std = getStandardCriteria();
  const src = Object.assign({}, std, values && typeof values === "object" ? values : {});
  if (ui.critHbmLimit) ui.critHbmLimit.value = src.hbm_peak_pct_limit ?? std.hbm_peak_pct_limit;
  if (ui.critRamLimit) ui.critRamLimit.value = src.ram_peak_pct_limit ?? std.ram_peak_pct_limit;
  if (ui.critTpotLimit) ui.critTpotLimit.value = src.tpot_p95_ms_limit ?? std.tpot_p95_ms_limit;
  if (ui.critTtftLimit) ui.critTtftLimit.value = src.ttft_p95_ms_limit !== null && src.ttft_p95_ms_limit !== undefined ? src.ttft_p95_ms_limit : "";
  if (ui.critMinTps) ui.critMinTps.value = src.min_agg_output_tps !== null && src.min_agg_output_tps !== undefined ? src.min_agg_output_tps : "";
  if (ui.critErrorMax) ui.critErrorMax.value = src.error_count_max ?? std.error_count_max;
  if (ui.critRetractedMax) ui.critRetractedMax.value = src.retracted_delta_max ?? std.retracted_delta_max;
  if (ui.critTtft120Max) ui.critTtft120Max.value = src.ttft_gt_120s_max ?? std.ttft_gt_120s_max;
}

function readAcceptanceCriteriaOverrides() {
  const std = getStandardCriteria();
  const out = {};
  const pairs = [
    ["hbm_peak_pct_limit", ui.critHbmLimit, false],
    ["ram_peak_pct_limit", ui.critRamLimit, false],
    ["tpot_p95_ms_limit", ui.critTpotLimit, false],
    ["ttft_p95_ms_limit", ui.critTtftLimit, true],
    ["min_agg_output_tps", ui.critMinTps, true],
    ["error_count_max", ui.critErrorMax, false],
    ["retracted_delta_max", ui.critRetractedMax, false],
    ["ttft_gt_120s_max", ui.critTtft120Max, false]
  ];
  for (const [key, el, optional] of pairs) {
    if (!el) continue;
    const raw = String(el.value ?? "").trim();
    if (raw === "") {
      continue;
    }
    const num = Number(raw);
    if (!Number.isFinite(num)) continue;
    if (optional || num !== Number(std[key])) {
      out[key] = num;
    }
  }
  return out;
}

const CRITERIA_PRESETS = {
  standard: {},
  relaxed: {
    hbm_peak_pct_limit: 96,
    ram_peak_pct_limit: 90,
    tpot_p95_ms_limit: 60,
    error_count_max: 1,
    retracted_delta_max: 1,
    ttft_gt_120s_max: 1
  },
  strict: {
    hbm_peak_pct_limit: 85,
    ram_peak_pct_limit: 80,
    tpot_p95_ms_limit: 35,
    ttft_p95_ms_limit: 2000,
    error_count_max: 0,
    retracted_delta_max: 0,
    ttft_gt_120s_max: 0
  }
};
const CRITERIA_SECONDARY_KEYS = new Set(["ram_peak_pct_limit", "ttft_p95_ms_limit", "min_agg_output_tps", "retracted_delta_max", "ttft_gt_120s_max"]);
const CRITERIA_SHORT_LABELS = {
  hbm_peak_pct_limit: "HBM≤",
  ram_peak_pct_limit: "RAM≤",
  tpot_p95_ms_limit: "TPOT≤",
  ttft_p95_ms_limit: "TTFT≤",
  min_agg_output_tps: "TPS≥",
  error_count_max: "错误≤",
  retracted_delta_max: "回退≤",
  ttft_gt_120s_max: "超时≤"
};

function matchesCriteriaPreset(overrides, presetName) {
  const std = getStandardCriteria();
  const target = Object.assign({}, std, CRITERIA_PRESETS[presetName] || {});
  const cur = Object.assign({}, std, overrides || {});
  return Object.keys(DEFAULT_STANDARD_CRITERIA).every((k) => {
    const a = cur[k] === undefined || cur[k] === "" ? null : cur[k];
    const b = target[k] === undefined || target[k] === "" ? null : target[k];
    return a === b || (a !== null && b !== null && Number(a) === Number(b));
  });
}

function syncCriteriaUi() {
  const ov = readAcceptanceCriteriaOverrides();
  const keys = Object.keys(ov);
  const count = keys.length;
  let activePreset = "";
  for (const name of ["standard", "relaxed", "strict"]) {
    if (matchesCriteriaPreset(ov, name)) { activePreset = name; break; }
  }
  if (ui.criteriaPresetChips) {
    ui.criteriaPresetChips.querySelectorAll("[data-criteria-preset]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-criteria-preset") === activePreset ? "true" : "false");
    });
  }
  const ignoreChecked = Boolean(ui.critIgnore && ui.critIgnore.checked);
  if (ui.btnCriteriaReset) ui.btnCriteriaReset.hidden = count === 0 && !ignoreChecked;
  if (ui.criteriaFieldsWrap) ui.criteriaFieldsWrap.classList.toggle("is-ignored", ignoreChecked);
  if (ui.criteriaIgnoreHint) ui.criteriaIgnoreHint.hidden = !ignoreChecked;
  if (ui.criteriaSummaryChip) {
    let label = "标准";
    if (count === 0) label = "标准";
    else if (activePreset === "relaxed") label = "宽松压测";
    else if (activePreset === "strict") label = "严格上线";
    else if (count <= 2) label = keys.map((k) => (CRITERIA_SHORT_LABELS[k] || k) + ov[k]).join(" · ");
    else label = "已调 " + count + " 项";
    ui.criteriaSummaryChip.textContent = ignoreChecked ? (count === 0 ? "已忽略" : (label + " · 已忽略")) : label;
    ui.criteriaSummaryChip.classList.toggle("policy-badge--warn", ignoreChecked);
    ui.criteriaSummaryChip.classList.toggle("policy-badge--accent", !ignoreChecked && count > 0);
  }
  syncJourneyStrategyNote();
}

function syncJourneyStrategyNote() {
  if (!ui.journeyStrategyNote) return;
  const critLabel = ui.criteriaSummaryChip ? (ui.criteriaSummaryChip.textContent || "").trim() : "标准";
  const engineLabel = state.engine === "auto" ? "自动" : state.engine;
  const modeLabel = state.loadMode === "local_agent" ? "本地" : "远端";
  ui.journeyStrategyNote.textContent = (critLabel || "标准") + " · " + engineLabel + " · " + modeLabel;
}

function hasSoakAtomSelected() {
  return getCheckedAtomIds().includes("soak_endurance_stability");
}

function syncPolicyUi() {
  syncCriteriaUi();
  const hasSoak = hasSoakAtomSelected();
  if (ui.soakDurationBar) ui.soakDurationBar.hidden = !hasSoak;
  const soakOv = state.atomOverrides.soak_endurance_stability || {};
  const activeDur = Number((soakOv.extra_params && soakOv.extra_params.duration_sec) || (ui.qpRecipe && ui.qpRecipe.value === "soak_24h_unattended" ? 86400 : 300));
  if (ui.soakDurationChips) {
    ui.soakDurationChips.querySelectorAll("[data-soak-dur]").forEach((btn) => {
      btn.setAttribute("aria-pressed", Number(btn.getAttribute("data-soak-dur")) === activeDur ? "true" : "false");
    });
  }
  const pol = readExecutionPolicy();
  const polDiffs = [];
  if (pol.failure_policy === "continue_on_failure") polDiffs.push("跳过失败继续");
  if (pol.max_stage_retries !== DEFAULT_EXECUTION_POLICY.max_stage_retries) polDiffs.push("阶段重试 " + pol.max_stage_retries + " 次");
  if (pol.transient_retry_max !== DEFAULT_EXECUTION_POLICY.transient_retry_max) polDiffs.push("瞬态重试 " + pol.transient_retry_max + " 次");
  if (pol.circuit_breaker_threshold !== DEFAULT_EXECUTION_POLICY.circuit_breaker_threshold) polDiffs.push("熔断阈值 " + pol.circuit_breaker_threshold);
  if (pol.warmup_requests !== DEFAULT_EXECUTION_POLICY.warmup_requests) polDiffs.push("预热 " + pol.warmup_requests);
  if (pol.hbm_abort_pct !== DEFAULT_EXECUTION_POLICY.hbm_abort_pct) polDiffs.push("HBM 熔断 " + pol.hbm_abort_pct + "%");
  if (pol.worker_processes > DEFAULT_EXECUTION_POLICY.worker_processes) polDiffs.push(pol.worker_processes + " 进程");
  const hasCustomPolicy = polDiffs.length > 0;
  if (ui.policySummaryChip) {
    const bits = [];
    if (hasSoak && activeDur >= 3600) bits.push(Math.round(activeDur / 3600) + "h 浸泡");
    if (polDiffs.length) bits.push(...polDiffs.slice(0, 2));
    if (polDiffs.length > 2) bits.push("+" + (polDiffs.length - 2) + " 项");
    ui.policySummaryChip.textContent = bits.length ? bits.join(" · ") : "默认保护";
    ui.policySummaryChip.classList.toggle("policy-badge--warn", pol.failure_policy === "continue_on_failure");
    ui.policySummaryChip.classList.toggle("policy-badge--accent", pol.failure_policy !== "continue_on_failure" && (hasCustomPolicy || (hasSoak && activeDur >= 3600)));
  }
  const critOvCount = Object.keys(readAcceptanceCriteriaOverrides()).length;
  const ignoreCrit = Boolean(ui.critIgnore && ui.critIgnore.checked);
  if (ui.blueprintPolicyChip) {
    const show = hasSoak || hasCustomPolicy || critOvCount > 0 || ignoreCrit;
    ui.blueprintPolicyChip.hidden = !show;
    if (show) {
      const parts = [];
      if (hasSoak) {
        parts.push("无人值守保护 · " + (SOAK_DUR_LABELS[activeDur] || formatDuration(activeDur)));
      }
      if (polDiffs.length) parts.push(polDiffs.slice(0, 3).join(" · "));
      if (critOvCount > 0) parts.push("自定义验收 " + critOvCount + " 项");
      if (ignoreCrit) parts.push("已忽略验收（不中断）");
      const isWarn = ignoreCrit || (!hasSoak && pol.failure_policy === "continue_on_failure");
      ui.blueprintPolicyChip.classList.toggle("blueprint-policy-chip--warn", isWarn);
      ui.blueprintPolicyChip.innerHTML = iconSvg(isWarn ? "ic-alert" : "ic-shield-check", "ui-icon--xs") + '<span>' + esc(parts.join(" · ")) + '</span>';
    }
  }
}

function renderAtomOverridePanel() {
  if (!ui.atomOverridePanel) return;
  if (!editingOverrideAtomId) { ui.atomOverridePanel.hidden = true; return; }
  const atom = (catalogCache.atoms || []).find((a) => a.atom_id === editingOverrideAtomId);
  if (!atom) { editingOverrideAtomId = null; ui.atomOverridePanel.hidden = true; return; }
  const tmpl = (atom.stage_templates && atom.stage_templates[0]) || {};
  const tmplEx = tmpl.extra_params || {};
  const ov = state.atomOverrides[editingOverrideAtomId] || {};
  const ex = ov.extra_params || {};
  const isSoak = atom.atom_id === "soak_endurance_stability";
  const isKvEvict = atom.atom_id === "kv_cache_eviction_thrash";
  const isCodingMulti = atom.atom_id === "coding_multiturn_session";
  const recipeDefaultDur = (isSoak && ui.qpRecipe && ui.qpRecipe.value === "soak_24h_unattended") ? 86400 : 0;
  const defDur = Number(ex.duration_sec || recipeDefaultDur || tmplEx.duration_sec || (isSoak ? 300 : 0));
  const defRate = ex.request_rate !== undefined ? ex.request_rate : (tmplEx.request_rate !== undefined ? tmplEx.request_rate : "");
  const defPoolCount = Number(ex.pool_count ?? tmplEx.pool_count ?? 3);
  const defPrefixRatio = Number(ex.shared_prefix_ratio ?? tmplEx.shared_prefix_ratio ?? (isCodingMulti ? 0.65 : 0.80));
  const defPrefixMode = String(ex.session_prefix_mode ?? tmplEx.session_prefix_mode ?? "shared_root");
  const defSysTokens = Number(ex.shared_system_tokens ?? tmplEx.shared_system_tokens ?? 0);
  const defTurns = Number(ex.turns_per_user ?? tmplEx.turns_per_user ?? 4);
  const extraFields = isSoak
    ? '<label><span>时长 (秒)</span><input id="ov-dur" type="number" min="60" max="86400" value="' + esc(defDur || 300) + '" /></label>'
    : isKvEvict
      ? '<label><span>独立前缀池数</span><input id="ov-pool-count" type="number" min="2" max="64" value="' + esc(defPoolCount) + '" /></label>' +
        '<label><span>前缀复用比例</span><input id="ov-prefix-ratio" type="number" min="0.30" max="0.95" step="0.05" value="' + esc(defPrefixRatio) + '" /></label>'
      : isCodingMulti
        ? '<label><span>前缀隔离模式</span><select id="ov-prefix-mode">' +
            '<option value="shared_root"' + (defPrefixMode !== "per_session" ? " selected" : "") + '>共享仓库根前缀 (shared_root)</option>' +
            '<option value="per_session"' + (defPrefixMode === "per_session" ? " selected" : "") + '>每会话独立长前缀 (per_session)</option>' +
          '</select></label>' +
          '<label><span>前缀复用比例</span><input id="ov-prefix-ratio" type="number" min="0.10" max="0.95" step="0.05" value="' + esc(defPrefixRatio) + '" /></label>' +
          '<label><span>公共系统前缀 Tokens</span><input id="ov-sys-tokens" type="number" min="0" max="32768" step="256" value="' + esc(defSysTokens) + '" /></label>' +
          '<label><span>单会话轮数</span><input id="ov-turns" type="number" min="1" max="50" value="' + esc(defTurns) + '" /></label>'
        : '<div></div>';
  ui.atomOverridePanel.hidden = false;
  ui.atomOverridePanel.innerHTML =
    '<div class="override-head"><strong>' + iconSvg("ic-tune", "ui-icon--xs") + ' 调参：' + esc(cleanCatalogTitle(atom.title || atom.atom_id)) + '</strong>' +
    '<button class="dialog-close-btn" type="button" id="btn-ov-close" aria-label="关闭调参">' + iconSvg("ic-close", "ui-icon--xs") + '</button></div>' +
    '<div class="override-grid">' +
      '<label><span>并发</span><input id="ov-conc" type="number" min="1" max="512" value="' + esc(ov.concurrency ?? tmpl.concurrency ?? 4) + '" /></label>' +
      '<label><span>请求数</span><input id="ov-reqs" type="number" min="1" max="50000" value="' + esc(ov.num_requests ?? tmpl.num_requests ?? 8) + '" /></label>' +
      '<label><span>Prompt Tokens</span><input id="ov-ptok" type="number" min="0" max="262144" value="' + esc(ov.prompt_tokens ?? tmpl.prompt_tokens ?? 1024) + '" /></label>' +
      '<label><span>Max Tokens</span><input id="ov-mtok" type="number" min="0" max="32768" value="' + esc(ov.max_tokens ?? tmpl.max_tokens ?? 256) + '" /></label>' +
      '<label><span>到达率 RPS</span><input id="ov-rate" type="number" min="0" step="0.1" placeholder="闭环" value="' + esc(defRate) + '" /></label>' +
      extraFields +
    '</div>' +
    '<div class="override-actions"><button class="btn btn--ghost btn--small" type="button" id="btn-ov-reset">恢复默认</button>' +
    '<button class="btn btn--primary btn--small" type="button" id="btn-ov-apply">应用</button></div>';
  $("btn-ov-close").addEventListener("click", () => { editingOverrideAtomId = null; renderAtomOverridePanel(); });
  $("btn-ov-reset").addEventListener("click", () => { delete state.atomOverrides[editingOverrideAtomId]; editingOverrideAtomId = null; resetFlowForChoiceChange(); renderAtomOverridePanel(); syncPolicyUi(); renderExecutionBlueprint(); });
  $("btn-ov-apply").addEventListener("click", () => {
    const next = {
      concurrency: Math.max(1, Number($("ov-conc").value) || 1),
      num_requests: Math.max(1, Number($("ov-reqs").value) || 1),
      prompt_tokens: Math.max(0, Number($("ov-ptok").value) || 0),
      max_tokens: Math.max(0, Number($("ov-mtok").value) || 0),
      extra_params: {}
    };
    const rVal = $("ov-rate").value.trim();
    if (rVal && Number(rVal) > 0) next.extra_params.request_rate = Number(rVal);
    const dEl = $("ov-dur");
    if (dEl && Number(dEl.value) >= 60) next.extra_params.duration_sec = Math.min(86400, Number(dEl.value));
    const pEl = $("ov-pool-count");
    if (pEl && Number.isFinite(Number(pEl.value))) next.extra_params.pool_count = Math.max(2, Math.min(64, Math.round(Number(pEl.value))));
    const prEl = $("ov-prefix-ratio");
    if (prEl && Number.isFinite(Number(prEl.value))) {
      const minRatio = isKvEvict ? 0.3 : 0.1;
      next.extra_params.shared_prefix_ratio = Math.round(Math.max(minRatio, Math.min(0.95, Number(prEl.value))) * 100) / 100;
    }
    const pmEl = $("ov-prefix-mode");
    if (pmEl && (pmEl.value === "per_session" || pmEl.value === "shared_root")) next.extra_params.session_prefix_mode = pmEl.value;
    const sysEl = $("ov-sys-tokens");
    if (sysEl && Number.isFinite(Number(sysEl.value)) && Number(sysEl.value) >= 0) {
      next.extra_params.shared_system_tokens = Math.max(0, Math.min(32768, Math.round(Number(sysEl.value))));
    }
    const tEl = $("ov-turns");
    if (tEl && Number(tEl.value) >= 1) next.extra_params.turns_per_user = Math.max(1, Math.min(50, Math.round(Number(tEl.value))));
    state.atomOverrides[editingOverrideAtomId] = next;
    editingOverrideAtomId = null;
    resetFlowForChoiceChange();
    renderAtomOverridePanel();
    syncPolicyUi();
    renderExecutionBlueprint();
    showToast("已更新单原子参数", "ok");
  });
}

function renderBlueprintList(stages, node, editable) {
  const seenAtom = new Set();
  const renderItem = (st, idx) => {
    const rawUrls = Array.isArray(st.target_urls) && st.target_urls.length ? st.target_urls : [derivePreviewEndpoint(node)];
    const urlInfo = typeof formatBoundedList === "function"
      ? formatBoundedList(rawUrls, { maxVisible: 2, sep: ", " })
      : { text: rawUrls.join(", "), fullText: rawUrls.join(", ") };
    const aid = st.atom_id || "";
    const showControls = editable && aid && !seenAtom.has(aid);
    if (aid) seenAtom.add(aid);
    const controls = showControls ? (
      '<span class="bp-item-actions">' +
        '<button type="button" data-bp-move="-1" data-bp-atom="' + esc(aid) + '" title="上移" aria-label="上移">' + iconSvg("ic-arrow-up", "ui-icon--xs") + '</button>' +
        '<button type="button" data-bp-move="1" data-bp-atom="' + esc(aid) + '" title="下移" aria-label="下移">' + iconSvg("ic-arrow-down", "ui-icon--xs") + '</button>' +
        '<button type="button" data-bp-tune="' + esc(aid) + '" title="调参" aria-label="调参">' + iconSvg("ic-tune", "ui-icon--xs") + '</button>' +
        '<button type="button" data-bp-remove="' + esc(aid) + '" title="移除" aria-label="移除">' + iconSvg("ic-close", "ui-icon--xs") + '</button>' +
      '</span>'
    ) : "";
    const tuned = aid && state.atomOverrides && state.atomOverrides[aid] ? ' <span class="bp-tuned-tag">已调参</span>' : "";
    return '<li class="bp-item"><span class="bp-seq">' + pad2(st.seq_no || idx + 1) + '</span>' +
      '<div class="bp-body"><div class="bp-title-row"><strong title="' + esc(st.stage_name || st.name || st.profile) + '">' + esc(st.stage_name || st.name || st.profile) + tuned + '</strong>' +
      '<span class="bp-head-right">' + controls + '<span class="bp-dur">' + esc(formatDuration(st.estimated_duration_sec || st.dur)) + '</span></span></div>' +
      '<div class="bp-meta">' + esc(st.engine || "httpx") + ' · ' + esc(st.profile || "") + ' · c=' + esc(st.concurrency ?? st.c) + ' n=' + esc(st.num_requests ?? st.n) + '</div>' +
      '<div class="bp-meta" title="' + esc(urlInfo.fullText) + '">' + esc(urlInfo.text) + '</div></div></li>';
  };
  if (stages.length <= 6) return stages.map(renderItem).join("");
  const head = stages.slice(0, 6);
  const rest = stages.slice(6);
  return head.map(renderItem).join("") +
    '<li class="bp-more-row"><details class="ui-disclosure-more bp-more-disclosure"><summary>展开其余 ' + esc(rest.length) + ' 个阶段（共 ' + esc(stages.length) + ' 阶段）</summary>' +
      '<ol class="blueprint-list blueprint-list--nested">' + rest.map((st, i) => renderItem(st, i + 6)).join("") + '</ol>' +
    '</details></li>';
}

function renderExecutionBlueprint() {
  if (!ui.blueprintPreview) return;
  const node = state.nodes.find((n) => String(n.node_id) === String(state.selectedNode));
  syncPolicyUi();
  if (state.serverBlueprint && Array.isArray(state.serverBlueprint.stages)) {
    const stages = state.serverBlueprint.stages;
    ui.blueprintStats.hidden = false;
    ui.bpStatStages.textContent = String(stages.length);
    ui.bpStatDuration.textContent = formatDuration(stages.reduce((s, st) => s + Number(st.estimated_duration_sec || 0), 0));
    ui.bpStatMode.textContent = state.loadMode === "local_agent" ? "本地" : "远端";
    ui.blueprintSummary.textContent = "已通过服务端校验";
    ui.blueprintWarnings.hidden = true;
    ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node, false);
    return;
  }
  const atomMap = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, a]));
  const scale = INTENSITY_SCALES[composeIntensity] || 1.0;
  const stages = [];
  let seq = 1;
  let totalSec = 0;
  for (const aid of getCheckedAtomIds()) {
    const atom = atomMap.get(aid);
    if (!atom) continue;
    const eng = resolveClientEngine(atom);
    const ov = state.atomOverrides[aid] || {};
    const tmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, estimated_duration_sec: 30 }];
    for (const tmpl of tmpls) {
      const isProbe = tmpl.profile === "env_probe";
      const c = ov.concurrency ?? (isProbe ? tmpl.concurrency : Math.max(1, Math.round(tmpl.concurrency * scale)));
      const n = ov.num_requests ?? (isProbe ? tmpl.num_requests : Math.max(1, Math.round(tmpl.num_requests * scale)));
      const ovDur = ov.extra_params && ov.extra_params.duration_sec ? Number(ov.extra_params.duration_sec) : 0;
      const defaultDur = (tmpl.profile === "soak_endurance" && ui.qpRecipe && ui.qpRecipe.value === "soak_24h_unattended") ? 86400 : tmpl.estimated_duration_sec;
      const dur = ovDur > 0 ? ovDur : Number(defaultDur || 0);
      totalSec += dur;
      stages.push({ seq_no: seq++, atom_id: aid, name: tmpl.stage_suffix || aid, profile: tmpl.profile, engine: eng, c, n, dur });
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
  const activeSvc = typeof getActiveComposeService === "function" ? getActiveComposeService() : null;
  const hasTarget = Boolean(state.selectedNode || state.selectedServiceId);
  const targetLabel = activeSvc ? ("服务: " + (activeSvc.display_name || activeSvc.service_id)) : (state.selectedServiceId ? ("服务: " + state.selectedServiceId) : (node ? node.node_id : "未选节点"));
  ui.blueprintSummary.textContent = targetLabel + " · " + (ui.qpModel.value.trim() || "未填模型");
  ui.blueprintWarnings.hidden = hasTarget;
  if (!hasTarget) ui.blueprintWarnings.textContent = "请先选择一个在线节点或逻辑服务。";
  ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node, true);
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
  const policyChecks = [
    [ui.polStageRetries, "阶段重试次数", 0, 5],
    [ui.polReqRetries, "瞬态请求重试", 0, 5],
    [ui.polCbThresh, "连续失败熔断阈值", 3, 100],
    [ui.polWarmup, "预热请求数", 0, 16],
    [ui.polHbmAbort, "HBM 红线熔断 (%)", 70, 99]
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
    [ui.critHbmLimit, "HBM 上限 (%)", 10, 100, false],
    [ui.critTpotLimit, "TPOT P95 上限 (ms)", 1, 10000, false],
    [ui.critErrorMax, "允许最大错误数", 0, 100000, false],
    [ui.critRamLimit, "RAM 上限 (%)", 10, 100, true],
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

function cloneExperimentToCompose(data) {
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
  if (first.engine) state.engine = first.engine;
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
  if (ui.policyDisclosure) ui.policyDisclosure.addEventListener("change", () => { resetFlowForChoiceChange(); syncPolicyUi(); });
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
    const tn = el.closest("[data-bp-tune]");
    if (tn) { editingOverrideAtomId = tn.getAttribute("data-bp-tune"); renderAtomOverridePanel(); return; }
    const rm = el.closest("[data-bp-remove]");
    if (rm) {
      const aid = rm.getAttribute("data-bp-remove");
      state.selectedAtoms = getCheckedAtomIds().filter((x) => x !== aid);
      delete state.atomOverrides[aid]; if (editingOverrideAtomId === aid) editingOverrideAtomId = null;
      ui.qpRecipe.value = ""; renderAtomOverridePanel(); resetFlowForChoiceChange(); updateAtomSummary(); renderRecipeCards(); renderAtomCards(); syncJourney();
    }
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
      else if (k === "strategy") scrollToElement($("compose-section-criteria") || $("compose-section-strategy"));
      else if (k === "draft") ui.btnQuickPlan.focus();
      else if (k === "confirm") { if (state.lastDraftId && !ui.draftCallout.hidden) ui.btnDraftConfirm.focus(); else { state.filter = "draft"; renderLedger(); setView("runs"); } }
    });
  });
}
