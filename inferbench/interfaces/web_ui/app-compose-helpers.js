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
  if (ui.polCacheCleanupMode) ui.polCacheCleanupMode.value = String(src.cache_cleanup_mode || "off");
  if (ui.polCacheCleanupFailure) ui.polCacheCleanupFailure.value = String(src.cache_cleanup_on_failure || "warn_and_continue");
  if (ui.polCacheCleanupCooldown) ui.polCacheCleanupCooldown.value = Number(src.cache_cleanup_cooldown_sec || 0);
  if (ui.polCacheCleanupVerify) ui.polCacheCleanupVerify.checked = src.cache_cleanup_verify_metrics !== false;
  const coldEl = ui.polCacheCleanupColdVerify || (typeof $ === "function" ? $("pol-cache-cleanup-cold-verify") : null);
  if (coldEl) coldEl.value = String(src.cache_cleanup_cold_verification || "off");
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
  const coldEl = ui.polCacheCleanupColdVerify || (typeof $ === "function" ? $("pol-cache-cleanup-cold-verify") : null);
  const ccColdVerify = coldEl ? String(coldEl.value || "off") : "off";
  const ccCooldown = parseBoundedInt(ui.polCacheCleanupCooldown, 0, 0, 120);
  if (ccMode !== "off" || ccCooldown > 0 || ccFailure !== "warn_and_continue" || !ccVerify || ccColdVerify !== "off") {
    pol.cache_cleanup_mode = ccMode;
    pol.cache_cleanup_on_failure = ccFailure;
    pol.cache_cleanup_verify_metrics = ccVerify;
    pol.cache_cleanup_cooldown_sec = ccCooldown;
    if (ccColdVerify !== "off") pol.cache_cleanup_cold_verification = ccColdVerify;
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
  if (typeof syncRouterSessionBarUi === "function") syncRouterSessionBarUi();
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
  if (pol.cache_cleanup_cold_verification === "strict") polDiffs.push("冷态严格门禁");
  else if (pol.cache_cleanup_cold_verification === "lenient") polDiffs.push("冷态宽松排除");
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
  const rulersEl = typeof $ === "function" ? $("criteria-slo-rulers") : null;
  if (rulersEl && typeof renderComposeSloRulers === "function") {
    const critObj = readAcceptanceCriteriaOverrides();
    rulersEl.innerHTML = renderComposeSloRulers(Object.assign(getStandardCriteria(), critObj));
  }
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

const MAX_CUSTOM_STAGES = 32;
const UTILITY_SINGLE_STAGE_ATOMS = new Set(["env_probe_and_liveness", "cache_cleanup"]);

function parseRangeStepsInput(raw, opts) {
  const cfg = opts || {};
  const allowK = Boolean(cfg.allowK);
  const minVal = cfg.minVal !== undefined ? cfg.minVal : 1;
  const maxVal = cfg.maxVal !== undefined ? cfg.maxVal : 512;
  const maxItems = cfg.maxItems || MAX_CUSTOM_STAGES;
  const out = [];
  const seen = new Set();
  for (const tok of String(raw || "").split(/[\s,，]+/).filter(Boolean)) {
    const m = !allowK && tok.match(/^(\d+(?:\.\d+)?)\s*(?:-|\.\.)\s*(\d+(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?$/);
    if (m) {
      const start = Number(m[1]), end = Number(m[2]), step = Number(m[3] || 1);
      if (!Number.isFinite(start) || !Number.isFinite(end) || !Number.isFinite(step) || step <= 0) continue;
      const dir = start <= end ? 1 : -1;
      for (let v = start; dir > 0 ? v <= end + 1e-9 : v >= end - 1e-9; v += dir * step) {
        const r = Math.round(v);
        if (r >= minVal && r <= maxVal && !seen.has(r)) { seen.add(r); out.push(r); }
        if (out.length >= maxItems) return out;
      }
      continue;
    }
    let s = tok.toLowerCase(), mult = 1;
    if (allowK && s.endsWith("k")) { mult = 1024; s = s.slice(0, -1); }
    const n = Number(s) * mult;
    if (!Number.isFinite(n)) continue;
    const r = Math.round(n);
    if (r >= minVal && r <= maxVal && !seen.has(r)) { seen.add(r); out.push(r); }
    if (out.length >= maxItems) return out;
  }
  return out;
}

function deriveClientStageSuffix(atom, baseTmpl, row, totalStages, used) {
  const aid = atom.atom_id;
  const baseSuffix = String(baseTmpl.stage_suffix || aid);
  let cand = baseSuffix;
  if (aid === "context_length_ladder") {
    const p = Number(row.prompt_tokens || 0);
    cand = "ctx_" + (p >= 1024 && p % 1024 === 0 ? (Math.round(p / 1024) + "k") : String(p));
  } else if (aid === "prefix_ratio_matrix") {
    const ratio = Number((row.extra_params && row.extra_params.shared_prefix_ratio) ?? (baseTmpl.extra_params && baseTmpl.extra_params.shared_prefix_ratio) ?? 0);
    cand = "prefix_r" + Math.round(ratio * 100);
  } else if (/_c\d+$/.test(baseSuffix)) {
    cand = baseSuffix.replace(/_c\d+$/, "") + "_c" + row.concurrency;
  } else if (totalStages > 1 && Number(row.concurrency) !== Number(baseTmpl.concurrency)) {
    cand = baseSuffix + "_c" + row.concurrency;
  }
  let fin = cand;
  if (used.has(fin)) {
    let n = 2;
    while (used.has(cand + "_" + n)) n += 1;
    fin = cand + "_" + n;
  }
  used.add(fin);
  return fin;
}

function deriveClientStageLabel(atom, baseTmpl, row, totalStages) {
  const explicit = String(row.stage_label || "").trim();
  if (explicit) return explicit;
  const aid = atom.atom_id;
  if (aid === "context_length_ladder") {
    const p = Number(row.prompt_tokens || 0);
    return (p >= 1024 && p % 1024 === 0 ? (Math.round(p / 1024) + "K") : String(p)) + " 上下文";
  }
  if (aid === "prefix_ratio_matrix") {
    const ratio = Number((row.extra_params && row.extra_params.shared_prefix_ratio) ?? (baseTmpl.extra_params && baseTmpl.extra_params.shared_prefix_ratio) ?? 0);
    return "共享 " + Math.round(ratio * 100) + "%";
  }
  if (/_c\d+$/.test(String(baseTmpl.stage_suffix || ""))) {
    if (Number(row.concurrency) === Number(baseTmpl.concurrency) && baseTmpl.stage_label) return baseTmpl.stage_label;
    return Number(row.concurrency) === 1 ? "单路 (c=1)" : ("并发 " + row.concurrency);
  }
  if (baseTmpl.stage_label) return baseTmpl.stage_label;
  return totalStages > 1 ? (Number(row.concurrency) === 1 ? "单路 (c=1)" : ("并发 " + row.concurrency)) : "";
}

function resolveClientAtomStages(atom, ov, options) {
  const opts = options || {}, aid = atom.atom_id;
  const isSingleStream = Boolean(opts.isSingleStream);
  const scale = Number(opts.scale || 1.0);
  const recipeId = String(opts.recipeId || "");
  const autoCleanCooldown = Number(opts.autoCleanCooldown || 0);
  const atomOv = ov && typeof ov === "object" ? ov : {};
  const atomExtra = atomOv.extra_params && typeof atomOv.extra_params === "object" ? atomOv.extra_params : {};
  const baseTmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length
    ? atom.stage_templates
    : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, prompt_tokens: 1024, max_tokens: 256, estimated_duration_sec: 30 }];

  if (Array.isArray(atomOv.stages) && atomOv.stages.length) {
    const bySuffix = new Map(baseTmpls.map((t) => [String(t.stage_suffix || ""), t]));
    const used = new Set(), total = atomOv.stages.length;
    return atomOv.stages.slice(0, MAX_CUSTOM_STAGES).map((item, idx) => {
      const src = item && typeof item === "object" ? item : {};
      const tKey = String(src.template_suffix || "").trim(), sKey = String(src.stage_suffix || "").trim();
      const baseTmpl = (tKey && bySuffix.get(tKey)) || (sKey && bySuffix.get(sKey)) || (total === baseTmpls.length && baseTmpls[idx] ? baseTmpls[idx] : baseTmpls[0]);
      const rowExtra = Object.assign({}, baseTmpl.extra_params || {}, atomExtra, src.extra_params || {});
      const conc = Math.max(1, Number(src.concurrency ?? baseTmpl.concurrency ?? 1));
      const reqs = Math.max(1, Number(src.num_requests ?? baseTmpl.num_requests ?? 1));
      const ptok = Math.max(0, Number(src.prompt_tokens ?? baseTmpl.prompt_tokens ?? 0));
      const mtok = Math.max(0, Number(src.max_tokens ?? baseTmpl.max_tokens ?? 0));
      const rawTopDur = src.duration_sec !== undefined ? src.duration_sec : (src.extra_params && src.extra_params.duration_sec !== undefined ? src.extra_params.duration_sec : atomExtra.duration_sec);
      const ovDur = rawTopDur !== undefined && rawTopDur !== null && String(rawTopDur).trim() !== "" ? Number(rawTopDur) : NaN;
      const isDurBlocked = baseTmpl.profile === "env_probe" || baseTmpl.profile === "cache_cleanup" || baseTmpl.profile === "slo_knee_point_finder";
      const defDur = (baseTmpl.profile === "soak_endurance" && recipeId === "soak_24h_unattended") ? 86400 : Number(src.estimated_duration_sec ?? baseTmpl.estimated_duration_sec ?? 60);
      const hasOvDur = Number.isFinite(ovDur) && ovDur >= 0;
      if (hasOvDur && ovDur === 0) delete rowExtra.duration_sec;
      else if (hasOvDur && ovDur > 0 && !isDurBlocked) rowExtra.duration_sec = ovDur;
      const dur = ((hasOvDur && ovDur > 0 && !isDurBlocked) ? ovDur : defDur) + (baseTmpl.profile === "cache_cleanup" ? autoCleanCooldown : 0);
      if (baseTmpl.profile === "soak_endurance" && !(hasOvDur && ovDur === 0)) rowExtra.duration_sec = dur;
      const row = { template_suffix: String(baseTmpl.stage_suffix || ""), concurrency: conc, num_requests: reqs, prompt_tokens: ptok, max_tokens: mtok, stage_label: String(src.stage_label || ""), extra_params: rowExtra };
      return {
        template_suffix: row.template_suffix, stage_suffix: deriveClientStageSuffix(atom, baseTmpl, row, total, used),
        stage_label: deriveClientStageLabel(atom, baseTmpl, row, total), profile: baseTmpl.profile,
        concurrency: conc, num_requests: reqs, prompt_tokens: ptok, max_tokens: mtok,
        estimated_duration_sec: dur, extra_params: rowExtra, is_custom_stage: true,
      };
    });
  }

  let tmpls = baseTmpls;
  if (aid === "router_session_affinity_kv" && tmpls.length && typeof expandRouterSessionClientTemplates === "function") {
    tmpls = expandRouterSessionClientTemplates(tmpls);
  }
  const hasSteps = SWEEPABLE_SINGLE_STREAM_ATOMS.has(aid) && Array.isArray(atomOv.concurrency_steps) && atomOv.concurrency_steps.length > 0;
  if (aid === "context_length_ladder" && Array.isArray(atomOv.context_lengths) && atomOv.context_lengths.length) {
    const base = baseTmpls[0];
    tmpls = atomOv.context_lengths.filter((v) => Number(v) > 0).map((rawP) => {
      const ptok = Math.max(256, Math.round(Number(rawP)));
      const lbl = ptok >= 1024 && ptok % 1024 === 0 ? (Math.round(ptok / 1024) + "k") : String(ptok);
      return Object.assign({}, base, { stage_suffix: "ctx_" + lbl, stage_label: lbl.toUpperCase() + " 上下文", prompt_tokens: ptok, concurrency: ptok >= 65536 ? 1 : (ptok >= 32768 ? 2 : Number(base.concurrency || 4)) });
    });
  } else if (aid === "prefix_ratio_matrix" && Array.isArray(atomOv.prefix_ratios) && atomOv.prefix_ratios.length) {
    const base = baseTmpls[0];
    tmpls = atomOv.prefix_ratios.map((rawR) => {
      const r = Math.min(0.95, Math.max(0, Number(rawR) || 0)), pct = Math.round(r * 100);
      return Object.assign({}, base, { stage_suffix: "prefix_ratio_" + pct, stage_label: pct + "% 前缀复用", extra_params: Object.assign({}, base.extra_params || {}, { shared_prefix_ratio: r }) });
    });
  }
  if (hasSteps) {
    const steps = parseConcurrencyStepsInput(atomOv.concurrency_steps.join(","));
    if (steps.length) {
      if (ORTHOGONAL_MULTI_TEMPLATE_ATOMS.has(aid)) {
        tmpls = steps.length === 1
          ? tmpls.map((t) => Object.assign({}, t, { concurrency: steps[0], num_requests: atomOv.num_requests === undefined ? scaledStepRequestsClient(t, steps[0]) : t.num_requests, allow_concurrency_scaling: false }))
          : steps.flatMap((c) => tmpls.map((t) => Object.assign({}, t, { stage_suffix: (t.stage_suffix || aid) + "_c" + c, stage_label: (t.stage_label || t.stage_suffix || aid) + " · " + (c === 1 ? "单路 c=1" : ("并发 " + c)), concurrency: c, num_requests: scaledStepRequestsClient(t, c), allow_concurrency_scaling: false })));
      } else {
        const base = tmpls[0], prefix = String(base.stage_suffix || aid).replace(/_c\d+$/, "");
        tmpls = steps.map((c) => Object.assign({}, base, { stage_suffix: prefix + "_c" + c, stage_label: c === 1 ? "单路 (c=1)" : ("并发 " + c), concurrency: c, num_requests: scaledStepRequestsClient(base, c), allow_concurrency_scaling: false }));
      }
    }
  } else if (isSingleStream && atomOv.concurrency === undefined && PURE_CONCURRENCY_LADDER_ATOMS.has(aid)) {
    const base = tmpls[0], prefix = String(base.stage_suffix || aid).replace(/_c\d+$/, "");
    tmpls = [Object.assign({}, base, { stage_suffix: prefix + "_c1", stage_label: "单路 (c=1)", concurrency: 1, num_requests: scaledStepRequestsClient(base, 1), allow_concurrency_scaling: false })];
  }
  return tmpls.map((tmpl) => {
    const stageOv = (state.atomOverrides && state.atomOverrides[aid + "." + String(tmpl.stage_suffix || "")]) || {};
    const mergedOv = Object.assign({}, atomOv, stageOv);
    const isProbe = tmpl.profile === "env_probe" || tmpl.profile === "cache_cleanup";
    const minReqs = Number(tmpl.min_requests || 1);
    const rawConc = hasSteps ? tmpl.concurrency : (isSingleStream && !isProbe ? 1 : (isProbe || tmpl.allow_concurrency_scaling === false ? tmpl.concurrency : Math.max(1, Math.round(tmpl.concurrency * scale))));
    const c = isProbe ? tmpl.concurrency : (hasSteps && stageOv.concurrency === undefined ? tmpl.concurrency : (mergedOv.concurrency ?? rawConc));
    const rawReqs = isProbe || hasSteps ? tmpl.num_requests : (isSingleStream ? Math.max(minReqs, Math.min(4, tmpl.num_requests || 1), Math.round((tmpl.num_requests || 1) * scale)) : Math.max(minReqs, Math.round((tmpl.num_requests || 1) * scale)));
    const rsaLinkedReqs = (aid === "router_session_affinity_kv" && mergedOv.num_requests === undefined && (atomExtra.sessions || atomExtra.turns_per_session))
      ? (Math.max(1, Number(atomExtra.sessions || c)) * Math.max(1, Number(atomExtra.turns_per_session || 4)))
      : null;
    const n = mergedOv.num_requests ?? rsaLinkedReqs ?? rawReqs;
    const mergedExtra = Object.assign({}, tmpl.extra_params || {}, atomExtra, stageOv.extra_params || {});
    const rawMergedDur = stageOv.duration_sec !== undefined ? stageOv.duration_sec : (atomOv.duration_sec !== undefined ? atomOv.duration_sec : ((stageOv.extra_params && stageOv.extra_params.duration_sec !== undefined) ? stageOv.extra_params.duration_sec : atomExtra.duration_sec));
    const ovDur = rawMergedDur !== undefined && rawMergedDur !== null && String(rawMergedDur).trim() !== "" ? Number(rawMergedDur) : NaN;
    const isDurBlocked = isProbe || tmpl.profile === "slo_knee_point_finder";
    const defDur = (tmpl.profile === "soak_endurance" && recipeId === "soak_24h_unattended") ? 86400 : Number(tmpl.estimated_duration_sec || 0);
    const hasOvDur = Number.isFinite(ovDur) && ovDur >= 0;
    if (hasOvDur && ovDur === 0) delete mergedExtra.duration_sec;
    else if (hasOvDur && ovDur > 0 && !isDurBlocked) mergedExtra.duration_sec = ovDur;
    const dur = ((hasOvDur && ovDur > 0 && !isDurBlocked) ? ovDur : defDur) + (tmpl.profile === "cache_cleanup" ? autoCleanCooldown : 0);
    if (tmpl.profile === "soak_endurance" && !(hasOvDur && ovDur === 0)) mergedExtra.duration_sec = dur;
    const suffixRaw = String(tmpl.stage_suffix || aid);
    return {
      template_suffix: suffixRaw, stage_suffix: /_c\d+$/.test(suffixRaw) ? (suffixRaw.replace(/_c\d+$/, "") + "_c" + c) : suffixRaw,
      stage_label: tmpl.stage_label || "", profile: tmpl.profile, concurrency: c, num_requests: n,
      prompt_tokens: Number(mergedOv.prompt_tokens ?? tmpl.prompt_tokens ?? 0), max_tokens: Number(mergedOv.max_tokens ?? tmpl.max_tokens ?? 0),
      estimated_duration_sec: dur, extra_params: mergedExtra, is_custom_stage: false,
    };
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
    const recipeId = ui.qpRecipe ? String(ui.qpRecipe.value || "") : "";
    const resolved = typeof resolveClientAtomStages === "function"
      ? resolveClientAtomStages(atom, ov, { isSingleStream, scale, recipeId, autoCleanCooldown })
      : (Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{ stage_suffix: aid, profile: aid, concurrency: 1, num_requests: 1, estimated_duration_sec: 30 }]).map((tmpl) => ({
          stage_suffix: tmpl.stage_suffix || aid,
          stage_label: tmpl.stage_label || "",
          profile: tmpl.profile,
          concurrency: tmpl.concurrency ?? 1,
          num_requests: tmpl.num_requests ?? 1,
          prompt_tokens: tmpl.prompt_tokens,
          max_tokens: tmpl.max_tokens,
          estimated_duration_sec: Number(tmpl.estimated_duration_sec || 0),
          extra_params: tmpl.extra_params || {},
        }));
    for (const tmpl of resolved) {
      const seqNo = seq++;
      const dur = Number(tmpl.estimated_duration_sec || 0);
      const stageObj = {
        seq_no: seqNo,
        stage_name: pad2(seqNo) + "_" + (tmpl.stage_suffix || aid),
        atom_id: aid,
        atom_title: atom.title || aid,
        stage_label: tmpl.stage_label || "",
        profile: tmpl.profile,
        engine: eng,
        concurrency: tmpl.concurrency,
        num_requests: tmpl.num_requests,
        prompt_tokens: tmpl.prompt_tokens,
        max_tokens: tmpl.max_tokens,
        estimated_duration_sec: dur,
        extra_params: Object.assign({}, tmpl.extra_params || {}, tmpl.profile === "soak_endurance" ? { duration_sec: dur } : {})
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
    const tlEmpty = typeof $ === "function" ? $("blueprint-timeline-slot") : null;
    if (tlEmpty) { tlEmpty.hidden = true; tlEmpty.innerHTML = ""; }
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
  const tlSlot = typeof $ === "function" ? $("blueprint-timeline-slot") : null;
  if (tlSlot) {
    const tlHtml = typeof renderBlueprintTimelineSvg === "function" ? renderBlueprintTimelineSvg(stages, getStandardCriteria(), polNow) : "";
    tlSlot.innerHTML = tlHtml;
    tlSlot.hidden = !tlHtml;
  }
  ui.blueprintPreview.innerHTML = renderBlueprintList(stages, node, true);
}
