"use strict";
// Centered modal editor for per-stage blueprint tuning & custom stage counts (max 32).
// Relies on shared stage expansion helpers defined in app-compose-helpers.js.

let editingOverrideFocusIdx = -1;
let tuneDraftState = null;

function cloneTuneObj(val) {
  return val && typeof val === "object" ? JSON.parse(JSON.stringify(val)) : val;
}

function getTuneLadderType(atomId) {
  if (atomId === "context_length_ladder") return "context_length";
  if (atomId === "prefix_ratio_matrix") return "prefix_ratio";
  return "concurrency";
}

function buildTuneDraftForAtom(atom, focusIdx) {
  const aid = atom.atom_id;
  const ov = (state.atomOverrides && state.atomOverrides[aid]) || {};
  const isSingleStream = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
  const scale = (typeof INTENSITY_SCALES !== "undefined" && typeof composeIntensity !== "undefined" ? INTENSITY_SCALES[composeIntensity] : 1.0) || 1.0;
  const recipeId = ui.qpRecipe ? String(ui.qpRecipe.value || "") : "";
  const stages = resolveClientAtomStages(atom, ov, { isSingleStream, scale, recipeId });
  const baseTmpl = (Array.isArray(atom.stage_templates) && atom.stage_templates[0]) || {};
  const baseEx = baseTmpl.extra_params || {};
  const ovEx = ov.extra_params || {};
  const isSoak = aid === "soak_endurance_stability";
  const recipeDefaultDur = (isSoak && recipeId === "soak_24h_unattended") ? 86400 : 0;
  const sharedExtra = Object.assign({}, baseEx, ovEx);
  if (isSoak && !ovEx.duration_sec) sharedExtra.duration_sec = recipeDefaultDur || Number(baseEx.duration_sec || 300);
  if (aid === "coding_multiturn_session" && ovEx.tool_pause_ms === undefined && isSingleStream) sharedExtra.tool_pause_ms = 0;
  const includeUnpinnedControl = typeof ov.include_unpinned_control === "boolean" ? ov.include_unpinned_control : undefined;
  return { atomId: aid, focusIdx: Number.isInteger(focusIdx) ? focusIdx : -1, engine: ov.engine || "", includeUnpinnedControl, extra: sharedExtra, stages: stages.map((s) => cloneTuneObj(s)), forceSingleConc: false, ladderNote: "", ladderTone: "" };
}

function openAtomTuneDialog(atomId, focusIdx) {
  if (!atomId) return;
  editingOverrideAtomId = atomId;
  editingOverrideFocusIdx = Number.isInteger(focusIdx) ? focusIdx : -1;
  tuneDraftState = null;
  renderAtomOverridePanel();
  if (ui.atomTuneDialog && typeof ui.atomTuneDialog.showModal === "function" && !ui.atomTuneDialog.open) {
    ui.atomTuneDialog.showModal();
  }
  if (editingOverrideFocusIdx >= 0 && typeof window !== "undefined" && window.requestAnimationFrame) {
    window.requestAnimationFrame(() => {
      if (!ui.atomOverridePanel || typeof ui.atomOverridePanel.querySelector !== "function") return;
      const row = ui.atomOverridePanel.querySelector('[data-stage-row="' + editingOverrideFocusIdx + '"]');
      if (row) {
        if (typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "center", behavior: "smooth" });
        const inp = row.querySelector('input[data-field="concurrency"], input[data-field="prompt_tokens"], input[data-field="shared_prefix_ratio"]');
        if (inp && typeof inp.focus === "function") inp.focus();
      }
    });
  }
}

function closeAtomTuneDialog() {
  editingOverrideAtomId = null;
  editingOverrideFocusIdx = -1;
  tuneDraftState = null;
  if (ui.atomTuneDialog && ui.atomTuneDialog.open) {
    if (typeof closeDialogSmooth === "function") void closeDialogSmooth(ui.atomTuneDialog);
    else ui.atomTuneDialog.close();
  }
  if (ui.atomOverridePanel && !ui.atomTuneDialog) ui.atomOverridePanel.hidden = true;
}

function clearAtomOverridesFor(atomId) {
  if (!state.atomOverrides || !atomId) return;
  delete state.atomOverrides[atomId];
  const prefix = atomId + ".";
  for (const k of Object.keys(state.atomOverrides)) {
    if (k.startsWith(prefix)) delete state.atomOverrides[k];
  }
}

