"use strict";
// Global Inference Topology Studio: multi-node PD+DP disaggregated SVG graph,
// container/K8s matrix, drift change log, and interactive endpoint inspector.

const ARCH_LABELS = {
  pd_dp_disaggregated: "多机 PD+DP 分离",
  pd_disaggregated: "PD 分离架构",
  multi_node_dp: "多机 DP 并行",
  multi_node_tp_pp: "多机 TP/PP 并行",
  router_pool: "路由多实例池",
  standalone: "单机独立部署"
};

const ROLE_LABELS = {
  router: "北向路由",
  coordinator: "协调网关",
  prefill: "Prefill 计算",
  decode: "Decode 生成",
  unified: "统一推理",
  kv_store: "KV 存储",
  exporter: "指标采集",
  unknown: "未识别"
};

const FRESH_LABELS = { fresh: "实时", aging: "老化", stale: "过期", missing: "未探测" };

const CHANGE_TYPE_LABELS = {
  topology_discovered: "首次发现",
  service_added: "服务新增",
  service_removed: "服务下线",
  service_changed: "服务变更",
  container_added: "容器新增",
  container_removed: "容器移除",
  container_restarted: "容器重启"
};

const ATTR_SOURCE_LABELS = {
  smi: "SMI 实时归属",
  device_mount: "设备挂载",
  env: "环境变量",
  k8s_limit_count: "K8s 限额(保守)",
  unknown: "未知"
};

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

let topoData = null;
let topoSubView = "graph"; // graph | nodes | changes
let topoClusterId = "all";
let topoSelectedInstanceId = "";
let topoRefreshBusy = false;
let topoLoadError = "";

function initTopologyUi() {
  ui.topoSummary = $("topo-summary");
  ui.topoClusterTabs = $("topo-cluster-tabs");
  ui.topoModeTabs = $("topo-mode-tabs");
  ui.topoCanvas = $("topo-canvas");
  ui.topoInspector = $("topo-inspector");
  ui.topoSubpanel = $("topo-subpanel");
  ui.btnRefreshTopology = $("btn-refresh-topology");
  ui.navTopoBadge = $("nav-topology-badge");
}

async function loadGlobalTopology() {
  if (!state.connected) return null;
  try {
    const data = await fetchJson("/v1/topology/global");
    topoLoadError = "";
    topoData = data;
    if (ui.navTopoBadge) {
      const cnt = (data && data.summary && data.summary.cluster_count) || 0;
      ui.navTopoBadge.textContent = String(cnt);
      ui.navTopoBadge.hidden = cnt <= 0;
    }
    if (typeof renderFleet === "function" && state.view === "nodes") renderFleet();
    renderTopologyView();
    return data;
  } catch (err) {
    topoLoadError = friendlyError(err);
    if (state.view === "topology") renderTopologyView();
    showToast("拓扑加载失败：" + topoLoadError, "error");
    return null;
  }
}

function getNodeTopologySummary(nodeId) {
  if (!topoData || !Array.isArray(topoData.nodes)) return null;
  return topoData.nodes.find((n) => String(n.node_id) === String(nodeId)) || null;
}

function renderTopoSummary() {
  if (!ui.topoSummary) return;
  if (topoLoadError) {
    ui.topoSummary.innerHTML = '<div class="empty-state" role="alert"><strong>拓扑数据不可用</strong><span>' +
      esc(topoLoadError) + '</span></div>';
    return;
  }
  const s = (topoData && topoData.summary) || {};
  const cells = [
    ["推理集群", s.cluster_count || 0, (s.router_count || 0) + " 网关"],
    ["推理实例", s.instance_count || 0, "P " + (s.prefill_count || 0) + " · D " + (s.decode_count || 0)],
    ["K8s 容器", s.container_count || 0, (s.node_count || 0) + " 节点"],
    ["推荐发压入口", s.recommended_loadgen_count || 0, "北向直达"],
    ["Metrics 端点", s.metrics_endpoint_count || 0, (s.exporter_count || 0) + " Exporter"],
    ["过期 / 未探测", s.stale_node_count || 0, s.stale_node_count ? "建议重探" : "全部新鲜"]
  ];
  ui.topoSummary.innerHTML = cells.map(([label, val, sub]) =>
    '<div class="topo-kpi' + (label.includes("过期") && val > 0 ? " is-warn" : "") + '">' +
      '<span>' + esc(label) + '</span><strong class="tabular">' + esc(val) + '</strong><small>' + esc(sub) + '</small>' +
    '</div>'
  ).join("");
}

