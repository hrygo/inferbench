"use strict";
// Router Session Affinity KV Cache (router_session_affinity_kv) UI controls & blueprint helpers.

function initRouterSessionUi() {
  ui.routerSessionBar = $("router-session-bar");
  ui.rsaSessionHeader = $("rsa-session-header");
  ui.rsaHeaderPresets = $("rsa-header-presets");
  ui.rsaStageModeGroup = $("rsa-stage-mode-group");
  ui.rsaUnpinnedModeWrap = $("rsa-unpinned-mode-wrap");
  ui.rsaUnpinnedMode = $("rsa-unpinned-mode");
}

function hasRouterSessionAtomSelected() {
  return getCheckedAtomIds().includes("router_session_affinity_kv");
}

function getRouterSessionConfig() {
  const ov = (state.atomOverrides && state.atomOverrides.router_session_affinity_kv) || {};
  const ex = (ov && ov.extra_params) || {};
  const isAblation = Boolean(ui.qpRecipe && ui.qpRecipe.value === "router_session_kv_ablation");
  const includeControl = typeof ov.include_unpinned_control === "boolean"
    ? ov.include_unpinned_control
    : (typeof ex.include_unpinned_control === "boolean" ? ex.include_unpinned_control : isAblation);
  const scale = INTENSITY_SCALES[composeIntensity] || 1.0;
  const header = String(ex.session_id_header !== undefined ? ex.session_id_header : (state.routerSessionHeader || "")).trim();
  const unpinnedMode = String(ex.unpinned_mode || "omit_header").trim().toLowerCase() === "random_session" ? "random_session" : "omit_header";
  return {
    header,
    includeControl,
    unpinnedMode,
    sessions: Number(ex.sessions || ov.concurrency || Math.max(1, Math.round(16 * scale))),
    turns: Math.max(1, Number(ex.turns_per_session || 4)),
    ratio: ex.shared_prefix_ratio !== undefined ? Number(ex.shared_prefix_ratio) : 0.85,
    growth: ex.turn_growth_tokens !== undefined ? Number(ex.turn_growth_tokens) : 256,
    pauseMs: ex.turn_pause_ms !== undefined ? Number(ex.turn_pause_ms) : 0
  };
}

function patchRouterSessionOverride(patch) {
  const cur = (state.atomOverrides && state.atomOverrides.router_session_affinity_kv) || {};
  const nextExtra = Object.assign({}, cur.extra_params || {}, patch.extra_params || {});
  state.atomOverrides.router_session_affinity_kv = Object.assign({}, cur, patch, { extra_params: nextExtra });
  if (patch.extra_params && patch.extra_params.session_id_header !== undefined) {
    state.routerSessionHeader = String(patch.extra_params.session_id_header || "").trim();
  }
}

function syncRouterSessionBarUi() {
  const hasRsa = hasRouterSessionAtomSelected();
  if (ui.routerSessionBar) ui.routerSessionBar.hidden = !hasRsa;
  if (!hasRsa) return;
  const rsa = getRouterSessionConfig();
  if (ui.rsaSessionHeader && document.activeElement !== ui.rsaSessionHeader) ui.rsaSessionHeader.value = rsa.header;
  if (ui.rsaHeaderPresets) {
    ui.rsaHeaderPresets.querySelectorAll("[data-rsa-header]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-rsa-header") === (rsa.header || "X-Session-Id") ? "true" : "false");
    });
  }
  if (ui.rsaStageModeGroup) {
    const m = rsa.includeControl ? "ablation" : "single";
    ui.rsaStageModeGroup.querySelectorAll('input[name="rsa_stage_mode"]').forEach((r) => { r.checked = r.value === m; });
  }
  if (ui.rsaUnpinnedModeWrap) ui.rsaUnpinnedModeWrap.hidden = !rsa.includeControl;
  if (ui.rsaUnpinnedMode) ui.rsaUnpinnedMode.value = rsa.unpinnedMode;
}