function buildSharedFieldsHtml(atom, draft) {
  const aid = atom.atom_id;
  const ex = draft.extra || {};
  const tmpl = (Array.isArray(atom.stage_templates) && atom.stage_templates[0]) || {};
  const tmplEx = tmpl.extra_params || {};
  const isSoak = aid === "soak_endurance_stability";
  const isKvEvict = aid === "kv_cache_eviction_thrash";
  const isCodingMulti = aid === "coding_multiturn_session";
  const isCodingTree = aid === "coding_branching_tree";
  const isGoodput = aid === "goodput_concurrency_sweep";
  const isSingleMode = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
  const compat = getCompatibleEnginesForAtom(atom);
  const avail = getAvailableEnginesForMode();
  const baseEng = state.engine === "httpx" ? "httpx" : resolveAutoEngineForAtom(atom);
  const curEng = draft.engine && compat.includes(draft.engine) ? draft.engine : "";
  const engineField = compat.length > 1
    ? '<label><span>发压引擎</span><select id="ov-engine"><option value="">跟随全局（' + esc(baseEng) + '）</option>' +
      compat.map((e) => {
        const ok = e === "httpx" || avail.has(e);
        return '<option value="' + esc(e) + '"' + (curEng === e ? " selected" : "") + (ok || curEng === e ? "" : " disabled") + '>' +
          esc(e) + (ok ? "" : "（未就绪）") + '</option>';
      }).join("") + '</select></label>'
    : '<label><span>发压引擎</span><input type="text" value="httpx（固定语义专用）" readonly disabled /></label>';
  const defRate = ex.request_rate !== undefined ? ex.request_rate : "";
  const isUtility = UTILITY_SINGLE_STAGE_ATOMS.has(aid);
  let extra = '<label><span>默认到达率 RPS</span><input id="ov-rate" type="number" min="0" step="0.1" placeholder="闭环" value="' + esc(defRate) + '" /></label>';
  if (!isUtility) {
    const curInR = ex.input_range_ratio ?? tmplEx.input_range_ratio;
    const curOutR = ex.output_range_ratio ?? tmplEx.output_range_ratio;
    const defInR = curInR !== undefined && (Number(curInR) > 0 || Number(tmplEx.input_range_ratio || 0) > 0) ? curInR : "";
    const defOutR = curOutR !== undefined && (Number(curOutR) > 0 || Number(tmplEx.output_range_ratio || 0) > 0) ? curOutR : "";
    const defCal = String(ex.prompt_length_calibration ?? tmplEx.prompt_length_calibration ?? "off") === "auto" ? "auto" : "off";
    extra += '<label><span>输入长度方差比</span><input id="ov-in-range" type="number" min="0" max="0.95" step="0.05" placeholder="0 (定长)" value="' + esc(defInR) + '" /></label>' +
      '<label><span>输出长度方差比</span><input id="ov-out-range" type="number" min="0" max="0.95" step="0.05" placeholder="0 (定长)" value="' + esc(defOutR) + '" /></label>' +
      '<label><span>Token 长度校准</span><select id="ov-prompt-cal"><option value="off"' + (defCal !== "auto" ? " selected" : "") + '>默认启发式 (off)</option><option value="auto"' + (defCal === "auto" ? " selected" : "") + '>服务端 /tokenize 校准 (auto)</option></select></label>';
  }
  if (isSoak) {
    extra += '<label><span>时长 (秒)</span><input id="ov-dur" type="number" min="60" max="86400" value="' + esc(Number(ex.duration_sec || 300)) + '" /></label>';
  } else if (isKvEvict) {
    extra += '<label><span>独立前缀池数</span><input id="ov-pool-count" type="number" min="2" max="64" value="' + esc(Number(ex.pool_count ?? tmplEx.pool_count ?? 3)) + '" /></label>' +
      '<label><span>前缀复用比例</span><input id="ov-prefix-ratio" type="number" min="0.30" max="0.95" step="0.05" value="' + esc(Number(ex.shared_prefix_ratio ?? tmplEx.shared_prefix_ratio ?? 0.8)) + '" /></label>';
  } else if (isCodingMulti) {
    const defPrefixMode = String(ex.session_prefix_mode ?? tmplEx.session_prefix_mode ?? "shared_root");
    const defGrowthMode = String(ex.context_growth_mode ?? tmplEx.context_growth_mode ?? "fixed_budget");
    const defToolPause = ex.tool_pause_ms !== undefined ? ex.tool_pause_ms : (isSingleMode ? 0 : Number(tmplEx.tool_pause_ms ?? 250));
    extra += '<label><span>前缀隔离模式</span><select id="ov-prefix-mode">' +
        '<option value="shared_root"' + (defPrefixMode !== "per_session" ? " selected" : "") + '>共享仓库根前缀 (shared_root)</option>' +
        '<option value="per_session"' + (defPrefixMode === "per_session" ? " selected" : "") + '>每会话独立长前缀 (per_session)</option>' +
      '</select></label>' +
      '<label><span>上下文增长模式</span><select id="ov-growth-mode">' +
        '<option value="fixed_budget"' + (defGrowthMode !== "snowball" ? " selected" : "") + '>定长预算 (fixed_budget)</option>' +
        '<option value="snowball"' + (defGrowthMode === "snowball" ? " selected" : "") + '>真雪球累加 (snowball)</option>' +
      '</select></label>' +
      '<label><span>前缀复用比例</span><input id="ov-prefix-ratio" type="number" min="0.10" max="0.95" step="0.05" value="' + esc(Number(ex.shared_prefix_ratio ?? tmplEx.shared_prefix_ratio ?? 0.65)) + '" /></label>' +
      '<label><span>公共系统前缀 Tokens</span><input id="ov-sys-tokens" type="number" min="0" max="32768" step="256" value="' + esc(Number(ex.shared_system_tokens ?? tmplEx.shared_system_tokens ?? 0)) + '" /></label>' +
      '<label><span>单会话轮数</span><input id="ov-turns" type="number" min="1" max="50" value="' + esc(Number(ex.turns_per_user ?? tmplEx.turns_per_user ?? 4)) + '" /></label>' +
      '<label><span>单轮增量 Tokens</span><input id="ov-turn-delta" type="number" min="32" max="65536" step="64" placeholder="自动" value="' + esc(ex.turn_delta_tokens !== undefined ? ex.turn_delta_tokens : (tmplEx.turn_delta_tokens ?? "")) + '" /></label>' +
      '<label><span>并发会话数 (可选)</span><input id="ov-sessions" type="number" min="1" max="256" placeholder="自动" value="' + esc(ex.sessions !== undefined ? ex.sessions : (tmplEx.sessions ?? "")) + '" /></label>' +
      '<label><span>工具停顿 (ms)</span><input id="ov-tool-pause" type="number" min="0" max="5000" step="50" value="' + esc(defToolPause) + '" /></label>';
  } else if (isCodingTree) {
    extra += '<label><span>分支数</span><input id="ov-branch-factor" type="number" min="1" max="32" value="' + esc(Number(ex.branch_factor ?? tmplEx.branch_factor ?? 4)) + '" /></label>' +
      '<label><span>分支深度</span><input id="ov-branch-depth" type="number" min="1" max="16" value="' + esc(Number(ex.branch_depth ?? tmplEx.branch_depth ?? 2)) + '" /></label>';
  } else if (isGoodput) {
    extra += '<label><span>TTFT SLO (ms)</span><input id="ov-slo-ttft" type="number" min="50" step="50" value="' + esc(Number(ex.slo_ttft_ms ?? tmplEx.slo_ttft_ms ?? 2000)) + '" /></label>' +
      '<label><span>TPOT SLO (ms)</span><input id="ov-slo-tpot" type="number" min="5" step="5" value="' + esc(Number(ex.slo_tpot_ms ?? tmplEx.slo_tpot_ms ?? 50)) + '" /></label>';
  } else if (aid === "router_session_affinity_kv" && typeof buildRouterSessionTuneFieldsHtml === "function") {
    extra += buildRouterSessionTuneFieldsHtml(ex);
  }
  return engineField + extra;
}

function buildLadderBarHtml(atom, draft) {
  const aid = atom.atom_id;
  if (UTILITY_SINGLE_STAGE_ATOMS.has(aid)) return "";
  const ltype = getTuneLadderType(aid);
  let title = "快捷生成并发阶梯";
  let hint = "支持区间 1-10、步长 2-20:2 或列表 1, 2, 4, 8（最多 " + MAX_CUSTOM_STAGES + " 阶段）";
  let placeholder = "如 1-10 或 1, 2, 4, 8";
  let presets = ["1-10", "1, 2, 4, 8", "1, 4, 8, 16, 32"];
  if (ltype === "context_length") {
    title = "快捷生成上下文长度阶梯";
    hint = "支持 4k, 8k, 16k, 32k, 64k 或具体 Token 数（最多 " + MAX_CUSTOM_STAGES + " 阶段）";
    placeholder = "如 4k, 8k, 16k, 32k, 64k";
    presets = ["4k, 16k, 32k, 64k", "2k, 4k, 8k, 16k, 32k, 64k"];
  } else if (ltype === "prefix_ratio") {
    title = "快捷生成前缀共享率阶梯 (%)";
    hint = "输入 0~95 百分比列表或区间，如 0, 25, 50, 75, 90";
    placeholder = "如 0, 25, 50, 75, 90";
    presets = ["0, 50, 85", "0, 25, 50, 75, 90"];
  }
  const presetHtml = presets.map((p) =>
    '<button type="button" class="tune-chip-btn" data-tune-preset="' + esc(p) + '">' + esc(ltype === "prefix_ratio" ? (p + "%") : p) + '</button>'
  ).join("");
  const fbClass = draft.ladderTone === "error" ? "tune-ladder-fb is-error" : "tune-ladder-fb is-ok";
  const fbHtml = draft.ladderNote ? ('<p class="' + fbClass + '" role="status">' + esc(draft.ladderNote) + '</p>') : "";
  return '<section class="tune-section">' +
    '<div class="tune-section-head"><div><strong>' + esc(title) + '</strong><span class="tune-section-hint">' + esc(hint) + '</span></div>' +
    '<div class="tune-presets">' + presetHtml + '</div></div>' +
    '<div class="tune-ladder-row">' +
      '<input id="ov-ladder-input" type="text" placeholder="' + esc(placeholder) + '" value="" />' +
      '<label class="tune-check"><input id="ov-ladder-auto-reqs" type="checkbox" checked /><span>自动推算请求数</span></label>' +
      '<button type="button" class="btn btn--secondary btn--small" id="btn-ov-gen-ladder">生成阶段列表</button>' +
    '</div>' + fbHtml +
  '</section>';
}