function renderClusterTabs() {
  if (!ui.topoClusterTabs) return;
  const clusters = (topoData && Array.isArray(topoData.clusters)) ? topoData.clusters : [];
  if (topoClusterId !== "all" && !clusters.some((c) => c.cluster_id === topoClusterId)) topoClusterId = "all";
  const btns = ['<button type="button" class="topo-chip" data-topo-cluster="all" aria-pressed="' + (topoClusterId === "all") + '">全部集群 <span>' + clusters.length + '</span></button>'];
  clusters.forEach((c) => {
    const label = c.name || c.cluster_id;
    const archTag = ARCH_LABELS[c.architecture] || c.architecture;
    btns.push(
      '<button type="button" class="topo-chip" data-topo-cluster="' + esc(c.cluster_id) + '" aria-pressed="' + (topoClusterId === c.cluster_id) + '">' +
        '<span>' + esc(label) + '</span><em>' + esc(archTag) + '</em>' +
      '</button>'
    );
  });
  const tabsHtml = btns.join("");
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.topoClusterTabs, tabsHtml);
  else ui.topoClusterTabs.innerHTML = tabsHtml;
}

function _parLabel(par) {
  const p = par || {};
  const bits = [];
  if ((p.tp_size || 1) > 1) bits.push("TP" + p.tp_size);
  if ((p.pp_size || 1) > 1) bits.push("PP" + p.pp_size);
  if ((p.dp_size || 1) > 1) bits.push("DP" + p.dp_size);
  if ((p.ep_size || 1) > 1) bits.push("EP" + p.ep_size);
  if (p.dp_rank !== null && p.dp_rank !== undefined) bits.push("r" + p.dp_rank);
  return bits.length ? bits.join("·") : "单卡/默认";
}

function _shorten(str, maxLen) {
  const s = String(str || "");
  return s.length > maxLen ? s.slice(0, maxLen - 1) + "…" : s;
}

