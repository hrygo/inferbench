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