function buildStageTableHtml(atom, draft) {
  const aid = atom.atom_id;
  const isUtility = UTILITY_SINGLE_STAGE_ATOMS.has(aid);
  const isPrefix = aid === "prefix_ratio_matrix";
  const isColdWarm = aid === "prefix_cold_warm_pair";
  const rows = draft.stages || [];
  const headCols =
    '<th class="tune-col-seq">#</th>' +
    '<th class="tune-col-label">阶段名称</th>' +
    (isPrefix ? '<th class="tune-col-num">共享率 %</th>' : "") +
    (isColdWarm ? '<th class="tune-col-phase">缓存相</th>' : "") +
    '<th class="tune-col-num">并发 c</th>' +
    '<th class="tune-col-num">请求数 n</th>' +
    '<th class="tune-col-tok">Prompt</th>' +
    '<th class="tune-col-num">Max</th>' +
    (isUtility ? "" : '<th class="tune-col-ops">操作</th>');

  const bodyRows = rows.map((row, idx) => {
    const focused = idx === draft.focusIdx ? " is-focused" : "";
    const ratioPct = Math.round(Number((row.extra_params && row.extra_params.shared_prefix_ratio) ?? 0) * 100);
    const phaseVal = String((row.extra_params && row.extra_params.phase) || "cold");
    const opsCell = isUtility ? "" : (
      '<td class="tune-col-ops">' +
        '<button type="button" class="tune-row-btn" data-tune-row-act="up" data-idx="' + idx + '"' + (idx === 0 ? " disabled" : "") + ' title="上移" aria-label="上移">' + iconSvg("ic-arrow-up", "ui-icon--xs") + '</button>' +
        '<button type="button" class="tune-row-btn" data-tune-row-act="down" data-idx="' + idx + '"' + (idx === rows.length - 1 ? " disabled" : "") + ' title="下移" aria-label="下移">' + iconSvg("ic-arrow-down", "ui-icon--xs") + '</button>' +
        '<button type="button" class="tune-row-btn" data-tune-row-act="dup" data-idx="' + idx + '"' + (rows.length >= MAX_CUSTOM_STAGES ? " disabled" : "") + ' title="复制阶段" aria-label="复制阶段">' + iconSvg("ic-copy", "ui-icon--xs") + '</button>' +
        '<button type="button" class="tune-row-btn" data-tune-row-act="del" data-idx="' + idx + '"' + (rows.length <= 1 ? " disabled" : "") + ' title="删除阶段" aria-label="删除阶段">' + iconSvg("ic-close", "ui-icon--xs") + '</button>' +
      '</td>'
    );
    return '<tr class="tune-row' + focused + '" data-stage-row="' + idx + '">' +
      '<td class="tune-col-seq">' + pad2(idx + 1) + '</td>' +
      '<td class="tune-col-label"><input type="text" data-idx="' + idx + '" data-field="stage_label" value="' + esc(row.stage_label || "") + '" placeholder="阶段 ' + (idx + 1) + '" /></td>' +
      (isPrefix ? '<td class="tune-col-num"><input type="number" min="0" max="95" step="5" data-idx="' + idx + '" data-field="shared_prefix_ratio" value="' + esc(ratioPct) + '" /></td>' : "") +
      (isColdWarm
        ? '<td class="tune-col-phase"><select data-idx="' + idx + '" data-field="phase">' +
            '<option value="cold"' + (phaseVal === "cold" ? " selected" : "") + '>冷缓存</option>' +
            '<option value="warm"' + (phaseVal === "warm" ? " selected" : "") + '>热缓存</option>' +
          '</select></td>'
        : "") +
      '<td class="tune-col-num"><input type="number" min="1" max="512" data-idx="' + idx + '" data-field="concurrency" value="' + esc(row.concurrency) + '" /></td>' +
      '<td class="tune-col-num"><input type="number" min="1" max="50000" data-idx="' + idx + '" data-field="num_requests" value="' + esc(row.num_requests) + '" /></td>' +
      '<td class="tune-col-tok"><input type="number" min="0" max="262144" step="256" data-idx="' + idx + '" data-field="prompt_tokens" value="' + esc(row.prompt_tokens) + '" /></td>' +
      '<td class="tune-col-num"><input type="number" min="0" max="32768" step="32" data-idx="' + idx + '" data-field="max_tokens" value="' + esc(row.max_tokens) + '" /></td>' +
      opsCell +
    '</tr>';
  }).join("");

  const addBtn = isUtility ? "" : (
    '<button type="button" class="btn btn--secondary btn--small" id="btn-ov-add-stage"' + (rows.length >= MAX_CUSTOM_STAGES ? " disabled" : "") + '>' +
      iconSvg("ic-plus", "ui-icon--xs") + '<span>添加阶段</span></button>'
  );
  return '<section class="tune-stage-wrap">' +
    '<div class="tune-section-head"><div><strong>各阶段独立参数</strong><span class="tune-section-hint">修改单行仅影响当前阶段，互不覆盖</span></div>' + addBtn + '</div>' +
    '<div class="tune-table-scroll"><table class="tune-table"><thead><tr>' + headCols + '</tr></thead><tbody id="tune-stage-tbody">' + bodyRows + '</tbody></table></div>' +
  '</section>';
}

function readClampedIntField(id, target, key, minV, maxV, clearOnEmpty) {
  const el = $(id);
  if (!el) return;
  const raw = String(el.value ?? "").trim();
  if (raw === "" || !Number.isFinite(Number(raw)) || Number(raw) < minV) { if (clearOnEmpty) delete target[key]; return; }
  target[key] = Math.max(minV, Math.min(maxV, Math.round(Number(raw))));
}

function readRangeRatioField(id, target, key) {
  const el = $(id);
  if (!el) return;
  const raw = String(el.value ?? "").trim();
  if (raw !== "" && Number.isFinite(Number(raw)) && Number(raw) >= 0) target[key] = Math.round(Math.min(0.95, Math.max(0, Number(raw))) * 1000) / 1000;
  else delete target[key];
}

