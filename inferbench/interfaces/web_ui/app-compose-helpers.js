"use strict";
// Shared composer selection, endpoint, execution-policy and blueprint-preview helpers.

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

function resolveClientEngine(atom) {
  if (!atom || atom.atom_id === "env_probe_and_liveness" || atom.atom_id === "cache_cleanup") return "httpx";
  const compat = getCompatibleEnginesForAtom(atom);
  const ov = state.atomOverrides && state.atomOverrides[atom.atom_id];
  const ovEng = ov && ov.engine ? String(ov.engine).trim().toLowerCase() : "";
  if (ovEng && compat.includes(ovEng)) return ovEng;
  if (state.engine === "httpx") return "httpx";
  return resolveAutoEngineForAtom(atom);
}

function getAvailableEnginesForMode() {
  const mode = state.loadMode || "remote";
  const avail = new Set(["httpx"]);
  if (mode === "local_agent") {
    const node = state.nodes.find((n) => String(n.node_id) === String(state.selectedNode));
    const runners = node && node.capabilities && Array.isArray(node.capabilities.external_runners) ? node.capabilities.external_runners : null;
    if (runners) {
      for (const e of runners) if (e) avail.add(String(e).trim().toLowerCase());
      return avail;
    }
  }
  for (const e of (catalogCache.control_available_engines || [])) if (e) avail.add(String(e).trim().toLowerCase());
  return avail;
}

function getCompatibleEnginesForAtom(atom) {
  if (!atom || atom.atom_id === "env_probe_and_liveness" || atom.atom_id === "cache_cleanup") return ["httpx"];
  const matrix = catalogCache.atom_engine_matrix && catalogCache.atom_engine_matrix[atom.atom_id];
  const preferred = Array.isArray(atom.preferred_engines) ? atom.preferred_engines : [];
  if (matrix && typeof matrix === "object") {
    const out = [];
    for (const e of preferred.concat(Object.keys(matrix))) {
      const k = String(e || "").trim().toLowerCase();
      if (!k || out.includes(k)) continue;
      if (matrix[k] && matrix[k].semantic_scope === "full") out.push(k);
    }
    return out.length ? out : ["httpx"];
  }
  const fallback = preferred.map((e) => String(e || "").trim().toLowerCase()).filter(Boolean);
  if (!fallback.includes("httpx")) fallback.push("httpx");
  return fallback;
}

