"use strict";
// Shared topology filtering, grouping and compact-label helpers.

function _findMatchingServiceForCluster(clusterId, url) {
  if (typeof SVC_STATE === "undefined" || !Array.isArray(SVC_STATE.items)) return null;
  const active = SVC_STATE.items.filter((s) => String(s.status || "").toLowerCase() !== "archived");
  if (clusterId) {
    const byCid = active.find((s) => s.discovered_snapshot && String(s.discovered_snapshot.cluster_id || "") === String(clusterId));
    if (byCid) return byCid;
  }
  if (url) {
    const norm = String(url).replace(/\/+$/, "");
    const byUrl = active.find((s) => {
      const list = Array.isArray(s.effective_entry_urls) && s.effective_entry_urls.length ? s.effective_entry_urls : (Array.isArray(s.entry_urls) ? s.entry_urls : []);
      return list.some((u) => String(u).replace(/\/+$/, "") === norm);
    });
    if (byUrl) return byUrl;
  }
  return null;
}

function _clusterInstances(cluster, instMap) {
  const ids = []
    .concat(cluster.router_ids || [])
    .concat(cluster.prefill_ids || [])
    .concat(cluster.decode_ids || [])
    .concat(cluster.unified_ids || []);
  return ids.map((id) => instMap.get(id)).filter(Boolean);
}

function isNoiseTopoCluster(cluster, instMap) {
  if (!cluster || typeof cluster !== "object") return true;
  const name = String(cluster.name || cluster.cluster_id || "").toLowerCase();
  const models = Array.isArray(cluster.models) ? cluster.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  const insts = _clusterInstances(cluster, instMap);
  const engines = insts.map((i) => String(i.engine || "").trim().toLowerCase()).filter(Boolean);
  const hasRealEngine = engines.some((e) => e !== "unknown" && e !== "nginx_gateway" && e !== "nginx");
  const hasEndpoints = Array.isArray(cluster.recommended_loadgen_endpoints) && cluster.recommended_loadgen_endpoints.length > 0;

  if (!models.length && (/^unknown[-_]?cluster/.test(name) || name === "unknown")) return true;
  if (!models.length && !hasRealEngine && !hasEndpoints) return true;
  if (!models.length && engines.length > 0 && engines.every((e) => e === "unknown" || e === "nginx_gateway" || e === "nginx")) return true;
  return false;
}

function _clusterModelKey(cluster, instMap) {
  const models = Array.isArray(cluster.models) ? cluster.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  if (models.length) return models[0];
  const insts = _clusterInstances(cluster, instMap);
  const eng = insts.map((i) => String(i.engine || "").trim()).find((e) => e && e.toLowerCase() !== "unknown");
  return cluster.name || eng || cluster.cluster_id || "推理集群";
}

function _clusterArchBucket(cluster) {
  const arch = String(cluster.architecture || "standalone");
  if (arch === "pd_dp_disaggregated" || arch === "pd_disaggregated" || arch === "multi_node_dp" || arch === "multi_node_tp_pp") {
    return "pd";
  }
  if (arch === "router_pool") return "router";
  return "standalone";
}

function _displayRole(role) {
  const key = String(role || "").toLowerCase();
  if (!key || key === "unknown") return "推理实例";
  return ROLE_LABELS[key] || role;
}

function _getCleanTopoClusters() {
  const clusters = (topoData && Array.isArray(topoData.clusters)) ? topoData.clusters : [];
  const instances = (topoData && Array.isArray(topoData.instances)) ? topoData.instances : [];
  const instMap = new Map(instances.map((i) => [i.instance_id, i]));
  const valid = [];
  let hiddenNoise = 0;
  clusters.forEach((c) => {
    if (isNoiseTopoCluster(c, instMap)) hiddenNoise += 1;
    else valid.push(c);
  });
  return { valid, hiddenNoise, instMap };
}

function _parLabel(par) {
  const p = par || {};
  const bits = [];
  if ((p.tp_size || 1) > 1) bits.push("TP" + p.tp_size);
  if ((p.pp_size || 1) > 1) bits.push("PP" + p.pp_size);
  if ((p.dp_size || 1) > 1) bits.push("DP" + p.dp_size);
  if ((p.ep_size || 1) > 1) bits.push("EP" + p.ep_size);
  if (p.dp_rank !== null && p.dp_rank !== undefined) bits.push("r" + p.dp_rank);
  return bits.length ? bits.join("·") : "单卡";
}

function _shorten(str, maxLen) {
  const s = String(str || "");
  return s.length > maxLen ? s.slice(0, maxLen - 1) + "…" : s;
}