function readSharedFieldsIntoDraft(atom, draft) {
  const aid = atom.atom_id;
  const eEl = $("ov-engine");
  if (eEl && !eEl.disabled) draft.engine = String(eEl.value || "");
  const rEl = $("ov-rate");
  if (rEl) {
    const rv = String(rEl.value || "").trim();
    if (rv && Number(rv) > 0) draft.extra.request_rate = Number(rv);
    else delete draft.extra.request_rate;
  }
  readRangeRatioField("ov-in-range", draft.extra, "input_range_ratio");
  readRangeRatioField("ov-out-range", draft.extra, "output_range_ratio");
  const calEl = $("ov-prompt-cal");
  if (calEl && (calEl.value === "auto" || calEl.value === "off")) draft.extra.prompt_length_calibration = calEl.value;
  const gmEl = $("ov-growth-mode");
  if (gmEl && (gmEl.value === "snowball" || gmEl.value === "fixed_budget")) draft.extra.context_growth_mode = gmEl.value;
  const pmEl = $("ov-prefix-mode");
  if (pmEl && (pmEl.value === "per_session" || pmEl.value === "shared_root")) draft.extra.session_prefix_mode = pmEl.value;
  const prEl = $("ov-prefix-ratio");
  if (prEl && String(prEl.value ?? "").trim() !== "" && Number.isFinite(Number(prEl.value))) {
    const minRatio = aid === "kv_cache_eviction_thrash" ? 0.3 : 0.1;
    draft.extra.shared_prefix_ratio = Math.round(Math.max(minRatio, Math.min(0.95, Number(prEl.value))) * 100) / 100;
  }
  readClampedIntField("ov-turn-delta", draft.extra, "turn_delta_tokens", 32, 65536, true);
  readClampedIntField("ov-dur", draft.extra, "duration_sec", 60, 86400, false);
  readClampedIntField("ov-pool-count", draft.extra, "pool_count", 2, 64, false);
  readClampedIntField("ov-sys-tokens", draft.extra, "shared_system_tokens", 0, 32768, false);
  readClampedIntField("ov-turns", draft.extra, "turns_per_user", 1, 50, false);
  readClampedIntField("ov-sessions", draft.extra, "sessions", 1, 256, true);
  readClampedIntField("ov-tool-pause", draft.extra, "tool_pause_ms", 0, 5000, false);
  readClampedIntField("ov-branch-factor", draft.extra, "branch_factor", 1, 32, false);
  readClampedIntField("ov-branch-depth", draft.extra, "branch_depth", 1, 16, false);
  readClampedIntField("ov-slo-ttft", draft.extra, "slo_ttft_ms", 50, 1000000, false);
  readClampedIntField("ov-slo-tpot", draft.extra, "slo_tpot_ms", 5, 1000000, false);
  if (aid === "router_session_affinity_kv" && typeof readRouterSessionTuneFieldsIntoDraft === "function") {
    readRouterSessionTuneFieldsIntoDraft(draft);
  }
}