function _drawClusterSvg(cluster, instMap, allEdges) {
  const routers = (cluster.router_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const prefills = (cluster.prefill_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const decodes = (cluster.decode_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const unified = (cluster.unified_ids || []).map((id) => instMap.get(id)).filter(Boolean);
  const isPD = prefills.length > 0 || decodes.length > 0;

  const sortByRank = (arr) => arr.slice().sort((a, b) => {
    const ar = ((a.parallelism || {}).dp_rank ?? 0), br = ((b.parallelism || {}).dp_rank ?? 0);
    if (ar !== br) return ar - br;
    return String(a.instance_id).localeCompare(String(b.instance_id));
  });

  const pSorted = sortByRank(prefills);
  const dSorted = sortByRank(decodes);
  const uSorted = sortByRank(unified);

  const CARD_W = 196;
  const CARD_H = 84;
  const GAP_Y = 20;
  const TOP_Y = 58;

  const cols = [];
  if (isPD) {
    if (routers.length) cols.push({ title: "北向路由 / 网关", tone: "router", x: 30, items: routers });
    const px = routers.length ? 290 : 40;
    if (pSorted.length) cols.push({ title: "Prefill 计算池", tone: "prefill", x: px, items: pSorted });
    const dx = px + CARD_W + 130;
    if (dSorted.length) cols.push({ title: "Decode 生成池", tone: "decode", x: dx, items: dSorted });
    if (uSorted.length) cols.push({ title: "其他实例", tone: "unified", x: dx + CARD_W + 64, items: uSorted });
  } else {
    if (routers.length) cols.push({ title: "北向路由 / 网关", tone: "router", x: 40, items: routers });
    const ux = routers.length ? 330 : 40;
    if (uSorted.length) cols.push({ title: cluster.architecture === "multi_node_dp" ? "多机 DP 工作池" : "推理服务实例", tone: "unified", x: ux, items: uSorted });
  }

  const maxRows = Math.max(1, ...cols.map((c) => c.items.length));
  const svgW = Math.max(760, cols.length ? (cols[cols.length - 1].x + CARD_W + 40) : 760);
  const svgH = Math.max(264, TOP_Y + maxRows * (CARD_H + GAP_Y) + 54);

  const pos = new Map();
  cols.forEach((col) => {
    const colH = col.items.length * CARD_H + Math.max(0, col.items.length - 1) * GAP_Y;
    const availH = svgH - TOP_Y - 26;
    const startY = TOP_Y + Math.max(0, Math.round((availH - colH) / 2));
    col.items.forEach((item, idx) => {
      pos.set(item.instance_id, { x: col.x, y: startY + idx * (CARD_H + GAP_Y), w: CARD_W, h: CARD_H, colTone: col.tone });
    });
  });

  const cEdgeSet = new Set(cluster.edge_ids || []);
  const edges = allEdges.filter((e) => cEdgeSet.has(e.edge_id) && pos.has(e.source_id) && pos.has(e.target_id));

  let busSvg = "";
  if (isPD && pSorted.length && dSorted.length) {
    const pCol = cols.find((c) => c.tone === "prefill");
    const dCol = cols.find((c) => c.tone === "decode");
    if (pCol && dCol) {
      const bx = Math.round((pCol.x + CARD_W + dCol.x) / 2);
      const busLbl = (cluster.transfer_backend || "KV").toUpperCase() + " KV 总线";
      busSvg =
        '<g class="topo-fabric-bus">' +
          '<line x1="' + bx + '" y1="' + (TOP_Y - 12) + '" x2="' + bx + '" y2="' + (svgH - 22) + '" />' +
          '<rect x="' + (bx - 58) + '" y="' + (TOP_Y - 24) + '" width="116" height="20" rx="10" />' +
          '<text x="' + bx + '" y="' + (TOP_Y - 10) + '" text-anchor="middle">' + esc(busLbl) + '</text>' +
        '</g>';
    }
  }

  const colHeaders = cols.map((c) =>
    '<text class="topo-col-label" x="' + (c.x + CARD_W / 2) + '" y="24" text-anchor="middle">' + esc(c.title) + ' (' + c.items.length + ')</text>'
  ).join("");

  const edgesSvg = edges.map((e) => {
    const s = pos.get(e.source_id);
    const t = pos.get(e.target_id);
    const sameCol = Math.abs(s.x - t.x) < 10;
    const isSkip = !sameCol && t.x - (s.x + s.w) > 200;
    let d = "";
    let lx = 0, ly = 0;
    if (sameCol) {
      const ex = s.x + s.w;
      const sy = s.y + s.h / 2, ty = t.y + t.h / 2;
      const bulge = 40;
      d = "M" + ex + " " + sy + " C" + (ex + bulge) + " " + sy + " " + (ex + bulge) + " " + ty + " " + ex + " " + ty;
      lx = ex + bulge - 6; ly = (sy + ty) / 2;
    } else if (isSkip) {
      // Skip-column edge (e.g. Router -> Decode bypassing Prefill pool): route cleanly underneath
      const x1 = s.x + s.w / 2;
      const y1 = s.y + s.h;
      const x2 = t.x + t.w / 2;
      const y2 = t.y + t.h;
      const arcY = svgH - 8;
      d = "M" + x1 + " " + y1 + " C" + x1 + " " + arcY + " " + x2 + " " + arcY + " " + x2 + " " + y2;
      lx = (x1 + x2) / 2; ly = arcY - 6;
    } else {
      const x1 = s.x < t.x ? s.x + s.w : s.x;
      const x2 = s.x < t.x ? t.x : t.x + t.w;
      const y1 = s.y + s.h / 2;
      const y2 = t.y + t.h / 2;
      const cx = (x1 + x2) / 2;
      d = "M" + x1 + " " + y1 + " C" + cx + " " + y1 + " " + cx + " " + y2 + " " + x2 + " " + y2;
      lx = cx; ly = (y1 + y2) / 2;
    }
    const markerPrefix = "topo-arrow-" + String(cluster.cluster_id || "c").replace(/[^a-zA-Z0-9_-]/g, "_");
    const cls = "topo-edge topo-edge--" + esc(e.kind) + (e.inferred ? " is-inferred" : "");
    return '<g class="topo-edge-group">' +
      '<path class="' + cls + '" d="' + d + '" marker-end="url(#' + markerPrefix + '-' + esc(e.kind === "kv_transfer" ? "kv" : (e.kind === "dp_sync" || e.kind === "tp_pp_collective" ? "dp" : "route")) + ')" />' +
      (e.label && !isSkip ? '<text class="topo-edge-label" x="' + Math.round(lx) + '" y="' + Math.round(ly - 5) + '" text-anchor="middle">' + esc(e.label) + '</text>' : "") +
    '</g>';
  }).join("");

  const nodesSvg = Array.from(pos.entries()).map(([iid, box], idx) => {
    const inst = instMap.get(iid);
    const selected = topoSelectedInstanceId === iid;
    const isStale = inst.lifecycle_state === "stale";
    const par = inst.parallelism || {};
    const pod = inst.k8s_pod_name ? _shorten(inst.k8s_pod_name, 22) : ("PID " + (inst.pid || "—"));
    const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
    const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target) && (inst.role === "router" || inst.role === "coordinator" || !routers.length);
    const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
    const dotCls = inst.health_status === "healthy" ? "is-ok" : (inst.health_status === "degraded" ? "is-warn" : "is-idle");
    const clipId = "topo-clip-" + String(cluster.cluster_id || "c").replace(/[^a-zA-Z0-9_-]/g, "_") + "-" + idx;
    const r = 10;
    const metX = box.x + (hasLg ? 66 : 15);
    return '<g class="topo-node topo-node--' + esc(inst.role) + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + '" data-topo-select="' + esc(iid) + '" tabindex="0" role="button" aria-pressed="' + (selected ? "true" : "false") + '" aria-label="' + esc(inst.engine + " " + inst.role + " " + inst.node_id) + '">' +
      '<defs><clipPath id="' + esc(clipId) + '"><rect x="' + box.x + '" y="' + box.y + '" width="' + box.w + '" height="' + box.h + '" rx="' + r + '" /></clipPath></defs>' +
      '<rect class="topo-node-bg" x="' + box.x + '" y="' + box.y + '" width="' + box.w + '" height="' + box.h + '" rx="' + r + '" />' +
      '<rect class="topo-node-stripe" x="' + box.x + '" y="' + box.y + '" width="5" height="' + box.h + '" clip-path="url(#' + esc(clipId) + ')" />' +
      '<rect class="topo-node-card" x="' + box.x + '" y="' + box.y + '" width="' + box.w + '" height="' + box.h + '" rx="' + r + '" fill="none" />' +
      '<circle class="topo-node-dot ' + dotCls + '" cx="' + (box.x + box.w - 15) + '" cy="' + (box.y + 19) + '" r="4" />' +
      '<text class="topo-node-title" x="' + (box.x + 15) + '" y="' + (box.y + 23) + '">' + esc(_shorten((ROLE_LABELS[inst.role] || inst.role) + " · " + inst.engine, 20)) + '</text>' +
      '<text class="topo-node-meta" x="' + (box.x + 15) + '" y="' + (box.y + 41) + '">' + esc(inst.node_id + portTxt + " · " + _parLabel(par)) + '</text>' +
      '<text class="topo-node-sub" x="' + (box.x + 15) + '" y="' + (box.y + 57) + '">' + esc(pod) + '</text>' +
      '<g class="topo-node-tags">' +
        (hasLg ? '<rect x="' + (box.x + 15) + '" y="' + (box.y + 64) + '" width="46" height="16" rx="8" class="topo-tag-lg" /><text x="' + (box.x + 38) + '" y="' + (box.y + 72) + '" text-anchor="middle" dominant-baseline="central">压测入口</text>' : "") +
        (hasMet ? '<rect x="' + metX + '" y="' + (box.y + 64) + '" width="44" height="16" rx="8" class="topo-tag-met" /><text x="' + (metX + 22) + '" y="' + (box.y + 72) + '" text-anchor="middle" dominant-baseline="central">Metrics</text>' : "") +
      '</g>' +
    '</g>';
  }).join("");

  const rec = (cluster.recommended_loadgen_endpoints || []).find((e) => e.recommended);
  const archLbl = ARCH_LABELS[cluster.architecture] || cluster.architecture;
  const hostBadges = (cluster.node_ids || []).map((nid) => '<span class="topo-host-chip">' + esc(nid) + '</span>').join("");
  const markerPrefix = "topo-arrow-" + String(cluster.cluster_id || "c").replace(/[^a-zA-Z0-9_-]/g, "_");
  return '<article class="topo-cluster-card">' +
    '<header class="topo-cluster-head">' +
      '<div>' +
        '<div class="topo-cluster-title-row"><h3>' + esc(cluster.name) + '</h3><span class="badge badge--running">' + esc(archLbl) + '</span>' +
        (cluster.transfer_backend ? '<span class="cap-chip">' + esc(cluster.transfer_backend.toUpperCase()) + '</span>' : "") +
        (cluster.k8s_namespace ? '<span class="cap-chip">ns/' + esc(cluster.k8s_namespace) + '</span>' : "") +
        '</div>' +
        '<p class="topo-cluster-sub">' + esc((cluster.models || []).join(", ") || "未识别模型") + ' · ' + esc((cluster.node_ids || []).length) + ' 节点 · ' + esc((cluster.recommended_loadgen_endpoints || []).length) + ' 接口</p>' +
      '</div>' +
      '<div class="topo-cluster-actions">' +
        (rec ? '<button class="btn btn--primary btn--small" type="button" data-topo-compose-url="' + esc(rec.url) + '" data-topo-compose-node="' + esc(rec.node_id) + '" data-topo-compose-model="' + esc((rec.models && rec.models[0]) || (cluster.models && cluster.models[0]) || "") + '" data-topo-compose-cluster="' + esc(cluster.cluster_id) + '">' + iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">用推荐入口压测</span></button>' : "") +
        '<button class="btn btn--secondary btn--small" type="button" data-topo-open-services="1">查看推理服务</button>' +
      '</div>' +
    '</header>' +
    '<div class="topo-svg-wrap">' +
      '<svg class="topo-svg" viewBox="0 0 ' + svgW + ' ' + svgH + '" role="group" aria-roledescription="交互式拓扑图" aria-label="' + esc(cluster.name + " 拓扑关系图") + '">' +
        '<defs>' +
          '<marker id="' + markerPrefix + '-route" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M1 1.5L8.5 5 1 8.5Z" class="topo-arrow-route" /></marker>' +
          '<marker id="' + markerPrefix + '-kv" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M1 1.5L8.5 5 1 8.5Z" class="topo-arrow-kv" /></marker>' +
          '<marker id="' + markerPrefix + '-dp" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M1 1.5L8.5 5 1 8.5Z" class="topo-arrow-dp" /></marker>' +
        '</defs>' +
        busSvg + colHeaders + edgesSvg + nodesSvg +
      '</svg>' +
    '</div>' +
    '<footer class="topo-cluster-foot"><span>承载节点</span>' + hostBadges + '</footer>' +
  '</article>';
}

function renderTopoGraphPanel() {
  if (!ui.topoCanvas) return;
  const clusters = (topoData && Array.isArray(topoData.clusters)) ? topoData.clusters : [];
  const instances = (topoData && Array.isArray(topoData.instances)) ? topoData.instances : [];
  const edges = (topoData && Array.isArray(topoData.edges)) ? topoData.edges : [];
  if (!clusters.length) {
    ui.topoCanvas.innerHTML = '<div class="empty-state"><span class="empty-state-icon">' + iconSvg("ic-nav-topology", "ui-icon--lg") + '</span><strong>尚未发现推理服务拓扑</strong><span>节点 Agent 上报环境快照后将自动绘制全局 PD/DP 拓扑；也可点击右上角「全网重探」。</span></div>';
    return;
  }
  const instMap = new Map(instances.map((i) => [i.instance_id, i]));
  const visible = topoClusterId === "all" ? clusters : clusters.filter((c) => c.cluster_id === topoClusterId);
  if (!topoSelectedInstanceId && visible.length) {
    const first = (visible[0].router_ids && visible[0].router_ids[0]) || (visible[0].prefill_ids && visible[0].prefill_ids[0]) || (visible[0].unified_ids && visible[0].unified_ids[0]) || "";
    topoSelectedInstanceId = first;
  }
  ui.topoCanvas.innerHTML = visible.map((c) => _drawClusterSvg(c, instMap, edges)).join("");
}

function renderTopoInspector() {
  if (!ui.topoInspector) return;
  const instances = (topoData && Array.isArray(topoData.instances)) ? topoData.instances : [];
  const inst = instances.find((i) => i.instance_id === topoSelectedInstanceId);
  if (!inst) {
    ui.topoInspector.innerHTML = '<p class="empty-note">点击拓扑图中的任意实例节点查看并行度、K8s 容器与可用端点。</p>';
    return;
  }
  const par = inst.parallelism || {};
  const eps = Array.isArray(inst.endpoints) ? inst.endpoints : [];
  const lgEps = eps.filter((e) => e.is_loadgen_target);
  const metEps = eps.filter((e) => e.is_metrics_target);
  const flagRows = Object.entries(inst.key_flags || {}).slice(0, 10);
  const HEALTH_LABELS = { healthy: "健康", degraded: "降级", unhealthy: "异常", unknown: "未知" };
  const freshTxt = FRESH_LABELS[inst.freshness] || inst.freshness || "";
  const freshPill = freshTxt && inst.freshness !== "fresh"
    ? ' <span class="topo-fresh-pill is-' + esc(inst.freshness === "stale" ? "stale" : "aging") + '">' + esc(freshTxt) + '</span>'
    : (freshTxt ? ' <span class="topo-fresh-pill is-fresh">' + esc(freshTxt) + '</span>' : "");
  const podFull = inst.k8s_pod_name ? ((inst.k8s_namespace ? inst.k8s_namespace + "/" : "") + inst.k8s_pod_name) : "";
  const facts = [
    ["引擎 / 版本", inst.engine + (inst.engine_version ? " v" + inst.engine_version : ""), ""],
    ["角色 / 模式", (ROLE_LABELS[inst.role] || inst.role) + " · " + (ARCH_LABELS[inst.deployment_pattern] || inst.deployment_pattern), ""],
    ["并行拓扑", _parLabel(par) + (par.nnodes > 1 ? (" · " + par.node_rank + "/" + par.nnodes + " 节点") : ""), ""],
    ["KV 传输", par.disaggregation_transfer_backend ? par.disaggregation_transfer_backend.toUpperCase() : "—", ""],
    ["Bootstrap 端口", par.bootstrap_port ? String(par.bootstrap_port) : "—", "is-mono"],
    ["会合地址", par.dist_init_addr || "—", "is-mono"],
    ["承载节点", inst.node_id, "", freshPill],
    ["K8s Pod", podFull || "宿主机 / 裸金属", podFull ? "is-mono is-pod" : ""],
    (() => {
      const phys = Array.isArray(inst.physical_device_indices) && inst.physical_device_indices.length ? inst.physical_device_indices : (Array.isArray(inst.allocated_devices) ? inst.allocated_devices : []);
      const src = String(inst.device_attribution_source || "unknown").toLowerCase();
      const srcBadge = ' <span class="topo-attr-badge is-' + esc(src) + '">' + esc(ATTR_SOURCE_LABELS[src] || src) + '</span>';
      return ["物理卡归属", phys.length ? ("[" + phys.join(", ") + "]") : "—", "is-mono", srcBadge];
    })()
  ];

  const ownerCluster = ((topoData && Array.isArray(topoData.clusters)) ? topoData.clusters : []).find((c) =>
    (c.router_ids || []).includes(inst.instance_id) || (c.prefill_ids || []).includes(inst.instance_id) || (c.decode_ids || []).includes(inst.instance_id) || (c.unified_ids || []).includes(inst.instance_id)
  );
  const ownerClusterId = ownerCluster ? String(ownerCluster.cluster_id || "") : "";
  const lgHtml = lgEps.map((ep) =>
    '<div class="topo-ep-row"><div class="topo-ep-head"><span class="badge badge--running">发压</span><code title="' + esc(ep.url) + '">' + esc(ep.url) + '</code></div>' +
    '<div class="topo-ep-btns topo-ep-btns--pair">' +
      '<button class="btn btn--primary btn--small" type="button" data-topo-compose-url="' + esc(ep.url) + '" data-topo-compose-node="' + esc(inst.node_id) + '" data-topo-compose-model="' + esc((inst.models && inst.models[0]) || "") + '" data-topo-compose-cluster="' + esc(ownerClusterId) + '">带入新建实验</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-topo-copy="' + esc(ep.url) + '">复制</button>' +
    '</div></div>'
  ).join("");
  const metHtml = metEps.map((ep) =>
    '<div class="topo-ep-row"><div class="topo-ep-head"><span class="badge badge--completed">' + esc(ep.metrics_format || "Metrics") + '</span><code title="' + esc(ep.url) + '">' + esc(ep.url) + '</code></div>' +
    '<div class="topo-ep-btns"><button class="btn btn--secondary btn--small" type="button" data-topo-copy="' + esc(ep.url) + '">复制地址</button></div></div>'
  ).join("");

  const healthLbl = HEALTH_LABELS[inst.health_status] || inst.health_status || "未知";
  const inspHtml =
    '<div class="topo-insp-head"><div><span class="dialog-kicker">' + esc(ROLE_LABELS[inst.role] || inst.role) + '</span><h3>' + esc(inst.engine + " · " + inst.node_id) + '</h3></div>' +
    '<span class="badge badge--' + (inst.health_status === "healthy" ? "completed" : (inst.health_status === "degraded" ? "draft" : "neutral")) + '" title="' + esc(inst.health_status || "") + '">' + esc(healthLbl) + '</span></div>' +
    '<dl class="topo-insp-dl">' + facts.map(([k, v, cls, extra]) => {
      const emptyCls = v === "—" ? " is-empty" : "";
      const titleAttr = (cls || "").includes("is-pod") ? (' title="' + esc(v) + '"') : "";
      return '<div><dt>' + esc(k) + '</dt><dd class="' + esc((cls || "") + emptyCls).trim() + '"' + titleAttr + '>' + esc(v) + (extra || "") + '</dd></div>';
    }).join("") + '</dl>' +
    (lgHtml ? '<div class="topo-insp-sec"><h4>发压端点</h4>' + lgHtml + '</div>' : "") +
    (metHtml ? '<div class="topo-insp-sec"><h4>Metrics 端点</h4>' + metHtml + '</div>' : "") +
    (flagRows.length ? '<div class="topo-insp-sec"><h4>关键启动参数（已脱敏）</h4><div class="topo-flag-list">' + flagRows.map(([k, v]) => '<code>' + esc(k) + '=' + esc(v) + '</code>').join("") + '</div></div>' : "");
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.topoInspector, inspHtml);
  else ui.topoInspector.innerHTML = inspHtml;
}

function renderTopoSubpanel() {
  if (!ui.topoSubpanel) return;
  if (topoSubView === "nodes") {
    const nodes = (topoData && Array.isArray(topoData.nodes)) ? topoData.nodes : [];
    const containers = (topoData && Array.isArray(topoData.containers)) ? topoData.containers : [];
    ui.topoSubpanel.innerHTML = nodes.map((n) => {
      const cList = containers.filter((c) => c.node_id === n.node_id);
      const hw = n.hardware || {};
      const k8s = n.k8s || {};
      const cRows = cList.length ? (
        '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr><th>容器 / Pod</th><th>命名空间</th><th>运行时</th><th>设备</th><th>重启</th></tr></thead><tbody>' +
        cList.map((c) => '<tr><td><strong>' + esc(c.k8s_pod_name || c.name) + '</strong><br><small>' + esc(_shorten(c.image, 44)) + '</small></td><td>' + esc(c.k8s_namespace || "—") + '</td><td>' + esc(c.runtime) + '</td><td>' + esc((c.allocated_devices || []).join(", ") || "—") + '</td><td>' + esc(c.restart_count || 0) + '</td></tr>').join("") +
        '</tbody></table></div>'
      ) : '<p class="empty-note">未探测到容器工作负载。</p>';
      return '<article class="panel topo-node-detail"><div class="topo-cluster-head"><div><h3>' + esc(n.node_id) + ' <span class="badge badge--' + (n.freshness === "fresh" ? "completed" : (n.freshness === "aging" ? "draft" : "offline")) + '">' + esc(FRESH_LABELS[n.freshness] || n.freshness) + '</span></h3>' +
        '<p class="topo-cluster-sub">' + esc(n.host_ip) + ' · ' + esc(k8s.in_kubernetes ? ("K8s / " + k8s.runtime_name) : (k8s.runtime_name || "裸金属")) + ' · ' + esc((hw.interconnect || "").toUpperCase()) + ((hw.rdma_interfaces && hw.rdma_interfaces.length) ? (" · RDMA " + hw.rdma_interfaces.join(",")) : "") + ' · rev ' + esc(n.revision_no || 0) + '</p></div>' +
        (typeof isAdmin === "function" && !isAdmin() ? "" : '<button class="btn btn--secondary btn--small" type="button" data-topo-refresh-node="' + esc(n.node_id) + '">重探节点</button>') + '</div>' + cRows + '</article>';
    }).join("") || '<p class="empty-note">暂无节点数据。</p>';
    return;
  }
  const events = (topoData && Array.isArray(topoData.recent_changes)) ? topoData.recent_changes : [];
  ui.topoSubpanel.innerHTML = events.length
    ? '<div class="topo-change-list">' + events.map((ev) =>
        '<article class="ev-card" data-cat="node"><div class="ev-cat-bar"></div><div class="ev-body"><div class="ev-top"><div class="ev-title-group"><span class="ev-type-badge">' + esc(CHANGE_TYPE_LABELS[ev.change_type] || ev.change_type) + '</span><span class="ev-summary">' + esc(ev.summary) + '</span></div><time class="ev-time">' + esc(formatClock(ev.ts)) + '</time></div><div class="ev-meta"><span>节点 ' + esc(ev.node_id) + '</span><span>' + esc(ev.entity_id) + '</span></div></div></article>'
      ).join("") + '</div>'
    : '<p class="empty-note">暂无拓扑变更记录。</p>';
}

function renderTopologyView() {
  if (!ui.topoSummary) return;
  renderTopoSummary();
  renderClusterTabs();
  if (ui.topoModeTabs) {
    ui.topoModeTabs.querySelectorAll("[data-topo-mode]").forEach((b) => {
      b.setAttribute("aria-pressed", b.getAttribute("data-topo-mode") === topoSubView ? "true" : "false");
    });
  }
  const showGraph = topoSubView === "graph";
  if (ui.topoCanvas) ui.topoCanvas.parentElement.hidden = !showGraph;
  if (ui.topoSubpanel) ui.topoSubpanel.hidden = showGraph;
  if (showGraph) {
    renderTopoGraphPanel();
    renderTopoInspector();
  } else {
    renderTopoSubpanel();
  }
}

async function handleRefreshAllTopologies() {
  if (topoRefreshBusy || !state.connected) return;
  topoRefreshBusy = true;
  if (ui.btnRefreshTopology) { ui.btnRefreshTopology.disabled = true; setBtnLabel(ui.btnRefreshTopology, "探测中…"); }
  try {
    const result = await fetchJson("/v1/topology/refresh-all", { method: "POST", headers: { "X-Actor": "human" } });
    const refreshed = result && Array.isArray(result.refreshed) ? result.refreshed : [];
    const failed = refreshed.filter((item) => !item || item.ok === false);
    const loaded = await loadGlobalTopology();
    if (!loaded) return;
    const svcOk = typeof loadServices === "function" ? await loadServices() : true;
    if (!refreshed.length) {
      showToast("没有在线节点可重探", "error");
    } else if (failed.length) {
      showToast("全网重探完成：" + (refreshed.length - failed.length) + " 成功，" + failed.length + " 失败" + (svcOk === false ? "（服务列表刷新失败）" : ""), "error");
    } else if (svcOk === false) {
      showToast("全网拓扑探测已完成，但服务列表刷新失败", "error");
    } else {
      showToast("全网拓扑探测已完成：" + refreshed.length + " 个节点", "ok");
    }
  } catch (err) {
    showToast("全网重探失败：" + friendlyError(err), "error");
  } finally {
    topoRefreshBusy = false;
    if (ui.btnRefreshTopology) { ui.btnRefreshTopology.disabled = false; setBtnLabel(ui.btnRefreshTopology, "全网重探"); }
  }
}

function applyTopologyToCompose(url, nodeId, model, clusterId) {
  const matched = _findMatchingServiceForCluster(clusterId, url);
  if (matched && typeof launchComposeFromService === "function") {
    launchComposeFromService(matched.service_id, { overrideUrl: url, overrideModel: model });
    return;
  }
  state.selectedServiceId = "";
  if (nodeId && state.nodes.some((n) => String(n.node_id) === nodeId && String(n.status).toLowerCase() === "online")) {
    selectNode(nodeId, { stayInView: true });
  }
  if (ui.qpTarget && url) ui.qpTarget.value = url;
  if (ui.qpModel && model) ui.qpModel.value = model;
  if (typeof resetFlowForChoiceChange === "function") resetFlowForChoiceChange();
  if (typeof syncJourney === "function") syncJourney();
  setView("compose");
  showToast("已将拓扑入口带入新建实验", "ok");
}

function wireTopologyEvents() {
  initTopologyUi();
  if (ui.btnRefreshTopology) ui.btnRefreshTopology.addEventListener("click", () => { void handleRefreshAllTopologies(); });
  if (ui.topoClusterTabs) {
    ui.topoClusterTabs.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-topo-cluster]") : null;
      if (!btn) return;
      topoClusterId = btn.getAttribute("data-topo-cluster") || "all";
      topoSelectedInstanceId = "";
      renderTopologyView();
    });
  }
  if (ui.topoModeTabs) {
    ui.topoModeTabs.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-topo-mode]") : null;
      if (!btn) return;
      topoSubView = btn.getAttribute("data-topo-mode") || "graph";
      renderTopologyView();
    });
  }
  const viewEl = $("view-topology");
  if (viewEl) {
    viewEl.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const sel = el.closest("[data-topo-select]");
      if (sel) { topoSelectedInstanceId = sel.getAttribute("data-topo-select"); renderTopoGraphPanel(); renderTopoInspector(); return; }
      const cp = el.closest("[data-topo-copy]");
      if (cp) { copyTextWithToast(cp.getAttribute("data-topo-copy"), "端点 URL"); return; }
      if (el.closest("[data-topo-open-services]")) { setView("services"); return; }
      const cmp = el.closest("[data-topo-compose-url]");
      if (cmp) {
        applyTopologyToCompose(cmp.getAttribute("data-topo-compose-url"), cmp.getAttribute("data-topo-compose-node"), cmp.getAttribute("data-topo-compose-model"), cmp.getAttribute("data-topo-compose-cluster"));
        return;
      }
      const rfn = el.closest("[data-topo-refresh-node]");
      if (rfn) {
        const nid = rfn.getAttribute("data-topo-refresh-node");
        rfn.disabled = true;
        fetchJson("/v1/nodes/" + encodeURIComponent(nid) + "/topology/refresh", { method: "POST" })
          .then(() => loadGlobalTopology())
          .then((loaded) => {
            if (!loaded) return;
            return Promise.resolve(typeof loadServices === "function" ? loadServices() : true).then((svcOk) => {
              if (svcOk === false) showToast("节点 " + nid + " 拓扑已更新，但服务列表刷新失败", "error");
              else showToast("节点 " + nid + " 拓扑已更新", "ok");
            });
          })
          .catch((e) => showToast("重探失败：" + friendlyError(e), "error"))
          .finally(() => { if (rfn.isConnected) rfn.disabled = false; });
      }
    });
    viewEl.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const sel = ev.target instanceof Element ? ev.target.closest("[data-topo-select]") : null;
      if (!sel) return;
      ev.preventDefault();
      const id = sel.getAttribute("data-topo-select");
      topoSelectedInstanceId = id;
      renderTopoGraphPanel();
      renderTopoInspector();
      const next = viewEl.querySelector('[data-topo-select="' + (window.CSS && CSS.escape ? CSS.escape(id) : id) + '"]');
      if (next && next.focus) next.focus();
    });
  }
}