function expandRouterSessionClientTemplates(tmpls) {
  const rsa = getRouterSessionConfig();
  const stickyBase = Object.assign({}, tmpls[0], {
    stage_label: "Sticky 粘性 · " + (rsa.header || "X-Session-Id"),
    extra_params: Object.assign({}, tmpls[0].extra_params || {}, { session_id_header: rsa.header || "X-Session-Id" })
  });
  if (!rsa.includeControl) return [stickyBase];
  const ctrlLabel = rsa.unpinnedMode === "omit_header" ? "Unpinned 对照 · omit_header" : "Unpinned 对照 · random_session";
  return [
    stickyBase,
    Object.assign({}, tmpls[0], {
      stage_suffix: "router_session_unpinned",
      stage_label: ctrlLabel,
      extra_params: Object.assign({}, tmpls[0].extra_params || {}, {
        affinity_mode: "unpinned",
        unpinned_mode: rsa.unpinnedMode,
        session_id_header: rsa.unpinnedMode === "omit_header" ? "" : (rsa.header || "X-Session-Id")
      })
    })
  ];
}

function applyRouterSessionRoutingOverrides(payload) {
  if (!hasRouterSessionAtomSelected()) return;
  const rsa = getRouterSessionConfig();
  if (rsa.header) payload.routing_overrides = { session_id_header: rsa.header };
}

function buildRouterSessionTuneFieldsHtml(ex) {
  const rsaCfg = getRouterSessionConfig();
  return '<label><span>自定义 Header</span><input id="ov-rsa-header" type="text" placeholder="X-Session-Id" value="' + esc(ex.session_id_header ?? rsaCfg.header) + '" /></label>' +
    '<label><span>会话数 (sessions)</span><input id="ov-rsa-sessions" type="number" min="1" max="256" value="' + esc(Number(ex.sessions ?? rsaCfg.sessions)) + '" /></label>' +
    '<label><span>每会话轮数 (turns)</span><input id="ov-rsa-turns" type="number" min="1" max="16" value="' + esc(Number(ex.turns_per_session ?? rsaCfg.turns)) + '" /></label>' +
    '<label><span>共享前缀比例</span><input id="ov-prefix-ratio" type="number" min="0.30" max="0.95" step="0.05" value="' + esc(Number(ex.shared_prefix_ratio ?? rsaCfg.ratio)) + '" /></label>' +
    '<label><span>每轮增量 Tokens</span><input id="ov-rsa-growth" type="number" min="0" max="4096" step="64" value="' + esc(Number(ex.turn_growth_tokens ?? rsaCfg.growth)) + '" /></label>' +
    '<label><span>轮间停顿 (ms)</span><input id="ov-rsa-pause" type="number" min="0" max="5000" step="50" value="' + esc(Number(ex.turn_pause_ms ?? rsaCfg.pauseMs)) + '" /></label>';
}

function readRouterSessionTuneFieldsIntoDraft(draft) {
  const hEl = $("ov-rsa-header");
  if (hEl) {
    const hv = String(hEl.value || "").trim();
    if (hv) draft.extra.session_id_header = hv; else delete draft.extra.session_id_header;
    state.routerSessionHeader = hv;
  }
  readClampedIntField("ov-rsa-sessions", draft.extra, "sessions", 1, 256, true);
  readClampedIntField("ov-rsa-turns", draft.extra, "turns_per_session", 1, 16, false);
  readClampedIntField("ov-rsa-growth", draft.extra, "turn_growth_tokens", 0, 4096, false);
  readClampedIntField("ov-rsa-pause", draft.extra, "turn_pause_ms", 0, 5000, false);
}

function wireRouterSessionEvents() {
  if (ui.rsaSessionHeader) ui.rsaSessionHeader.addEventListener("input", () => {
    patchRouterSessionOverride({ extra_params: { session_id_header: ui.rsaSessionHeader.value.trim() } });
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
  });
  if (ui.rsaHeaderPresets) ui.rsaHeaderPresets.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-rsa-header]") : null;
    if (!btn) return;
    const hdr = String(btn.getAttribute("data-rsa-header") || "").trim();
    if (ui.rsaSessionHeader) ui.rsaSessionHeader.value = hdr;
    patchRouterSessionOverride({ extra_params: { session_id_header: hdr } });
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
  });
  if (ui.rsaStageModeGroup) ui.rsaStageModeGroup.addEventListener("change", (ev) => {
    if (!ev.target || ev.target.name !== "rsa_stage_mode") return;
    patchRouterSessionOverride({ include_unpinned_control: ev.target.value === "ablation" });
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
  });
  if (ui.rsaUnpinnedMode) ui.rsaUnpinnedMode.addEventListener("change", () => {
    patchRouterSessionOverride({ extra_params: { unpinned_mode: ui.rsaUnpinnedMode.value } });
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
  });
}