function _topoInstanceHealth(inst) {
  const nodes = typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : [];
  if (typeof ibEvaluateTopoInstanceHealth === "function") {
    return ibEvaluateTopoInstanceHealth(inst, nodes);
  }
  const hs = String((inst && inst.health_status) || "unknown").toLowerCase();
  const isStale = inst && (inst.lifecycle_state === "stale" || inst.freshness === "stale");
  if (hs === "unhealthy" || hs === "offline" || hs === "failed" || hs === "critical" || hs === "error") {
    return { level: "danger", dotCls: "is-danger", badgeTone: "failed", reasons: ["实例异常"], nodeHealth: null, summary: null };
  }
  if (hs === "degraded" || hs === "warn" || hs === "warning" || isStale || (inst && inst.freshness === "aging")) {
    return { level: "warn", dotCls: "is-warn", badgeTone: "draft", reasons: [isStale ? "拓扑已过期" : "状态降级"], nodeHealth: null, summary: null };
  }
  if (hs === "healthy" || hs === "ok" || hs === "online" || hs === "active") {
    return { level: "ok", dotCls: "is-ok", badgeTone: "completed", reasons: [], nodeHealth: null, summary: null };
  }
  return { level: "neutral", dotCls: "is-idle", badgeTone: "neutral", reasons: [], nodeHealth: null, summary: null };
}

function _topoClusterHealth(cluster, instMap) {
  const rank = { neutral: 0, ok: 1, warn: 2, danger: 3 };
  let level = "neutral";
  const reasons = [];
  const insts = _clusterInstances(cluster, instMap);
  insts.forEach((inst) => {
    const h = _topoInstanceHealth(inst);
    if ((rank[h.level] || 0) > (rank[level] || 0)) level = h.level;
    h.reasons.forEach((r) => reasons.push(r));
  });
  const nodes = typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : [];
  const byId = new Map(nodes.map((n) => [String(n.node_id || ""), n]));
  (cluster.node_ids || []).forEach((nid) => {
    const node = byId.get(String(nid));
    if (node && typeof ibEvaluateNodeHealth === "function") {
      const nh = ibEvaluateNodeHealth(node);
      if ((rank[nh.level] || 0) > (rank[level] || 0)) level = nh.level;
      if (nh.level === "danger" || nh.level === "warn") {
        nh.reasons.slice(0, 1).forEach((r) => reasons.push(nid + "：" + r));
      }
    }
  });
  const uniq = Array.from(new Set(reasons));
  const cardCls = level === "danger" ? " is-health-danger" : (level === "warn" ? " is-health-warn" : "");
  const badgeHtml = level === "danger"
    ? '<span class="badge badge--failed" title="' + esc(uniq.join(" · ")) + '">节点告警</span>'
    : (level === "warn" ? '<span class="badge badge--draft" title="' + esc(uniq.join(" · ")) + '">阈值预警</span>' : "");
  return { level, reasons: uniq, cardCls, badgeHtml };
}

function _topoHostChipItem(nid) {
  const id = String(nid || "");
  const nodes = typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : [];
  const node = nodes.find((n) => String(n.node_id || "") === id);
  if (node && typeof ibEvaluateNodeHealth === "function") {
    const nh = ibEvaluateNodeHealth(node);
    const mod = nh.level === "danger" ? " topo-host-chip--danger" : (nh.level === "warn" ? " topo-host-chip--warn" : (nh.level === "ok" ? " topo-host-chip--ok" : ""));
    const tip = nh.reasons.length ? (id + " · " + nh.reasons.join(" · ")) : (id + " · 正常");
    return { text: id, title: tip, cls: "topo-host-chip" + mod };
  }
  return { text: id, title: id, cls: "topo-host-chip" };
}

function _topoInstanceMetricTagHtml(health) {
  if (!health || !health.summary) return "";
  const s = health.summary;
  const m = (health.nodeHealth && health.nodeHealth.metrics) || {};
  const bits = [];
  if (s.hbm_peak_pct !== null && s.hbm_peak_pct !== undefined && Number.isFinite(Number(s.hbm_peak_pct))) {
    const cls = m.hbmTone === "danger" ? "cap-chip--danger" : (m.hbmTone === "warn" ? "cap-chip--warn" : "");
    bits.push('<span class="cap-chip ' + cls + '" title="宿主节点 HBM 峰值">HBM ' + esc(Number(s.hbm_peak_pct).toFixed(0)) + '%</span>');
  }
  if (s.card_temp_max_c !== null && s.card_temp_max_c !== undefined && Number.isFinite(Number(s.card_temp_max_c))) {
    const cls = m.tempTone === "danger" ? "cap-chip--danger" : (m.tempTone === "warn" ? "cap-chip--warn" : "");
    bits.push('<span class="cap-chip ' + cls + '" title="宿主节点峰值温度">' + esc(Math.round(Number(s.card_temp_max_c))) + '°C</span>');
  }
  return bits.join("");
}

// ============================================================================
// Option B: Host-Grouped Swimlane Topology Renderers
// Separates inference process health from host-level HBM/temperature alerts,
// removes N×M bezier spaghetti via orthogonal trunk aggregation, and renders
// physical GPU allocation rack strips inside clean white worker cards.
// ============================================================================

