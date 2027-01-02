"use strict";
// Unified stage & atom display-name SSOT (`InferBenchStageDisplay`) plus execution
// blueprint / pending-plan stage rendering shared across all Web UI views.
// Keeps raw stage_name/profile traceable and falls back safely for unknown stages.

(function (globalScope) {
  const _EN_SUFFIX_RE = /\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/;
  let _latestCatalog = null;
  const _catalogListeners = new Set();

  function cleanTitle(title) {
    if (typeof cleanCatalogTitle === "function") return cleanCatalogTitle(title);
    const raw = String(title || "");
    return raw.replace(_EN_SUFFIX_RE, "").trim() || raw.trim();
  }

  function _hasAtoms(cat) {
    return Boolean(cat && Array.isArray(cat.atoms) && cat.atoms.length > 0);
  }

  function getCatalog(overrideCatalog) {
    if (_hasAtoms(overrideCatalog)) return overrideCatalog;
    if (_hasAtoms(_latestCatalog)) return _latestCatalog;
    if (typeof catalogCache !== "undefined" && _hasAtoms(catalogCache)) return catalogCache;
    return { atoms: [], recipes: [] };
  }

  function onCatalogReady(listener) {
    if (typeof listener !== "function") return function () {};
    _catalogListeners.add(listener);
    return function () { _catalogListeners.delete(listener); };
  }

  function notifyCatalogUpdated(catalog) {
    if (_hasAtoms(catalog)) _latestCatalog = catalog;
    const snapshot = getCatalog(catalog);
    _catalogListeners.forEach((fn) => {
      try { fn(snapshot); } catch (_) { /* keep sibling subscribers isolated */ }
    });
  }

  function buildAtomMap(catalogOrMap) {
    if (catalogOrMap instanceof Map) return catalogOrMap;
    if (catalogOrMap && typeof catalogOrMap.get === "function" && typeof catalogOrMap.forEach === "function") {
      return catalogOrMap;
    }
    const atoms = Array.isArray(catalogOrMap)
      ? catalogOrMap
      : (getCatalog(catalogOrMap).atoms || []);
    const map = new Map();
    atoms.forEach((a) => {
      const id = a && (a.atom_id || a.id);
      if (id) map.set(String(id), a);
    });
    return map;
  }

  function _matchExactTemplate(templates, rawName, suffix) {
    if (!Array.isArray(templates) || !templates.length) return null;
    if (rawName) {
      const exact = templates.find((t) => t && t.stage_suffix === rawName);
      if (exact) return exact;
    }
    if (suffix && suffix !== rawName) {
      const bySuffix = templates.find((t) => t && t.stage_suffix === suffix);
      if (bySuffix) return bySuffix;
    }
    return null;
  }

  function _lookupAtomBySuffix(map, targetName) {
    if (!targetName || !map || typeof map.forEach !== "function") return { status: "none", atom: null, stageLabel: "" };
    let found = null;
    let foundTmpl = null;
    let matches = 0;
    map.forEach((candidate) => {
      const templates = candidate && Array.isArray(candidate.stage_templates) ? candidate.stage_templates : [];
      const tmpl = templates.find((t) => t && t.stage_suffix === targetName);
      if (!tmpl) return;
      matches += 1;
      if (matches === 1) {
        found = candidate;
        foundTmpl = tmpl;
      }
    });
    if (matches === 1) {
      return { status: "unique", atom: found, stageLabel: String((foundTmpl && foundTmpl.stage_label) || "").trim() };
    }
    return matches > 1
      ? { status: "ambiguous", atom: null, stageLabel: "" }
      : { status: "none", atom: null, stageLabel: "" };
  }

  function _findUniqueAtomBySuffix(map, targetName) {
    const res = _lookupAtomBySuffix(map, targetName);
    return res.status === "unique" ? { atom: res.atom, stageLabel: res.stageLabel } : null;
  }

  function _findUniqueAtomByBasePrefix(map, base) {
    if (!base || !map || typeof map.forEach !== "function") return null;
    let found = null;
    let matches = 0;
    map.forEach((candidate) => {
      const templates = candidate && Array.isArray(candidate.stage_templates) ? candidate.stage_templates : [];
      const hit = templates.some((t) => t && String(t.stage_suffix || "").replace(/_c\d+$/i, "") === base);
      if (!hit) return;
      matches += 1;
      if (matches === 1) found = candidate;
    });
    return matches === 1 ? { atom: found, stageLabel: "" } : null;
  }

  function _applyDynamicRules(candidateMap, name, blockedIds) {
    if (!name || !candidateMap || typeof candidateMap.get !== "function") return null;
    const blocked = blockedIds instanceof Set ? blockedIds : new Set();
    for (let i = 0; i < DYNAMIC_STAGE_RULES.length; i += 1) {
      const rule = DYNAMIC_STAGE_RULES[i];
      if (blocked.has(rule.id)) continue;
      const hit = rule.match(candidateMap, name, blocked);
      if (hit && hit.atom) return hit;
    }
    return null;
  }

  // Declarative OCP strategy list for parameterized stage suffixes.
  const DYNAMIC_STAGE_RULES = [
    {
      id: "ctx",
      match(map, name) {
        const m = /^(?:ctx_|.*_long_ctx_|long_ctx_)(\d+[km]?)$/i.exec(name);
        if (!m) return null;
        const atom = map.get("context_length_ladder");
        return atom ? { atom, stageLabel: m[1].toUpperCase() + " 上下文" } : null;
      },
    },
    {
      id: "prefix",
      match(map, name) {
        const m = /^(?:prefix_ratio_|prefix_r)(\d+)$/i.exec(name);
        if (!m) return null;
        const atom = map.get("prefix_ratio_matrix");
        return atom ? { atom, stageLabel: m[1] + "% 前缀复用" } : null;
      },
    },
    {
      id: "conc",
      match(map, name, blocked) {
        const m = /^(.+)_c(\d+)$/i.exec(name);
        if (!m) return null;
        const base = m[1];
        const conc = Number(m[2]);
        const nextBlocked = new Set(blocked);
        nextBlocked.add("conc");
        nextBlocked.add("dup");
        const baseHit = _findUniqueAtomBySuffix(map, base)
          || _applyDynamicRules(map, base, nextBlocked)
          || _findUniqueAtomByBasePrefix(map, base);
        if (!baseHit || !baseHit.atom) return null;
        const cLabel = conc === 1 ? "单路 c=1" : ("并发 " + conc);
        const stageLabel = baseHit.stageLabel
          ? (baseHit.stageLabel + " · " + cLabel)
          : (conc === 1 ? "单路 (c=1)" : ("并发 " + conc));
        return { atom: baseHit.atom, stageLabel };
      },
    },
    {
      id: "dup",
      match(map, name, blocked) {
        const m = /^(.+)_(\d+)$/.exec(name);
        if (!m || Number(m[2]) < 2) return null;
        const base = m[1];
        const dupIdx = m[2];
        const suffixHit = _lookupAtomBySuffix(map, base);
        if (suffixHit.status === "ambiguous") return null;
        let baseHit = suffixHit.status === "unique" ? { atom: suffixHit.atom, stageLabel: suffixHit.stageLabel } : null;
        if (!baseHit) {
          const nextBlocked = new Set(blocked);
          nextBlocked.add("dup");
          baseHit = _applyDynamicRules(map, base, nextBlocked);
        }
        if (!baseHit || !baseHit.atom) return null;
        const stageLabel = baseHit.stageLabel ? (baseHit.stageLabel + " · #" + dupIdx) : ("#" + dupIdx);
        return { atom: baseHit.atom, stageLabel };
      },
    },
  ];

  function _resolveAtomAndStage(map, explicitAtomId, rawName, suffix) {
    const explicitAtom = explicitAtomId ? map.get(explicitAtomId) : null;
    if (explicitAtom) {
      const templates = Array.isArray(explicitAtom.stage_templates) ? explicitAtom.stage_templates : [];
      const exactTmpl = _matchExactTemplate(templates, rawName, suffix);
      if (exactTmpl) {
        return { atom: explicitAtom, stageLabel: String(exactTmpl.stage_label || "").trim() };
      }
      const singleMap = new Map([[String(explicitAtom.atom_id || explicitAtomId), explicitAtom]]);
      const dyn = _applyDynamicRules(singleMap, rawName)
        || (suffix && suffix !== rawName ? _applyDynamicRules(singleMap, suffix) : null);
      if (dyn) return dyn;
      const concMatch = /_c(\d+)(?:_(\d+))?$/i.exec(suffix || rawName);
      if (concMatch) {
        const conc = Number(concMatch[1]);
        const dupRaw = concMatch[2];
        let stageLabel = conc === 1 ? "单路 (c=1)" : ("并发 " + conc);
        if (dupRaw && Number(dupRaw) >= 2) stageLabel += " · #" + dupRaw;
        return { atom: explicitAtom, stageLabel };
      }
      const fallbackTmpl = templates.length === 1 ? templates[0] : null;
      return { atom: explicitAtom, stageLabel: String((fallbackTmpl && fallbackTmpl.stage_label) || "").trim() };
    }
    // 1. Unique exact template match across catalog (full rawName before stripped suffix).
    if (rawName) {
      const exactHit = _lookupAtomBySuffix(map, rawName);
      if (exactHit.status === "unique") return { atom: exactHit.atom, stageLabel: exactHit.stageLabel };
      if (exactHit.status === "ambiguous") return { atom: null, stageLabel: "" };
    }
    if (suffix && suffix !== rawName) {
      const bySuffix = _lookupAtomBySuffix(map, suffix);
      if (bySuffix.status === "unique") return { atom: bySuffix.atom, stageLabel: bySuffix.stageLabel };
      if (bySuffix.status === "ambiguous") return { atom: null, stageLabel: "" };
    }
    // 2. Direct atom_id match (e.g. stage_filter or breakdown entry carrying atom_id as stage_name).
    const direct = (rawName && map.get(rawName)) || (suffix && map.get(suffix)) || null;
    if (direct) {
      const templates = Array.isArray(direct.stage_templates) ? direct.stage_templates : [];
      const single = templates.length === 1 ? templates[0] : null;
      return { atom: direct, stageLabel: String((single && single.stage_label) || "").trim() };
    }
    // 3. Dynamic parameterized stage suffix rules.
    const dyn = _applyDynamicRules(map, rawName)
      || (suffix && suffix !== rawName ? _applyDynamicRules(map, suffix) : null);
    return dyn || { atom: null, stageLabel: "" };
  }

  function resolveAtomTitle(atomIdOrObj, catalogOrMap) {
    if (atomIdOrObj && typeof atomIdOrObj === "object") {
      const rawObjTitle = String(atomIdOrObj.title || atomIdOrObj.display_name || atomIdOrObj.name || "").trim();
      const rawObjId = String(atomIdOrObj.atom_id || atomIdOrObj.id || "").trim();
      if (rawObjTitle) return cleanTitle(rawObjTitle);
      return rawObjId ? resolveAtomTitle(rawObjId, catalogOrMap) : "";
    }
    const id = String(atomIdOrObj || "").trim();
    if (!id) return "";
    const map = buildAtomMap(catalogOrMap);
    const atom = map.get(id);
    if (!atom) return id;
    const raw = String(atom.title || atom.display_name || atom.name || id).trim();
    return cleanTitle(raw) || id;
  }

  function _resolveBlueprintDisplay(stage, atomMap) {
    const st = stage && typeof stage === "object" ? stage : {};
    const extra = st.extra_params && typeof st.extra_params === "object"
      ? st.extra_params
      : (st.extra && typeof st.extra === "object" ? st.extra : {});
    const explicitAtomId = String(st.atom_id || extra.atom_id || "").trim();
    const map = buildAtomMap(atomMap);
    const rawName = String(st.stage_name || st.active_stage_name || st.name || st.profile || "").trim();
    const suffix = rawName.replace(/^\d+_/, "");
    const resolved = _resolveAtomAndStage(map, explicitAtomId, rawName, suffix);
    const atom = resolved.atom;
    const resolvedAtomId = atom ? String(atom.atom_id || atom.id || "").trim() : "";
    const fullAtomTitle = String(st.atom_title || (atom && (atom.title || atom.display_name)) || "").trim();
    const atomTitle = fullAtomTitle ? cleanTitle(fullAtomTitle) : "";
    const stageLabel = String(st.stage_label || resolved.stageLabel || "").trim();
    return {
      atomId: resolvedAtomId || explicitAtomId,
      atomTitle,
      fullAtomTitle,
      stageLabel: atomTitle ? stageLabel : "",
      rawName: rawName || explicitAtomId || "未命名阶段",
      suffix,
      profile: String(st.profile || ""),
      engine: String(st.engine || "httpx"),
      concurrency: st.concurrency !== undefined ? st.concurrency : (st.c !== undefined ? st.c : "—"),
      numRequests: st.num_requests !== undefined ? st.num_requests : (st.n !== undefined ? st.n : "—"),
      promptTokens: st.prompt_tokens,
      maxTokens: st.max_tokens,
      extra,
      estimatedDurationSec: st.estimated_duration_sec !== undefined ? st.estimated_duration_sec : st.dur,
      nodeId: String(st.node_id || ""),
      urls: Array.isArray(st.target_urls) ? st.target_urls.map((u) => String(u)).filter(Boolean) : [],
      hasAtomTitle: Boolean(atomTitle),
    };
  }

  function _hasExecMetadata(obj) {
    return Boolean(
      obj.profile || obj.engine ||
      obj.concurrency !== undefined || obj.c !== undefined ||
      obj.num_requests !== undefined || obj.n !== undefined
    );
  }

  function _lightweightTooltip(view) {
    const bits = [];
    if (view.fullAtomTitle) bits.push(view.fullAtomTitle);
    else if (view.atomTitle) bits.push(view.atomTitle);
    if (view.stageLabel) bits.push(view.stageLabel);
    if (view.rawName) bits.push("标识 " + view.rawName);
    return bits.join(" · ");
  }

  function resolveStage(stageOrName, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const base = options.planStage && typeof options.planStage === "object" ? options.planStage : {};
    const input = typeof stageOrName === "string"
      ? { stage_name: stageOrName }
      : (stageOrName && typeof stageOrName === "object" ? stageOrName : {});
    const merged = Object.assign({}, base, input);
    if (!merged.stage_name && merged.active_stage_name) merged.stage_name = merged.active_stage_name;
    if (!input.stage_name && base.stage_name && !merged.stage_name) merged.stage_name = base.stage_name;
    const map = buildAtomMap(options.atomMap || options.catalog);
    const view = _resolveBlueprintDisplay(merged, map);
    const rawName = view.rawName || "未命名阶段";
    const hasTitle = Boolean(view.atomTitle) && view.atomTitle !== rawName;
    const title = hasTitle ? view.atomTitle : rawName;
    const stageLabel = hasTitle ? view.stageLabel : "";
    const fullLabel = title + (stageLabel ? (" · " + stageLabel) : "");
    const seqRaw = merged.seq_no;
    const seq = seqRaw !== null && seqRaw !== undefined && seqRaw !== "" && Number.isFinite(Number(seqRaw))
      ? Number(seqRaw) : undefined;
    const tooltip = _hasExecMetadata(merged)
      ? blueprintStageTooltip(view, seq)
      : _lightweightTooltip(view);
    return {
      view,
      atomId: view.atomId,
      title,
      stageLabel,
      fullLabel,
      rawName,
      renamed: hasTitle,
      tooltip: tooltip || rawName,
    };
  }

  function formatStageLabel(stageOrName, opts) {
    return resolveStage(stageOrName, opts).fullLabel;
  }

  globalScope.InferBenchStageDisplay = {
    cleanTitle,
    getCatalog,
    onCatalogReady,
    notifyCatalogUpdated,
    buildAtomMap,
    resolveAtomTitle,
    resolveBlueprintStageDisplay: _resolveBlueprintDisplay,
    resolveStage,
    formatStageLabel,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);

function blueprintAtomMap() {
  return InferBenchStageDisplay.buildAtomMap();
}

function blueprintCleanTitle(title) {
  return InferBenchStageDisplay.cleanTitle(title);
}

function resolveBlueprintStageDisplay(stage, atomMap) {
  return InferBenchStageDisplay.resolveBlueprintStageDisplay(stage, atomMap);
}

function groupBlueprintStages(stages, atomMap) {
  const map = InferBenchStageDisplay.buildAtomMap(atomMap);
  const groups = [];
  (Array.isArray(stages) ? stages : []).forEach((stage, idx) => {
    const st = stage && typeof stage === "object" ? stage : {};
    const view = resolveBlueprintStageDisplay(st, map);
    const seq = Number(st.seq_no) || (idx + 1);
    const entry = { stage: st, view, seq };
    const key = view.hasAtomTitle ? ("atom:" + (view.atomId || view.atomTitle)) : ("stage:" + idx);
    const last = groups[groups.length - 1];
    if (last && last.key === key) {
      last.entries.push(entry);
      return;
    }
    groups.push({ key, atomId: view.atomId, atomTitle: view.atomTitle, entries: [entry] });
  });
  return groups;
}

// Run-detail views receive a live run stage plus (optionally) its plan stage. Merge the
// plan metadata (extra_params.atom_id/profile/engine) with the run stage so detail cards,
// insight tables and live-mission chips reuse the same title + stage label as the blueprint.
function resolveRunStageDisplay(stage, planStage, atomMap) {
  return InferBenchStageDisplay.resolveStage(stage, { planStage, atomMap }).view;
}

function runStageTitleParts(stage, planStage, atomMap) {
  const res = InferBenchStageDisplay.resolveStage(stage, { planStage, atomMap });
  return {
    view: res.view,
    title: res.title,
    stageLabel: res.stageLabel,
    rawName: res.rawName,
    renamed: res.renamed,
    tooltip: res.tooltip,
  };
}

function blueprintStageTooltip(view, seq) {
  const bits = [];
  if (seq) bits.push("阶段 " + pad2(seq));
  if (view.fullAtomTitle) bits.push(view.fullAtomTitle);
  if (view.rawName) bits.push("标识 " + view.rawName);
  if (view.profile) bits.push("profile " + view.profile);
  if (view.engine) bits.push("引擎 " + view.engine);
  bits.push(blueprintParamText(view));
  if (view.promptTokens !== undefined && view.promptTokens !== null) {
    bits.push("prompt " + view.promptTokens + " / max " + (view.maxTokens !== undefined && view.maxTokens !== null ? view.maxTokens : "—"));
  }
  if (view.nodeId) bits.push("节点 " + view.nodeId);
  return bits.join(" · ");
}

function blueprintDurationText(stage) {
  const raw = stage ? (stage.estimated_duration_sec !== undefined ? stage.estimated_duration_sec : stage.dur) : undefined;
  return formatDuration(raw);
}

function blueprintGroupDuration(entries) {
  const total = (Array.isArray(entries) ? entries : []).reduce((sum, entry) => {
    const st = entry && entry.stage ? entry.stage : {};
    const raw = st.estimated_duration_sec !== undefined ? st.estimated_duration_sec : st.dur;
    const num = Number(raw);
    return sum + (Number.isFinite(num) && num > 0 ? num : 0);
  }, 0);
  return formatDuration(total);
}

function blueprintUrlsForEntries(entries, fallbackUrl) {
  const urls = [];
  (Array.isArray(entries) ? entries : []).forEach((entry) => {
    const raw = entry && entry.view && entry.view.urls.length
      ? entry.view.urls
      : (fallbackUrl ? [fallbackUrl] : []);
    raw.forEach((u) => { if (u && !urls.includes(u)) urls.push(u); });
  });
  return urls;
}

function blueprintFormatUrlList(urls) {
  const list = (Array.isArray(urls) ? urls : []).map(String).filter(Boolean);
  if (typeof formatBoundedList === "function") {
    return formatBoundedList(list, { maxVisible: 2, sep: ", " });
  }
  return { text: list.join(", "), fullText: list.join(", ") };
}

function blueprintEffectiveConcurrencyCap(view) {
  const extra = view && view.extra && typeof view.extra === "object" ? view.extra : {};
  const profile = String((view && view.profile) || "");
  const numReq = Math.max(1, Number(view && view.numRequests) || 1);
  if (profile === "coding_branching_tree") {
    const bf = Math.max(1, Number(extra.branch_factor) || 4);
    return Math.min(numReq, bf);
  }
  if (profile === "coding_long_horizon") {
    const sessions = Number(extra.sessions);
    if (Number.isFinite(sessions) && sessions > 0) return Math.min(numReq, Math.floor(sessions));
    const turns = Math.max(1, Number(extra.turns_per_user || extra.turns) || 4);
    return Math.min(numReq, Math.ceil(numReq / turns));
  }
  if (profile === "conversation_replay") {
    if (extra.trace_records || String(extra.trace_path || "").trim()) return null;
    const sessions = Math.max(1, Number(extra.sessions) || 8);
    return Math.min(numReq, sessions);
  }
  return null;
}

function blueprintParamText(view) {
  const profile = String((view && view.profile) || "");
  const extra = view && view.extra && typeof view.extra === "object" ? view.extra : {};
  const c = view && view.concurrency !== undefined ? view.concurrency : "—";
  const n = view && view.numRequests !== undefined ? view.numRequests : "—";
  if (profile === "soak_endurance") {
    const dur = Number(extra.duration_sec || (view && view.estimatedDurationSec) || 0);
    const pool = Math.max(8, Math.min(64, Number(n) || 8));
    if (dur > 0) return "c=" + c + " · 时长=" + formatDuration(dur) + " (种子池=" + pool + ")";
  }
  if (profile === "slo_knee_point_finder") {
    const iters = Math.max(1, Math.min(10, Number(extra.max_iterations) || 5));
    const rawProbe = Number(extra.probe_requests_per_step);
    const nNum = Number(n);
    const rawAtt = extra.slo_attainment_min;
    const attMin = (rawAtt !== undefined && rawAtt !== null && String(rawAtt).trim() !== "") ? Number(rawAtt) : 0.95;
    const effAtt = Number.isFinite(attMin) && attMin >= 0 && attMin <= 1 ? attMin : 0.95;
    const gap = Math.max(0.01, Math.round((1 - effAtt) * 1e6) / 1e6);
    const minRes = Math.max(1, Math.ceil(Math.round((1 / gap) * 1e9) / 1e9));
    const defProbe = Number.isFinite(nNum) && nNum >= minRes
      ? minRes
      : (Number.isFinite(nNum) && nNum >= 4 ? Math.max(4, Math.floor(nNum)) : Math.max(1, nNum || minRes));
    const probeN = Number.isFinite(rawProbe) && rawProbe > 0 ? Math.floor(rawProbe) : defProbe;
    const hasMaxProbe = extra.max_probe_requests_per_step !== undefined && extra.max_probe_requests_per_step !== null && String(extra.max_probe_requests_per_step).trim() !== "";
    const hasConfirm = extra.confirm_requests !== undefined && extra.confirm_requests !== null && String(extra.confirm_requests).trim() !== "";
    const lowRes = probeN < minRes && !hasMaxProbe && !hasConfirm && !blueprintParseBool(extra.sequential_wilson_ci);
    const cdSec = Number(extra.step_cooldown_sec || 0);
    const cdTag = Number.isFinite(cdSec) && cdSec > 0 ? (" · 冷却" + cdSec + "s") : "";
    if (lowRes) {
      return "c=" + c + " · ≤" + iters + "×" + probeN + " req" + cdTag;
    }
    const seqOn = hasMaxProbe || extra.sequential_wilson_ci === undefined || extra.sequential_wilson_ci === null || blueprintParseBool(extra.sequential_wilson_ci);
    const maxProbeN = hasMaxProbe
      ? Math.max(probeN, Math.min(400, Math.floor(Number(extra.max_probe_requests_per_step) || probeN)))
      : (seqOn ? Math.max(probeN, Math.min(100, probeN * 4)) : probeN);
    const confirmN = hasConfirm ? Math.max(0, Math.floor(Number(extra.confirm_requests) || 0)) : Math.max(100, probeN);
    if (maxProbeN > probeN) {
      return "c=" + c + " · ≤" + iters + "×(" + probeN + "~" + maxProbeN + ") req" + (confirmN > 0 ? (" + 确认" + confirmN) : "") + cdTag;
    }
    return "c=" + c + " · ≤" + iters + "×" + probeN + " req" + (confirmN > 0 ? (" + 确认" + confirmN) : "") + cdTag;
  }
  const stageDur = Number(extra.duration_sec || 0);
  if (Number.isFinite(stageDur) && stageDur > 0) {
    return "c=" + c + " · 时长=" + formatDuration(stageDur);
  }
  const cap = blueprintEffectiveConcurrencyCap(view);
  const cNum = Number(c);
  if (cap !== null && Number.isFinite(cNum) && cNum > cap) {
    return "c=" + c + " (有效≤" + cap + ") n=" + n;
  }
  return "c=" + c + " n=" + n;
}

function blueprintControlsHtml(atomId) {
  const aid = esc(atomId);
  return '<span class="bp-item-actions">' +
    '<button type="button" data-bp-move="-1" data-bp-atom="' + aid + '" title="上移" aria-label="上移">' + iconSvg("ic-arrow-up", "ui-icon--xs") + '</button>' +
    '<button type="button" data-bp-move="1" data-bp-atom="' + aid + '" title="下移" aria-label="下移">' + iconSvg("ic-arrow-down", "ui-icon--xs") + '</button>' +
    '<button type="button" data-bp-tune="' + aid + '" title="调参" aria-label="调参">' + iconSvg("ic-tune", "ui-icon--xs") + '</button>' +
    '<button type="button" data-bp-remove="' + aid + '" title="移除" aria-label="移除">' + iconSvg("ic-close", "ui-icon--xs") + '</button>' +
    '</span>';
}

function blueprintAtomControls(view, opts) {
  if (!opts.editable || !view.atomId) return "";
  if (opts.seenAtoms) {
    if (opts.seenAtoms.has(view.atomId)) return "";
    opts.seenAtoms.add(view.atomId);
  }
  return blueprintControlsHtml(view.atomId);
}

function blueprintTunedTag(view, opts) {
  const overrides = opts.atomOverrides;
  if (!view.atomId || !overrides) return "";
  const prefix = view.atomId + ".";
  const hasOverride = Boolean(overrides[view.atomId]) || Object.keys(overrides).some((k) => k.startsWith(prefix));
  return hasOverride ? '<span class="bp-tuned-tag">已调参</span>' : "";
}

function blueprintUrlMeta(urlInfo) {
  if (!urlInfo || !urlInfo.text) return "";
  return '<div class="bp-meta" title="' + esc(urlInfo.fullText) + '">' + esc(urlInfo.text) + '</div>';
}

function renderBlueprintSingleCard(entry, opts) {
  const view = entry.view;
  const urls = blueprintUrlsForEntries([entry], opts.fallbackUrl);
  const urlInfo = blueprintFormatUrlList(urls);
  const tooltip = blueprintStageTooltip(view, entry.seq) + (urls.length ? " · " + urls.join(", ") : "");
  const title = view.atomTitle || view.rawName || view.profile || "未命名阶段";
  const tags = [];
  if (view.atomTitle && view.stageLabel) tags.push('<span class="bp-stage-tag">' + esc(view.stageLabel) + '</span>');
  const tuned = blueprintTunedTag(view, opts);
  if (tuned) tags.push(tuned);
  const controls = blueprintAtomControls(view, opts);
  const metaBits = [view.rawName];
  if (opts.includeNode && view.nodeId) metaBits.push(view.nodeId);
  metaBits.push(blueprintParamText(view), view.engine);
  return '<li class="bp-item">' +
    '<span class="bp-seq">' + pad2(entry.seq) + '</span>' +
    '<div class="bp-body">' +
      '<div class="bp-title-row"><div class="bp-title-main"><strong tabindex="0" title="' + esc(tooltip) + '">' + esc(title) + '</strong>' + tags.join("") + '</div>' +
      '<span class="bp-head-right">' + controls + '<span class="bp-dur">' + esc(blueprintDurationText(entry.stage)) + '</span></span></div>' +
      '<div class="bp-meta" title="' + esc(tooltip) + '">' + esc(metaBits.filter(Boolean).join(" · ")) + '</div>' +
      blueprintUrlMeta(urlInfo) +
    '</div></li>';
}

function blueprintParseBool(value) {
  if (typeof value === "boolean") return value;
  const text = String(value || "").trim().toLowerCase();
  return text === "1" || text === "true" || text === "yes" || text === "on";
}

function blueprintIsColdStage(stage) {
  const st = stage && typeof stage === "object" ? stage : {};
  const extra = st.extra_params && typeof st.extra_params === "object" ? st.extra_params : {};
  const phase = String(extra.phase || "").trim().toLowerCase();
  if (phase === "warm") return false;
  if (phase === "cold") return true;
  if (Object.prototype.hasOwnProperty.call(extra, "is_cold")) return blueprintParseBool(extra.is_cold);
  if (blueprintParseBool(extra.nocache)) return true;
  const nameLow = String(st.stage_name || st.name || "").toLowerCase();
  return nameLow.includes("cold") && !nameLow.includes("warm");
}

function blueprintStageAtomKey(stage) {
  const st = stage && typeof stage === "object" ? stage : {};
  const extra = st.extra_params && typeof st.extra_params === "object" ? st.extra_params : {};
  const atomId = String(st.atom_id || extra.atom_id || "").trim();
  return atomId || String(st.profile || "").trim();
}

function shouldShowBlueprintCleanup(policy, prevStage, currStage) {
  const pol = policy && typeof policy === "object" ? policy : {};
  const mode = String(pol.cache_cleanup_mode || "off").trim().toLowerCase();
  if (!mode || mode === "off") return false;
  const coldVerify = String(pol.cache_cleanup_cold_verification || "off").trim().toLowerCase();
  const curr = currStage && typeof currStage === "object" ? currStage : {};
  const currProf = String(curr.profile || "").trim();
  if (currProf === "env_probe" || currProf === "cache_cleanup") return false;
  const prev = prevStage && typeof prevStage === "object" ? prevStage : null;
  if (prev && String(prev.profile || "").trim() === "cache_cleanup") return false;
  if (mode === "between_stages") {
    if (!prev || String(prev.profile || "").trim() === "env_probe") {
      return blueprintIsColdStage(curr) || (Boolean(coldVerify) && coldVerify !== "off");
    }
    return true;
  }
  if (mode === "between_atoms") {
    if (!prev || String(prev.profile || "").trim() === "env_probe") {
      return blueprintIsColdStage(curr) || (Boolean(coldVerify) && coldVerify !== "off");
    }
    return blueprintStageAtomKey(prev) !== blueprintStageAtomKey(curr);
  }
  if (mode === "before_cold_stage") {
    return blueprintIsColdStage(curr);
  }
  return false;
}

function renderBlueprintCleanupDivider(policy) {
  const pol = policy && typeof policy === "object" ? policy : {};
  const mode = String(pol.cache_cleanup_mode || "off").trim().toLowerCase();
  const coldVerify = String(pol.cache_cleanup_cold_verification || "off").trim().toLowerCase();
  const modeLabels = {
    between_atoms: "原子/臂切换间",
    between_stages: "每阶段切换前",
    before_cold_stage: "冷阶段前",
  };
  const parts = [modeLabels[mode] || mode];
  if (coldVerify === "strict") parts.push("冷态严格门禁");
  else if (coldVerify === "lenient") parts.push("冷态宽松排除");
  if (String(pol.cache_cleanup_on_failure || "") === "fail_fast") parts.push("fail_fast");
  const cd = Number(pol.cache_cleanup_cooldown_sec || 0);
  if (cd > 0) parts.push("冷却 " + cd + "s");
  return '<li class="bp-cleanup-divider"><span>' + (typeof iconSvg === "function" ? iconSvg("ic-bolt-clean", "ui-icon--xs") : "") + ' 自动清理推理引擎缓存</span><em>' + esc(parts.join(" · ")) + '</em></li>';
}

function renderBlueprintGroupCard(group, opts) {
  const entries = group.entries || [];
  const first = entries[0];
  const last = entries[entries.length - 1];
  const view = first.view;
  const atomId = group.atomId || view.atomId || "";
  const title = group.atomTitle || view.rawName || atomId || "未命名案例";
  const urls = blueprintUrlsForEntries(entries, opts.fallbackUrl);
  const urlInfo = blueprintFormatUrlList(urls);
  const rangeLabel = first.seq !== last.seq ? (pad2(first.seq) + "–" + pad2(last.seq)) : pad2(first.seq);
  const engines = Array.from(new Set(entries.map((e) => e.view.engine).filter(Boolean)));
  const groupTooltip = [
    title,
    atomId ? ("原子 " + atomId) : "",
    entries.length + " 个阶段",
    entries.map((e) => e.view.rawName).join(" / "),
    urls.join(", "),
  ].filter(Boolean).join(" · ");
  const tuned = blueprintTunedTag(view, opts);
  const controls = blueprintAtomControls(view, opts);
  const children = entries.map((entry, idx) => {
    const v = entry.view;
    const childUrls = blueprintUrlsForEntries([entry], opts.fallbackUrl);
    const childTooltip = blueprintStageTooltip(v, entry.seq) + (childUrls.length ? " · " + childUrls.join(", ") : "");
    const label = v.stageLabel || v.rawName || v.profile || "阶段";
    const childMeta = [];
    if (v.stageLabel) childMeta.push(v.rawName);
    if (opts.includeNode && v.nodeId) childMeta.push(v.nodeId);
    childMeta.push(blueprintParamText(v));
    const divider = idx > 0 && shouldShowBlueprintCleanup(opts.cleanupPolicy, entries[idx - 1].stage, entry.stage)
      ? renderBlueprintCleanupDivider(opts.cleanupPolicy)
      : "";
    const childTuneBtn = (opts.editable && atomId)
      ? '<button type="button" class="bp-child-tune-btn" data-bp-tune-stage="' + esc(atomId) + '" data-bp-stage-idx="' + idx + '" title="调整该阶段参数" aria-label="调整该阶段参数">' + iconSvg("ic-tune", "ui-icon--xs") + '</button>'
      : "";
    return divider + '<li class="bp-child">' +
      '<span class="bp-seq bp-seq--sub">' + pad2(entry.seq) + '</span>' +
      '<div class="bp-body">' +
        '<div class="bp-child-row"><strong tabindex="0" title="' + esc(childTooltip) + '">' + esc(label) + '</strong>' +
        '<span class="bp-head-right">' + childTuneBtn + '<span class="bp-dur">' + esc(blueprintDurationText(entry.stage)) + '</span></span></div>' +
        '<div class="bp-meta" title="' + esc(childTooltip) + '">' + esc(childMeta.filter(Boolean).join(" · ")) + '</div>' +
      '</div></li>';
  }).join("");
  return '<li class="bp-group">' +
    '<div class="bp-group-head">' +
      '<span class="bp-range" title="' + esc("阶段 " + rangeLabel + "，共 " + entries.length + " 个阶段") + '">' + esc(rangeLabel) + '</span>' +
      '<div class="bp-body">' +
        '<div class="bp-title-row"><div class="bp-title-main"><strong tabindex="0" title="' + esc(groupTooltip) + '">' + esc(title) + '</strong>' +
        '<span class="bp-stage-tag bp-stage-tag--count">' + esc(entries.length) + ' 阶段</span>' + tuned + '</div>' +
        '<span class="bp-head-right">' + controls + '<span class="bp-dur">' + esc(blueprintGroupDuration(entries)) + '</span></span></div>' +
        '<div class="bp-meta" title="' + esc(groupTooltip) + '">' + esc([atomId || view.rawName, engines.join(" / ")].filter(Boolean).join(" · ")) + '</div>' +
        blueprintUrlMeta(urlInfo) +
      '</div>' +
    '</div>' +
    '<ol class="bp-children">' + children + '</ol>' +
  '</li>';
}

// Callers rendering several slices (e.g. head + expandable rest) must pass one
// shared `seenAtoms` Set so atom-level edit controls render only once overall.
function renderBlueprintGroupItems(groups, opts) {
  const options = opts || {};
  const seenAtoms = options.seenAtoms || new Set();
  const prevStageRef = options.prevStageRef || { stage: null };
  const renderOpts = Object.assign({}, options, { seenAtoms, prevStageRef });
  return (Array.isArray(groups) ? groups : []).map((group) => {
    const entries = group && Array.isArray(group.entries) ? group.entries : [];
    if (!entries.length) return "";
    if (entries.length === 1 || !group.atomTitle) {
      return entries.map((entry) => {
        const divider = shouldShowBlueprintCleanup(renderOpts.cleanupPolicy, prevStageRef.stage, entry.stage)
          ? renderBlueprintCleanupDivider(renderOpts.cleanupPolicy)
          : "";
        prevStageRef.stage = entry.stage;
        return divider + renderBlueprintSingleCard(entry, renderOpts);
      }).join("");
    }
    const divider = shouldShowBlueprintCleanup(renderOpts.cleanupPolicy, prevStageRef.stage, entries[0].stage)
      ? renderBlueprintCleanupDivider(renderOpts.cleanupPolicy)
      : "";
    prevStageRef.stage = entries[entries.length - 1].stage;
    return divider + renderBlueprintGroupCard(group, renderOpts);
  }).join("");
}