function generateLadderStages(atom, draft, rawText) {
  readSharedFieldsIntoDraft(atom, draft);
  const aid = atom.atom_id;
  const baseTmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{}];
  const base = draft.stages[0] || cloneTuneObj(baseTmpls[0]);
  const autoEl = $("ov-ladder-auto-reqs");
  const autoReqs = autoEl ? Boolean(autoEl.checked) : true;
  const ltype = getTuneLadderType(aid);

  if (ltype === "context_length") {
    const lens = parseRangeStepsInput(rawText, { allowK: true, minVal: 256, maxVal: 262144 });
    if (!lens.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入有效上下文长度，例如 4k, 8k, 16k, 32k, 64k"; return false; }
    draft.stages = lens.map((ptok) => {
      const lbl = ptok >= 1024 && ptok % 1024 === 0 ? (Math.round(ptok / 1024) + "K 上下文") : (ptok + " 上下文");
      const conc = ptok >= 65536 ? 1 : (ptok >= 32768 ? 2 : Number(base.concurrency || 4));
      return Object.assign(cloneTuneObj(base), { template_suffix: String(baseTmpls[0].stage_suffix || ""), stage_label: lbl, prompt_tokens: ptok, concurrency: conc, num_requests: autoReqs ? Math.max(2, conc * 2) : Number(base.num_requests || 8) });
    });
  } else if (ltype === "prefix_ratio") {
    const pcts = parseRangeStepsInput(rawText, { minVal: 0, maxVal: 95 });
    if (!pcts.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入 0~95 的百分比列表，例如 0, 25, 50, 75, 90"; return false; }
    draft.stages = pcts.map((pct) => {
      const row = cloneTuneObj(base);
      row.template_suffix = String(baseTmpls[0].stage_suffix || "");
      row.stage_label = "共享 " + pct + "%";
      row.extra_params = Object.assign({}, row.extra_params || {}, { shared_prefix_ratio: Math.round(pct) / 100 });
      return row;
    });
  } else {
    const steps = parseRangeStepsInput(rawText, { minVal: 1, maxVal: 512 });
    if (!steps.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入有效并发阶梯，例如 1-10 或 1, 2, 4, 8"; return false; }
    const isMultiTemplateHetero = baseTmpls.length > 1 && !PURE_CONCURRENCY_LADDER_ATOMS.has(aid);
    if (isMultiTemplateHetero) {
      const generated = [];
      for (const c of steps) {
        const cTag = c === 1 ? "单路 c=1" : ("并发 " + c);
        for (const t of baseTmpls) {
          const baseLbl = String(t.stage_label || t.stage_suffix || aid);
          generated.push({ template_suffix: String(t.stage_suffix || ""), stage_suffix: String(t.stage_suffix || aid), stage_label: steps.length === 1 ? baseLbl : (baseLbl + " · " + cTag), profile: t.profile, concurrency: c, num_requests: autoReqs ? scaledStepRequestsClient(t, c) : Number(t.num_requests || 8), prompt_tokens: Number(t.prompt_tokens ?? 0), max_tokens: Number(t.max_tokens ?? 0), estimated_duration_sec: Number(t.estimated_duration_sec || 60), extra_params: cloneTuneObj(t.extra_params || {}) });
        }
      }
      const truncated = generated.length > MAX_CUSTOM_STAGES;
      draft.stages = generated.slice(0, MAX_CUSTOM_STAGES);
      draft.focusIdx = -1;
      draft.ladderTone = "ok";
      draft.ladderNote = truncated
        ? ("原正交展开共 " + generated.length + " 个阶段，已按上限截断至 " + MAX_CUSTOM_STAGES + " 个阶段，可继续逐行微调。")
        : ("已正交生成 " + draft.stages.length + " 个阶段（保留全部异构子模板），可继续逐行微调。");
      return true;
    }
    const baseTmpl0 = baseTmpls[0] || base;
    draft.stages = steps.map((c) => Object.assign(cloneTuneObj(base), { template_suffix: String(baseTmpl0.stage_suffix || ""), stage_label: c === 1 ? "单路 (c=1)" : ("并发 " + c), concurrency: c, num_requests: autoReqs ? scaledStepRequestsClient(baseTmpl0, c) : Number(base.num_requests || 8) }));
  }
  draft.focusIdx = -1;
  draft.ladderTone = "ok";
  draft.ladderNote = "已生成 " + draft.stages.length + " 个阶段，可继续逐行微调任意参数。";
  return true;
}

function appendNextStageToDraft(atom, draft) {
  if (draft.stages.length >= MAX_CUSTOM_STAGES) return;
  readSharedFieldsIntoDraft(atom, draft);
  const last = draft.stages[draft.stages.length - 1];
  const next = cloneTuneObj(last);
  const ltype = getTuneLadderType(atom.atom_id);
  if (ltype === "context_length") {
    next.prompt_tokens = Math.min(262144, Math.max(4096, Number(last.prompt_tokens || 4096) * 2));
    next.stage_label = (next.prompt_tokens >= 1024 && next.prompt_tokens % 1024 === 0 ? Math.round(next.prompt_tokens / 1024) + "K" : String(next.prompt_tokens)) + " 上下文";
  } else if (ltype === "prefix_ratio") {
    const curPct = Math.round(Number((last.extra_params && last.extra_params.shared_prefix_ratio) ?? 0) * 100);
    const nextPct = Math.min(95, curPct + 10);
    next.extra_params = Object.assign({}, next.extra_params || {}, { shared_prefix_ratio: nextPct / 100 });
    next.stage_label = "共享 " + nextPct + "%";
  } else if (atom.atom_id === "prefix_cold_warm_pair") {
    const nextPhase = String((last.extra_params && last.extra_params.phase) || "cold") === "cold" ? "warm" : "cold";
    next.extra_params = Object.assign({}, next.extra_params || {}, { phase: nextPhase, warmup_requests: nextPhase === "warm" ? 2 : 0 });
    next.template_suffix = nextPhase === "warm" ? "prefix_warm" : "prefix_cold";
    next.stage_label = nextPhase === "warm" ? "热缓存阶段" : "冷缓存阶段";
  } else {
    const prev = draft.stages.length >= 2 ? Number(draft.stages[draft.stages.length - 2].concurrency || 0) : 0;
    const curC = Number(last.concurrency || 1);
    const delta = prev > 0 && curC > prev ? (curC - prev) : Math.max(1, curC);
    next.concurrency = Math.min(512, curC + delta);
    next.num_requests = Math.max(Number(last.num_requests || 1), next.concurrency * 2);
    next.stage_label = "并发 " + next.concurrency;
  }
  draft.stages.push(next);
  draft.focusIdx = draft.stages.length - 1;
}

function buildCompactSharedExtra(atom, draft) {
  const aid = atom.atom_id;
  const tmpl = (Array.isArray(atom.stage_templates) && atom.stage_templates[0]) || {};
  const tmplEx = tmpl.extra_params || {};
  const isSingleMode = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
  const recipeId = ui.qpRecipe ? String(ui.qpRecipe.value || "") : "";
  const baseToolPause = isSingleMode ? 0 : Number(tmplEx.tool_pause_ms ?? 250);
  const out = {};
  const ex = draft.extra || {};
  if (ex.request_rate !== undefined && Number(ex.request_rate) > 0 && Number(ex.request_rate) !== Number(tmplEx.request_rate)) {
    out.request_rate = Number(ex.request_rate);
  }
  if (ex.input_range_ratio !== undefined && Math.abs(Number(ex.input_range_ratio) - Number(tmplEx.input_range_ratio ?? 0)) > 1e-6) {
    out.input_range_ratio = Number(ex.input_range_ratio);
  }
  if (ex.output_range_ratio !== undefined && Math.abs(Number(ex.output_range_ratio) - Number(tmplEx.output_range_ratio ?? 0)) > 1e-6) {
    out.output_range_ratio = Number(ex.output_range_ratio);
  }
  if (ex.prompt_length_calibration && ex.prompt_length_calibration !== String(tmplEx.prompt_length_calibration ?? "off")) {
    out.prompt_length_calibration = ex.prompt_length_calibration;
  }
  if (aid === "soak_endurance_stability" && Number(ex.duration_sec) >= 60) {
    const defSoak = recipeId === "soak_24h_unattended" ? 86400 : Number(tmplEx.duration_sec || 300);
    const durVal = Math.min(86400, Math.round(Number(ex.duration_sec)));
    if (durVal !== defSoak) out.duration_sec = durVal;
  }
  if (aid === "kv_cache_eviction_thrash") {
    if (ex.pool_count !== undefined && Number(ex.pool_count) !== Number(tmplEx.pool_count ?? 3)) out.pool_count = Number(ex.pool_count);
    if (ex.shared_prefix_ratio !== undefined && Math.abs(Number(ex.shared_prefix_ratio) - Number(tmplEx.shared_prefix_ratio ?? 0.8)) > 1e-6) {
      out.shared_prefix_ratio = Number(ex.shared_prefix_ratio);
    }
  }
  if (aid === "coding_multiturn_session") {
    if (ex.session_prefix_mode && ex.session_prefix_mode !== String(tmplEx.session_prefix_mode ?? "shared_root")) out.session_prefix_mode = ex.session_prefix_mode;
    if (ex.context_growth_mode && ex.context_growth_mode !== String(tmplEx.context_growth_mode ?? "fixed_budget")) out.context_growth_mode = ex.context_growth_mode;
    if (ex.turn_delta_tokens !== undefined && Number(ex.turn_delta_tokens) !== Number(tmplEx.turn_delta_tokens)) out.turn_delta_tokens = Number(ex.turn_delta_tokens);
    if (ex.shared_prefix_ratio !== undefined && Math.abs(Number(ex.shared_prefix_ratio) - Number(tmplEx.shared_prefix_ratio ?? 0.65)) > 1e-6) {
      out.shared_prefix_ratio = Number(ex.shared_prefix_ratio);
    }
    if (ex.shared_system_tokens !== undefined && Number(ex.shared_system_tokens) !== Number(tmplEx.shared_system_tokens ?? 0)) out.shared_system_tokens = Number(ex.shared_system_tokens);
    if (ex.turns_per_user !== undefined && Number(ex.turns_per_user) !== Number(tmplEx.turns_per_user ?? 4)) out.turns_per_user = Number(ex.turns_per_user);
    if (ex.sessions !== undefined && Number(ex.sessions) !== Number(tmplEx.sessions)) out.sessions = Number(ex.sessions);
    if (ex.tool_pause_ms !== undefined && Number(ex.tool_pause_ms) !== baseToolPause) out.tool_pause_ms = Number(ex.tool_pause_ms);
  }
  if (aid === "coding_branching_tree") {
    if (ex.branch_factor !== undefined && Number(ex.branch_factor) !== Number(tmplEx.branch_factor ?? 4)) out.branch_factor = Number(ex.branch_factor);
    if (ex.branch_depth !== undefined && Number(ex.branch_depth) !== Number(tmplEx.branch_depth ?? 2)) out.branch_depth = Number(ex.branch_depth);
  }
  if (aid === "goodput_concurrency_sweep") {
    if (ex.slo_ttft_ms !== undefined && Number(ex.slo_ttft_ms) !== Number(tmplEx.slo_ttft_ms ?? 2000)) out.slo_ttft_ms = Number(ex.slo_ttft_ms);
    if (ex.slo_tpot_ms !== undefined && Number(ex.slo_tpot_ms) !== Number(tmplEx.slo_tpot_ms ?? 50)) out.slo_tpot_ms = Number(ex.slo_tpot_ms);
  }
  if (aid === "router_session_affinity_kv" && typeof buildCompactRouterSessionExtra === "function") {
    buildCompactRouterSessionExtra(ex, tmplEx, out);
  }
  return out;
}

function stagesMatchDefaults(atom, rows, defaultStages) {
  if (rows.length !== defaultStages.length) return false;
  const aid = atom.atom_id;
  return rows.every((r, idx) => {
    const d = defaultStages[idx];
    if (!d) return false;
    if (Number(r.concurrency) !== Number(d.concurrency)) return false;
    if (Number(r.num_requests) !== Number(d.num_requests)) return false;
    if (Number(r.prompt_tokens) !== Number(d.prompt_tokens)) return false;
    if (Number(r.max_tokens) !== Number(d.max_tokens)) return false;
    if (String(r.stage_label || "").trim() !== String(d.stage_label || "").trim()) return false;
    if (String(r.template_suffix || "") && String(d.template_suffix || "") && String(r.template_suffix) !== String(d.template_suffix)) return false;
    const rex = r.extra_params || {}, dex = d.extra_params || {};
    if (aid === "prefix_ratio_matrix" && Math.abs(Number(rex.shared_prefix_ratio ?? 0) - Number(dex.shared_prefix_ratio ?? 0)) > 1e-6) return false;
    if (aid === "prefix_cold_warm_pair" && (String(rex.phase || "") !== String(dex.phase || "") || Number(rex.warmup_requests ?? 0) !== Number(dex.warmup_requests ?? 0))) return false;
    if (aid === "disaggregated_pd_transfer" && String(rex.pd_phase || "") !== String(dex.pd_phase || "")) return false;
    return true;
  });
}

function resolveRowTemplateSuffix(atom, row) {
  const aid = atom.atom_id;
  const ex = row.extra_params || {};
  if (aid === "prefix_cold_warm_pair" && ex.phase) return ex.phase === "warm" ? "prefix_warm" : "prefix_cold";
  if (aid === "disaggregated_pd_transfer" && ex.pd_phase) return ex.pd_phase === "decode_pool_bandwidth" ? "pd_decode_pool" : "pd_kv_transfer";
  return String(row.template_suffix || "").trim();
}

function buildAppliedOverridePayload(atom, draft) {
  const aid = atom.atom_id;
  const baseTmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{}];
  const isSingleStream = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
  const scale = (typeof INTENSITY_SCALES !== "undefined" && typeof composeIntensity !== "undefined" ? INTENSITY_SCALES[composeIntensity] : 1.0) || 1.0;
  const recipeId = ui.qpRecipe ? String(ui.qpRecipe.value || "") : "";
  const defaultStages = resolveClientAtomStages(atom, {}, { isSingleStream, scale, recipeId });
  const sharedExtra = buildCompactSharedExtra(atom, draft);
  const rows = draft.stages || [];
  const next = {};
  if (draft.engine) next.engine = draft.engine;
  if (aid === "router_session_affinity_kv" && typeof draft.includeUnpinnedControl === "boolean") next.include_unpinned_control = draft.includeUnpinnedControl;
  if (Object.keys(sharedExtra).length) next.extra_params = sharedExtra;

  // Keep single-stage scalar override lean when a single-stage atom stays single-stage
  // with unchanged stage_label; compare against intensity-scaled defaults so quick/heavy align.
  if (baseTmpls.length === 1 && rows.length === 1 && !UTILITY_SINGLE_STAGE_ATOMS.has(aid)) {
    const r = rows[0];
    const defRow = defaultStages[0] || baseTmpls[0];
    const curLabel = String(r.stage_label || "").trim();
    const defLabel = String(defRow.stage_label || "").trim();
    if (curLabel === defLabel) {
      if (Number(r.concurrency) !== Number(defRow.concurrency) || (draft.forceSingleConc && Number(r.concurrency) === 1)) {
        next.concurrency = Math.max(1, Math.round(Number(r.concurrency) || 1));
      }
      if (Number(r.num_requests) !== Number(defRow.num_requests)) next.num_requests = Math.max(1, Math.round(Number(r.num_requests) || 1));
      if (Number(r.prompt_tokens) !== Number(defRow.prompt_tokens ?? 0)) next.prompt_tokens = Math.max(0, Math.round(Number(r.prompt_tokens) || 0));
      if (Number(r.max_tokens) !== Number(defRow.max_tokens ?? 0)) next.max_tokens = Math.max(0, Math.round(Number(r.max_tokens) || 0));
      if (!Object.keys(next).length) return null;
      if (!next.extra_params) next.extra_params = {};
      return next;
    }
  }

  if (!Object.keys(next).length && stagesMatchDefaults(atom, rows, defaultStages)) return null;

  next.stages = rows.slice(0, MAX_CUSTOM_STAGES).map((r) => {
    const item = {
      concurrency: Math.max(1, Math.round(Number(r.concurrency) || 1)),
      num_requests: Math.max(1, Math.round(Number(r.num_requests) || 1)),
      prompt_tokens: Math.max(0, Math.round(Number(r.prompt_tokens) || 0)),
      max_tokens: Math.max(0, Math.round(Number(r.max_tokens) || 0)),
    };
    if (String(r.stage_label || "").trim()) item.stage_label = String(r.stage_label).trim();
    const tSuf = resolveRowTemplateSuffix(atom, r);
    if (tSuf) item.template_suffix = tSuf;
    const rowEx = {};
    const ex = r.extra_params || {};
    if (aid === "prefix_ratio_matrix" && ex.shared_prefix_ratio !== undefined) rowEx.shared_prefix_ratio = Number(ex.shared_prefix_ratio);
    if (aid === "prefix_cold_warm_pair" && ex.phase) {
      rowEx.phase = String(ex.phase);
      if (ex.warmup_requests !== undefined) rowEx.warmup_requests = Number(ex.warmup_requests);
    }
    if (aid === "disaggregated_pd_transfer" && ex.pd_phase) rowEx.pd_phase = String(ex.pd_phase);
    if (Object.keys(rowEx).length) item.extra_params = rowEx;
    return item;
  });
  return next;
}

function updateTuneSummaryText(draft) {
  const el = $("tune-summary-note");
  if (!el || !draft) return;
  const totalReqs = (draft.stages || []).reduce((s, r) => s + Math.max(0, Number(r.num_requests || 0)), 0);
  el.textContent = "共 " + (draft.stages || []).length + " 阶段 · 合计 " + totalReqs + " 请求";
}

function renderAtomOverridePanel() {
  if (!ui.atomOverridePanel) return;
  if (!editingOverrideAtomId) {
    if (!ui.atomTuneDialog) ui.atomOverridePanel.hidden = true;
    return;
  }
  const atom = (catalogCache.atoms || []).find((a) => a.atom_id === editingOverrideAtomId);
  if (!atom) {
    closeAtomTuneDialog();
    return;
  }
  if (!tuneDraftState || tuneDraftState.atomId !== atom.atom_id) {
    tuneDraftState = buildTuneDraftForAtom(atom, editingOverrideFocusIdx);
  }
  const draft = tuneDraftState;
  const isUtility = UTILITY_SINGLE_STAGE_ATOMS.has(atom.atom_id);
  const titleText = cleanCatalogTitle(atom.title || atom.atom_id);
  const countBadge = isUtility ? "1 阶段" : (draft.stages.length + " / " + MAX_CUSTOM_STAGES + " 阶段");
  const singleStreamBtn = isUtility ? "" : '<button class="btn btn--ghost btn--small" type="button" id="btn-ov-single-stream">设为单路 (c=1)</button>';

  ui.atomOverridePanel.hidden = false;
  ui.atomOverridePanel.innerHTML =
    '<header class="modal-header tune-dialog-head">' +
      '<div class="modal-head-main">' +
        '<span class="modal-emblem" aria-hidden="true">' + iconSvg("ic-tune", "ui-icon--sm") + '</span>' +
        '<div class="modal-head-copy">' +
          '<div class="tune-head-title-row"><h2 id="atom-tune-dialog-title">调参：' + esc(titleText) + '</h2>' +
          '<span class="bp-stage-tag bp-stage-tag--count">' + esc(countBadge) + '</span></div>' +
          '<p class="dialog-sub">' + esc(atom.atom_id) + ' · 公共参数与各阶段参数分离编辑</p>' +
        '</div>' +
      '</div>' +
      '<button class="dialog-close-btn" type="button" id="btn-ov-close" aria-label="关闭调参">' + iconSvg("ic-close", "ui-icon--xs") + '</button>' +
    '</header>' +
    '<div class="modal-body tune-dialog-body">' +
      (typeof renderStageDualAxisPreviewSvg === "function" ? renderStageDualAxisPreviewSvg(draft.stages, draft.focusIdx) : "") +
      '<section class="tune-section"><div class="tune-section-head"><div><strong>公共参数</strong><span class="tune-section-hint">编辑后可一键同步覆盖至本原子全部阶段</span></div></div>' +
      (typeof buildSharedStageSyncNoticeHtml === "function" ? buildSharedStageSyncNoticeHtml(draft) : "") +
      '<div class="tune-shared-grid">' + buildSharedFieldsHtml(atom, draft) + '</div></section>' +
      buildLadderBarHtml(atom, draft) + buildStageTableHtml(atom, draft) +
    '</div>' +
    '<footer class="modal-footer tune-dialog-foot">' +
      '<div class="tune-foot-left">' + singleStreamBtn +
        '<button class="btn btn--ghost btn--small" type="button" id="btn-ov-reset">恢复默认</button>' +
      '</div>' +
      '<div class="modal-footer-actions">' +
        '<span class="tune-summary-note" id="tune-summary-note"></span>' +
        '<button class="btn btn--ghost btn--small" type="button" id="btn-ov-cancel">取消</button>' +
        '<button class="btn btn--primary btn--small" type="button" id="btn-ov-apply">应用到蓝图</button>' +
      '</div>' +
    '</footer>';

  updateTuneSummaryText(draft);

  const closeBtn = $("btn-ov-close");
  if (closeBtn) closeBtn.addEventListener("click", closeAtomTuneDialog);
  const syncBtn = $("btn-ov-sync-shared-stages");
  if (syncBtn && typeof applySharedParamsToStages === "function") syncBtn.addEventListener("click", () => {
    readSharedFieldsIntoDraft(atom, draft); applySharedParamsToStages(atom, draft); renderAtomOverridePanel(); showToast("已将公共参数同步至全部阶段", "ok");
  });
  const cancelBtn = $("btn-ov-cancel");
  if (cancelBtn) cancelBtn.addEventListener("click", closeAtomTuneDialog);
  const resetBtn = $("btn-ov-reset");
  if (resetBtn) resetBtn.addEventListener("click", () => {
    clearAtomOverridesFor(atom.atom_id);
    closeAtomTuneDialog();
    resetFlowForChoiceChange();
    syncPolicyUi();
    renderExecutionBlueprint();
    showToast("已恢复原子默认参数", "ok");
  });
  const ssBtn = $("btn-ov-single-stream");
  if (ssBtn) ssBtn.addEventListener("click", () => {
    readSharedFieldsIntoDraft(atom, draft);
    draft.forceSingleConc = true;
    const baseTmpls = Array.isArray(atom.stage_templates) && atom.stage_templates.length ? atom.stage_templates : [{}];
    const bySuffix = new Map(baseTmpls.map((t) => [String(t.stage_suffix || ""), t]));
    if (PURE_CONCURRENCY_LADDER_ATOMS.has(atom.atom_id) || baseTmpls.length === 1) {
      const baseTmpl = baseTmpls[0] || draft.stages[0];
      const row = cloneTuneObj(draft.stages[0] || baseTmpl);
      row.template_suffix = String(baseTmpl.stage_suffix || "");
      row.concurrency = 1;
      row.num_requests = scaledStepRequestsClient(baseTmpl, 1);
      row.stage_label = PURE_CONCURRENCY_LADDER_ATOMS.has(atom.atom_id) ? "单路 (c=1)" : String(baseTmpl.stage_label || "");
      draft.stages = [row];
      draft.focusIdx = 0;
      draft.ladderNote = "已切换为单路 (c=1) 阶段配置。";
    } else {
      draft.stages = (draft.stages || []).map((r, idx) => {
        const matched = (r.template_suffix && bySuffix.get(r.template_suffix)) || baseTmpls[idx] || baseTmpls[0];
        const nextRow = cloneTuneObj(r);
        nextRow.concurrency = 1;
        nextRow.num_requests = scaledStepRequestsClient(matched, 1);
        if (baseTmpls.length === 1 && !String(nextRow.stage_label || "").trim()) nextRow.stage_label = "";
        return nextRow;
      });
      draft.focusIdx = 0;
      draft.ladderNote = draft.stages.length > 1
        ? ("已将全部 " + draft.stages.length + " 个阶段设为单路 (c=1)，保留各自异构子模板。")
        : "已切换为单路 (c=1) 阶段配置。";
    }
    if (atom.atom_id === "coding_multiturn_session") draft.extra.tool_pause_ms = 0;
    draft.ladderTone = "ok";
    renderAtomOverridePanel();
  });
  const genBtn = $("btn-ov-gen-ladder");
  if (genBtn) genBtn.addEventListener("click", () => {
    const inp = $("ov-ladder-input");
    generateLadderStages(atom, draft, inp ? inp.value : "");
    renderAtomOverridePanel();
  });
  const ladderInp = $("ov-ladder-input");
  if (ladderInp) ladderInp.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      generateLadderStages(atom, draft, ladderInp.value);
      renderAtomOverridePanel();
    }
  });
  const addBtn = $("btn-ov-add-stage");
  if (addBtn) addBtn.addEventListener("click", () => {
    appendNextStageToDraft(atom, draft);
    renderAtomOverridePanel();
  });
  const applyBtn = $("btn-ov-apply");
  if (applyBtn) applyBtn.addEventListener("click", () => {
    if (typeof checkRouterSessionTuneBeforeApply === "function" && !checkRouterSessionTuneBeforeApply(atom.atom_id)) return;
    readSharedFieldsIntoDraft(atom, draft);
    clearAtomOverridesFor(atom.atom_id);
    const applied = buildAppliedOverridePayload(atom, draft);
    if (applied) state.atomOverrides[atom.atom_id] = applied;
    closeAtomTuneDialog();
    resetFlowForChoiceChange(); syncPolicyUi(); renderExecutionBlueprint();
    showToast(applied ? "已更新阶段参数" : "参数与默认一致，无需覆盖", "ok");
  });

  if (typeof ui.atomOverridePanel.querySelectorAll === "function") {
    ui.atomOverridePanel.querySelectorAll("[data-tune-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = btn.getAttribute("data-tune-preset") || "";
        generateLadderStages(atom, draft, val);
        renderAtomOverridePanel();
      });
    });
    ui.atomOverridePanel.querySelectorAll("[data-tune-row-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        readSharedFieldsIntoDraft(atom, draft);
        const act = btn.getAttribute("data-tune-row-act");
        const idx = Number(btn.getAttribute("data-idx"));
        const arr = draft.stages;
        if (act === "up" && idx > 0) { [arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]]; draft.focusIdx = idx - 1; }
        else if (act === "down" && idx < arr.length - 1) { [arr[idx], arr[idx + 1]] = [arr[idx + 1], arr[idx]]; draft.focusIdx = idx + 1; }
        else if (act === "dup" && arr.length < MAX_CUSTOM_STAGES) { arr.splice(idx + 1, 0, cloneTuneObj(arr[idx])); draft.focusIdx = idx + 1; }
        else if (act === "del" && arr.length > 1) { arr.splice(idx, 1); draft.focusIdx = Math.min(idx, arr.length - 1); }
        renderAtomOverridePanel();
      });
    });
    const tbody = $("tune-stage-tbody");
    if (tbody) {
      const syncCell = (ev) => {
        const el = ev.target;
        if (!el || !el.getAttribute) return;
        const idx = Number(el.getAttribute("data-idx"));
        const field = el.getAttribute("data-field");
        const row = draft.stages[idx];
        if (!row || !field) return;
        if (field === "stage_label") row.stage_label = String(el.value || "");
        else if (field === "shared_prefix_ratio") {
          const pct = Math.max(0, Math.min(95, Number(el.value) || 0));
          row.extra_params = Object.assign({}, row.extra_params || {}, { shared_prefix_ratio: Math.round(pct) / 100 });
        } else if (field === "phase") {
          const ph = el.value === "warm" ? "warm" : "cold";
          row.extra_params = Object.assign({}, row.extra_params || {}, { phase: ph, warmup_requests: ph === "warm" ? 2 : 0 });
          row.template_suffix = ph === "warm" ? "prefix_warm" : "prefix_cold";
        } else {
          const minV = (field === "concurrency" || field === "num_requests") ? 1 : 0;
          row[field] = Math.max(minV, Math.round(Number(el.value) || 0));
        }
        updateTuneSummaryText(draft);
      };
      tbody.addEventListener("input", syncCell);
      tbody.addEventListener("change", syncCell);
    }
  }
}