function _topoInstanceProcessHealth(inst) {
  if (!inst || typeof inst !== "object") {
    return { level: "neutral", dotCls: "is-idle", label: "待探测", reasons: [] };
  }
  const hs = String(inst.health_status || "unknown").toLowerCase();
  const life = String(inst.lifecycle_state || "").toLowerCase();
  const fresh = String(inst.freshness || "").toLowerCase();
  const reasons = [];
  let level = "neutral";
  if (hs === "unhealthy" || hs === "offline" || hs === "failed" || hs === "critical" || hs === "error") {
    level = "danger";
    reasons.push("实例进程异常 (" + hs + ")");
  } else if (hs === "degraded" || hs === "warn" || hs === "warning") {
    level = "warn";
    reasons.push("实例状态降级");
  } else if (hs === "healthy" || hs === "ok" || hs === "online" || hs === "active") {
    level = "ok";
  }
  if (life === "stale" || fresh === "stale") {
    if (level !== "danger") level = "warn";
    reasons.push("拓扑探测已过期");
  } else if (fresh === "aging") {
    if (level !== "danger") level = "warn";
    reasons.push("拓扑探测老化");
  }
  const dotCls = level === "danger" ? "is-danger" : (level === "warn" ? "is-warn" : (level === "ok" ? "is-ok" : "is-idle"));
  const label = level === "danger" ? "异常" : (level === "warn" ? (life === "stale" || fresh === "stale" ? "过期" : "降级") : (level === "ok" ? "健康" : "待探测"));
  return { level, dotCls, label, reasons };
}

function _topoDeviceIndices(inst) {
  const raw = Array.isArray(inst && inst.physical_device_indices) && inst.physical_device_indices.length
    ? inst.physical_device_indices
    : (Array.isArray(inst && inst.allocated_devices) ? inst.allocated_devices : []);
  const out = [];
  raw.forEach((v) => {
    const m = String(v).match(/\d+/);
    const n = m ? Number(m[0]) : NaN;
    if (Number.isInteger(n) && n >= 0 && n < 64 && !out.includes(n)) out.push(n);
  });
  return out.sort((a, b) => a - b);
}

function _topoFormatGpuRange(indices) {
  if (!indices || !indices.length) return "";
  const ranges = [];
  let start = indices[0];
  let prev = indices[0];
  for (let i = 1; i < indices.length; i += 1) {
    if (indices[i] === prev + 1) {
      prev = indices[i];
    } else {
      ranges.push(start === prev ? String(start) : (start + "–" + prev));
      start = indices[i];
      prev = indices[i];
    }
  }
  ranges.push(start === prev ? String(start) : (start + "–" + prev));
  return "GPU " + ranges.join(",");
}

function _topoHostGroupInfo(nodeId, insts) {
  const nid = String(nodeId || "unknown");
  const nodes = typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : [];
  const node = nodes.find((n) => String(n.node_id || "") === nid) || null;
  const nh = node && typeof ibEvaluateNodeHealth === "function" ? ibEvaluateNodeHealth(node) : null;
  const sum = node && node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
  const level = nh ? nh.level : "neutral";
  const hbmVal = sum && sum.hbm_peak_pct !== null && sum.hbm_peak_pct !== undefined && Number.isFinite(Number(sum.hbm_peak_pct))
    ? Number(sum.hbm_peak_pct) : null;
  const tempVal = sum && sum.card_temp_max_c !== null && sum.card_temp_max_c !== undefined && Number.isFinite(Number(sum.card_temp_max_c))
    ? Number(sum.card_temp_max_c) : null;
  let maxIdx = -1;
  (insts || []).forEach((it) => _topoDeviceIndices(it).forEach((d) => { if (d > maxIdx) maxIdx = d; }));
  let rawCards = Number((node && (node.gpu_count || node.card_count || node.device_count)) || (sum && sum.card_count) || 0);
  if (!Number.isFinite(rawCards) || rawCards <= 0) rawCards = maxIdx >= 0 ? maxIdx + 1 : 0;
  let totalCards = 0;
  if (rawCards > 0) {
    totalCards = rawCards <= 4 ? 4 : (rawCards <= 8 ? 8 : Math.min(16, Math.ceil(rawCards / 4) * 4));
  }
  const bits = [];
  if (hbmVal !== null) bits.push("HBM " + Math.round(hbmVal) + "%");
  if (tempVal !== null) bits.push(Math.round(tempVal) + "°C");
  let pillText = "";
  if (level === "danger") pillText = (bits.length ? bits.join(" · ") + " " : "") + "告警";
  else if (level === "warn") pillText = (bits.length ? bits.join(" · ") + " " : "") + "预警";
  else if (bits.length) pillText = bits.join(" · ");
  else if (level === "ok") pillText = "宿主健康";
  const hbmTone = nh && nh.metrics && nh.metrics.hbmTone ? nh.metrics.hbmTone : (level === "danger" ? "danger" : (level === "warn" ? "warn" : (hbmVal !== null ? "ok" : "neutral")));
  const hbmBadgeText = hbmVal !== null ? ("HBM " + Math.round(hbmVal) + "%") : "";
  const reasons = nh && Array.isArray(nh.reasons) ? nh.reasons : [];
  return { nodeId: nid, node, level, hbmVal, hbmTone, hbmBadgeText, tempVal, totalCards, pillText, reasons };
}

