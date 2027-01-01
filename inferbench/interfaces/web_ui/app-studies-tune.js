"use strict";
// Step 2 Workload Tuning Matrix, Execution Policy & 740px Right Slide-Over Drawer for Study Creation Studio.
// Reuses global stage expansion helpers from app-compose-helpers.js with standalone fallbacks.

(function (globalScope) {
  const MAX_STAGES = typeof MAX_CUSTOM_STAGES !== "undefined" ? MAX_CUSTOM_STAGES : 32;
  const UTILITY_ATOMS = typeof UTILITY_SINGLE_STAGE_ATOMS !== "undefined" ? UTILITY_SINGLE_STAGE_ATOMS : new Set(["env_probe_and_liveness", "cache_cleanup"]);
  const SCALE_MAP = typeof INTENSITY_SCALES !== "undefined" ? INTENSITY_SCALES : { single_stream: 0.5, quick: 0.5, standard: 1.0, heavy: 2.0 };
  const EXCLUDED_ATOMS = new Set(["env_probe", "env_probe_and_liveness"]);
  const _byId = (id) => (typeof $ === "function" ? $(id) : (typeof document !== "undefined" ? document.getElementById(id) : null));
  const _clone = (v) => (v && typeof v === "object" ? JSON.parse(JSON.stringify(v)) : v);
  const _pad2 = (n) => (n < 10 ? "0" + n : String(n));
  const _esc = (v) => (typeof esc === "function" ? esc(v) : String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;"));
  const _fmtDur = (sec) => { const s = Math.max(0, Math.round(Number(sec || 0))); return s >= 3600 ? (s / 3600).toFixed(1) + "h" : (s >= 120 ? (s / 60).toFixed(1) + "m" : s + "s"); };
  const _fmtTok = (tok) => { const n = Number(tok || 0); return n >= 1024 && n % 1024 === 0 ? Math.round(n / 1024) + "K" : String(n); };
  const _ico = (name, cls) => (typeof iconSvg === "function" ? iconSvg(name, cls || "ui-icon--xs") : '<svg class="ui-icon ' + _esc(cls || "ui-icon--xs") + '" viewBox="0 0 24 24" aria-hidden="true"><use href="#' + _esc(name) + '"></use></svg>');
  const _cleanTitle = (raw) => (globalScope.InferBenchStageDisplay && typeof globalScope.InferBenchStageDisplay.cleanTitle === "function")
    ? globalScope.InferBenchStageDisplay.cleanTitle(raw)
    : (typeof cleanCatalogTitle === "function" ? cleanCatalogTitle(raw) : String(raw || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(raw || ""));
  const _ladderType = (aid) => (aid === "context_length_ladder" ? "context_length" : (aid === "prefix_ratio_matrix" ? "prefix_ratio" : "concurrency"));
  const _getCatalog = (ui) => (ui && ui.atomCatalog && Array.isArray(ui.atomCatalog.atoms)) ? ui.atomCatalog : ((typeof catalogCache !== "undefined" && catalogCache && Array.isArray(catalogCache.atoms)) ? catalogCache : { atoms: [], recipes: [], categories: {} });

  function defaultExecPolicy() {
    return { warmup_requests: 8, ignore_eos_perf: true, prompt_seed: 20261222, input_range_ratio: 0, output_range_ratio: 0, prompt_length_calibration: "off", context_growth_mode: "fixed_budget", cache_cleanup_enabled: true, cache_cleanup_cold_verification: "auto", hbm_abort_pct: null, failure_policy: "fail_fast", max_stage_retries: 2, worker_processes: 1, open_loop_unbounded: false };
  }
  function ensureTuneState(ui) {
    if (ui.wizardRecipeId === undefined) ui.wizardRecipeId = "";
    if (!ui.wizardCatalogTab) ui.wizardCatalogTab = "recipes";
    if (!ui.wizardAtomOverrides || typeof ui.wizardAtomOverrides !== "object") ui.wizardAtomOverrides = {};
    if (!ui.wizardIntensity) ui.wizardIntensity = "standard";
    if (!ui.wizardEngine) ui.wizardEngine = "auto";
    if (!ui.wizardLoadMode) ui.wizardLoadMode = "remote";
    if (!ui.wizardScoringBasis) ui.wizardScoringBasis = "full_span";
    if (ui.wizardTrimPct === undefined) ui.wizardTrimPct = 0.1;
    if (!ui.wizardExecPolicy || typeof ui.wizardExecPolicy !== "object") ui.wizardExecPolicy = defaultExecPolicy();
    if (!Array.isArray(ui.wizardSelectedAtoms)) ui.wizardSelectedAtoms = ["baseline_smoke"];
    return ui;
  }
  function resetTuneState(ui) {
    Object.assign(ui, { wizardRecipeId: "", wizardCatalogTab: "recipes", wizardAtomOverrides: {}, wizardIntensity: "standard", wizardEngine: "auto", wizardLoadMode: "remote", wizardScoringBasis: "full_span", wizardTrimPct: 0.1, wizardExecPolicy: defaultExecPolicy(), wizardSelectedAtoms: ["baseline_smoke"], wizardTuneDraft: null, wizardTuneAtomId: "", wizardTuneFocusIdx: -1, wizardTuneReturnEl: null, wizardCatalogSearch: "" });
  }
  function getSelectedAtomIds(ui) {
    if (Array.isArray(ui.wizardSelectedAtoms) && ui.wizardSelectedAtoms.length) return ui.wizardSelectedAtoms.filter((id) => id && !EXCLUDED_ATOMS.has(id));
    if (typeof document !== "undefined" && typeof document.querySelectorAll === "function") {
      return Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((c) => c.dataset && c.dataset.atom).filter((id) => id && !EXCLUDED_ATOMS.has(id));
    }
    return [];
  }
  function setSelectedAtomIds(ui, ids) {
    const clean = [], seen = new Set();
    (ids || []).forEach((raw) => { const id = String(raw || "").trim(); if (id && !EXCLUDED_ATOMS.has(id) && !seen.has(id)) { seen.add(id); clean.push(id); } });
    ui.wizardSelectedAtoms = clean;
    Object.keys(ui.wizardAtomOverrides || {}).forEach((k) => { if (!seen.has(k.split(".", 1)[0])) delete ui.wizardAtomOverrides[k]; });
    if (typeof document !== "undefined" && typeof document.querySelectorAll === "function") {
      document.querySelectorAll("#sc-atoms .study-chip").forEach((c) => { if (c.classList) c.classList.toggle("is-selected", seen.has(c.dataset && c.dataset.atom)); });
    }
  }
  function _parseRange(raw, opts) {
    if (typeof parseRangeStepsInput === "function") return parseRangeStepsInput(raw, opts);
    const cfg = opts || {}, allowK = Boolean(cfg.allowK), minV = cfg.minVal ?? 1, maxV = cfg.maxVal ?? 512, out = [], seen = new Set();
    String(raw || "").split(/[\s,，]+/).filter(Boolean).forEach((tok) => {
      const m = !allowK && tok.match(/^(\d+)\s*(?:-|\.\.)\s*(\d+)(?::(\d+))?$/);
      if (m) {
        const a = Number(m[1]), b = Number(m[2]), step = Math.max(1, Number(m[3] || 1));
        for (let v = a; a <= b ? v <= b : v >= b; v += a <= b ? step : -step) { if (v >= minV && v <= maxV && !seen.has(v) && out.length < MAX_STAGES) { seen.add(v); out.push(v); } }
        return;
      }
      let s = tok.toLowerCase(), mult = 1;
      if (allowK && s.endsWith("k")) { mult = 1024; s = s.slice(0, -1); }
      const n = Math.round(Number(s) * mult);
      if (Number.isFinite(n) && n >= minV && n <= maxV && !seen.has(n) && out.length < MAX_STAGES) { seen.add(n); out.push(n); }
    });
    return out;
  }
  const _scaledReqs = (tmpl, c) => (typeof scaledStepRequestsClient === "function" ? scaledStepRequestsClient(tmpl, c) : Math.max(Number(tmpl.num_requests || 4), c * 2));
  function _resolveStagesForAtom(atom, ov, ui) {
    const isSingleStream = ui.wizardIntensity === "single_stream", scale = SCALE_MAP[ui.wizardIntensity] || 1.0;
    if (typeof resolveClientAtomStages === "function") return resolveClientAtomStages(atom, ov || {}, { isSingleStream, scale, recipeId: ui.wizardRecipeId || "" });
    const baseTmpls = (Array.isArray(atom.stage_templates) && atom.stage_templates.length) ? atom.stage_templates : [{ stage_suffix: atom.atom_id, stage_label: "", profile: atom.atom_id, concurrency: 2, num_requests: 8, prompt_tokens: 512, max_tokens: 128, estimated_duration_sec: 30, extra_params: {} }];
    if (ov && Array.isArray(ov.stages) && ov.stages.length) {
      return ov.stages.slice(0, MAX_STAGES).map((st, idx) => {
        const bt = baseTmpls[idx] || baseTmpls[0];
        return Object.assign({}, _clone(bt), _clone(st), { extra_params: Object.assign({}, bt.extra_params || {}, ov.extra_params || {}, st.extra_params || {}), is_custom_stage: true });
      });
    }
    return baseTmpls.map((t) => {
      const m = Object.assign({}, _clone(t), ov || {}), isP = UTILITY_ATOMS.has(atom.atom_id);
      return { template_suffix: String(t.stage_suffix || atom.atom_id), stage_suffix: String(t.stage_suffix || atom.atom_id), stage_label: String(t.stage_label || ""), profile: t.profile || atom.atom_id,
        concurrency: isP ? t.concurrency : (ov && ov.concurrency != null ? ov.concurrency : (isSingleStream ? 1 : Math.max(1, Math.round((t.concurrency || 1) * scale)))),
        num_requests: ov && ov.num_requests != null ? ov.num_requests : Math.max(1, Math.round((t.num_requests || 1) * scale)),
        prompt_tokens: Number(m.prompt_tokens ?? t.prompt_tokens ?? 0), max_tokens: Number(m.max_tokens ?? t.max_tokens ?? 0),
        estimated_duration_sec: Number(t.estimated_duration_sec || 30), extra_params: Object.assign({}, t.extra_params || {}, (ov && ov.extra_params) || {}), is_custom_stage: false };
    });
  }
  const _resolveEngineLabel = (atom, ov, ui) => (ov && ov.engine) || (ui.wizardEngine && ui.wizardEngine !== "auto" ? ui.wizardEngine : (UTILITY_ATOMS.has(atom.atom_id) ? "httpx" : ((atom.preferred_engines && atom.preferred_engines[0]) || "httpx")));
  const _compatEngines = (atom) => (typeof getCompatibleEnginesForAtom === "function" ? getCompatibleEnginesForAtom(atom) : Array.from(new Set([...(atom.preferred_engines || []), "httpx"])));
  const isAtomTuned = (ui, aid) => Boolean((ui.wizardAtomOverrides || {})[aid] && Object.keys(ui.wizardAtomOverrides[aid]).length > 0);
  const _fallbackAtom = (aid) => ({ atom_id: aid, title: aid, preferred_engines: ["httpx"], stage_templates: [{ stage_suffix: aid, concurrency: 2, num_requests: 8, prompt_tokens: 512, max_tokens: 128, estimated_duration_sec: 30 }] });

  function computeStudyResolvedStages(ui) {
    ensureTuneState(ui);
    const byId = new Map((_getCatalog(ui).atoms || []).map((a) => [String(a.atom_id || a.id), a]));
    const stages = []; let seq = 1;
    getSelectedAtomIds(ui).forEach((aid) => {
      const atom = byId.get(aid) || _fallbackAtom(aid), ov = (ui.wizardAtomOverrides || {})[aid] || {}, tuned = isAtomTuned(ui, aid), eng = _resolveEngineLabel(atom, ov, ui);
      _resolveStagesForAtom(atom, ov, ui).forEach((st, idx) => {
        stages.push({ seq_no: seq++, atom_id: aid, atom_title: _cleanTitle(atom.title || aid), stage_idx: idx, stage_label: st.stage_label || _cleanTitle(atom.title || aid), stage_suffix: st.stage_suffix || aid,
          concurrency: Number(st.concurrency || 1), num_requests: Number(st.num_requests || 1), prompt_tokens: Number(st.prompt_tokens || 0), max_tokens: Number(st.max_tokens || 0),
          estimated_duration_sec: Math.max(10, Number(st.estimated_duration_sec || 30)), engine: eng, is_tuned: tuned, extra_params: st.extra_params || {} });
      });
    });
    return stages;
  }
  function computeStudyChecksumPreview(ui) {
    const payload = JSON.stringify({ atoms: getSelectedAtomIds(ui), ov: ui.wizardAtomOverrides || {}, int: ui.wizardIntensity || "standard", eng: ui.wizardEngine || "auto", lm: ui.wizardLoadMode || "remote", basis: ui.wizardScoringBasis || "full_span", trim: ui.wizardTrimPct || 0, ep: ui.wizardExecPolicy || defaultExecPolicy() });
    let h1 = 2166136261, h2 = 2246822519;
    for (let i = 0; i < payload.length; i += 1) { const ch = payload.charCodeAt(i); h1 = Math.imul(h1 ^ ch, 16777619) >>> 0; h2 = Math.imul(h2 ^ (ch + i), 3266489917) >>> 0; }
    return "sha256:" + h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0").slice(0, 4) + "…";
  }
  function _atomSummaryPills(atom, stages, ov, ui) {
    const eng = _resolveEngineLabel(atom, ov, ui), pills = [];
    if (stages.length > 1) {
      if (atom.atom_id === "context_length_ladder") pills.push({ txt: stages.map((s) => _fmtTok(s.prompt_tokens)).join(" / "), accent: true });
      else if (atom.atom_id === "prefix_ratio_matrix") pills.push({ txt: stages.map((s) => Math.round(Number((s.extra_params && s.extra_params.shared_prefix_ratio) || 0) * 100) + "%").join(" / "), accent: true });
      else pills.push({ txt: "c=" + stages[0].concurrency + "→" + stages[stages.length - 1].concurrency + " (" + stages.length + " 阶段)", accent: true });
    } else if (stages[0]) {
      const s = stages[0]; pills.push({ txt: "c=" + s.concurrency + " · n=" + s.num_requests });
      if (s.prompt_tokens || s.max_tokens) pills.push({ txt: _fmtTok(s.prompt_tokens) + "→" + _fmtTok(s.max_tokens) + " tok" });
    }
    const maxToks = stages.map((s) => Number(s.max_tokens || 0));
    if (stages.length > 1 && maxToks.every((m) => m === maxToks[0]) && maxToks[0] > 0) pills.push({ txt: "Max " + maxToks[0] });
    pills.push({ txt: eng });
    const ex = (ov && ov.extra_params) || {};
    if (ex.prompt_length_calibration === "auto") pills.push({ txt: "/tokenize 校准" });
    if (ex.request_rate) pills.push({ txt: ex.request_rate + " RPS" });
    return pills;
  }

  function renderStudyStep2Catalog(ui) {
    ensureTuneState(ui);
    const cat = _getCatalog(ui), tab = ui.wizardCatalogTab || "recipes", q = String(ui.wizardCatalogSearch || "").trim().toLowerCase();
    const recBtn = _byId("sc-cat-tab-recipes"), atomBtn = _byId("sc-cat-tab-atoms");
    if (recBtn) { recBtn.classList.toggle("is-active", tab === "recipes"); recBtn.setAttribute("aria-pressed", tab === "recipes" ? "true" : "false"); recBtn.textContent = "推荐场景配方 (" + (cat.recipes || []).length + ")"; }
    if (atomBtn) { atomBtn.classList.toggle("is-active", tab === "atoms"); atomBtn.setAttribute("aria-pressed", tab === "atoms" ? "true" : "false"); atomBtn.textContent = "自定义原子库 (" + (cat.atoms || []).filter((a) => !EXCLUDED_ATOMS.has(a.atom_id)).length + ")"; }
    if (_byId("sc-recipes-wrap")) _byId("sc-recipes-wrap").hidden = tab !== "recipes";
    if (_byId("sc-atoms-drawer") && tab === "atoms") _byId("sc-atoms-drawer").open = true;
    const recHost = _byId("sc-recipes");
    if (!recHost) return;
    const recipes = (cat.recipes || []).filter((r) => !q || `${r.title || ""} ${r.recipe_id || ""} ${r.description || ""}`.toLowerCase().includes(q));
    const selKey = getSelectedAtomIds(ui).slice().sort().join(",");
    recHost.innerHTML = recipes.length ? recipes.map((rc) => {
      const rid = String(rc.recipe_id || rc.id || ""), list = (rc.atom_ids || rc.atoms || []).filter((id) => !EXCLUDED_ATOMS.has(String(id)));
      const active = (ui.wizardRecipeId && ui.wizardRecipeId === rid) || (selKey && selKey === list.slice().sort().join(","));
      return '<button type="button" class="study-recipe-card' + (active ? " is-active" : "") + '" data-study-recipe="' + _esc(rid) + '" data-recipe-atoms="' + _esc(list.join(",")) + '" title="' + _esc(rc.description || "") + '">' +
        '<span class="study-recipe-card-top"><span class="study-recipe-card-title">' + _esc(_cleanTitle(rc.title || rid)) + '</span>' + (active ? _ico("ic-check") : "") + '</span>' +
        '<span class="study-recipe-card-meta">' + list.length + ' 项负载' + (active ? " · 已选中" : "") + '</span></button>';
    }).join("") : '<p class="study-muted">无匹配场景配方</p>';
  }

  function renderStudyWorkloadMatrix(ui) {
    ensureTuneState(ui);
    const host = _byId("sc-workload-matrix"), lockEl = _byId("sc-ctrl-lock-badge");
    if (lockEl) lockEl.textContent = "控制变量锁 · 参数同步应用于全部 " + ((ui.wizardArms || []).length || 2) + " 个实验臂并计入 suite_checksum";
    if (!host) return;
    const byId = new Map((_getCatalog(ui).atoms || []).map((a) => [String(a.atom_id || a.id), a])), ids = getSelectedAtomIds(ui);
    if (!ids.length) { host.innerHTML = '<div class="study-wl-empty">尚未选择任何评测负载，请从上方推荐配方或原子库中添加至少 1 项。</div>'; return; }
    host.innerHTML = ids.map((aid, idx) => {
      const atom = byId.get(aid) || _fallbackAtom(aid), ov = (ui.wizardAtomOverrides || {})[aid] || {}, tuned = isAtomTuned(ui, aid);
      const stages = _resolveStagesForAtom(atom, ov, ui), badge = tuned ? ("已调优 · " + stages.length + " 阶段") : (stages.length > 1 ? (stages.length + " 阶段") : "默认");
      const pills = _atomSummaryPills(atom, stages, ov, ui).map((p) => '<span class="study-wl-pill' + (p.accent ? " is-accent" : "") + '">' + _esc(p.txt) + '</span>').join("");
      return '<div class="study-wl-card' + (tuned ? " is-tuned" : "") + '" data-wl-atom="' + _esc(aid) + '"><div class="study-wl-main">' +
        '<div class="study-wl-head"><span class="study-wl-num">' + _pad2(idx + 1) + '</span><strong class="study-wl-title">' + _esc(_cleanTitle(atom.title || aid)) + '</strong><code class="study-wl-id">' + _esc(aid) + '</code><span class="study-wl-badge' + (tuned ? " is-tuned" : "") + '">' + _esc(badge) + '</span></div>' +
        '<div class="study-wl-pills">' + pills + '</div></div><div class="study-wl-actions">' +
        (tuned ? '<button type="button" class="btn btn--secondary btn--small" data-wl-reset="' + _esc(aid) + '">重置</button>' : "") +
        '<button type="button" class="btn ' + (tuned ? "btn--primary" : "btn--secondary") + ' btn--small" data-wl-tune="' + _esc(aid) + '">' + _ico("ic-tune") + '<span>调优参数</span></button>' +
        '<button type="button" class="btn btn--ghost btn--small study-wl-rm" data-remove-atom="' + _esc(aid) + '" aria-label="移除 ' + _esc(_cleanTitle(atom.title || aid)) + '">×</button></div></div>';
    }).join("");
  }

  function renderStudyExecPolicyBar(ui) {
    ensureTuneState(ui);
    const ep = ui.wizardExecPolicy || defaultExecPolicy();
    const toggle = (sel, attr, cur) => document.querySelectorAll(sel).forEach((b) => { const on = b.dataset[attr] === cur; b.classList.toggle("is-active", on); b.setAttribute("aria-pressed", on ? "true" : "false"); });
    toggle("[data-intensity-val]", "intensityVal", ui.wizardIntensity);
    toggle("[data-load-mode-val]", "loadModeVal", ui.wizardLoadMode);
    toggle("[data-basis-val]", "basisVal", ui.wizardScoringBasis);
    if (_byId("sc-engine")) _byId("sc-engine").value = ui.wizardEngine || "auto";
    const sync = (id, v, chk) => { const el = _byId(id); if (!el) return; if (chk) el.checked = Boolean(v); else if (el.value !== String(v ?? "")) el.value = v ?? ""; };
    sync("sc-ep-warmup", ep.warmup_requests); sync("sc-ep-ignore-eos", ep.ignore_eos_perf, true); sync("sc-ep-seed", ep.prompt_seed);
    sync("sc-ep-trim", Math.round((ui.wizardTrimPct || 0.1) * 100)); sync("sc-ep-in-ratio", ep.input_range_ratio || ""); sync("sc-ep-out-ratio", ep.output_range_ratio || "");
    sync("sc-ep-cal", ep.prompt_length_calibration || "off"); sync("sc-ep-growth", ep.context_growth_mode || "fixed_budget"); sync("sc-ep-hbm-abort", ep.hbm_abort_pct || "");
    sync("sc-ep-retries", ep.max_stage_retries); sync("sc-ep-workers", ep.worker_processes); sync("sc-ep-failure", ep.failure_policy || "fail_fast"); sync("sc-ep-open-loop", ep.open_loop_unbounded, true);
    const chipsHost = _byId("sc-ep-chips");
    if (chipsHost) {
      const ratio = (Number(ep.input_range_ratio || 0) > 0 || Number(ep.output_range_ratio || 0) > 0) ? ("方差 " + Number(ep.input_range_ratio || 0).toFixed(2) + "/" + Number(ep.output_range_ratio || 0).toFixed(2)) : "定长";
      chipsHost.innerHTML = ["预热 " + ep.warmup_requests + " req", ep.ignore_eos_perf ? "忽略 EOS" : "遵守 EOS", "种子 " + ep.prompt_seed, ratio, ep.cache_cleanup_enabled ? ("冷清缓存(" + (ep.cache_cleanup_cold_verification || "auto") + ")") : "不清缓存", ep.hbm_abort_pct ? ("HBM " + ep.hbm_abort_pct + "%") : "HBM 95%"]
        .map((c) => '<span class="study-ep-chip">' + _esc(c) + '</span>').join("");
    }
  }

  function _readDrawerShared(atom, draft) {
    const val = (id) => { const el = _byId(id); return el ? el.value : undefined; };
    const engEl = _byId("std-ov-engine");
    if (engEl && !engEl.disabled) draft.engine = String(engEl.value || "");
    const rate = val("std-ov-rate");
    if (rate !== undefined) { if (String(rate).trim() && Number(rate) > 0) draft.extra.request_rate = Number(rate); else delete draft.extra.request_rate; }
    [["std-ov-in-range", "input_range_ratio"], ["std-ov-out-ratio", "output_range_ratio"]].forEach(([id, k]) => {
      const raw = val(id); if (raw === undefined) return;
      if (String(raw).trim() !== "" && Number.isFinite(Number(raw))) draft.extra[k] = Math.round(Math.min(0.95, Math.max(0, Number(raw))) * 1000) / 1000; else delete draft.extra[k];
    });
    const setIf = (id, key, fn) => { const v = val(id); if (v !== undefined && String(v).trim() !== "") draft.extra[key] = fn ? fn(v) : v; };
    setIf("std-ov-cal", "prompt_length_calibration"); setIf("std-ov-growth-mode", "context_growth_mode");
    setIf("std-ov-dur", "duration_sec", (v) => Math.max(60, Math.min(86400, Math.round(Number(v)))));
    setIf("std-ov-turns", "turns_per_user", (v) => Math.max(1, Math.min(50, Math.round(Number(v)))));
    setIf("std-ov-prefix-ratio", "shared_prefix_ratio", (v) => Math.round(Math.min(0.95, Math.max(0.1, Number(v))) * 100) / 100);
    setIf("std-ov-slo-ttft", "slo_ttft_ms", Number); setIf("std-ov-slo-tpot", "slo_tpot_ms", Number);
    setIf("std-ov-pool-count", "pool_count", (v) => Math.max(2, Math.min(64, Math.round(Number(v)))));
    setIf("std-ov-branch-factor", "branch_factor", (v) => Math.max(1, Math.min(32, Math.round(Number(v)))));
  }
  function _buildDraft(atom, focusIdx, ui) {
    const ov = (ui.wizardAtomOverrides || {})[atom.atom_id] || {}, bt = (Array.isArray(atom.stage_templates) && atom.stage_templates[0]) || {};
    return { atomId: atom.atom_id, focusIdx: Number.isInteger(focusIdx) ? focusIdx : -1, engine: ov.engine || "", extra: Object.assign({}, bt.extra_params || {}, ov.extra_params || {}), stages: _resolveStagesForAtom(atom, ov, ui).map(_clone), defaults: _resolveStagesForAtom(atom, {}, ui).map(_clone), ladderNote: "", ladderTone: "ok" };
  }
  function _countModified(draft) {
    let diff = draft.engine ? 1 : 0;
    draft.stages.forEach((st, i) => { const d = draft.defaults[i]; if (!d) { diff += 1; return; } ["concurrency", "num_requests", "prompt_tokens", "max_tokens"].forEach((k) => { if (Number(st[k] || 0) !== Number(d[k] || 0)) diff += 1; }); });
    return diff;
  }
  function _generateDrawerLadder(atom, draft, rawText) {
    _readDrawerShared(atom, draft);
    const ltype = _ladderType(atom.atom_id), baseTmpls = (Array.isArray(atom.stage_templates) && atom.stage_templates.length) ? atom.stage_templates : [{}];
    const base = draft.stages[0] || _clone(baseTmpls[0]), autoReqs = _byId("std-ov-ladder-auto") ? Boolean(_byId("std-ov-ladder-auto").checked) : true;
    if (ltype === "context_length") {
      const lens = _parseRange(rawText, { allowK: true, minVal: 256, maxVal: 262144 });
      if (!lens.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入有效上下文长度，如 4k, 16k, 32k, 64k, 128k"; return; }
      draft.stages = lens.map((ptok) => {
        const conc = ptok >= 65536 ? 1 : (ptok >= 32768 ? 2 : Number(base.concurrency || 4));
        const dur = ptok >= 131072 ? 240 : (ptok >= 65536 ? 160 : (ptok >= 32768 ? 110 : (ptok >= 16384 ? 75 : 45)));
        return Object.assign(_clone(base), { template_suffix: String(baseTmpls[0].stage_suffix || ""), stage_label: _fmtTok(ptok) + " 上下文", prompt_tokens: ptok, concurrency: conc, num_requests: autoReqs ? Math.max(4, conc * 2) : Number(base.num_requests || 8), estimated_duration_sec: dur });
      });
    } else if (ltype === "prefix_ratio") {
      const pcts = _parseRange(rawText, { minVal: 0, maxVal: 95 });
      if (!pcts.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入 0~95 百分比列表，如 0, 50, 85"; return; }
      draft.stages = pcts.map((pct) => Object.assign(_clone(base), { template_suffix: String(baseTmpls[0].stage_suffix || ""), stage_label: "共享 " + pct + "%", extra_params: Object.assign({}, base.extra_params || {}, { shared_prefix_ratio: pct / 100 }) }));
    } else {
      const steps = _parseRange(rawText, { minVal: 1, maxVal: 512 });
      if (!steps.length) { draft.ladderTone = "error"; draft.ladderNote = "请输入有效并发阶梯，如 1-10 或 1, 2, 4, 8"; return; }
      const bt0 = baseTmpls[0] || base;
      draft.stages = steps.map((c) => Object.assign(_clone(base), { template_suffix: String(bt0.stage_suffix || ""), stage_label: c === 1 ? "单路 (c=1)" : ("并发 " + c), concurrency: c, num_requests: autoReqs ? _scaledReqs(bt0, c) : Number(base.num_requests || 8) }));
    }
    draft.focusIdx = -1; draft.ladderTone = "ok"; draft.ladderNote = "已生成 " + draft.stages.length + " 个阶段，可直接在下表逐行独立微调，互不覆盖";
  }
  function _buildOverrideFromDraft(atom, draft) {
    const out = {}, bt = (Array.isArray(atom.stage_templates) && atom.stage_templates[0]) || {}, btEx = bt.extra_params || {}, exOut = {};
    if (draft.engine) out.engine = draft.engine;
    Object.keys(draft.extra || {}).forEach((k) => { if (draft.extra[k] !== undefined && draft.extra[k] !== btEx[k]) exOut[k] = draft.extra[k]; });
    if (Object.keys(exOut).length) out.extra_params = exOut;
    const stagesOut = draft.stages.slice(0, MAX_STAGES).map((r) => {
      const item = { concurrency: Math.max(1, Math.round(Number(r.concurrency) || 1)), num_requests: Math.max(1, Math.round(Number(r.num_requests) || 1)), prompt_tokens: Math.max(0, Math.round(Number(r.prompt_tokens) || 0)), max_tokens: Math.max(0, Math.round(Number(r.max_tokens) || 0)) };
      if (String(r.stage_label || "").trim()) item.stage_label = String(r.stage_label).trim();
      if (r.template_suffix) item.template_suffix = String(r.template_suffix);
      const re = {};
      if (atom.atom_id === "prefix_ratio_matrix" && r.extra_params && r.extra_params.shared_prefix_ratio !== undefined) re.shared_prefix_ratio = Number(r.extra_params.shared_prefix_ratio);
      if (atom.atom_id === "prefix_cold_warm_pair" && r.extra_params && r.extra_params.phase) re.phase = String(r.extra_params.phase);
      if (Object.keys(re).length) item.extra_params = re;
      return item;
    });
    const same = stagesOut.length === draft.defaults.length && stagesOut.every((st, i) => {
      const d = draft.defaults[i];
      return d && st.concurrency === Number(d.concurrency) && st.num_requests === Number(d.num_requests) && st.prompt_tokens === Number(d.prompt_tokens) && st.max_tokens === Number(d.max_tokens) && String(st.stage_label || "") === String(d.stage_label || "");
    });
    if (!same) {
      if (stagesOut.length === 1 && draft.defaults.length === 1 && !UTILITY_ATOMS.has(atom.atom_id) && String(stagesOut[0].stage_label || "") === String(draft.defaults[0].stage_label || "")) {
        ["concurrency", "num_requests", "prompt_tokens", "max_tokens"].forEach((k) => { if (stagesOut[0][k] !== Number(draft.defaults[0][k] || 0)) out[k] = stagesOut[0][k]; });
      } else out.stages = stagesOut;
    }
    return Object.keys(out).length ? out : null;
  }
  function _extraAtomFieldsHtml(aid, ex) {
    if (aid === "soak_endurance_stability") return '<label><span>浸泡时长 (秒)</span><input id="std-ov-dur" type="number" min="60" max="86400" value="' + _esc(Number(ex.duration_sec || 300)) + '" /></label>';
    if (aid === "kv_cache_eviction_thrash") return '<label><span>独立前缀池数</span><input id="std-ov-pool-count" type="number" min="2" max="64" value="' + _esc(Number(ex.pool_count || 3)) + '" /></label><label><span>前缀复用比例</span><input id="std-ov-prefix-ratio" type="number" min="0.3" max="0.95" step="0.05" value="' + _esc(Number(ex.shared_prefix_ratio || 0.8)) + '" /></label>';
    if (aid === "coding_multiturn_session") return '<label><span>单会话轮数</span><input id="std-ov-turns" type="number" min="1" max="50" value="' + _esc(Number(ex.turns_per_user || 4)) + '" /></label><label><span>上下文增长模式</span><select id="std-ov-growth-mode"><option value="fixed_budget"' + (ex.context_growth_mode !== "snowball" ? " selected" : "") + '>fixed_budget</option><option value="snowball"' + (ex.context_growth_mode === "snowball" ? " selected" : "") + '>snowball</option></select></label>';
    if (aid === "coding_branching_tree") return '<label><span>分支数</span><input id="std-ov-branch-factor" type="number" min="1" max="32" value="' + _esc(Number(ex.branch_factor || 4)) + '" /></label>';
    if (aid === "goodput_concurrency_sweep") return '<label><span>TTFT SLO (ms)</span><input id="std-ov-slo-ttft" type="number" min="50" value="' + _esc(Number(ex.slo_ttft_ms || 2000)) + '" /></label><label><span>TPOT SLO (ms)</span><input id="std-ov-slo-tpot" type="number" min="5" value="' + _esc(Number(ex.slo_tpot_ms || 50)) + '" /></label>';
    return "";
  }

  function renderStudyTuneDrawer(ui) {
    const drawer = _byId("study-tune-drawer"); if (!drawer || !ui.wizardTuneAtomId || !ui.wizardTuneDraft) return;
    const atom = (_getCatalog(ui).atoms || []).find((a) => a.atom_id === ui.wizardTuneAtomId) || _fallbackAtom(ui.wizardTuneAtomId);
    const draft = ui.wizardTuneDraft, armCount = (ui.wizardArms || []).length || 2, reps = Math.max(1, Number((_byId("sc-replicates") && _byId("sc-replicates").value) || 3) || 3);
    const armNames = (ui.wizardArms || []).map((a) => a.label).filter(Boolean).join(" / ") || "A0 / B0";
    const isUtil = UTILITY_ATOMS.has(atom.atom_id), ltype = _ladderType(atom.atom_id), ex = draft.extra || {}, compat = _compatEngines(atom);
    const presets = ltype === "context_length" ? ["4k, 16k, 32k, 64k", "4k, 16k, 32k, 64k, 128k", "2k, 4k, 8k, 16k, 32k, 64k"] : (ltype === "prefix_ratio" ? ["0, 50, 85", "0, 25, 50, 75, 90"] : ["1-10", "1, 2, 4, 8", "1, 4, 8, 16, 32"]);
    const ladderTitle = ltype === "context_length" ? "2. 快捷生成上下文长度阶梯" : (ltype === "prefix_ratio" ? "2. 快捷生成前缀共享率阶梯 (%)" : "2. 快捷生成并发阶梯");
    const baseSec = draft.defaults.reduce((s, r) => s + Math.max(10, Number(r.estimated_duration_sec || 30)), 0);
    const curSec = draft.stages.reduce((s, r) => s + Math.max(10, Number(r.estimated_duration_sec || 30)), 0), dSec = Math.round(curSec - baseSec);
    const hasHeavy = draft.stages.some((r) => Number(r.prompt_tokens || 0) >= 65536 || Number(r.concurrency || 0) >= 32);
    const rowsHtml = draft.stages.map((st, idx) => {
      const def = draft.defaults[idx], isNew = !def, ovC = (k) => (def && Number(st[k] || 0) !== Number(def[k] || 0)) ? " is-overridden" : "";
      return '<tr class="' + (isNew ? "is-added-row" : (idx === draft.focusIdx ? "is-focused-row" : "")) + '" data-std-row="' + idx + '">' +
        '<td class="std-col-seq">' + _pad2(idx + 1) + '</td>' +
        '<td><div class="std-label-cell"><input type="text" data-std-field="stage_label" data-idx="' + idx + '" value="' + _esc(st.stage_label || "") + '" aria-label="阶段 ' + (idx + 1) + ' 名称" />' + (isNew ? '<span class="std-tag-new">新增</span>' : "") + '</div></td>' +
        '<td class="std-col-num"><input class="' + ovC("concurrency") + '" type="number" min="1" max="512" data-std-field="concurrency" data-idx="' + idx + '" value="' + _esc(st.concurrency) + '" aria-label="阶段 ' + (idx + 1) + ' 并发" /></td>' +
        '<td class="std-col-num"><input class="' + ovC("num_requests") + '" type="number" min="1" max="50000" data-std-field="num_requests" data-idx="' + idx + '" value="' + _esc(st.num_requests) + '" aria-label="阶段 ' + (idx + 1) + ' 请求数" /></td>' +
        '<td class="std-col-tok"><input class="' + ovC("prompt_tokens") + '" type="number" min="0" max="262144" step="256" data-std-field="prompt_tokens" data-idx="' + idx + '" value="' + _esc(st.prompt_tokens) + '" aria-label="阶段 ' + (idx + 1) + ' Prompt" /></td>' +
        '<td class="std-col-num"><input class="' + ovC("max_tokens") + '" type="number" min="0" max="32768" step="32" data-std-field="max_tokens" data-idx="' + idx + '" value="' + _esc(st.max_tokens) + '" aria-label="阶段 ' + (idx + 1) + ' Max" /></td>' +
        '<td class="std-col-est">~' + _esc(_fmtDur(st.estimated_duration_sec || 30)) + '</td>' +
        '<td class="std-col-ops"><span class="std-ops"><button type="button" data-std-act="up" data-idx="' + idx + '"' + (idx === 0 ? " disabled" : "") + ' aria-label="上移">↑</button><button type="button" data-std-act="down" data-idx="' + idx + '"' + (idx === draft.stages.length - 1 ? " disabled" : "") + ' aria-label="下移">↓</button><button type="button" data-std-act="dup" data-idx="' + idx + '"' + (draft.stages.length >= MAX_STAGES ? " disabled" : "") + '>复制</button><button type="button" class="is-del" data-std-act="del" data-idx="' + idx + '"' + (draft.stages.length <= 1 ? " disabled" : "") + '>删</button></span></td></tr>';
    }).join("");
    drawer.innerHTML =
      '<header class="std-drawer-head"><div class="std-head-copy"><h2 id="study-tune-drawer-title">调优负载参数 · ' + _esc(_cleanTitle(atom.title || atom.atom_id)) + ' <code>(' + _esc(atom.atom_id) + ')</code></h2>' +
        '<span class="std-lock-pill">' + _ico("ic-shield-check") + '<span>全局控制变量 · 保存后同步应用于全部 ' + armCount + ' 臂（' + _esc(armNames) + '）并刷新 suite_checksum</span></span></div>' +
        '<div class="std-head-actions"><button type="button" class="btn btn--secondary btn--small" id="std-btn-reset">恢复默认模板</button><button type="button" class="dialog-close-btn" id="std-btn-close" aria-label="关闭抽屉">' + _ico("ic-close") + '</button></div></header>' +
      '<div class="std-drawer-body">' +
        '<section class="std-sec"><h3>1. 原子级共享参数</h3><div class="std-shared-grid">' +
          '<label><span>发压引擎</span><select id="std-ov-engine"' + (compat.length <= 1 ? " disabled" : "") + '><option value="">跟随全局 (' + _esc(ui.wizardEngine === "auto" ? _resolveEngineLabel(atom, {}, ui) : ui.wizardEngine) + ')</option>' + compat.map((e) => '<option value="' + _esc(e) + '"' + (draft.engine === e ? " selected" : "") + '>' + _esc(e) + '</option>').join("") + '</select></label>' +
          '<label><span>默认到达率 RPS</span><input id="std-ov-rate" type="number" min="0" step="0.1" placeholder="闭环 / 不限速" value="' + _esc(ex.request_rate ?? "") + '" /></label>' +
          '<label><span>输入 / 输出长度方差比</span><div class="std-pair-inputs"><input id="std-ov-in-range" type="number" min="0" max="0.95" step="0.05" placeholder="0" value="' + _esc(ex.input_range_ratio ?? "") + '" aria-label="输入方差比" /><span>/</span><input id="std-ov-out-range" type="number" min="0" max="0.95" step="0.05" placeholder="0" value="' + _esc(ex.output_range_ratio ?? "") + '" aria-label="输出方差比" /></div></label>' +
          '<label><span>Token 长度校准</span><select id="std-ov-cal"><option value="off"' + (ex.prompt_length_calibration !== "auto" ? " selected" : "") + '>默认启发式 (off)</option><option value="auto"' + (ex.prompt_length_calibration === "auto" ? " selected" : "") + '>服务端 /tokenize 校准 (auto)</option></select></label>' +
          _extraAtomFieldsHtml(atom.atom_id, ex) + '</div></section>' +
        (isUtil ? "" : '<section class="std-sec"><div class="std-sec-row"><h3>' + _esc(ladderTitle) + '</h3><span class="std-hint">最多 ' + MAX_STAGES + ' 阶段</span></div><div class="std-ladder-box"><div class="std-preset-row"><span>快捷预设：</span>' + presets.map((p) => '<button type="button" class="std-preset-chip" data-std-preset="' + _esc(p) + '">' + _esc(ltype === "prefix_ratio" ? (p + "%") : p) + '</button>').join("") + '</div><div class="std-ladder-input-row"><input id="std-ov-ladder-input" type="text" placeholder="' + _esc(presets[0]) + '" /><label class="std-chk"><input id="std-ov-ladder-auto" type="checkbox" checked /><span>自动推算请求数</span></label><button type="button" class="btn btn--secondary btn--small" id="std-btn-gen-ladder">生成阶段列表</button></div>' + (draft.ladderNote ? '<div class="std-ladder-fb is-' + _esc(draft.ladderTone || "ok") + '" role="status">' + _esc(draft.ladderNote) + '</div>' : "") + '</div></section>') +
        '<section class="std-sec"><div class="std-sec-row"><div class="std-sec-title-group"><h3>3. 各阶段独立参数表</h3><span class="std-mono-muted">' + draft.stages.length + ' / ' + MAX_STAGES + ' 阶段</span><span class="std-legend-pill">蓝色输入框 = 已覆盖默认模板</span></div>' + (isUtil ? "" : '<button type="button" class="btn btn--secondary btn--small" id="std-btn-add-stage"' + (draft.stages.length >= MAX_STAGES ? " disabled" : "") + '>+ 添加阶段</button>') + '</div><div class="std-table-wrap"><table class="std-table"><thead><tr><th>#</th><th>阶段名称</th><th class="num">并发 c</th><th class="num">请求数 n</th><th class="num">Prompt</th><th class="num">Max</th><th class="num">预估</th><th class="num">操作</th></tr></thead><tbody id="std-stage-tbody">' + rowsHtml + '</tbody></table></div></section>' +
        '<div class="std-impact-strip' + (hasHeavy ? " is-warn" : "") + '"><span><strong>耗时增量：</strong>单轮 ~' + (curSec / 60).toFixed(1) + ' min（' + (dSec >= 0 ? "+" : "") + (dSec / 60).toFixed(1) + ' min）· 全实验 ' + (dSec >= 0 ? "+" : "") + ((dSec * armCount * reps) / 60).toFixed(0) + ' min</span><span><strong>安全守卫：</strong>' + (hasHeavy ? "≥64K 长文/高并发联动 95% HBM 熔断" : "沿用默认 P0 显存与错误率门禁") + '</span></div></div>' +
      '<footer class="std-drawer-foot"><span class="std-mono-muted" id="std-mod-count">已修改 ' + _countModified(draft) + ' 项参数（偏离默认模板）</span><div class="std-foot-actions"><button type="button" class="btn btn--ghost btn--small" id="std-btn-cancel">取消</button><button type="button" class="btn btn--primary btn--small" id="std-btn-apply">应用调优到全部 ' + armCount + ' 个实验臂</button></div></footer>';
  }

  function openStudyTuneDrawer(ui, atomId, focusIdx, triggerEl) {
    ensureTuneState(ui);
    const atom = (_getCatalog(ui).atoms || []).find((a) => a.atom_id === atomId) || _fallbackAtom(atomId);
    Object.assign(ui, { wizardTuneAtomId: atomId, wizardTuneFocusIdx: Number.isInteger(focusIdx) ? focusIdx : -1, wizardTuneReturnEl: triggerEl || (typeof document !== "undefined" ? document.activeElement : null), wizardTuneDraft: _buildDraft(atom, focusIdx, ui) });
    const ws = _byId("sc-studio-workspace"), scrim = _byId("study-tune-scrim"), drawer = _byId("study-tune-drawer");
    if (ws && ws.setAttribute) ws.setAttribute("inert", "");
    if (scrim) scrim.hidden = false;
    if (drawer) { drawer.hidden = false; renderStudyTuneDrawer(ui); const f = drawer.querySelector && drawer.querySelector("select, input, button"); if (f && typeof f.focus === "function") f.focus(); }
  }
  function closeStudyTuneDrawer(ui) {
    const ws = _byId("sc-studio-workspace"), scrim = _byId("study-tune-scrim"), drawer = _byId("study-tune-drawer"), ret = ui.wizardTuneReturnEl;
    if (ws && ws.removeAttribute) ws.removeAttribute("inert");
    if (drawer) drawer.hidden = true; if (scrim) scrim.hidden = true;
    Object.assign(ui, { wizardTuneAtomId: "", wizardTuneDraft: null, wizardTuneReturnEl: null });
    if (ret && typeof ret.focus === "function") ret.focus();
  }
  const isDrawerOpen = () => Boolean(_byId("study-tune-drawer") && !_byId("study-tune-drawer").hidden);
  function applyDrawerDraft(ui, onChanged) {
    if (!ui.wizardTuneAtomId || !ui.wizardTuneDraft) return;
    const atom = (_getCatalog(ui).atoms || []).find((a) => a.atom_id === ui.wizardTuneAtomId) || _fallbackAtom(ui.wizardTuneAtomId);
    _readDrawerShared(atom, ui.wizardTuneDraft);
    const payload = _buildOverrideFromDraft(atom, ui.wizardTuneDraft);
    if (payload) ui.wizardAtomOverrides[ui.wizardTuneAtomId] = payload; else delete ui.wizardAtomOverrides[ui.wizardTuneAtomId];
    ui.wizardDirtySource = "form"; closeStudyTuneDrawer(ui); if (typeof onChanged === "function") onChanged();
  }

  function bindTuneEvents(ui, onChanged) {
    ensureTuneState(ui);
    const notify = () => { if (typeof onChanged === "function") onChanged(); }, on = (id, ev, fn) => { const el = _byId(id); if (el && el.addEventListener) el.addEventListener(ev, fn); };
    on("sc-cat-tab-recipes", "click", () => { ui.wizardCatalogTab = "recipes"; renderStudyStep2Catalog(ui); });
    on("sc-cat-tab-atoms", "click", () => { ui.wizardCatalogTab = "atoms"; renderStudyStep2Catalog(ui); });
    on("sc-cat-search", "input", (e) => { ui.wizardCatalogSearch = e.target.value; renderStudyStep2Catalog(ui); if (globalScope.InferBenchStudyWizard && globalScope.InferBenchStudyWizard.filterAtomCatalog) globalScope.InferBenchStudyWizard.filterAtomCatalog(e.target.value); });
    on("sc-btn-add-atom", "click", () => { ui.wizardCatalogTab = "atoms"; renderStudyStep2Catalog(ui); const d = _byId("sc-atoms-drawer"); if (d) { d.open = true; if (d.scrollIntoView) d.scrollIntoView({ behavior: "smooth", block: "nearest" }); } });
    on("sc-workload-matrix", "click", (e) => {
      const t = e.target.closest("[data-wl-tune]"), r = e.target.closest("[data-wl-reset]"), rm = e.target.closest("[data-remove-atom]");
      if (t) openStudyTuneDrawer(ui, t.dataset.wlTune, -1, t);
      else if (r) { delete ui.wizardAtomOverrides[r.dataset.wlReset]; ui.wizardDirtySource = "form"; notify(); }
      else if (rm) { setSelectedAtomIds(ui, getSelectedAtomIds(ui).filter((id) => id !== rm.dataset.removeAtom)); ui.wizardDirtySource = "form"; notify(); }
    });
    document.querySelectorAll("[data-intensity-val]").forEach((b) => b.addEventListener("click", () => { ui.wizardIntensity = b.dataset.intensityVal; ui.wizardDirtySource = "form"; notify(); }));
    document.querySelectorAll("[data-load-mode-val]").forEach((b) => b.addEventListener("click", () => { ui.wizardLoadMode = b.dataset.loadModeVal; ui.wizardDirtySource = "form"; notify(); }));
    document.querySelectorAll("[data-basis-val]").forEach((b) => b.addEventListener("click", () => { ui.wizardScoringBasis = b.dataset.basisVal; ui.wizardDirtySource = "form"; notify(); }));
    on("sc-engine", "change", (e) => { ui.wizardEngine = e.target.value; ui.wizardDirtySource = "form"; notify(); });
    [["sc-ep-warmup", "warmup_requests", "n"], ["sc-ep-ignore-eos", "ignore_eos_perf", "b"], ["sc-ep-seed", "prompt_seed", "n"], ["sc-ep-trim", "trim_pct", "t"], ["sc-ep-in-ratio", "input_range_ratio", "n"], ["sc-ep-out-ratio", "output_range_ratio", "n"], ["sc-ep-cal", "prompt_length_calibration", "s"], ["sc-ep-growth", "context_growth_mode", "s"], ["sc-ep-hbm-abort", "hbm_abort_pct", "o"], ["sc-ep-retries", "max_stage_retries", "n"], ["sc-ep-workers", "worker_processes", "n"], ["sc-ep-failure", "failure_policy", "s"], ["sc-ep-open-loop", "open_loop_unbounded", "b"]].forEach(([id, key, k]) => on(id, "change", (e) => {
      const ep = ui.wizardExecPolicy || (ui.wizardExecPolicy = defaultExecPolicy());
      if (k === "b") ep[key] = Boolean(e.target.checked); else if (k === "t") ui.wizardTrimPct = Math.max(0.01, Math.min(0.35, (Number(e.target.value) || 10) / 100));
      else if (k === "o") ep[key] = String(e.target.value).trim() === "" ? null : Number(e.target.value); else if (k === "n") ep[key] = Number(e.target.value) || 0; else ep[key] = String(e.target.value);
      ui.wizardDirtySource = "form"; notify();
    }));
    on("study-tune-scrim", "click", () => closeStudyTuneDrawer(ui));
    const drawer = _byId("study-tune-drawer");
    if (!drawer || !drawer.addEventListener) return;
    drawer.addEventListener("click", (e) => {
      const aid = ui.wizardTuneAtomId, draft = ui.wizardTuneDraft; if (!aid || !draft) return;
      const atom = (_getCatalog(ui).atoms || []).find((a) => a.atom_id === aid) || _fallbackAtom(aid);
      if (e.target.closest("#std-btn-close, #std-btn-cancel")) { closeStudyTuneDrawer(ui); return; }
      if (e.target.closest("#std-btn-apply")) { applyDrawerDraft(ui, onChanged); return; }
      if (e.target.closest("#std-btn-reset")) { delete ui.wizardAtomOverrides[aid]; ui.wizardDirtySource = "form"; closeStudyTuneDrawer(ui); notify(); return; }
      const pre = e.target.closest("[data-std-preset]");
      if (pre) { _generateDrawerLadder(atom, draft, pre.dataset.stdPreset); renderStudyTuneDrawer(ui); return; }
      if (e.target.closest("#std-btn-gen-ladder")) { _generateDrawerLadder(atom, draft, _byId("std-ov-ladder-input") ? _byId("std-ov-ladder-input").value : ""); renderStudyTuneDrawer(ui); return; }
      if (e.target.closest("#std-btn-add-stage") && draft.stages.length < MAX_STAGES) {
        _readDrawerShared(atom, draft); const last = draft.stages[draft.stages.length - 1] || { concurrency: 2, num_requests: 8, prompt_tokens: 4096, max_tokens: 256 }, next = _clone(last);
        if (_ladderType(aid) === "context_length") { next.prompt_tokens = Math.min(262144, Math.max(4096, Number(last.prompt_tokens || 4096) * 2)); next.stage_label = _fmtTok(next.prompt_tokens) + " 上下文"; }
        else { next.concurrency = Math.min(512, Number(last.concurrency || 1) * 2); next.stage_label = "并发 " + next.concurrency; }
        draft.stages.push(next); draft.focusIdx = draft.stages.length - 1; renderStudyTuneDrawer(ui); return;
      }
      const actBtn = e.target.closest("[data-std-act]");
      if (actBtn) {
        _readDrawerShared(atom, draft); const act = actBtn.dataset.stdAct, idx = Number(actBtn.dataset.idx), arr = draft.stages;
        if (act === "up" && idx > 0) [arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]];
        else if (act === "down" && idx < arr.length - 1) [arr[idx], arr[idx + 1]] = [arr[idx + 1], arr[idx]];
        else if (act === "dup" && arr.length < MAX_STAGES) arr.splice(idx + 1, 0, _clone(arr[idx]));
        else if (act === "del" && arr.length > 1) arr.splice(idx, 1);
        renderStudyTuneDrawer(ui);
      }
    });
    const syncCell = (e) => {
      const draft = ui.wizardTuneDraft, field = e.target && e.target.dataset && e.target.dataset.stdField; if (!draft || !field) return;
      const row = draft.stages[Number(e.target.dataset.idx)]; if (!row) return;
      row[field] = field === "stage_label" ? String(e.target.value || "") : Math.max((field === "concurrency" || field === "num_requests") ? 1 : 0, Math.round(Number(e.target.value) || 0));
      if (_byId("std-mod-count")) _byId("std-mod-count").textContent = "已修改 " + _countModified(draft) + " 项参数（偏离默认模板）";
    };
    drawer.addEventListener("input", syncCell); drawer.addEventListener("change", syncCell);
  }

  function buildSuiteSpecPayload(ui, atoms, reps) {
    ensureTuneState(ui);
    const ep = ui.wizardExecPolicy || defaultExecPolicy(), spec = { atoms: atoms.slice(), replicates: reps };
    if (ui.wizardRecipeId) spec.recipe_id = ui.wizardRecipeId;
    if (ui.wizardAtomOverrides && Object.keys(ui.wizardAtomOverrides).length) spec.atom_overrides = _clone(ui.wizardAtomOverrides);
    if (ui.wizardIntensity && ui.wizardIntensity !== "standard") spec.intensity = ui.wizardIntensity;
    if (ui.wizardEngine && ui.wizardEngine !== "auto") spec.engine = ui.wizardEngine;
    if (ui.wizardLoadMode && ui.wizardLoadMode !== "remote") spec.load_mode = ui.wizardLoadMode;
    if (Number(ep.warmup_requests) !== 8) spec.warmup_requests = Number(ep.warmup_requests);
    if (ep.ignore_eos_perf === false) spec.ignore_eos_perf = false;
    if (Number(ep.prompt_seed) !== 20261222) spec.prompt_seed = Number(ep.prompt_seed);
    if (ui.wizardScoringBasis === "steady_state") { spec.scoring_metric_basis = "steady_state"; spec.steady_state_window_mode = "trim_pct"; spec.steady_state_trim_pct = Math.round((ui.wizardTrimPct || 0.1) * 10000) / 10000; }
    if (Number(ep.input_range_ratio || 0) > 0) spec.input_range_ratio = Number(ep.input_range_ratio);
    if (Number(ep.output_range_ratio || 0) > 0) spec.output_range_ratio = Number(ep.output_range_ratio);
    if (ep.prompt_length_calibration && ep.prompt_length_calibration !== "off") spec.prompt_length_calibration = ep.prompt_length_calibration;
    if (ep.context_growth_mode && ep.context_growth_mode !== "fixed_budget") spec.context_growth_mode = ep.context_growth_mode;
    if (ep.open_loop_unbounded) spec.open_loop_unbounded = true;
    const epOut = {};
    if (ep.failure_policy && ep.failure_policy !== "fail_fast") epOut.failure_policy = ep.failure_policy;
    if (Number(ep.max_stage_retries) !== 2) epOut.max_stage_retries = Number(ep.max_stage_retries);
    if (Number(ep.worker_processes) > 1) epOut.worker_processes = Number(ep.worker_processes);
    if (ep.hbm_abort_pct != null && Number(ep.hbm_abort_pct) > 0) epOut.hbm_abort_pct = Number(ep.hbm_abort_pct);
    if (Object.keys(epOut).length) spec.execution_policy = epOut;
    return spec;
  }

  globalScope.InferBenchStudyTune = {
    defaultExecPolicy, ensureTuneState, resetTuneState, getSelectedAtomIds, setSelectedAtomIds,
    isAtomTuned, computeStudyResolvedStages, computeStudyChecksumPreview,
    renderStudyStep2Catalog, renderStudyWorkloadMatrix, renderStudyExecPolicyBar,
    openStudyTuneDrawer, closeStudyTuneDrawer, renderStudyTuneDrawer, isDrawerOpen,
    applyDrawerDraft, bindTuneEvents, buildSuiteSpecPayload,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