function inferTemplateSuffixForClonedStage(atom, stage, idx, total) {
  const baseTmpls = Array.isArray(atom.stage_templates) ? atom.stage_templates : [];
  if (!baseTmpls.length) return "";
  const bySuffix = new Map(baseTmpls.map((t) => [String(t.stage_suffix || ""), t]));
  const ex = (stage && stage.extra_params) || {};
  const explicit = String(ex.template_suffix || "").trim();
  if (explicit && bySuffix.has(explicit)) return explicit;
  if (atom.atom_id === "prefix_cold_warm_pair" && ex.phase) return ex.phase === "warm" ? "prefix_warm" : "prefix_cold";
  if (atom.atom_id === "disaggregated_pd_transfer" && ex.pd_phase) return ex.pd_phase === "decode_pool_bandwidth" ? "pd_decode_pool" : "pd_kv_transfer";
  const rawSuffix = String((stage && stage.stage_name) || "").replace(/^\d+_/, "");
  if (rawSuffix) {
    if (bySuffix.has(rawSuffix)) return rawSuffix;
    const prefixHit = baseTmpls.find((t) => t.stage_suffix && rawSuffix.startsWith(t.stage_suffix + "_"));
    if (prefixHit) return String(prefixHit.stage_suffix);
  }
  return (total === baseTmpls.length && baseTmpls[idx]) ? String(baseTmpls[idx].stage_suffix || "") : String(baseTmpls[0].stage_suffix || "");
}