function _topoRenderGpuRackHtml(inst, totalCards, tone) {
  const indices = _topoDeviceIndices(inst);
  if (!indices.length) {
    const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
    const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target);
    const fallbackTags = [];
    if (hasLg) fallbackTags.push('<span class="topo-micro-pill is-accent">压测入口</span>');
    if (hasMet) fallbackTags.push('<span class="topo-micro-pill">Metrics</span>');
    return fallbackTags.length ? ('<div class="topo-gpu-rack topo-gpu-rack--tags">' + fallbackTags.join("") + '</div>') : "";
  }
  const slotCount = Math.min(16, Math.max(4, totalCards || (Math.max(...indices) + 1 <= 4 ? 4 : 8)));
  const activeSet = new Set(indices);
  const slotCls = tone === "prefill" ? "is-prefill" : (tone === "decode" ? "is-decode" : "is-unified");
  const slots = [];
  for (let i = 0; i < slotCount; i += 1) {
    slots.push('<span class="topo-gpu-slot' + (activeSet.has(i) ? (" is-on " + slotCls) : "") + '"></span>');
  }
  return '<div class="topo-gpu-rack" title="物理卡归属：[' + esc(indices.join(", ")) + ']">' +
    '<span class="topo-gpu-label">' + esc(_topoFormatGpuRange(indices)) + '</span>' +
    '<div class="topo-gpu-slots" aria-hidden="true">' + slots.join("") + '</div>' +
  '</div>';
}

function _topoSortInsts(arr) {
  return (arr || []).slice().sort((a, b) => {
    const ar = ((a.parallelism || {}).dp_rank ?? 0);
    const br = ((b.parallelism || {}).dp_rank ?? 0);
    if (ar !== br) return ar - br;
    const na = String(a.node_id || "").localeCompare(String(b.node_id || ""));
    if (na !== 0) return na;
    return String(a.instance_id || "").localeCompare(String(b.instance_id || ""));
  });
}

function _topoGroupByHost(insts) {
  const map = new Map();
  _topoSortInsts(insts).forEach((inst) => {
    const nid = String(inst.node_id || "unknown");
    if (!map.has(nid)) map.set(nid, []);
    map.get(nid).push(inst);
  });
  return Array.from(map.entries()).sort((a, b) => a[0].localeCompare(b[0]));
}

function _topoRenderRouterCardHtml(inst, selected) {
  const ph = _topoInstanceProcessHealth(inst);
  const hi = _topoHostGroupInfo(inst.node_id, [inst]);
  const isStale = inst.lifecycle_state === "stale";
  const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
  const engName = String(inst.engine || "router");
  const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target);
  const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
  const hbmCls = hi.hbmTone === "danger" ? "is-danger" : (hi.hbmTone === "warn" ? "is-warn" : (hi.hbmTone === "ok" ? "is-ok" : ""));
  const hbmTip = hi.reasons.length ? ("宿主 " + inst.node_id + "：" + hi.reasons.join(" · ")) : ("宿主 " + inst.node_id + " 显存峰值");
  const procCls = ph.level === "danger" ? " is-proc-danger" : (ph.level === "warn" ? " is-proc-warn" : "");
  const tip = engName + " · " + inst.node_id + portTxt + (ph.reasons.length ? (" · " + ph.reasons.join("；")) : "");
  return '<article class="topo-swim-card' + procCls + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + '" data-topo-select="' + esc(inst.instance_id) + '" data-trunk-src="' + esc(inst.instance_id) + '" tabindex="0" role="button" aria-pressed="' + (selected ? "true" : "false") + '" title="' + esc(tip) + '">' +
    '<div class="topo-swim-card-head">' +
      '<div class="topo-swim-card-title"><span class="topo-inst-dot ' + ph.dotCls + '" aria-hidden="true"></span><strong>' + esc(engName) + '</strong></div>' +
      (hi.hbmBadgeText ? ('<span class="topo-hbm-pill ' + hbmCls + '" title="' + esc(hbmTip) + '">' + esc(hi.hbmBadgeText) + '</span>') : "") +
    '</div>' +
    '<div class="topo-swim-card-addr">' + esc(inst.node_id + portTxt) + '</div>' +
    '<div class="topo-swim-card-tags">' +
      (hasLg ? '<span class="topo-micro-pill is-accent">压测入口</span>' : "") +
      (hasMet ? '<span class="topo-micro-pill">Metrics</span>' : "") +
      (ph.level === "danger" || ph.level === "warn" ? ('<span class="topo-micro-pill ' + (ph.level === "danger" ? "is-danger" : "is-warn") + '">' + esc(ph.label) + '</span>') : "") +
    '</div>' +
  '</article>';
}

