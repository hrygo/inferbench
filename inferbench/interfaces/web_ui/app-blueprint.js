"use strict";
// Execution blueprint / pending-plan stage presentation shared by compose and runs views.
// Resolves human-readable atom titles + stage labels from server fields or the atom catalog,
// groups consecutive stages of the same atom, and always keeps raw stage_name/profile traceable.

function blueprintAtomMap() {
  const atoms = (typeof catalogCache !== "undefined" && catalogCache && Array.isArray(catalogCache.atoms))
    ? catalogCache.atoms : [];
  return new Map(atoms.map((a) => [a.atom_id, a]));
}

function blueprintCleanTitle(title) {
  if (typeof cleanCatalogTitle === "function") return cleanCatalogTitle(title);
  return String(title || "").trim();
}

// Fallback for stages without extra_params.atom_id (e.g. persisted run summaries):
// resolve by unique stage_suffix across the catalog; ambiguous or unknown names stay raw.
function findBlueprintAtomByStageName(map, rawName, suffix) {
  if (!rawName || !map || typeof map.forEach !== "function") return null;
  let found = null;
  let matches = 0;
  map.forEach((candidate) => {
    const templates = candidate && Array.isArray(candidate.stage_templates) ? candidate.stage_templates : [];
    const hit = templates.some((t) => t && (t.stage_suffix === rawName || t.stage_suffix === suffix));
    if (!hit) return;
    matches += 1;
    if (matches === 1) found = candidate;
  });
  return matches === 1 ? found : null;
}

function resolveBlueprintStageDisplay(stage, atomMap) {
  const st = stage && typeof stage === "object" ? stage : {};
  const extra = st.extra_params && typeof st.extra_params === "object" ? st.extra_params : {};
  const atomId = String(st.atom_id || extra.atom_id || "");
  const map = atomMap && typeof atomMap.get === "function" ? atomMap : blueprintAtomMap();
  const rawName = String(st.stage_name || st.name || st.profile || "");
  const suffix = rawName.replace(/^\d+_/, "");
  const atom = atomId ? map.get(atomId) : findBlueprintAtomByStageName(map, rawName, suffix);
  const templates = atom && Array.isArray(atom.stage_templates) ? atom.stage_templates : [];
  // Match the full raw stage_name first, then the prefix-stripped suffix, so a
  // future suffix that itself starts with digits is never shadowed by the strip.
  const tmpl = templates.find((t) => t && t.stage_suffix === rawName)
    || templates.find((t) => t && t.stage_suffix === suffix)
    || (templates.length === 1 ? templates[0] : null);
  const fullAtomTitle = String(st.atom_title || (atom && atom.title) || "").trim();
  const atomTitle = fullAtomTitle ? blueprintCleanTitle(fullAtomTitle) : "";
  const stageLabel = String(st.stage_label || (tmpl && tmpl.stage_label) || "").trim();
  return {
    atomId,
    atomTitle,
    fullAtomTitle,
    stageLabel: atomTitle ? stageLabel : "",
    rawName: rawName || atomId || "未命名阶段",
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

function groupBlueprintStages(stages, atomMap) {
  const map = atomMap && typeof atomMap.get === "function" ? atomMap : blueprintAtomMap();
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
  const base = planStage && typeof planStage === "object" ? planStage : {};
  const live = stage && typeof stage === "object" ? stage : {};
  const merged = Object.assign({}, base, live);
  if (!live.stage_name && base.stage_name) merged.stage_name = base.stage_name;
  return resolveBlueprintStageDisplay(merged, atomMap);
}

function runStageTitleParts(stage, planStage, atomMap) {
  const view = resolveRunStageDisplay(stage, planStage, atomMap);
  const rawName = view.rawName || "未命名阶段";
  const hasTitle = Boolean(view.atomTitle) && view.atomTitle !== rawName;
  const seqRaw = stage && stage.seq_no;
  const seq = seqRaw !== null && seqRaw !== undefined && seqRaw !== "" && Number.isFinite(Number(seqRaw))
    ? Number(seqRaw) : undefined;
  return {
    view,
    title: hasTitle ? view.atomTitle : rawName,
    stageLabel: hasTitle ? view.stageLabel : "",
    rawName,
    renamed: hasTitle,
    tooltip: blueprintStageTooltip(view, seq),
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
    return "c=" + c + " · ≤" + iters + "×" + probeN + " req";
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
  const curr = currStage && typeof currStage === "object" ? currStage : {};
  const currProf = String(curr.profile || "").trim();
  if (currProf === "env_probe" || currProf === "cache_cleanup") return false;
  const prev = prevStage && typeof prevStage === "object" ? prevStage : null;
  if (prev && String(prev.profile || "").trim() === "cache_cleanup") return false;
  if (mode === "between_stages") {
    return Boolean(prev && String(prev.profile || "").trim() !== "env_probe");
  }
  if (mode === "between_atoms") {
    if (!prev || String(prev.profile || "").trim() === "env_probe") return false;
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
  const modeLabels = {
    between_atoms: "原子/臂切换间",
    between_stages: "每阶段切换前",
    before_cold_stage: "冷阶段前",
  };
  const parts = [modeLabels[mode] || mode];
  if (String(pol.cache_cleanup_on_failure || "") === "fail_fast") parts.push("fail_fast");
  const cd = Number(pol.cache_cleanup_cooldown_sec || 0);
  if (cd > 0) parts.push("冷却 " + cd + "s");
  return '<li class="bp-cleanup-divider"><span>⚡ 自动清理推理引擎缓存</span><em>' + esc(parts.join(" · ")) + '</em></li>';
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
