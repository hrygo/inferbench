"use strict";
// Shared topology filtering, grouping and compact-label helpers.
// Delegates pure Option B swimlane rendering to InferBenchTopoSwimlane.

function _topoSwimlaneApi() {
  if (typeof InferBenchTopoSwimlane !== "undefined" && InferBenchTopoSwimlane) return InferBenchTopoSwimlane;
  if (typeof window !== "undefined" && window.InferBenchTopoSwimlane) return window.InferBenchTopoSwimlane;
  return null;
}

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
  const api = _topoSwimlaneApi();
  if (api) return api.parLabel(par);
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
  const ph = _topoInstanceProcessHealth(inst);
  return {
    level: ph.level,
    dotCls: ph.dotCls,
    badgeTone: ph.level === "danger" ? "failed" : (ph.level === "warn" ? "draft" : (ph.level === "ok" ? "completed" : "neutral")),
    reasons: ph.reasons,
    nodeHealth: null,
    summary: null,
  };
}

function _topoClusterHealth(cluster, instMap) {
  const rank = { neutral: 0, ok: 1, warn: 2, danger: 3 };
  let level = "neutral";
  const reasons = [];
  _clusterInstances(cluster, instMap).forEach((inst) => {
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

function _topoInstanceProcessHealth(inst) {
  const api = _topoSwimlaneApi();
  if (api) return api.processHealth(inst);
  return { level: "neutral", dotCls: "is-idle", label: "待探测", reasons: [] };
}

function _topoDeviceIndices(inst) {
  const api = _topoSwimlaneApi();
  if (api) return api.deviceIndices(inst);
  return [];
}

function _topoFormatGpuRange(indices) {
  const api = _topoSwimlaneApi();
  if (api) return api.formatGpuRange(indices);
  return "";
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
  const rawCards = Number((node && (node.gpu_count || node.card_count || node.device_count)) || (sum && sum.card_count) || 0);
  const api = _topoSwimlaneApi();
  const actualCards = api ? api.resolveActualCardCount(rawCards, insts) : (Number.isFinite(rawCards) && rawCards > 0 ? Math.floor(rawCards) : 0);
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
  return { nodeId: nid, node, level, hbmVal, hbmTone, hbmBadgeText, tempVal, actualCards, totalCards: actualCards, pillText, reasons };
}

function _topoRenderClusterSwimlaneHtml(cluster, instMap, allEdges, selectedId) {
  const api = _topoSwimlaneApi();
  if (!api) return "";
  const routers = (cluster.router_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const prefills = (cluster.prefill_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const decodes = (cluster.decode_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const unified = (cluster.unified_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const memberIds = new Set([].concat(routers, prefills, decodes, unified).map((it) => String(it.instance_id || "")));
  const hasRdma = (Array.isArray(allEdges) ? allEdges : []).some((e) => {
    if (!e) return false;
    const matchCluster = (e.cluster_id && String(e.cluster_id) === String(cluster.cluster_id || "")) ||
      memberIds.has(String(e.source_id || "")) || memberIds.has(String(e.target_id || ""));
    return matchCluster && /rdma|kv|mooncake|nixl/i.test(String(e.protocol || e.kind || ""));
  });
  const stageHtml = api.renderClusterStageHtml(
    {
      title: cluster.name || cluster.cluster_id || "集群",
      backend: cluster.transfer_backend || "",
      hasRdma,
      unifiedTitle: cluster.architecture === "multi_node_dp" ? "多机 DP 工作池" : "推理服务实例",
      routers,
      prefills,
      decodes,
      unified,
    },
    {
      escFn: esc,
      selectedId,
      roleDesc: "交互式拓扑图",
      stageRole: (cluster.name || "集群") + " 拓扑关系图",
      processHealthFn: _topoInstanceProcessHealth,
      hostInfoFn: _topoHostGroupInfo,
      cardAttrsFn: (inst, _role, meta) => ({
        attrs: {
          "data-topo-select": inst.instance_id,
          tabindex: "0",
          role: "button",
          "aria-pressed": meta && meta.selected ? "true" : "false",
        },
      }),
    },
  );
  const rec = (cluster.recommended_loadgen_endpoints || []).find((e) => e.recommended);
  const archLbl = ARCH_LABELS[cluster.architecture] || cluster.architecture;
  const ch = _topoClusterHealth(cluster, instMap);
  const hostBadges = typeof renderArrayChips === "function"
    ? renderArrayChips(cluster.node_ids || [], { maxVisible: 6, chipClass: "topo-host-chip", wrapClass: "card-chip-list card-chip-list--inline", renderItem: (nid) => _topoHostChipItem(nid) })
    : (cluster.node_ids || []).map((nid) => '<span class="topo-host-chip" title="' + esc(nid) + '">' + esc(nid) + '</span>').join("");
  const modelsInfo = typeof formatBoundedList === "function"
    ? formatBoundedList(cluster.models || [], { maxVisible: 3, sep: ", ", empty: "在线推理集群" })
    : { text: (cluster.models || []).join(", ") || "在线推理集群", fullText: (cluster.models || []).join(", ") || "在线推理集群" };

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
  const api = _topoSwimlaneApi();
  if (api) api.alignTrunkSvgs(rootEl);
}

function _observeTopoTrunkAlignment(rootEl) {
  const api = _topoSwimlaneApi();
  if (api) api.observeTrunkAlignment(rootEl);
}

function renderContainerGpuSlotBar(container, nodeInsts, totalCards) {
  const c = container || {};
  const insts = Array.isArray(nodeInsts) ? nodeInsts : [];
  const rawDevs = Array.isArray(c.allocated_devices) ? c.allocated_devices : [];
  const podName = String(c.k8s_pod_name || "").trim();
  const cId = String(c.container_id || "").trim();
  const matchedInsts = insts.filter((it) => {
    if (!it) return false;
    if (podName && String(it.k8s_pod_name || "").trim() === podName) return true;
    if (cId && String(it.container_id || "").trim() === cId) return true;
    return false;
  });
  const indices = [];
  const addIdx = (val) => {
    const m = String(val).match(/\d+/);
    const n = m ? Number(m[0]) : NaN;
    if (Number.isInteger(n) && n >= 0 && n < 64 && !indices.includes(n)) indices.push(n);
  };
  rawDevs.forEach(addIdx);
  if (!indices.length) {
    matchedInsts.forEach((it) => {
      const fromHelper = _topoDeviceIndices(it);
      if (fromHelper.length) fromHelper.forEach(addIdx);
      else (Array.isArray(it.physical_device_indices) ? it.physical_device_indices : (Array.isArray(it.allocated_devices) ? it.allocated_devices : [])).forEach(addIdx);
    });
  }
  indices.sort((a, b) => a - b);
  const pids = matchedInsts.map((it) => it.pid).filter((v) => v !== undefined && v !== null);
  const ports = [];
  matchedInsts.forEach((it) => (Array.isArray(it.listen_ports) ? it.listen_ports : []).forEach((p) => { if (!ports.includes(p)) ports.push(p); }));
  const pidPortHtml = (pids.length || ports.length)
    ? '<span class="topo-pid-ports">' + esc([pids.length ? "PID " + pids.slice(0, 2).join(",") : "", ports.length ? ":" + ports.slice(0, 2).join(",:") : ""].filter(Boolean).join(" · ")) + '</span>'
    : '<span class="field-hint">—</span>';
  if (!indices.length) return { pidPortHtml, gpuHtml: '<span class="field-hint">—</span>' };
  const maxSlot = Math.min(16, Math.max(Number(totalCards) || 0, indices[indices.length - 1] + 1, 1));
  const active = new Set(indices);
  const slots = Array.from({ length: maxSlot }, (_, i) => '<i class="' + (active.has(i) ? "is-on" : "") + '"></i>').join("");
  const rangeText = _topoFormatGpuRange(indices) || ("GPU " + indices.join(","));
  return {
    pidPortHtml,
    gpuHtml: '<div class="topo-gpu-mini-wrap" title="' + esc("物理卡槽：[" + indices.join(", ") + "]") + '"><span class="topo-gpu-mini-bar" aria-hidden="true">' + slots + '</span><span class="topo-gpu-mini-lbl">' + esc(rangeText) + '</span></div>',
  };
}