function _topoRenderWorkerCardHtml(inst, selected, tone, totalCards) {
  const ph = _topoInstanceProcessHealth(inst);
  const isStale = inst.lifecycle_state === "stale";
  const par = inst.parallelism || {};
  const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
  const hasRank = par.dp_rank !== null && par.dp_rank !== undefined;
  const eng = String(inst.engine || "engine");
  const title = hasRank ? (eng + " · r" + par.dp_rank) : (portTxt ? (eng + " · " + portTxt) : eng);
  const parNoRank = _parLabel({ ...par, dp_rank: null });
  const metaLine = hasRank && portTxt ? (parNoRank + " · " + portTxt) : parNoRank;
  const procCls = ph.level === "danger" ? " is-proc-danger" : (ph.level === "warn" ? " is-proc-warn" : "");
  const statusTag = selected
    ? '<span class="topo-worker-state is-selected">已选中</span>'
    : ('<span class="topo-worker-state is-' + esc(ph.level) + '">' + esc(ph.label) + '</span>');
  const tip = title + " · " + inst.node_id + portTxt + (ph.reasons.length ? (" · " + ph.reasons.join("；")) : "");
  return '<article class="topo-worker-card' + procCls + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + '" data-topo-select="' + esc(inst.instance_id) + '" tabindex="0" role="button" aria-pressed="' + (selected ? "true" : "false") + '" title="' + esc(tip) + '">' +
    '<div class="topo-worker-head">' +
      '<div class="topo-worker-title"><span class="topo-inst-dot ' + ph.dotCls + '" aria-hidden="true"></span><strong>' + esc(title) + '</strong></div>' +
      statusTag +
    '</div>' +
    '<div class="topo-worker-meta">' + esc(metaLine) + '</div>' +
    _topoRenderGpuRackHtml(inst, totalCards, tone) +
  '</article>';
}

function _topoRenderHostGroupHtml(nodeId, items, selectedId, tone, roleTag) {
  const hi = _topoHostGroupInfo(nodeId, items);
  const hostMod = hi.level === "danger" ? " is-host-danger" : (hi.level === "warn" ? " is-host-warn" : (hi.level === "ok" ? " is-host-ok" : ""));
  const hasSelected = items.some((it) => it.instance_id === selectedId);
  const metaParts = [items.length + " 实例"];
  if (hi.totalCards > 0) metaParts.push(hi.totalCards + "× GPU");
  const pillCls = hi.level === "danger" ? "is-danger" : (hi.level === "warn" ? "is-warn" : (hi.level === "ok" ? "is-ok" : ""));
  const pillTip = hi.reasons.length ? ("宿主 " + hi.nodeId + "：" + hi.reasons.join(" · ")) : ("宿主 " + hi.nodeId);
  const serverIcon = '<svg class="topo-host-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2" y="4" width="20" height="7" rx="1.5"/><rect x="2" y="13" width="20" height="7" rx="1.5"/></svg>';
  const singleCls = items.length === 1 ? " is-single" : "";
  const cards = items.map((inst) => _topoRenderWorkerCardHtml(inst, inst.instance_id === selectedId, tone, hi.totalCards)).join("");
  return '<section class="topo-host-group' + hostMod + (hasSelected ? " has-selected" : "") + '" data-trunk-dst="' + esc((roleTag || tone) + ":" + hi.nodeId) + '" data-host-id="' + esc(hi.nodeId) + '">' +
    '<header class="topo-host-group-head">' +
      '<div class="topo-host-group-id">' + serverIcon + '<strong>' + esc(hi.nodeId) + '</strong><span>· ' + esc(metaParts.join(" · ")) + '</span></div>' +
      (hi.pillText ? ('<span class="topo-host-alert-pill ' + pillCls + '" title="' + esc(pillTip) + '">' + esc(hi.pillText) + '</span>') : "") +
    '</header>' +
    '<div class="topo-host-group-body' + singleCls + '">' + cards + '</div>' +
  '</section>';
}