function resolveAutoEngineForAtom(atom) {
  if (!atom || atom.atom_id === "env_probe_and_liveness") return "httpx";
  const avail = getAvailableEnginesForMode();
  for (const c of getCompatibleEnginesForAtom(atom)) {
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
  hbm_abort_pct: null,
  retracted_delta_abort_max: null,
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

function parseOptionalBoundedNumber(el, minVal, maxVal, roundInt) {
  if (!el) return null;
  const raw = String(el.value ?? "").trim();
  if (raw === "") return null;
  const num = Number(raw);
  if (!Number.isFinite(num)) return null;
  const clamped = Math.max(minVal, Math.min(maxVal, roundInt ? Math.round(num) : num));
  return roundInt ? clamped : Math.round(clamped * 10) / 10;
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
  if (ui.polHbmAbort) {
    const hbm = src.hbm_abort_pct;
    ui.polHbmAbort.value = hbm !== null && hbm !== undefined && Number(hbm) > 0 ? hbm : "";
  }
  if (ui.polRetractedAbort) {
    const ret = src.retracted_delta_abort_max !== undefined ? src.retracted_delta_abort_max : src.retracted_abort_delta;
    ui.polRetractedAbort.value = ret !== null && ret !== undefined && String(ret).trim() !== "" ? ret : "";
  }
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
    worker_processes: parseBoundedInt(ui.polWorkers, DEFAULT_EXECUTION_POLICY.worker_processes, 1, 8)
  };
  const hbmAbort = parseOptionalBoundedNumber(ui.polHbmAbort, 70, 99.9, false);
  if (hbmAbort !== null) pol.hbm_abort_pct = hbmAbort;
  const retractedAbort = parseOptionalBoundedNumber(ui.polRetractedAbort, 0, 100000, true);
  if (retractedAbort !== null) pol.retracted_delta_abort_max = retractedAbort;
  const soakOv = state.atomOverrides && state.atomOverrides.soak_endurance_stability;
  if (soakOv && soakOv.extra_params && soakOv.extra_params.duration_sec) {
    pol.soak_duration_sec = Number(soakOv.extra_params.duration_sec);
  }
  if (ui.critIgnore && ui.critIgnore.checked) {
    pol.ignore_acceptance_criteria = true;
  }
  const ccMode = ui.polCacheCleanupMode ? String(ui.polCacheCleanupMode.value || "off") : "off";
  const ccFailure = ui.polCacheCleanupFailure ? String(ui.polCacheCleanupFailure.value || "warn_and_continue") : "warn_and_continue";
  const ccVerify = ui.polCacheCleanupVerify ? Boolean(ui.polCacheCleanupVerify.checked) : true;
  const ccCooldown = parseBoundedInt(ui.polCacheCleanupCooldown, 0, 0, 120);
  if (ccMode !== "off" || ccCooldown > 0 || ccFailure !== "warn_and_continue" || !ccVerify) {
    pol.cache_cleanup_mode = ccMode;
    pol.cache_cleanup_on_failure = ccFailure;
    pol.cache_cleanup_verify_metrics = ccVerify;
    pol.cache_cleanup_cooldown_sec = ccCooldown;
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
  hbm_peak_pct_limit: "HBM动态≤",
  ram_peak_pct_limit: "RAM动态≤",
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

const SWEEPABLE_SINGLE_STREAM_ATOMS = new Set([
  "baseline_smoke",
  "goodput_concurrency_sweep",
  "context_length_ladder",
  "prefix_cold_warm_pair",
  "reasoning_cot_asymmetric",
  "coding_multiturn_session",
  "coding_branching_tree",
  "spec_decode_code_edit"
]);
const PURE_CONCURRENCY_LADDER_ATOMS = new Set(["goodput_concurrency_sweep", "spec_decode_code_edit"]);
const ORTHOGONAL_MULTI_TEMPLATE_ATOMS = new Set(["prefix_cold_warm_pair", "context_length_ladder"]);

function parseConcurrencyStepsInput(raw) {
  const seen = new Set();
  const out = [];
  for (const part of String(raw || "").split(/[\s,，]+/)) {
    const n = Number(part.trim());
    if (!Number.isFinite(n) || n <= 0) continue;
    const v = Math.max(1, Math.round(n));
    if (!seen.has(v)) { seen.add(v); out.push(v); }
  }
  return out;
}

function scaledStepRequestsClient(tmpl, c) {
  const baseReqs = Number(tmpl.num_requests || 1);
  const baseConc = Number(tmpl.concurrency || 1);
  const minReqs = Number(tmpl.min_requests || 1);
  if (c === 1 && baseConc > 1) {
    const turns = Number((tmpl.extra_params && tmpl.extra_params.turns_per_user) || 0);
    const target = turns > 0 ? Math.max(4, turns * 2) : 4;
    return Math.max(minReqs, Math.min(baseReqs, target));
  }
  return Math.max(baseReqs, c * 2);
}

function resolveClonedComposeIntensity(data, nonProbe) {
  const plan = data && data.plan;
  const metaInt = plan && plan.metadata && plan.metadata.intensity;
  if (metaInt && Object.prototype.hasOwnProperty.call(INTENSITY_SCALES, metaInt)) return metaInt;
  const notesMatch = plan && typeof plan.notes === "string" && plan.notes.match(/\bintensity=([a-z_]+)\b/);
  if (notesMatch && Object.prototype.hasOwnProperty.call(INTENSITY_SCALES, notesMatch[1])) return notesMatch[1];
  if (
    nonProbe.length > 0 &&
    nonProbe.every((s) => Number(s.concurrency) === 1 && s.extra_params && s.extra_params.single_stream === true)
  ) {
    return "single_stream";
  }
  return "standard";
}

function syncJourneyStrategyNote() {
  if (!ui.journeyStrategyNote) return;
  const critLabel = ui.criteriaSummaryChip ? (ui.criteriaSummaryChip.textContent || "").trim() : "标准";
  const engineLabel = state.engine === "httpx" ? "统一 httpx" : "按原子最佳";
  const modeLabel = state.loadMode === "local_agent" ? "本地" : "远端";
  const parts = [];
  if (typeof composeIntensity !== "undefined" && composeIntensity === "single_stream") parts.push("单路 c=1");
  parts.push(critLabel || "标准", engineLabel, modeLabel);
  ui.journeyStrategyNote.textContent = parts.join(" · ");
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
  if (pol.hbm_abort_pct !== undefined && pol.hbm_abort_pct !== null) polDiffs.push("HBM 动态熔断 " + pol.hbm_abort_pct + "%");
  if (pol.retracted_delta_abort_max !== undefined && pol.retracted_delta_abort_max !== null) polDiffs.push("驱逐熔断 >" + pol.retracted_delta_abort_max);
  if (pol.worker_processes > DEFAULT_EXECUTION_POLICY.worker_processes) polDiffs.push(pol.worker_processes + " 进程");
  const ccLabels = { between_atoms: "原子间清缓存", between_stages: "每阶段清缓存", before_cold_stage: "冷阶段前清缓存" };
  if (ccLabels[pol.cache_cleanup_mode]) {
    const cd = pol.cache_cleanup_cooldown_sec > 0 ? (" · 冷却 " + pol.cache_cleanup_cooldown_sec + "s") : "";
    polDiffs.push(ccLabels[pol.cache_cleanup_mode] + cd);
  } else if (pol.cache_cleanup_cooldown_sec > 0) {
    polDiffs.push("清缓存冷却 " + pol.cache_cleanup_cooldown_sec + "s");
  }
  if (pol.cache_cleanup_on_failure === "fail_fast") polDiffs.push("清缓存失败即停");
  if (pol.cache_cleanup_verify_metrics === false) polDiffs.push("跳过清缓存指标校验");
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
  const tmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{}];
  const tmpl = tmpls[0] || {};
  const tmplEx = tmpl.extra_params || {};
  const defTmplConc = Number(tmpl.concurrency ?? 4);
  const defTmplReqs = Number(tmpl.num_requests ?? 8);
  const defTmplPtok = Number(tmpl.prompt_tokens ?? 1024);
  const defTmplMtok = Number(tmpl.max_tokens ?? 256);
  const heteroReqs = tmpls.length > 1 && tmpls.some((t) => t.num_requests !== tmpl.num_requests);
  const isSingleMode = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
  const isProbeTmpl = tmpl.profile === "env_probe" || tmpl.profile === "cache_cleanup";
  const ssScale = (typeof INTENSITY_SCALES !== "undefined" && INTENSITY_SCALES.single_stream) || 0.25;
  const baseDispConc = (isSingleMode && !isProbeTmpl) ? 1 : defTmplConc;
  const baseDispReqs = (isSingleMode && !isProbeTmpl)
    ? (PURE_CONCURRENCY_LADDER_ATOMS.has(atom.atom_id)
      ? scaledStepRequestsClient(tmpl, 1)
      : Math.max(Number(tmpl.min_requests || 1), Math.min(4, defTmplReqs), Math.round(defTmplReqs * ssScale)))
    : defTmplReqs;
  const baseDispToolPause = isSingleMode ? 0 : Number(tmplEx.tool_pause_ms ?? 250);
  let forceSingleConc = false;
  const ov = state.atomOverrides[editingOverrideAtomId] || {};
  const ex = ov.extra_params || {};
  const isSoak = atom.atom_id === "soak_endurance_stability";
  const isKvEvict = atom.atom_id === "kv_cache_eviction_thrash";
  const isCodingMulti = atom.atom_id === "coding_multiturn_session";
  const isCodingTree = atom.atom_id === "coding_branching_tree";
  const isSweepable = SWEEPABLE_SINGLE_STREAM_ATOMS.has(atom.atom_id);
  const recipeDefaultDur = (isSoak && ui.qpRecipe && ui.qpRecipe.value === "soak_24h_unattended") ? 86400 : 0;
  const defDur = Number(ex.duration_sec || recipeDefaultDur || tmplEx.duration_sec || (isSoak ? 300 : 0));
  const defRate = ex.request_rate !== undefined ? ex.request_rate : (tmplEx.request_rate !== undefined ? tmplEx.request_rate : "");
  const defConcSteps = Array.isArray(ov.concurrency_steps) ? ov.concurrency_steps.join(", ") : "";
  const defPoolCount = Number(ex.pool_count ?? tmplEx.pool_count ?? 3);
  const defPrefixRatio = Number(ex.shared_prefix_ratio ?? tmplEx.shared_prefix_ratio ?? (isCodingMulti ? 0.65 : 0.80));
  const defPrefixMode = String(ex.session_prefix_mode ?? tmplEx.session_prefix_mode ?? "shared_root");
  const defSysTokens = Number(ex.shared_system_tokens ?? tmplEx.shared_system_tokens ?? 0);
  const defTurns = Number(ex.turns_per_user ?? tmplEx.turns_per_user ?? 4);
  const defSessions = ex.sessions !== undefined ? ex.sessions : (tmplEx.sessions !== undefined ? tmplEx.sessions : "");
  const defToolPause = ex.tool_pause_ms !== undefined ? ex.tool_pause_ms : baseDispToolPause;
  const defBranchFactor = Number(ex.branch_factor ?? tmplEx.branch_factor ?? 4);
  const defBranchDepth = Number(ex.branch_depth ?? tmplEx.branch_depth ?? 2);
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
          '<label><span>单会话轮数</span><input id="ov-turns" type="number" min="1" max="50" value="' + esc(defTurns) + '" /></label>' +
          '<label><span>并发会话数 (可选)</span><input id="ov-sessions" type="number" min="1" max="256" placeholder="自动" value="' + esc(defSessions) + '" /></label>' +
          '<label><span>工具停顿 (ms)</span><input id="ov-tool-pause" type="number" min="0" max="5000" step="50" value="' + esc(defToolPause) + '" /></label>'
        : isCodingTree
          ? '<label><span>分支数</span><input id="ov-branch-factor" type="number" min="1" max="32" value="' + esc(defBranchFactor) + '" /></label>' +
            '<label><span>分支深度</span><input id="ov-branch-depth" type="number" min="1" max="16" value="' + esc(defBranchDepth) + '" /></label>'
          : '<div></div>';
  const concStepsField = isSweepable
    ? '<label><span>并发阶梯 (可选)</span><input id="ov-conc-steps" type="text" placeholder="如 1, 4, 8" value="' + esc(defConcSteps) + '" /></label>'
    : "";
  const singleStreamBtn = isSweepable
    ? '<button class="btn btn--ghost btn--small" type="button" id="btn-ov-single-stream">设为单路 (c=1)</button>'
    : "";
  const compat = getCompatibleEnginesForAtom(atom);
  const avail = getAvailableEnginesForMode();
  const baseEng = state.engine === "httpx" ? "httpx" : resolveAutoEngineForAtom(atom);
  const curEng = ov.engine && compat.includes(ov.engine) ? ov.engine : "";
  const engineField = compat.length > 1
    ? '<label><span>发压引擎</span><select id="ov-engine"><option value="">跟随全局（' + esc(baseEng) + '）</option>' +
      compat.map((e) => {
        const ok = e === "httpx" || avail.has(e);
        return '<option value="' + esc(e) + '"' + (curEng === e ? " selected" : "") + (ok || curEng === e ? "" : " disabled") + '>' +
          esc(e) + (ok ? "" : "（未就绪）") + '</option>';
      }).join("") + '</select></label>'
    : '<label><span>发压引擎</span><input type="text" value="httpx（固定语义专用）" readonly disabled /></label>';
  ui.atomOverridePanel.hidden = false;
  ui.atomOverridePanel.innerHTML =
    '<div class="override-head"><strong>' + iconSvg("ic-tune", "ui-icon--xs") + ' 调参：' + esc(cleanCatalogTitle(atom.title || atom.atom_id)) + '</strong>' +
    '<button class="dialog-close-btn" type="button" id="btn-ov-close" aria-label="关闭调参">' + iconSvg("ic-close", "ui-icon--xs") + '</button></div>' +
    '<div class="override-grid">' +
      '<label><span>并发</span><input id="ov-conc" type="number" min="1" max="512" value="' + esc(ov.concurrency ?? baseDispConc) + '" /></label>' +
      '<label><span>请求数</span><input id="ov-reqs" type="number" min="1" max="50000" value="' + esc(ov.num_requests ?? baseDispReqs) + '" /></label>' +
      '<label><span>Prompt Tokens</span><input id="ov-ptok" type="number" min="0" max="262144" value="' + esc(ov.prompt_tokens ?? tmpl.prompt_tokens ?? 1024) + '" /></label>' +
      '<label><span>Max Tokens</span><input id="ov-mtok" type="number" min="0" max="32768" value="' + esc(ov.max_tokens ?? tmpl.max_tokens ?? 256) + '" /></label>' +
      '<label><span>到达率 RPS</span><input id="ov-rate" type="number" min="0" step="0.1" placeholder="闭环" value="' + esc(defRate) + '" /></label>' +
      concStepsField + extraFields + engineField +
    '</div>' +
    '<div class="override-actions">' + singleStreamBtn + '<button class="btn btn--ghost btn--small" type="button" id="btn-ov-reset">恢复默认</button>' +
    '<button class="btn btn--primary btn--small" type="button" id="btn-ov-apply">应用</button></div>';
  $("btn-ov-close").addEventListener("click", () => { editingOverrideAtomId = null; renderAtomOverridePanel(); });
  const isPureLadder = PURE_CONCURRENCY_LADDER_ATOMS.has(atom.atom_id);
  const btnSingleStream = $("btn-ov-single-stream");
  if (btnSingleStream) btnSingleStream.addEventListener("click", () => {
    forceSingleConc = true;
    const cEl = $("ov-conc");
    if (cEl) cEl.value = "1";
    const csEl = $("ov-conc-steps");
    if (csEl) csEl.value = isPureLadder ? "1" : "";
    const reqEl = $("ov-reqs");
    if (reqEl && !isPureLadder && !heteroReqs && defTmplConc > 1) reqEl.value = String(scaledStepRequestsClient(tmpl, 1));
    const tpEl = $("ov-tool-pause");
    if (tpEl) tpEl.value = "0";
  });
  $("btn-ov-reset").addEventListener("click", () => { delete state.atomOverrides[editingOverrideAtomId]; editingOverrideAtomId = null; resetFlowForChoiceChange(); renderAtomOverridePanel(); syncPolicyUi(); renderExecutionBlueprint(); });
  $("btn-ov-apply").addEventListener("click", () => {
    const concVal = Math.max(1, Number($("ov-conc").value) || 1);
    const reqsVal = Math.max(1, Number($("ov-reqs").value) || 1);
    const ptokVal = Math.max(0, Number($("ov-ptok").value) || 0);
    const mtokVal = Math.max(0, Number($("ov-mtok").value) || 0);
    const csEl = $("ov-conc-steps");
    const steps = (csEl && String(csEl.value || "").trim()) ? parseConcurrencyStepsInput(csEl.value) : [];
    const next = { extra_params: {} };
    if (steps.length) {
      next.concurrency_steps = steps;
      if (reqsVal !== baseDispReqs) next.num_requests = reqsVal;
    } else {
      if (concVal !== baseDispConc || (forceSingleConc && concVal === 1)) next.concurrency = concVal;
      if (reqsVal !== baseDispReqs) next.num_requests = reqsVal;
    }
    if (ptokVal !== defTmplPtok) next.prompt_tokens = ptokVal;
    if (mtokVal !== defTmplMtok) next.max_tokens = mtokVal;
    const eEl = $("ov-engine");
    if (eEl && eEl.value) next.engine = eEl.value;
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
    const sessEl = $("ov-sessions");
    if (sessEl && String(sessEl.value || "").trim() && Number(sessEl.value) >= 1) {
      next.extra_params.sessions = Math.max(1, Math.min(256, Math.round(Number(sessEl.value))));
    }
    const tpEl = $("ov-tool-pause");
    if (tpEl && String(tpEl.value || "").trim() !== "" && Number.isFinite(Number(tpEl.value))) {
      const tpVal = Math.max(0, Math.min(5000, Math.round(Number(tpEl.value))));
      if (tpVal !== baseDispToolPause) next.extra_params.tool_pause_ms = tpVal;
    }
    const bfEl = $("ov-branch-factor");
    if (bfEl && Number(bfEl.value) >= 1) next.extra_params.branch_factor = Math.max(1, Math.min(32, Math.round(Number(bfEl.value))));
    const bdEl = $("ov-branch-depth");
    if (bdEl && Number(bdEl.value) >= 1) next.extra_params.branch_depth = Math.max(1, Math.min(16, Math.round(Number(bdEl.value))));
    state.atomOverrides[editingOverrideAtomId] = next;
    editingOverrideAtomId = null;
    resetFlowForChoiceChange();
    renderAtomOverridePanel();
    syncPolicyUi();
    renderExecutionBlueprint();
    showToast("已更新单原子参数", "ok");
  });
}

function syncBlueprintRecipeHint(recipeId) {
  if (!ui.blueprintRecipe) return;
  const rid = String(recipeId || "").trim();
  if (!rid) {
    ui.blueprintRecipe.textContent = "";
    ui.blueprintRecipe.hidden = true;
    return;
  }
  const recipe = (catalogCache.recipes || []).find((r) => r.recipe_id === rid);
  const title = recipe ? cleanCatalogTitle(recipe.title || rid) : rid;
  ui.blueprintRecipe.textContent = "场景配方：" + title;
  ui.blueprintRecipe.hidden = false;
}

function renderBlueprintList(stages, node, editable) {
  const groups = groupBlueprintStages(stages, blueprintAtomMap());
  const opts = {
    editable,
    atomOverrides: state.atomOverrides || {},
    fallbackUrl: derivePreviewEndpoint(node),
    cleanupPolicy: readExecutionPolicy(),
    // Shared across the head slice and the expandable rest so edit controls and dividers stay consistent.
    seenAtoms: new Set(),
    prevStageRef: { stage: null }
  };
  const maxGroups = 10;
  if (groups.length <= maxGroups) return renderBlueprintGroupItems(groups, opts);
  const head = renderBlueprintGroupItems(groups.slice(0, maxGroups), opts);
  const restGroups = groups.slice(maxGroups);
  const restStages = restGroups.reduce((sum, g) => sum + g.entries.length, 0);
  return head +
    '<li class="bp-more-row"><details class="ui-disclosure-more bp-more-disclosure"><summary>展开其余 ' + esc(restGroups.length) + ' 个案例（' + esc(restStages) + ' 个阶段，共 ' + esc(stages.length) + ' 阶段）</summary>' +
      '<ol class="blueprint-list blueprint-list--nested">' + renderBlueprintGroupItems(restGroups, opts) + '</ol>' +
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
    const bpMeta = state.serverBlueprint.metadata && typeof state.serverBlueprint.metadata === "object" ? state.serverBlueprint.metadata : {};
    syncBlueprintRecipeHint(bpMeta.recipe_id || (ui.qpRecipe ? ui.qpRecipe.value : ""));
    ui.blueprintWarnings.hidden = true;
    ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node, false);
    return;
  }
  const atomMap = new Map((catalogCache.atoms || []).map((a) => [a.atom_id, a]));
  const isSingleStream = composeIntensity === "single_stream";
  const scale = INTENSITY_SCALES[composeIntensity] || 1.0;
  const polNow = readExecutionPolicy();
  const autoCleanCooldown = Number(polNow.cache_cleanup_cooldown_sec || 0);
  const stages = [];
  let prevStage = null;
  let seq = 1;
  let totalSec = 0;
  for (const aid of getCheckedAtomIds()) {
    const atom = atomMap.get(aid);
    if (!atom) continue;
    const eng = resolveClientEngine(atom);
    const ov = state.atomOverrides[aid] || {};
    const baseTmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, estimated_duration_sec: 30 }];
    const hasSteps = SWEEPABLE_SINGLE_STREAM_ATOMS.has(aid) && Array.isArray(ov.concurrency_steps) && ov.concurrency_steps.length > 0;
    let tmpls = baseTmpls;
    if (hasSteps) {
      const steps = parseConcurrencyStepsInput(ov.concurrency_steps.join(","));
      if (steps.length) {
        if (ORTHOGONAL_MULTI_TEMPLATE_ATOMS.has(aid)) {
          if (steps.length === 1) {
            const c = steps[0];
            tmpls = baseTmpls.map((t) => Object.assign({}, t, {
              concurrency: c,
              num_requests: ov.num_requests === undefined ? scaledStepRequestsClient(t, c) : t.num_requests,
              allow_concurrency_scaling: false
            }));
          } else {
            tmpls = [];
            for (const c of steps) {
              const cLabel = c === 1 ? "单路 c=1" : ("并发 " + c);
              for (const t of baseTmpls) {
                tmpls.push(Object.assign({}, t, {
                  stage_suffix: (t.stage_suffix || aid) + "_c" + c,
                  stage_label: (t.stage_label || t.stage_suffix || aid) + " · " + cLabel,
                  concurrency: c,
                  num_requests: scaledStepRequestsClient(t, c),
                  allow_concurrency_scaling: false
                }));
              }
            }
          }
        } else {
          const base = baseTmpls[0];
          const prefix = String(base.stage_suffix || aid).replace(/_c\d+$/, "");
          tmpls = steps.map((c) => Object.assign({}, base, {
            stage_suffix: prefix + "_c" + c,
            stage_label: c === 1 ? "单路 (c=1)" : ("并发 " + c),
            concurrency: c,
            num_requests: scaledStepRequestsClient(base, c),
            allow_concurrency_scaling: false
          }));
        }
      }
    } else if (isSingleStream && ov.concurrency === undefined && PURE_CONCURRENCY_LADDER_ATOMS.has(aid)) {
      const base = baseTmpls[0];
      const prefix = String(base.stage_suffix || aid).replace(/_c\d+$/, "");
      tmpls = [Object.assign({}, base, {
        stage_suffix: prefix + "_c1",
        stage_label: "单路 (c=1)",
        concurrency: 1,
        num_requests: scaledStepRequestsClient(base, 1),
        allow_concurrency_scaling: false
      })];
    }
    for (const tmpl of tmpls) {
      const isProbe = tmpl.profile === "env_probe" || tmpl.profile === "cache_cleanup";
      const minReqs = Number(tmpl.min_requests || 1);
      const rawConc = hasSteps
        ? tmpl.concurrency
        : (isSingleStream && !isProbe
          ? 1
          : (isProbe || tmpl.allow_concurrency_scaling === false ? tmpl.concurrency : Math.max(1, Math.round(tmpl.concurrency * scale))));
      const c = isProbe ? tmpl.concurrency : (hasSteps ? tmpl.concurrency : (ov.concurrency ?? rawConc));
      const rawReqs = isProbe || hasSteps
        ? tmpl.num_requests
        : (isSingleStream
          ? Math.max(minReqs, Math.min(4, tmpl.num_requests || 1), Math.round((tmpl.num_requests || 1) * scale))
          : Math.max(minReqs, Math.round((tmpl.num_requests || 1) * scale)));
      const n = ov.num_requests ?? rawReqs;
      const ovDur = ov.extra_params && ov.extra_params.duration_sec ? Number(ov.extra_params.duration_sec) : 0;
      const defaultDur = (tmpl.profile === "soak_endurance" && ui.qpRecipe && ui.qpRecipe.value === "soak_24h_unattended") ? 86400 : tmpl.estimated_duration_sec;
      const extraCleanCooldown = tmpl.profile === "cache_cleanup" ? autoCleanCooldown : 0;
      const dur = (ovDur > 0 ? ovDur : Number(defaultDur || 0)) + extraCleanCooldown;
      const seqNo = seq++;
      const suffixRaw = tmpl.stage_suffix || aid;
      const suffix = /_c\d+$/.test(suffixRaw) ? (suffixRaw.replace(/_c\d+$/, "") + "_c" + c) : suffixRaw;
      const stageObj = {
        seq_no: seqNo,
        stage_name: pad2(seqNo) + "_" + suffix,
        atom_id: aid,
        atom_title: atom.title || aid,
        stage_label: tmpl.stage_label || "",
        profile: tmpl.profile,
        engine: eng,
        concurrency: c,
        num_requests: n,
        estimated_duration_sec: dur,
        extra_params: Object.assign({}, tmpl.extra_params || {}, ov.extra_params || {}, tmpl.profile === "soak_endurance" ? { duration_sec: dur } : {})
      };
      if (autoCleanCooldown > 0 && typeof shouldShowBlueprintCleanup === "function" && shouldShowBlueprintCleanup(polNow, prevStage, stageObj)) {
        totalSec += autoCleanCooldown;
      }
      totalSec += dur;
      stages.push(stageObj);
      prevStage = stageObj;
    }
  }
  if (!stages.length) {
    ui.blueprintStats.hidden = true;
    ui.blueprintWarnings.hidden = true;
    ui.blueprintSummary.textContent = "选择节点与场景预览阶段流水线";
    syncBlueprintRecipeHint("");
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
  syncBlueprintRecipeHint(ui.qpRecipe ? ui.qpRecipe.value : "");
  ui.blueprintWarnings.hidden = hasTarget;
  if (!hasTarget) ui.blueprintWarnings.textContent = "请先选择一个在线节点或逻辑服务。";
  ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node, true);
}
