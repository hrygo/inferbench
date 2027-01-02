"use strict";
// Pure inline SVG visualizations & UX helpers for #compose (R03).
// Zero external deps, Cobalt-Slate palette, safe under isolated Node vm tests.

function _cvEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _cvNum(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

const ATOM_DIM_META = {
  preflight_health: { icon: "ic-dim-preflight", label: "探活冒烟" },
  kv_cache: { icon: "ic-dim-kv", label: "KV 缓存" },
  long_horizon_coding: { icon: "ic-dim-coding", label: "长程编码" },
  decode_accel: { icon: "ic-dim-spec", label: "投机解码" },
  long_context: { icon: "ic-dim-longctx", label: "长上下文" },
  slo_capacity: { icon: "ic-dim-slo", label: "SLO 容量" },
  quality_gate: { icon: "ic-dim-quality", label: "质量门禁" },
  trace_replay: { icon: "ic-dim-trace", label: "重尾回放" },
  reasoning_agent: { icon: "ic-dim-reasoning", label: "深度推理" },
  stability_soak: { icon: "ic-dim-soak", label: "长时浸泡" },
  pd_disaggregation: { icon: "ic-dim-pd", label: "PD 分离" },
};

function resolveAtomDimMeta(catKey, rawLabel) {
  const k = String(catKey || "").trim();
  if (ATOM_DIM_META[k]) return ATOM_DIM_META[k];
  const fallback = String(rawLabel || k || "其他").trim();
  return { icon: "ic-sliders", label: fallback };
}

function renderAtomWaveformSvg(atomId, category) {
  const id = String(atomId || "").toLowerCase();
  const cat = String(category || "").toLowerCase();
  const gid = "aw_" + (id || cat || "gen").replace(/[^a-z0-9_]/g, "_");
  let body = "";
  let accent = "#2563EB";
  if (id === "env_probe_and_liveness" || cat === "preflight_health" && id.includes("probe")) {
    accent = "#0284C7";
    body = '<path d="M4 22H36L46 10L56 28L66 18L76 22H112L122 12L132 26L142 20L152 22H176" fill="none" stroke="' + accent + '" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<circle cx="46" cy="10" r="2.4" fill="' + accent + '"/><circle cx="122" cy="12" r="2.2" fill="' + accent + '"/>';
  } else if (id === "baseline_smoke" || cat === "preflight_health") {
    body = '<path d="M8 28H34V16H146V28H172V28Z" fill="url(#' + gid + ')" stroke="none"/>' +
      '<path d="M8 28H34V16H146V28H172" fill="none" stroke="' + accent + '" stroke-width="1.8" stroke-linejoin="round"/>';
  } else if (id === "prefix_cold_warm_pair" || cat === "kv_cache") {
    body = '<path d="M8 30H24L38 7L54 30H88L102 20L116 30H172" fill="none" stroke="' + accent + '" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<rect x="28" y="6" width="22" height="24" rx="3" fill="' + accent + '" fill-opacity="0.14"/>' +
      '<rect x="92" y="19" width="20" height="11" rx="3" fill="#059669" fill-opacity="0.22"/>';
  } else if (id === "context_length_ladder" || cat === "long_context") {
    const heights = [6, 11, 16, 22, 27];
    body = heights.map((h, i) => '<rect x="' + (16 + i * 32) + '" y="' + (31 - h) + '" width="22" height="' + h + '" rx="3" fill="url(#' + gid + ')" stroke="' + accent + '" stroke-opacity="0.45" stroke-width="0.8"/>').join("");
  } else if (id === "goodput_concurrency_sweep" || cat === "slo_capacity") {
    body = '<line x1="8" y1="14" x2="172" y2="14" stroke="#DC2626" stroke-width="1" stroke-dasharray="3 3" opacity="0.7"/>' +
      '<path d="M8 30C46 29 74 22 106 14C132 8 152 6 172 6L172 30Z" fill="url(#' + gid + ')"/>' +
      '<path d="M8 30C46 29 74 22 106 14C132 8 152 6 172 6" fill="none" stroke="' + accent + '" stroke-width="1.85"/>' +
      '<circle cx="106" cy="14" r="3" fill="#D97706"/>';
  } else if (id === "coding_multiturn_session" || cat === "long_horizon_coding") {
    body = '<path d="M10 29L10 23H36L36 29L48 29L48 18H78L78 29L90 29L90 13H126L126 29L138 29L138 7H170V29Z" fill="url(#' + gid + ')"/>' +
      '<path d="M10 29V23H36V29H48V18H78V29H90V13H126V29H138V7H170V29" fill="none" stroke="' + accent + '" stroke-width="1.65" stroke-linejoin="round"/>';
  } else if (id === "spec_decode_code_edit" || cat === "decode_accel") {
    body = '<rect x="18" y="18" width="26" height="12" rx="3" fill="#64748B" fill-opacity="0.32"/>' +
      '<rect x="52" y="8" width="26" height="22" rx="3" fill="' + accent + '" fill-opacity="0.78"/>' +
      '<rect x="102" y="19" width="26" height="11" rx="3" fill="#64748B" fill-opacity="0.32"/>' +
      '<rect x="136" y="6" width="26" height="24" rx="3" fill="#0284C7" fill-opacity="0.82"/>';
  } else if (id === "disaggregated_pd_transfer" || cat === "pd_disaggregation") {
    body = '<rect x="12" y="8" width="46" height="20" rx="5" fill="#2563EB" fill-opacity="0.16" stroke="#2563EB" stroke-width="1.3"/>' +
      '<rect x="122" y="8" width="46" height="20" rx="5" fill="#0284C7" fill-opacity="0.16" stroke="#0284C7" stroke-width="1.3"/>' +
      '<path d="M62 18H116M109 12L117 18L109 24" fill="none" stroke="#0284C7" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>';
  } else if (cat === "quality_gate") {
    accent = "#059669";
    body = '<path d="M12 24H54L68 12L86 12L100 22H168" fill="none" stroke="' + accent + '" stroke-width="1.85" stroke-linecap="round"/>' +
      '<circle cx="77" cy="12" r="3" fill="' + accent + '"/>';
  } else if (cat === "trace_replay") {
    accent = "#0284C7";
    body = '<path d="M8 29C22 28 32 8 44 10C56 12 68 25 96 27C126 29 148 29 172 29Z" fill="url(#' + gid + ')"/>' +
      '<path d="M8 29C22 28 32 8 44 10C56 12 68 25 96 27C126 29 148 29 172 29" fill="none" stroke="' + accent + '" stroke-width="1.8"/>';
  } else if (cat === "stability_soak") {
    accent = "#059669";
    body = '<path d="M8 19H30L38 14L46 23L54 18H90L98 13L106 22L114 18H150L158 15L166 20H172" fill="none" stroke="' + accent + '" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"/>';
  } else if (cat === "reasoning_agent") {
    body = '<circle cx="28" cy="18" r="5" fill="#2563EB" fill-opacity="0.22" stroke="#2563EB" stroke-width="1.3"/>' +
      '<circle cx="88" cy="10" r="5" fill="#0284C7" fill-opacity="0.22" stroke="#0284C7" stroke-width="1.3"/>' +
      '<circle cx="88" cy="26" r="5" fill="#0284C7" fill-opacity="0.22" stroke="#0284C7" stroke-width="1.3"/>' +
      '<circle cx="148" cy="18" r="5" fill="#059669" fill-opacity="0.22" stroke="#059669" stroke-width="1.3"/>' +
      '<path d="M33 16L83 10M33 20L83 26M93 10L143 16M93 26L143 20" stroke="#64748B" stroke-width="1.2"/>';
  } else {
    body = '<path d="M8 26Q48 10 88 18T172 10V30H8Z" fill="url(#' + gid + ')"/>' +
      '<path d="M8 26Q48 10 88 18T172 10" fill="none" stroke="' + accent + '" stroke-width="1.75"/>';
  }
  return '<svg class="atom-wave-svg" viewBox="0 0 180 36" height="36" preserveAspectRatio="none" aria-hidden="true">' +
    '<defs><linearGradient id="' + gid + '" x1="0" y1="0" x2="0" y2="1">' +
      '<stop offset="0%" stop-color="' + accent + '" stop-opacity="0.28"/>' +
      '<stop offset="100%" stop-color="' + accent + '" stop-opacity="0.02"/>' +
    '</linearGradient></defs>' +
    '<line x1="6" y1="30" x2="174" y2="30" stroke="var(--border-default, #CBD5E1)" stroke-width="0.7" stroke-dasharray="2 3"/>' +
    body +
  '</svg>';
}

function renderRecipeMiniDotsSvg(count) {
  const n = Math.min(8, Math.max(1, Number(count) || 1));
  const step = 14;
  const w = n * step + 4;
  const dots = [];
  for (let i = 0; i < n; i += 1) {
    const cx = 6 + i * step;
    if (i > 0) dots.push('<line x1="' + (cx - step + 3) + '" y1="6" x2="' + (cx - 3) + '" y2="6" stroke="currentColor" stroke-opacity="0.35" stroke-width="1.2"/>');
    dots.push('<circle cx="' + cx + '" cy="6" r="2.8" fill="currentColor" fill-opacity="' + (0.45 + 0.5 * (i / Math.max(1, n - 1))).toFixed(2) + '"/>');
  }
  return '<svg class="recipe-mini-dots" viewBox="0 0 ' + w + ' 12" width="' + w + '" height="12" aria-hidden="true">' + dots.join("") + '</svg>';
}

function renderRecipePipelineSvg(atomIds, catalog) {
  const ids = Array.isArray(atomIds) ? atomIds.filter(Boolean) : [];
  if (!ids.length) return "";
  const atoms = (catalog && Array.isArray(catalog.atoms)) ? catalog.atoms : [];
  const labelOf = (aid) => {
    if (typeof InferBenchStageDisplay !== "undefined") return InferBenchStageDisplay.resolveAtomTitle(aid, catalog);
    const hit = atoms.find((a) => a.atom_id === aid);
    const raw = (hit && hit.title) || aid;
    return typeof cleanCatalogTitle === "function" ? cleanCatalogTitle(raw) : String(raw);
  };
  const nodes = ids.slice(0, 8).map((aid, idx) => {
    const arrow = idx > 0 ? '<span class="recipe-pipe-arrow" aria-hidden="true">→</span>' : "";
    const title = labelOf(aid);
    return arrow + '<span class="recipe-pipe-node" title="' + _cvEsc(aid) + '"><em>' + (idx + 1) + '</em>' + _cvEsc(title) + '</span>';
  }).join("");
  const extra = ids.length > 8 ? '<span class="recipe-pipe-more">+' + (ids.length - 8) + '</span>' : "";
  const chev = typeof iconSvg === "function" ? iconSvg("ic-chevron-right", "ui-icon--xs") : "";
  return '<div class="recipe-pipeline-bar">' +
    '<div class="recipe-pipeline-track"><span class="bar-label">流水线</span>' + nodes + extra + '</div>' +
    '<button class="btn-text-action" type="button" id="btn-jump-atoms"><span>基于此配方微调原子</span>' + chev + '</button>' +
  '</div>';
}

function renderBlueprintTimelineSvg(stages, guardrails, cleanupPolicy) {
  const list = Array.isArray(stages) ? stages : [];
  if (!list.length) return "";
  const w = 320;
  const h = 76;
  const padL = 8;
  const padR = 8;
  const padT = 10;
  const padB = 20;
  const chartW = w - padL - padR;
  const chartH = h - padT - padB;
  const durs = list.map((s) => Math.max(1, Number((s && s.estimated_duration_sec) || 10)));
  const maxDur = Math.max.apply(null, durs);
  const concs = list.map((s) => Math.max(1, Number((s && s.concurrency) || 1)));
  const maxC = Math.max.apply(null, concs);
  const step = chartW / list.length;
  const barW = Math.max(6, Math.min(28, step - 4));
  const bars = [];
  const linePts = [];
  const cleanupMode = cleanupPolicy && String(cleanupPolicy.cache_cleanup_mode || "off").toLowerCase();
  list.forEach((s, i) => {
    const cx = padL + i * step + step / 2;
    const bh = Math.max(6, (durs[i] / maxDur) * (chartH - 6));
    const bx = cx - barW / 2;
    const by = padT + chartH - bh;
    const ly = padT + chartH - (concs[i] / maxC) * (chartH - 8) - 4;
    linePts.push(cx.toFixed(1) + "," + ly.toFixed(1));
    if (i > 0 && cleanupMode && cleanupMode !== "off") {
      const prevAtom = list[i - 1] && list[i - 1].atom_id;
      const showDiv = cleanupMode === "between_stages" || (cleanupMode === "between_atoms" && s.atom_id !== prevAtom);
      if (showDiv) {
        const dx = (padL + i * step).toFixed(1);
        bars.push('<line x1="' + dx + '" y1="' + padT + '" x2="' + dx + '" y2="' + (padT + chartH) + '" stroke="#D97706" stroke-width="1" stroke-dasharray="2 2"/>');
      }
    }
    bars.push('<rect x="' + bx.toFixed(1) + '" y="' + by.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + bh.toFixed(1) + '" rx="2" fill="url(#bp_tl_grad)"><title>' + _cvEsc((s.stage_name || s.atom_id || "S" + (i + 1)) + " · c=" + concs[i] + " · " + Math.round(durs[i]) + "s") + '</title></rect>');
  });
  const poly = linePts.length >= 2
    ? '<polyline fill="none" stroke="#0284C7" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="' + linePts.join(" ") + '"/>'
    : "";
  const g = guardrails && typeof guardrails === "object" ? guardrails : {};
  const hbmLim = _cvNum(g.hbm_limit_pct) !== null ? Number(g.hbm_limit_pct) : 92;
  const tpotLim = _cvNum(g.tpot_limit_ms) !== null ? Number(g.tpot_limit_ms) : 45;
  return '<div class="bp-timeline-card">' +
    '<div class="bp-timeline-head"><span>执行时序与并发剖面</span><em>HBM ≤ ' + hbmLim + '% · TPOT ≤ ' + tpotLim + 'ms</em></div>' +
    '<svg class="bp-timeline-svg" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="执行蓝图时序与并发剖面图">' +
      '<defs><linearGradient id="bp_tl_grad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#2563EB" stop-opacity="0.55"/><stop offset="100%" stop-color="#2563EB" stop-opacity="0.14"/></linearGradient></defs>' +
      bars.join("") + poly +
      '<text x="8" y="' + (h - 4) + '" font-size="9.5" fill="var(--ink-tertiary)">S01</text>' +
      '<text x="' + (w / 2) + '" y="' + (h - 4) + '" text-anchor="middle" font-size="9.5" fill="var(--ink-tertiary)">柱=耗时 · 线=并发(峰值 c=' + maxC + ')</text>' +
      '<text x="' + (w - 8) + '" y="' + (h - 4) + '" text-anchor="end" font-size="9.5" fill="var(--ink-tertiary)">S' + String(list.length).padStart(2, "0") + '</text>' +
    '</svg>' +
  '</div>';
}

function renderSloRulerSvg(metric, value, thresholds) {
  const th = thresholds || {};
  const min = _cvNum(th.min) !== null ? Number(th.min) : 0;
  const max = _cvNum(th.max) !== null ? Number(th.max) : 100;
  const warnAt = _cvNum(th.warn) !== null ? Number(th.warn) : 85;
  const critAt = _cvNum(th.crit) !== null ? Number(th.crit) : 92;
  const val = _cvNum(value) !== null ? Number(value) : warnAt;
  const unit = String(th.unit || "");
  const span = Math.max(1e-6, max - min);
  const pos = (x) => Math.min(100, Math.max(0, ((x - min) / span) * 100));
  const wPct = pos(warnAt);
  const cPct = pos(critAt);
  const vPct = pos(val);
  const w = 220;
  const vx = (vPct / 100) * (w - 16) + 8;
  const tone = val >= critAt ? "#DC2626" : (val >= warnAt ? "#D97706" : "#059669");
  return '<div class="slo-ruler-card">' +
    '<div class="slo-ruler-head"><span>' + _cvEsc(metric) + '</span><strong style="color:' + tone + '">≤ ' + _cvEsc(val) + _cvEsc(unit) + '</strong></div>' +
    '<svg class="slo-ruler-svg" viewBox="0 0 ' + w + ' 26" role="img" aria-label="' + _cvEsc(metric + " 安全标尺") + '">' +
      '<rect x="8" y="10" width="' + ((w - 16) * wPct / 100).toFixed(1) + '" height="6" rx="3" fill="#10B981" fill-opacity="0.72"/>' +
      '<rect x="' + (8 + (w - 16) * wPct / 100).toFixed(1) + '" y="10" width="' + Math.max(2, (w - 16) * (cPct - wPct) / 100).toFixed(1) + '" height="6" fill="#F59E0B" fill-opacity="0.78"/>' +
      '<rect x="' + (8 + (w - 16) * cPct / 100).toFixed(1) + '" y="10" width="' + Math.max(2, (w - 16) * (100 - cPct) / 100).toFixed(1) + '" height="6" rx="3" fill="#DC2626" fill-opacity="0.78"/>' +
      '<polygon points="' + vx.toFixed(1) + ',9 ' + (vx - 4).toFixed(1) + ',2 ' + (vx + 4).toFixed(1) + ',2" fill="' + tone + '"/>' +
      '<text x="8" y="24" font-size="8.5" fill="var(--ink-tertiary)">' + min + unit + '</text>' +
      '<text x="' + (8 + (w - 16) * wPct / 100).toFixed(1) + '" y="24" text-anchor="middle" font-size="8.5" fill="#D97706">' + warnAt + '</text>' +
      '<text x="' + (w - 8) + '" y="24" text-anchor="end" font-size="8.5" fill="var(--ink-tertiary)">' + max + unit + '</text>' +
    '</svg>' +
  '</div>';
}

function renderComposeSloRulers(criteria) {
  const c = criteria && typeof criteria === "object" ? criteria : {};
  const hbm = _cvNum(c.hbm_dynamic_limit_pct !== undefined ? c.hbm_dynamic_limit_pct : c.max_hbm_pct) ?? 92;
  const tpot = _cvNum(c.tpot_p95_limit_ms !== undefined ? c.tpot_p95_limit_ms : c.max_tpot_p95_ms) ?? 45;
  const errMax = _cvNum(c.max_error_count) ?? 0;
  return renderSloRulerSvg("HBM 动态上限", hbm, { min: 40, max: 100, warn: 85, crit: 92, unit: "%" }) +
    renderSloRulerSvg("TPOT P95 上限", tpot, { min: 0, max: 100, warn: 30, crit: 60, unit: "ms" }) +
    renderSloRulerSvg("错误请求容忍", errMax, { min: 0, max: 10, warn: 1, crit: 5, unit: "次" });
}

function renderStageDualAxisPreviewSvg(stages, activeIdx) {
  const list = Array.isArray(stages) ? stages : [];
  if (!list.length) return "";
  const w = 520;
  const h = 116;
  const padL = 38;
  const padR = 38;
  const padT = 16;
  const padB = 24;
  const chartW = w - padL - padR;
  const chartH = h - padT - padB;
  const toks = list.map((s) => Math.max(0, Number((s && s.prompt_tokens) || 0)));
  const maxTok = Math.max(4096, Math.max.apply(null, toks));
  const concs = list.map((s) => Math.max(1, Number((s && s.concurrency) || 1)));
  const maxC = Math.max(2, Math.max.apply(null, concs));
  const totalReqs = list.reduce((acc, s) => acc + Math.max(0, Number((s && s.num_requests) || 0)), 0);
  const estSec = list.reduce((acc, s) => acc + Math.max(5, Number((s && s.estimated_duration_sec) || (Number(s.num_requests || 1) * 1.5))), 0);
  const step = chartW / list.length;
  const barW = Math.min(36, Math.max(12, step - 10));
  const warnIndices = toks.map((t, i) => (t >= 32768 ? i : -1)).filter((i) => i >= 0);
  const warnBand = warnIndices.length
    ? '<rect x="' + (padL + warnIndices[0] * step).toFixed(1) + '" y="' + padT + '" width="' + ((warnIndices[warnIndices.length - 1] - warnIndices[0] + 1) * step).toFixed(1) + '" height="' + chartH + '" rx="4" fill="#F59E0B" fill-opacity="0.11"/>' +
      '<text x="' + (padL + warnIndices[0] * step + 4).toFixed(1) + '" y="' + (padT + 10) + '" font-size="8.5" fill="#D97706">KV 压力预警区</text>'
    : "";
  const bars = [];
  const pts = [];
  list.forEach((s, i) => {
    const cx = padL + i * step + step / 2;
    const bh = Math.max(4, (toks[i] / maxTok) * chartH);
    const active = i === Number(activeIdx);
    const fill = active ? "#2563EB" : "#60A5FA";
    bars.push('<rect x="' + (cx - barW / 2).toFixed(1) + '" y="' + (padT + chartH - bh).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + bh.toFixed(1) + '" rx="3" fill="' + fill + '" fill-opacity="' + (active ? "0.92" : "0.42") + '"><title>' + _cvEsc("S" + (i + 1) + " Prompt=" + toks[i] + " c=" + concs[i]) + '</title></rect>');
    const tokLbl = toks[i] >= 1024 ? Math.round(toks[i] / 1024) + "K" : String(toks[i]);
    bars.push('<text x="' + cx.toFixed(1) + '" y="' + (h - 7) + '" text-anchor="middle" font-size="9.5" fill="var(--ink-secondary)">' + _cvEsc(tokLbl) + '</text>');
    const cy = padT + chartH - (concs[i] / maxC) * (chartH - 10) - 4;
    pts.push(cx.toFixed(1) + "," + cy.toFixed(1));
  });
  const poly = pts.length >= 2
    ? '<polyline fill="none" stroke="#0284C7" stroke-width="2" points="' + pts.join(" ") + '"/>'
    : "";
  const dots = pts.map((p, i) => {
    const [x, y] = p.split(",");
    return '<circle cx="' + x + '" cy="' + y + '" r="' + (i === Number(activeIdx) ? "4" : "2.8") + '" fill="#0284C7"/>';
  }).join("");
  const durTxt = typeof formatDuration === "function" ? formatDuration(estSec) : (Math.round(estSec) + "s");
  return '<div class="tune-dual-axis-wrap">' +
    '<svg class="tune-dual-axis-svg" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="双轴阶段负载预览图">' +
      warnBand + bars.join("") + poly + dots +
      '<text x="4" y="' + (padT + 8) + '" font-size="9" fill="var(--ink-tertiary)">' + Math.round(maxTok / 1024) + 'K</text>' +
      '<text x="4" y="' + (padT + chartH) + '" font-size="9" fill="var(--ink-tertiary)">0</text>' +
      '<text x="' + (w - 4) + '" y="' + (padT + 8) + '" text-anchor="end" font-size="9" fill="#0284C7">c=' + maxC + '</text>' +
      '<text x="' + (w - 4) + '" y="' + (padT + chartH) + '" text-anchor="end" font-size="9" fill="var(--ink-tertiary)">c=1</text>' +
    '</svg>' +
    '<div class="tune-dual-stats">' +
      '<div><span>总阶段</span><strong>' + list.length + '</strong></div>' +
      '<div><span>总请求</span><strong>' + totalReqs + '</strong></div>' +
      '<div><span>预计耗时</span><strong>' + _cvEsc(durTxt) + '</strong></div>' +
    '</div>' +
  '</div>';
}

function renderComposeContextBarHtml(node, service, model, targetUrl, drawerOpen) {
  const targetName = service
    ? ("逻辑服务 · " + (service.display_name || service.service_id))
    : (node ? node.node_id : "未选择节点");
  const statusHtml = node
    ? (typeof nodeBadge === "function" ? nodeBadge(node.status || "online") : '<span class="badge badge--online">在线</span>')
    : (service ? '<span class="badge badge--running">服务模式</span>' : '<span class="badge badge--neutral">待选</span>');
  const spec = node
    ? [typeof vendorLabel === "function" ? vendorLabel(node.vendor) : node.vendor, node.card_count !== undefined ? node.card_count + " 卡" : ""].filter(Boolean).join(" · ")
    : "";
  const radar = typeof iconSvg === "function" ? iconSvg("ic-radar", "ui-icon--xs") : "";
  return '<div class="ctx-bar-main">' +
      '<strong class="ctx-bar-node">' + _cvEsc(targetName) + '</strong>' +
      statusHtml +
      (spec ? '<span class="ctx-bar-sep">·</span><span class="ctx-bar-meta">' + _cvEsc(spec) + '</span>' : "") +
      '<span class="ctx-bar-sep">|</span>' +
      '<span class="ctx-bar-meta" title="当前模型">' + _cvEsc(model || "未填模型") + '</span>' +
      (targetUrl ? '<span class="ctx-bar-sep">|</span><code class="ctx-bar-url" title="' + _cvEsc(targetUrl) + '">' + _cvEsc(targetUrl) + '</code>' : "") +
    '</div>' +
    '<div class="ctx-bar-actions">' +
      '<button type="button" class="btn btn--ghost btn--small" data-ctx-probe="1">' + radar + '<span>探测模型与端点</span></button>' +
      '<button type="button" class="btn btn--secondary btn--small" id="btn-toggle-node-picker" aria-expanded="' + (drawerOpen ? "true" : "false") + '">' + (drawerOpen ? "收起节点" : "切换节点") + '</button>' +
    '</div>';
}

function buildSharedStageSyncNoticeHtml(draft) {
  const rows = draft && Array.isArray(draft.stages) ? draft.stages : [];
  if (rows.length < 2) return "";
  const concs = new Set(rows.map((r) => Number(r.concurrency || 1)));
  const toks = new Set(rows.map((r) => Number(r.prompt_tokens || 0)));
  if (concs.size <= 1 && toks.size <= 1) return "";
  return '<div class="tune-sync-bar">' +
    '<span>检测到各阶段存在异构参数（并发或 Prompt 长度不同）；修改公共参数后需点击同步才能覆盖全部阶段。</span>' +
    '<button type="button" class="btn btn--secondary btn--small" id="btn-ov-sync-shared-stages">应用至全部阶段</button>' +
  '</div>';
}

function applySharedParamsToStages(atom, draft) {
  if (!draft || !Array.isArray(draft.stages) || !draft.stages.length) return 0;
  const src = draft.stages[Math.min(draft.stages.length - 1, Math.max(0, Number(draft.focusIdx || 0)))] || draft.stages[0];
  let changed = 0;
  draft.stages = draft.stages.map((r) => {
    const next = Object.assign({}, r);
    if (draft.shared && draft.shared.max_tokens !== undefined && Number(draft.shared.max_tokens) >= 0) {
      next.max_tokens = Math.round(Number(draft.shared.max_tokens));
      changed += 1;
    } else if (src.max_tokens !== undefined) {
      next.max_tokens = Math.round(Number(src.max_tokens));
      changed += 1;
    }
    if (draft.shared && draft.shared.prompt_tokens !== undefined && Number(draft.shared.prompt_tokens) >= 0) {
      next.prompt_tokens = Math.round(Number(draft.shared.prompt_tokens));
    }
    return next;
  });
  return changed;
}

if (typeof globalThis !== "undefined") {
  globalThis.__composeVisuals = {
    ATOM_DIM_META,
    resolveAtomDimMeta,
    renderAtomWaveformSvg,
    renderRecipeMiniDotsSvg,
    renderRecipePipelineSvg,
    renderBlueprintTimelineSvg,
    renderSloRulerSvg,
    renderComposeSloRulers,
    renderStageDualAxisPreviewSvg,
    renderComposeContextBarHtml,
    buildSharedStageSyncNoticeHtml,
    applySharedParamsToStages,
  };
}