function _topoRenderTrunkColHtml(srcCount, dstCount, opts) {
  const o = opts || {};
  const kind = o.kind === "kv" ? "kv" : "http";
  const label = o.label || (kind === "kv" ? "KV 总线" : "HTTP");
  const W = kind === "kv" ? 104 : 72;
  const H = Math.max(180, Math.max(srcCount, dstCount, 1) * 116);
  const cx = Math.round(W / 2);
  const ys = (n) => {
    if (n <= 1) return [Math.round(H / 2)];
    const pad = Math.round(H * 0.24);
    const step = (H - pad * 2) / (n - 1);
    return Array.from({ length: n }, (_, i) => Math.round(pad + i * step));
  };
  const srcYs = ys(Math.max(1, srcCount));
  const dstYs = ys(Math.max(1, dstCount));
  const allYs = srcYs.concat(dstYs);
  const minY = Math.min(...allYs);
  const maxY = Math.max(...allYs);
  const strokeMain = kind === "kv" ? "var(--cyan)" : "var(--accent)";
  const strokeMuted = "var(--border-strong)";
  const activeSrc = new Set(Array.isArray(o.activeSrcIdx) ? o.activeSrcIdx : []);
  const activeDst = new Set(Array.isArray(o.activeDstIdx) ? o.activeDstIdx : []);
  const srcPaths = srcYs.map((y, idx) => {
    const hi = activeSrc.has(idx) || (activeSrc.size === 0 && idx === 0);
    return '<path data-src-idx="' + idx + '" d="M 0 ' + y + ' L ' + cx + ' ' + y + '" stroke="' + (hi ? strokeMain : strokeMuted) + '" stroke-width="' + (hi ? "2.1" : "1.6") + '" fill="none" />' +
      '<circle data-src-dot="' + idx + '" cx="' + cx + '" cy="' + y + '" r="' + (hi ? "3.5" : "2.8") + '" fill="' + (hi ? strokeMain : "var(--ink-tertiary)") + '" />';
  }).join("");
  const dstPaths = dstYs.map((y, idx) => {
    const hi = activeDst.has(idx) || (activeDst.size === 0 && idx === 0);
    const col = hi ? strokeMain : strokeMuted;
    return '<path data-dst-idx="' + idx + '" d="M ' + cx + ' ' + y + ' L ' + W + ' ' + y + '" stroke="' + col + '" stroke-width="' + (hi ? "2.1" : "1.6") + '" fill="none" />' +
      '<polygon data-dst-arr="' + idx + '" points="' + (W - 6) + ',' + (y - 4) + ' ' + W + ',' + y + ' ' + (W - 6) + ',' + (y + 4) + '" fill="' + col + '" />';
  }).join("");
  const spineDash = kind === "kv" ? ' stroke-dasharray="5 4"' : "";
  const linkCount = Math.max(1, srcCount) * Math.max(1, dstCount);
  const tip = o.title || (label + " · 聚合 " + linkCount + " 组逻辑链路");
  return '<div class="topo-trunk-col topo-trunk-col--' + kind + '" data-trunk-col="' + kind + '" data-trunk-src-side="' + esc(o.srcSide || "") + '" data-trunk-dst-side="' + esc(o.dstSide || "") + '" data-trunk-w="' + W + '" title="' + esc(tip) + '">' +
    '<svg class="topo-trunk-svg" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" aria-hidden="true">' +
      '<line class="topo-trunk-spine" x1="' + cx + '" y1="' + minY + '" x2="' + cx + '" y2="' + maxY + '" stroke="' + (kind === "kv" ? "var(--cyan-border)" : "var(--border-strong)") + '" stroke-width="2.5"' + spineDash + ' />' +
      srcPaths + dstPaths +
    '</svg>' +
    '<span class="topo-trunk-pill topo-trunk-pill--' + kind + '">' + esc(label) + '</span>' +
  '</div>';
}