function restoreOverridesFromClonedStages(stages, atomMap) {
  const byAtom = new Map();
  for (const s of (Array.isArray(stages) ? stages : [])) {
    const aid = s && s.extra_params && s.extra_params.atom_id;
    if (!aid) continue;
    if (!byAtom.has(aid)) byAtom.set(aid, []);
    byAtom.get(aid).push(s);
  }
  byAtom.forEach((atomStages, aid) => {
    const atom = atomMap.get(aid);
    if (!atom || UTILITY_SINGLE_STAGE_ATOMS.has(aid)) return;
    const isSingleStream = typeof composeIntensity !== "undefined" && composeIntensity === "single_stream";
    const scale = (typeof INTENSITY_SCALES !== "undefined" && typeof composeIntensity !== "undefined" ? INTENSITY_SCALES[composeIntensity] : 1.0) || 1.0;
    const defaultStages = resolveClientAtomStages(atom, {}, { isSingleStream, scale });
    const inferredSuffixes = atomStages.map((s, idx) => inferTemplateSuffixForClonedStage(atom, s, idx, atomStages.length));
    const differsCount = atomStages.length !== defaultStages.length;
    const differsParam = atomStages.some((s, idx) => {
      const t = defaultStages[idx];
      if (!t) return true;
      const ex = s.extra_params || {}, tex = t.extra_params || {};
      if (Number(s.concurrency) !== Number(t.concurrency) || Number(s.num_requests) !== Number(t.num_requests)) return true;
      if (Number(s.prompt_tokens) !== Number(t.prompt_tokens) || Number(s.max_tokens) !== Number(t.max_tokens)) return true;
      if (s.stage_label && String(s.stage_label).trim() !== String(t.stage_label || "").trim()) return true;
      if (inferredSuffixes[idx] && t.template_suffix && inferredSuffixes[idx] !== t.template_suffix) return true;
      if (aid === "prefix_ratio_matrix" && ex.shared_prefix_ratio !== undefined && Math.abs(Number(ex.shared_prefix_ratio) - Number(tex.shared_prefix_ratio ?? 0)) > 1e-6) return true;
      if (aid === "prefix_cold_warm_pair" && ((ex.phase && String(ex.phase) !== String(tex.phase || "")) || (ex.warmup_requests !== undefined && Number(ex.warmup_requests) !== Number(tex.warmup_requests ?? 0)))) return true;
      if (aid === "disaggregated_pd_transfer" && ex.pd_phase && String(ex.pd_phase) !== String(tex.pd_phase || "")) return true;
      return false;
    });
    if (!differsCount && !differsParam) return;
    const prev = state.atomOverrides[aid] || {};
    const restoredStages = atomStages.slice(0, MAX_CUSTOM_STAGES).map((s, idx) => {
      const item = {
        concurrency: Math.max(1, Number(s.concurrency) || 1),
        num_requests: Math.max(1, Number(s.num_requests) || 1),
        prompt_tokens: Math.max(0, Number(s.prompt_tokens) || 0),
        max_tokens: Math.max(0, Number(s.max_tokens) || 0),
      };
      if (s.stage_label) item.stage_label = String(s.stage_label);
      if (inferredSuffixes[idx]) item.template_suffix = inferredSuffixes[idx];
      const ex = s.extra_params || {};
      const rowEx = {};
      if (aid === "prefix_ratio_matrix" && ex.shared_prefix_ratio !== undefined) rowEx.shared_prefix_ratio = Number(ex.shared_prefix_ratio);
      if (aid === "prefix_cold_warm_pair" && ex.phase) {
        rowEx.phase = String(ex.phase);
        if (ex.warmup_requests !== undefined) rowEx.warmup_requests = Number(ex.warmup_requests);
      }
      if (aid === "disaggregated_pd_transfer" && ex.pd_phase) rowEx.pd_phase = String(ex.pd_phase);
      if (Object.keys(rowEx).length) item.extra_params = rowEx;
      return item;
    });
    state.atomOverrides[aid] = Object.assign({}, prev, { stages: restoredStages });
  });
}