function _topoRenderClusterSwimlaneHtml(cluster, instMap, allEdges, selectedId) {
  const _ = allEdges;
  const routers = _topoSortInsts((cluster.router_ids || []).map((id) => instMap.get(id)).filter(Boolean));
  const prefills = _topoSortInsts((cluster.prefill_ids || []).map((id) => instMap.get(id)).filter(Boolean));
  const decodes = _topoSortInsts((cluster.decode_ids || []).map((id) => instMap.get(id)).filter(Boolean));
  const unified = _topoSortInsts((cluster.unified_ids || []).map((id) => instMap.get(id)).filter(Boolean));
  const isPD = prefills.length > 0 || decodes.length > 0;
  const rec = (cluster.recommended_loadgen_endpoints || []).find((e) => e.recommended);
  const archLbl = ARCH_LABELS[cluster.architecture] || cluster.architecture;
  const ch = typeof _topoClusterHealth === "function" ? _topoClusterHealth(cluster, instMap) : { level: "neutral", cardCls: "", badgeHtml: "" };
  const hostBadges = typeof renderArrayChips === "function"
    ? renderArrayChips(cluster.node_ids || [], { maxVisible: 6, chipClass: "topo-host-chip", wrapClass: "card-chip-list card-chip-list--inline", renderItem: (nid) => (typeof _topoHostChipItem === "function" ? _topoHostChipItem(nid) : { text: String(nid), title: String(nid), cls: "topo-host-chip" }) })
    : (cluster.node_ids || []).map((nid) => '<span class="topo-host-chip" title="' + esc(nid) + '">' + esc(nid) + '</span>').join("");
  const modelsInfo = typeof formatBoundedList === "function"
    ? formatBoundedList(cluster.models || [], { maxVisible: 3, sep: ", ", empty: "在线推理集群" })
    : { text: (cluster.models || []).join(", ") || "在线推理集群", fullText: (cluster.models || []).join(", ") || "在线推理集群" };

  let stageHtml = "";
  const routerCol = routers.length
    ? '<div class="topo-swim-col topo-swim-col--router" data-side="router">' +
        '<div class="topo-col-head"><span><span class="topo-col-dot is-router"></span><span>北向路由 / 网关 (' + routers.length + ')</span></span></div>' +
        '<div class="topo-router-stack">' + routers.map((r) => _topoRenderRouterCardHtml(r, r.instance_id === selectedId)).join("") + '</div>' +
      '</div>'
    : "";

  if (isPD) {
    const pHosts = _topoGroupByHost(prefills);
    const dHosts = _topoGroupByHost(decodes);
    const pActiveDst = pHosts.map(([, its], i) => (its.some((x) => x.instance_id === selectedId) ? i : -1)).filter((i) => i >= 0);
    const dActiveDst = dHosts.map(([, its], i) => (its.some((x) => x.instance_id === selectedId) ? i : -1)).filter((i) => i >= 0);
    const rActiveSrc = routers.map((r, i) => (r.instance_id === selectedId ? i : -1)).filter((i) => i >= 0);
    const kvLbl = (cluster.transfer_backend ? String(cluster.transfer_backend).toUpperCase() + " " : "") + "KV 总线";
    const pCol = prefills.length
      ? '<div class="topo-swim-col" data-side="prefill">' +
          '<div class="topo-col-head"><span><span class="topo-col-dot is-prefill"></span><span>Prefill 计算池 (' + prefills.length + ')</span></span></div>' +
          '<div class="topo-host-stack">' + pHosts.map(([nid, its]) => _topoRenderHostGroupHtml(nid, its, selectedId, "prefill", "prefill")).join("") + '</div>' +
        '</div>'
      : "";
    const dCol = decodes.length
      ? '<div class="topo-swim-col" data-side="decode">' +
          '<div class="topo-col-head"><span><span class="topo-col-dot is-decode"></span><span>Decode 生成池 (' + decodes.length + ')</span></span></div>' +
          '<div class="topo-host-stack">' + dHosts.map(([nid, its]) => _topoRenderHostGroupHtml(nid, its, selectedId, "decode", "decode")).join("") + '</div>' +
        '</div>'
      : "";
    const parts = [];
    if (routerCol) parts.push(routerCol);
    if (routerCol && pCol) parts.push(_topoRenderTrunkColHtml(routers.length, pHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "prefill", activeSrcIdx: rActiveSrc, activeDstIdx: pActiveDst }));
    if (pCol) parts.push(pCol);
    if (pCol && dCol) parts.push(_topoRenderTrunkColHtml(pHosts.length, dHosts.length, { kind: "kv", label: kvLbl, srcSide: "prefill", dstSide: "decode", activeSrcIdx: pActiveDst, activeDstIdx: dActiveDst }));
    if (dCol) parts.push(dCol);
    if (!pCol && routerCol && dCol) {
      parts.splice(1, 0, _topoRenderTrunkColHtml(routers.length, dHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "decode", activeSrcIdx: rActiveSrc, activeDstIdx: dActiveDst }));
    }
    stageHtml = '<div class="topo-swim-stage" role="group" aria-roledescription="交互式拓扑图" aria-label="' + esc((cluster.name || "集群") + " 拓扑关系图") + '"><div class="topo-swim-grid topo-swim-grid--pd' + (routerCol ? "" : " is-no-router") + '">' + parts.join("") + '</div></div>';
  } else {
    const uHosts = _topoGroupByHost(unified);
    const uTitle = cluster.architecture === "multi_node_dp" ? "多机 DP 工作池" : "推理服务实例";
    const rActiveSrc = routers.map((r, i) => (r.instance_id === selectedId ? i : -1)).filter((i) => i >= 0);
    const uActiveDst = uHosts.map(([, its], i) => (its.some((x) => x.instance_id === selectedId) ? i : -1)).filter((i) => i >= 0);
    const uCol = uHosts.length
      ? '<div class="topo-swim-col" data-side="unified">' +
          '<div class="topo-col-head"><span><span class="topo-col-dot is-unified"></span><span>' + esc(uTitle) + ' (' + unified.length + ') · 按物理宿主机分组</span></span><span class="topo-col-hint">宿主告警已上提至主机头栏</span></div>' +
          '<div class="topo-host-stack">' + uHosts.map(([nid, its]) => _topoRenderHostGroupHtml(nid, its, selectedId, "unified", "unified")).join("") + '</div>' +
        '</div>'
      : "";
    const gridCls = (routerCol && uCol) ? "topo-swim-grid" : "topo-swim-grid topo-swim-grid--single";
    stageHtml = '<div class="topo-swim-stage" role="group" aria-roledescription="交互式拓扑图" aria-label="' + esc((cluster.name || "集群") + " 拓扑关系图") + '"><div class="' + gridCls + '">' +
      routerCol +
      (routerCol && uCol ? _topoRenderTrunkColHtml(routers.length, uHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "unified", activeSrcIdx: rActiveSrc, activeDstIdx: uActiveDst }) : "") +
      uCol +
    '</div></div>';
  }

  return '<article class="topo-cluster-card topo-cluster-card--swim' + ch.cardCls + '" data-cluster-id="' + esc(cluster.cluster_id || "") + '">' +
    '<header class="topo-cluster-head">' +
      '<div>' +
        '<div class="topo-cluster-title-row"><h3 title="' + esc(cluster.name) + '">' + esc(cluster.name) + '</h3><span class="badge badge--running">' + esc(archLbl) + '</span>' +
        (cluster.transfer_backend ? '<span class="cap-chip">' + esc(cluster.transfer_backend.toUpperCase()) + '</span>' : "") +
        (cluster.k8s_namespace ? '<span class="cap-chip" title="ns/' + esc(cluster.k8s_namespace) + '">ns/' + esc(cluster.k8s_namespace) + '</span>' : "") +
        '</div>' +
        '<p class="topo-cluster-sub" title="' + esc(modelsInfo.fullText) + '">' + esc(modelsInfo.text) + ' · ' + esc((cluster.node_ids || []).length) + ' 节点 · ' + esc((cluster.recommended_loadgen_endpoints || []).length) + ' 接口</p>' +
      '</div>' +
      '<div class="topo-cluster-actions">' +
        (rec ? '<button class="btn btn--primary btn--small" type="button" data-topo-compose-url="' + esc(rec.url) + '" data-topo-compose-node="' + esc(rec.node_id) + '" data-topo-compose-model="' + esc((rec.models && rec.models[0]) || (cluster.models && cluster.models[0]) || "") + '" data-topo-compose-cluster="' + esc(cluster.cluster_id) + '">' + iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">用推荐入口压测</span></button>' : "") +
        '<button class="btn btn--secondary btn--small" type="button" data-topo-open-services="1">查看推理服务</button>' +
      '</div>' +
    '</header>' +
    stageHtml +
    '<footer class="topo-cluster-foot"><div class="topo-foot-hosts"><span>承载节点</span>' + hostBadges + '</div><span class="topo-foot-note">宿主机容器边界隔离进程健康与硬件告警</span></footer>' +
  '</article>';
}

function _alignTopoTrunkSvgs(rootEl) {
  if (!rootEl || typeof rootEl.querySelectorAll !== "function") return;
  rootEl.querySelectorAll("[data-trunk-col]").forEach((col) => {
    const grid = col.closest(".topo-swim-grid");
    const svg = col.querySelector(".topo-trunk-svg");
    if (!grid || !svg || typeof col.getBoundingClientRect !== "function") return;
    const cRect = col.getBoundingClientRect();
    if (!cRect.width || !cRect.height) return;
    const srcSide = col.getAttribute("data-trunk-src-side");
    const dstSide = col.getAttribute("data-trunk-dst-side");
    const srcCol = srcSide ? grid.querySelector('[data-side="' + srcSide + '"]') : null;
    const dstCol = dstSide ? grid.querySelector('[data-side="' + dstSide + '"]') : null;
    if (!srcCol || !dstCol) return;
    const srcItems = Array.from(srcCol.querySelectorAll("[data-trunk-src], .topo-host-group"));
    const dstItems = Array.from(dstCol.querySelectorAll("[data-trunk-dst], .topo-host-group"));
    const relMidY = (el) => {
      const r = el.getBoundingClientRect();
      return Math.round(r.top + r.height / 2 - cRect.top);
    };
    const srcYs = srcItems.map(relMidY);
    const dstYs = dstItems.map(relMidY);
    if (!srcYs.length || !dstYs.length) return;
    const W = Math.round(cRect.width);
    const H = Math.round(cRect.height);
    const cx = Math.round(W / 2);
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    const minY = Math.min(...srcYs, ...dstYs);
    const maxY = Math.max(...srcYs, ...dstYs);
    const spine = svg.querySelector(".topo-trunk-spine");
    if (spine) { spine.setAttribute("x1", String(cx)); spine.setAttribute("x2", String(cx)); spine.setAttribute("y1", String(minY)); spine.setAttribute("y2", String(maxY)); }
    srcYs.forEach((y, i) => {
      const p = svg.querySelector('[data-src-idx="' + i + '"]');
      const d = svg.querySelector('[data-src-dot="' + i + '"]');
      if (p) p.setAttribute("d", "M 0 " + y + " L " + cx + " " + y);
      if (d) { d.setAttribute("cx", String(cx)); d.setAttribute("cy", String(y)); }
    });
    dstYs.forEach((y, i) => {
      const p = svg.querySelector('[data-dst-idx="' + i + '"]');
      const a = svg.querySelector('[data-dst-arr="' + i + '"]');
      if (p) p.setAttribute("d", "M " + cx + " " + y + " L " + W + " " + y);
      if (a) a.setAttribute("points", (W - 6) + "," + (y - 4) + " " + W + "," + y + " " + (W - 6) + "," + (y + 4));
    });
    const pill = col.querySelector(".topo-trunk-pill");
    if (pill) pill.style.top = Math.round((minY + maxY) / 2) + "px";
  });
}
