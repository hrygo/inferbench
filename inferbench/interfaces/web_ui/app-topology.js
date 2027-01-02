"use strict";
// Global Inference Topology Studio: model-grouped single-row toolbar, noise filtering,
// shared host-grouped swimlane graphs, compact standalone instance grid, and clean inspector.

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
  unknown: "推理实例"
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
  k8s_limit_count: "K8s 限额",
  unknown: ""
};

let topoData = null;
let topoSubView = "graph"; // graph | nodes | changes
let topoModelFilter = "all";
let topoArchFilter = "all"; // all | pd | router | standalone
let topoSearchQuery = "";
let topoChangeTypeFilter = "all";
let topoChangeWindowFilter = "all";
let topoSelectedInstanceId = "";
let topoRefreshBusy = false;
let topoLoadError = "";

function initTopologyUi() {
  ui.topoSummary = $("topo-summary");
  ui.topoClusterTabs = $("topo-cluster-tabs");
  ui.topoModeTabs = $("topo-mode-tabs");
  ui.topoGraphControls = $("topo-graph-controls");
  ui.topoChangesControls = $("topo-changes-controls");
  ui.topoChangeTypeFilter = $("topo-change-type-filter");
  ui.topoChangeWindowFilter = $("topo-change-window-filter");
  ui.topoChangesMeta = $("topo-changes-meta");
  ui.topoSearch = $("topo-search");
  ui.topoArchSelect = $("topo-arch-filter");
  ui.topoFilterMeta = $("topo-filter-meta");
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
      const { valid } = _getCleanTopoClusters();
      const cnt = valid.length || (data && data.summary && data.summary.cluster_count) || 0;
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
  const { valid, hiddenNoise, instMap } = _getCleanTopoClusters();
  const validInstCount = valid.reduce((acc, c) => acc + _clusterInstances(c, instMap).length, 0);
  const clusterSub = hiddenNoise > 0
    ? ("已过滤 " + hiddenNoise + " 项非推理")
    : ((s.router_count || 0) + " 网关");
  const staleCount = Number(s.stale_node_count || 0);
  const agingCount = Number(s.aging_node_count || 0);
  const nodeTotal = Number(s.node_count || 0);
  const freshKpiLabel = staleCount > 0 ? "过期 / 未探测" : (agingCount > 0 ? "老化节点" : "过期 / 未探测");
  const freshKpiVal = staleCount > 0 ? staleCount : agingCount;
  const freshKpiSub = staleCount > 0
    ? (agingCount > 0 ? ("另有 " + agingCount + " 老化") : "建议重探")
    : (agingCount > 0 ? "建议刷新" : "全部新鲜");
  const cells = [
    ["推理集群", valid.length, clusterSub],
    ["推理实例", validInstCount || s.instance_count || 0, "P " + (s.prefill_count || 0) + " · D " + (s.decode_count || 0)],
    ["K8s 容器", s.container_count || 0, (s.node_count || 0) + " 节点"],
    ["推荐发压入口", s.recommended_loadgen_count || 0, "北向直达"],
    ["Metrics 端点", s.metrics_endpoint_count || 0, (s.exporter_count || 0) + " Exporter"],
    [freshKpiLabel, freshKpiVal, freshKpiSub]
  ];
  ui.topoSummary.innerHTML = cells.map(([label, val, sub], idx) => {
    let kpiCls = "";
    if (staleCount > 0 && label === "过期 / 未探测") kpiCls = (nodeTotal > 0 && staleCount >= Math.ceil(nodeTotal / 2)) ? " is-danger" : " is-warn";
    else if (agingCount > 0 && label === "老化节点") kpiCls = " is-warn";
    if (idx === 5 && (staleCount > 0 || agingCount > 0)) {
      return '<button type="button" class="topo-kpi topo-kpi--btn' + kpiCls + '" data-topo-jump-aging="1" title="点击跳转到节点与容器页签重探"><span>' + esc(label) + '</span><strong class="tabular">' + esc(val) + '</strong><small>' + esc(sub) + '</small></button>';
    }
    return '<div class="topo-kpi' + kpiCls + '"><span>' + esc(label) + '</span><strong class="tabular">' + esc(val) + '</strong><small>' + esc(sub) + '</small></div>';
  }).join("");
}

function renderClusterTabs() {
  if (!ui.topoClusterTabs) return;
  const { valid, instMap } = _getCleanTopoClusters();
  const groupCounts = new Map();
  valid.forEach((c) => {
    const key = _clusterModelKey(c, instMap);
    groupCounts.set(key, (groupCounts.get(key) || 0) + 1);
  });
  const sortedGroups = Array.from(groupCounts.entries()).sort((a, b) => {
    if (b[1] !== a[1]) return b[1] - a[1];
    return a[0].localeCompare(b[0]);
  });
  if (topoModelFilter !== "all" && !groupCounts.has(topoModelFilter)) topoModelFilter = "all";

  const btns = [
    '<button type="button" class="topo-chip" data-topo-model="all" aria-pressed="' + (topoModelFilter === "all") + '">全部模型 <em>' + valid.length + '</em></button>'
  ];
  sortedGroups.forEach(([modelKey, count]) => {
    btns.push(
      '<button type="button" class="topo-chip" data-topo-model="' + esc(modelKey) + '" aria-pressed="' + (topoModelFilter === modelKey) + '" title="' + esc(modelKey) + '">' +
        '<span>' + esc(_shorten(modelKey, 28)) + '</span><em>' + esc(count) + '</em>' +
      '</button>'
    );
  });
  const tabsHtml = btns.join("");
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.topoClusterTabs, tabsHtml);
  else ui.topoClusterTabs.innerHTML = tabsHtml;
}

function _renderStandaloneCard(cluster, inst) {
  const selected = topoSelectedInstanceId === inst.instance_id;
  const isStale = inst.lifecycle_state === "stale";
  const par = inst.parallelism || {};
  const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
  const hostAddr = String(inst.node_id || "") + portTxt;
  const podTxt = inst.k8s_pod_name ? _shorten(inst.k8s_pod_name, 26) : (inst.pid ? ("PID " + inst.pid) : "");
  const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target);
  const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
  const ph = typeof _topoInstanceProcessHealth === "function" ? _topoInstanceProcessHealth(inst) : { level: "neutral", dotCls: "is-idle", label: "待探测", reasons: [] };
  const hostHealth = typeof _topoInstanceHealth === "function" ? _topoInstanceHealth(inst) : null;
  const dotCls = ph.dotCls;
  const hCls = ph.level === "danger" ? " is-health-danger" : (ph.level === "warn" ? " is-health-warn" : (ph.level === "ok" ? " is-health-ok" : ""));
  const hTip = ph.reasons && ph.reasons.length ? (' title="' + esc(ph.reasons.join(" · ")) + '"') : "";
  const metricTags = typeof _topoInstanceMetricTagHtml === "function" ? _topoInstanceMetricTagHtml(hostHealth) : "";
  const modelName = (cluster.models && cluster.models[0]) || cluster.name || inst.engine;
  const rec = (cluster.recommended_loadgen_endpoints || []).find((e) => e.recommended) || (cluster.recommended_loadgen_endpoints || [])[0];
  const phys = Array.isArray(inst.physical_device_indices) && inst.physical_device_indices.length ? inst.physical_device_indices : (Array.isArray(inst.allocated_devices) ? inst.allocated_devices : []);
  const devBadge = phys.length ? ('<span class="cap-chip">卡 [' + esc(phys.slice(0, 4).join(",")) + (phys.length > 4 ? " +" + (phys.length - 4) : "") + ']</span>') : "";

  return '<article class="topo-inst-card' + hCls + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + '" data-topo-select="' + esc(inst.instance_id) + '" tabindex="0" role="button" aria-pressed="' + (selected ? "true" : "false") + '"' + hTip + '>' +
    '<div class="topo-inst-head"><div class="topo-inst-title-wrap"><span class="topo-inst-dot ' + dotCls + '" aria-hidden="true"></span><strong class="topo-inst-model" title="' + esc(modelName) + '">' + esc(modelName) + '</strong></div><span class="obs-engine-pill">' + esc(inst.engine || "engine") + '</span></div>' +
    '<div class="topo-inst-addr"><code title="' + esc(hostAddr) + '">' + esc(hostAddr) + '</code><span>' + esc(_parLabel(par)) + '</span>' + (podTxt ? '<span class="topo-inst-pod" title="' + esc(inst.k8s_pod_name || podTxt) + '">' + esc(podTxt) + '</span>' : "") + '</div>' +
    '<div class="topo-inst-foot"><div class="topo-inst-tags">' + (hasLg ? '<span class="cap-chip cap-chip--topo">压测入口</span>' : "") + (hasMet ? '<span class="cap-chip cap-chip--engine">Metrics</span>' : "") + metricTags + devBadge + '</div>' +
      (rec ? '<button class="btn btn--secondary btn--small topo-inst-btn" type="button" data-topo-compose-url="' + esc(rec.url) + '" data-topo-compose-node="' + esc(rec.node_id) + '" data-topo-compose-model="' + esc((rec.models && rec.models[0]) || modelName) + '" data-topo-compose-cluster="' + esc(cluster.cluster_id) + '">压测</button>' : "") +
    '</div>' +
  '</article>';
}

function _drawClusterSvg(cluster, instMap, allEdges) {
  if (typeof _topoRenderClusterSwimlaneHtml === "function") {
    return _topoRenderClusterSwimlaneHtml(cluster, instMap, allEdges, topoSelectedInstanceId);
  }
  return "";
}

function renderTopoGraphPanel() {
  if (!ui.topoCanvas) return;
  const { valid, instMap } = _getCleanTopoClusters();
  const edges = (topoData && Array.isArray(topoData.edges)) ? topoData.edges : [];
  if (!valid.length) {
    if (ui.topoFilterMeta) ui.topoFilterMeta.textContent = "";
    ui.topoCanvas.innerHTML = '<div class="empty-state"><span class="empty-state-icon">' + iconSvg("ic-nav-topology", "ui-icon--lg") + '</span><strong>尚未发现推理服务拓扑</strong><span>节点 Agent 上报环境快照后将自动绘制全局 PD/DP 拓扑；也可点击右上角「全网重探」。</span></div>';
    return;
  }

  const q = topoSearchQuery.trim().toLowerCase();
  const filtered = valid.filter((c) => {
    if (topoModelFilter !== "all" && _clusterModelKey(c, instMap) !== topoModelFilter) return false;
    if (topoArchFilter !== "all" && _clusterArchBucket(c) !== topoArchFilter) return false;
    if (q) {
      const insts = _clusterInstances(c, instMap);
      const hay = [
        c.name, c.cluster_id, (c.models || []).join(" "), (c.node_ids || []).join(" "),
        insts.map((i) => [i.engine, i.node_id, (i.listen_ports || []).join(" "), i.k8s_pod_name].join(" ")).join(" ")
      ].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (ui.topoFilterMeta) {
    ui.topoFilterMeta.textContent = filtered.length === valid.length
      ? ("共 " + valid.length + " 项")
      : ("显示 " + filtered.length + " / " + valid.length);
  }

  if (!filtered.length) {
    ui.topoCanvas.innerHTML = '<div class="empty-state"><strong>无匹配的推理拓扑</strong><span>尝试清空搜索词或切换模型/架构筛选。</span></div>';
    return;
  }

  const multiClusters = [];
  const standalonePairs = [];
  filtered.forEach((c) => {
    const insts = _clusterInstances(c, instMap);
    const isSingle = insts.length === 1 && c.architecture === "standalone" && !(c.router_ids && c.router_ids.length);
    if (isSingle) standalonePairs.push({ cluster: c, inst: insts[0] });
    else multiClusters.push(c);
  });

  const visibleInstIds = new Set();
  multiClusters.forEach((c) => _clusterInstances(c, instMap).forEach((i) => visibleInstIds.add(i.instance_id)));
  standalonePairs.forEach(({ inst }) => visibleInstIds.add(inst.instance_id));

  if (!topoSelectedInstanceId || !visibleInstIds.has(topoSelectedInstanceId)) {
    if (multiClusters.length) {
      const firstInsts = _clusterInstances(multiClusters[0], instMap);
      topoSelectedInstanceId = firstInsts[0] ? firstInsts[0].instance_id : "";
    } else if (standalonePairs.length) {
      topoSelectedInstanceId = standalonePairs[0].inst.instance_id;
    }
  }

  const parts = [];
  if (multiClusters.length) {
    parts.push(multiClusters.map((c) => _drawClusterSvg(c, instMap, edges)).join(""));
  }
  if (standalonePairs.length) {
    const headHtml =
      '<div class="topo-section-bar">' +
        '<div><strong>单机独立部署实例</strong><span>' + esc(standalonePairs.length) + ' 个在线实例 · 点击卡片查看右侧详情</span></div>' +
        '<button class="btn btn--secondary btn--small" type="button" data-topo-open-services="1">查看推理服务</button>' +
      '</div>';
    let bodyHtml = "";
    if (standalonePairs.length > 6) {
      const byModel = new Map();
      standalonePairs.forEach((pair) => {
        const key = _clusterModelKey(pair.cluster, instMap);
        if (!byModel.has(key)) byModel.set(key, []);
        byModel.get(key).push(pair);
      });
      const sorted = Array.from(byModel.entries()).sort((a, b) => (b[1].length - a[1].length) || a[0].localeCompare(b[0]));
      bodyHtml = sorted.map(([modelKey, items], gIdx) => {
        const nodeCount = new Set(items.map(({ inst }) => inst.node_id).filter(Boolean)).size;
        const open = gIdx === 0 || items.some(({ inst }) => inst.instance_id === topoSelectedInstanceId);
        return '<details class="topo-group-disclosure"' + (open ? " open" : "") + '>' +
          '<summary class="topo-group-summary"><span class="topo-group-title" title="' + esc(modelKey) + '">' + esc(_shorten(modelKey, 40)) + '</span><span class="topo-group-meta">' + esc(items.length) + ' 实例 · ' + esc(nodeCount) + ' 节点</span></summary>' +
          '<div class="topo-standalone-grid">' + items.map(({ cluster, inst }) => _renderStandaloneCard(cluster, inst)).join("") + '</div>' +
        '</details>';
      }).join("");
    } else {
      bodyHtml = '<div class="topo-standalone-grid" role="group" aria-label="单机独立部署实例">' + standalonePairs.map(({ cluster, inst }) => _renderStandaloneCard(cluster, inst)).join("") + '</div>';
    }
    parts.push('<section class="topo-standalone-section">' + headHtml + bodyHtml + '</section>');
  }
  ui.topoCanvas.innerHTML = parts.join("");
  if (typeof _observeTopoTrunkAlignment === "function") {
    _observeTopoTrunkAlignment(ui.topoCanvas);
  } else if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function" && typeof _alignTopoTrunkSvgs === "function") {
    window.requestAnimationFrame(() => _alignTopoTrunkSvgs(ui.topoCanvas));
  }
}

function renderTopoInspector() {
  if (!ui.topoInspector) return;
  const instances = (topoData && Array.isArray(topoData.instances)) ? topoData.instances : [];
  const inst = instances.find((i) => i.instance_id === topoSelectedInstanceId);
  if (!inst) {
    ui.topoInspector.innerHTML = '<p class="empty-note">点击左侧拓扑节点或实例卡片查看并行度、物理卡归属与可用端点。</p>';
    return;
  }
  const par = inst.parallelism || {};
  const eps = Array.isArray(inst.endpoints) ? inst.endpoints : [];
  const lgEps = eps.filter((e) => e.is_loadgen_target);
  const metEps = eps.filter((e) => e.is_metrics_target);
  const flagRows = Object.entries(inst.key_flags || {});
  const freshTxt = FRESH_LABELS[inst.freshness] || inst.freshness || "";
  const podFull = inst.k8s_pod_name ? ((inst.k8s_namespace ? inst.k8s_namespace + "/" : "") + inst.k8s_pod_name) : "";
  const roleLabel = _displayRole(inst.role);
  const archLabel = ARCH_LABELS[inst.deployment_pattern] || inst.deployment_pattern || "";
  const isDisagg = inst.role === "prefill" || inst.role === "decode" || String(inst.deployment_pattern || "").includes("pd");
  const ownerCluster = ((topoData && Array.isArray(topoData.clusters)) ? topoData.clusters : []).find((c) =>
    (c.router_ids || []).includes(inst.instance_id) || (c.prefill_ids || []).includes(inst.instance_id) || (c.decode_ids || []).includes(inst.instance_id) || (c.unified_ids || []).includes(inst.instance_id)
  );
  const ownerClusterId = ownerCluster ? String(ownerCluster.cluster_id || "") : "";
  const modelTitle = (inst.models && inst.models[0]) || (ownerCluster && ownerCluster.models && ownerCluster.models[0]) || "";
  const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
  const hasRank = par.dp_rank !== null && par.dp_rank !== undefined;
  const headTitle = hasRank ? (inst.engine + " · r" + par.dp_rank) : String(inst.engine || modelTitle || "推理实例");
  const headSub = [inst.node_id + portTxt, modelTitle || roleLabel].filter(Boolean).join(" · ");
  const ph = typeof _topoInstanceProcessHealth === "function" ? _topoInstanceProcessHealth(inst) : { level: "neutral", dotCls: "is-idle", label: "待探测", reasons: [] };
  const procBadgeTone = ph.level === "danger" ? "failed" : (ph.level === "warn" ? "draft" : (ph.level === "ok" ? "completed" : "neutral"));
  const procBadgeText = ph.level === "ok" ? "进程健康" : (ph.level === "danger" ? "进程异常" : (ph.level === "warn" ? "进程" + ph.label : ph.label));
  const hi = typeof _topoHostGroupInfo === "function" ? _topoHostGroupInfo(inst.node_id, [inst]) : { level: "neutral", pillText: "", reasons: [] };
  const phys = typeof _topoDeviceIndices === "function" ? _topoDeviceIndices(inst) : (Array.isArray(inst.physical_device_indices) ? inst.physical_device_indices : []);
  const src = String(inst.device_attribution_source || "unknown").toLowerCase();
  const srcLabel = ATTR_SOURCE_LABELS[src] || "";
  const tiles = [
    ["引擎版本", inst.engine + (inst.engine_version ? " v" + inst.engine_version : ""), "is-mono", ""],
    ["部署模式", archLabel || roleLabel, "", ""],
    ["并行拓扑", _parLabel(par) + (par.nnodes > 1 ? (" · " + par.node_rank + "/" + par.nnodes + " 节点") : ""), "is-mono", ""],
    ["承载节点", inst.node_id + (freshTxt ? " (" + freshTxt + ")" : ""), "is-mono", ""],
    ["物理卡归属", phys.length ? ("[" + phys.join(", ") + "]") : "—", "is-mono", srcLabel ? (' <span class="topo-attr-badge is-' + esc(src) + '">' + esc(srcLabel) + '</span>') : ""],
    [hi.level === "danger" ? "宿主阈值告警" : (hi.level === "warn" ? "宿主阈值预警" : "宿主阈值状态"), hi.pillText || "暂无遥测", "is-mono", "", hi.level === "danger" ? " is-danger" : (hi.level === "warn" ? " is-warn" : "")]
  ];
  if (isDisagg || par.disaggregation_transfer_backend) {
    tiles.push(["KV 传输", par.disaggregation_transfer_backend ? par.disaggregation_transfer_backend.toUpperCase() : "—", "is-mono", ""]);
  }
  if (par.bootstrap_port) tiles.push(["Bootstrap 端口", String(par.bootstrap_port), "is-mono", ""]);
  if (par.dist_init_addr) tiles.push(["会合地址", par.dist_init_addr, "is-mono", ""]);
  const gridHtml = '<div class="topo-insp-grid">' + tiles.map(([k, v, cls, extra, mod]) =>
    '<div class="topo-insp-tile' + (mod || "") + '"><span class="topo-insp-tile-k">' + esc(k) + '</span><strong class="topo-insp-tile-v ' + esc(cls || "") + '">' + esc(v) + (extra || "") + '</strong></div>'
  ).join("") + '</div>';
  const podBoxHtml = podFull
    ? '<div class="topo-insp-sec"><h4>完整 Pod 名称（仅详情面板展示）</h4><div class="topo-insp-pod-box" title="' + esc(podFull) + '">' + esc(podFull) + '</div></div>'
    : "";
  const lgHtml = lgEps.map((ep) =>
    '<div class="topo-ep-row"><div class="topo-ep-head"><span class="badge badge--running">发压</span><code title="' + esc(ep.url) + '">' + esc(ep.url) + '</code></div>' +
    '<div class="topo-ep-btns topo-ep-btns--pair">' +
      '<button class="btn btn--primary btn--small" type="button" data-topo-compose-url="' + esc(ep.url) + '" data-topo-compose-node="' + esc(inst.node_id) + '" data-topo-compose-model="' + esc(modelTitle) + '" data-topo-compose-cluster="' + esc(ownerClusterId) + '">带入单次压测</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-topo-study-node="' + esc(inst.node_id) + '" data-topo-study-url="' + esc(ep.url) + '">发起对照</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-topo-copy="' + esc(ep.url) + '">复制</button>' +
    '</div></div>'
  ).join("");
  const metHtml = metEps.map((ep) =>
    '<div class="topo-ep-row"><div class="topo-ep-head"><span class="badge badge--completed">' + esc(ep.metrics_format || "Metrics") + '</span><code title="' + esc(ep.url) + '">' + esc(ep.url) + '</code></div>' +
    '<div class="topo-ep-btns"><button class="btn btn--secondary btn--small" type="button" data-topo-copy="' + esc(ep.url) + '">复制地址</button></div></div>'
  ).join("");
  const inspHtml =
    '<div class="topo-insp-head"><div><div class="topo-insp-title-row"><span class="topo-inst-dot ' + ph.dotCls + '" aria-hidden="true"></span><h3>' + esc(headTitle) + '</h3></div><p class="topo-insp-sub" title="' + esc(headSub) + '">' + esc(headSub) + '</p></div>' +
    '<span class="badge badge--' + esc(procBadgeTone) + '" title="' + esc((ph.reasons.length ? ph.reasons : hi.reasons).join(" · ")) + '">' + esc(procBadgeText) + '</span></div>' +
    gridHtml + podBoxHtml +
    (lgHtml ? '<div class="topo-insp-sec"><h4>发压端点操作</h4>' + lgHtml + '</div>' : "") +
    (metHtml ? '<div class="topo-insp-sec"><h4>Metrics 端点</h4>' + metHtml + '</div>' : "") +
    (flagRows.length ? '<div class="topo-insp-sec"><h4>已脱敏启动参数</h4>' +
      (typeof renderArrayChips === "function"
        ? renderArrayChips(flagRows, {
            maxVisible: 6,
            wrapClass: "topo-flag-list card-chip-list",
            renderItem: ([k, v]) => '<code title="' + esc(k + '=' + v) + '">' + esc(k) + '=' + esc(v) + '</code>',
            itemLabel: ([k, v]) => k + "=" + v,
          })
        : '<div class="topo-flag-list">' + flagRows.slice(0, 10).map(([k, v]) => '<code title="' + esc(k + '=' + v) + '">' + esc(k) + '=' + esc(v) + '</code>').join("") + '</div>') +
      '</div>' : "");
  if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(ui.topoInspector, inspHtml);
  else ui.topoInspector.innerHTML = inspHtml;
}

function renderTopoSubpanel() {
  if (!ui.topoSubpanel) return;
  if (topoSubView === "nodes") {
    const rawNodes = (topoData && Array.isArray(topoData.nodes)) ? topoData.nodes : [];
    const containers = (topoData && Array.isArray(topoData.containers)) ? topoData.containers : [];
    const allInsts = (topoData && Array.isArray(topoData.instances)) ? topoData.instances : [];
    const agingNodes = rawNodes.filter((n) => n && (n.freshness === "aging" || n.freshness === "stale"));
    const admin = typeof isAdmin === "function" ? isAdmin() : true;
    const agingBanner = agingNodes.length
      ? '<div class="topo-aging-banner"><span>检测到 <strong>' + esc(agingNodes.length) + '</strong> 台节点拓扑老化/过期：' + esc(agingNodes.slice(0, 4).map((n) => n.node_id).join("、")) + '</span>' +
        (admin ? '<button class="btn btn--secondary btn--small" type="button" data-topo-refresh-aging="1">一键重探老化节点</button>' : '') + '</div>'
      : "";
    const q = topoSearchQuery.trim().toLowerCase();
    const nodes = q ? rawNodes.filter((n) => {
      const cList = containers.filter((c) => c.node_id === n.node_id);
      const hay = [n.node_id, n.host_ip, cList.map((c) => [c.k8s_pod_name, c.name, c.k8s_namespace, c.image].join(" ")).join(" ")].join(" ").toLowerCase();
      return hay.includes(q);
    }) : rawNodes;
    if (ui.topoFilterMeta) ui.topoFilterMeta.textContent = nodes.length === rawNodes.length ? ("共 " + rawNodes.length + " 节点") : ("显示 " + nodes.length + " / " + rawNodes.length);
    ui.topoSubpanel.innerHTML = agingBanner + (nodes.map((n) => {
      const cList = containers.filter((c) => c.node_id === n.node_id);
      const nodeInsts = allInsts.filter((it) => String(it.node_id || "") === String(n.node_id || ""));
      const hw = n.hardware || {};
      const k8s = n.k8s || {};
      const stateNode = (typeof state !== "undefined" && Array.isArray(state.nodes)) ? state.nodes.find((x) => String(x.node_id) === String(n.node_id)) : null;
      const totalCards = Number((stateNode && stateNode.card_count) || hw.card_count || 0);
      const restartTotal = cList.reduce((acc, c) => acc + Number(c.restart_count || 0), 0);
      const cRows = cList.length ? (
        '<details class="topo-node-disclosure"' + (nodes.length <= 2 || restartTotal > 0 ? " open" : "") + '>' +
          '<summary class="topo-group-summary"><span class="topo-group-title">容器工作负载</span><span class="topo-group-meta">' + esc(cList.length) + ' 个容器' + (restartTotal > 0 ? (" · 重启 " + restartTotal + " 次") : "") + '</span></summary>' +
          '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr><th>容器 / Pod</th><th>命名空间</th><th>运行时</th><th>PID / 端口</th><th>物理卡槽</th><th>重启</th></tr></thead><tbody>' +
          cList.map((c) => {
            const rc = Number(c.restart_count || 0);
            const rcHtml = rc >= 5 ? ('<span class="topo-restart-pill is-danger">' + esc(rc) + '</span>') : (rc > 0 ? ('<span class="topo-restart-pill is-warn">' + esc(rc) + '</span>') : esc(rc));
            const attr = typeof renderContainerGpuSlotBar === "function"
              ? renderContainerGpuSlotBar(c, nodeInsts, totalCards)
              : { pidPortHtml: "—", gpuHtml: esc((c.allocated_devices || []).join(", ") || "—") };
            return '<tr><td><strong>' + esc(c.k8s_pod_name || c.name) + '</strong><br><small>' + esc(_shorten(c.image, 44)) + '</small></td><td>' + esc(c.k8s_namespace || "—") + '</td><td>' + esc(c.runtime) + '</td><td>' + attr.pidPortHtml + '</td><td>' + attr.gpuHtml + '</td><td>' + rcHtml + '</td></tr>';
          }).join("") +
          '</tbody></table></div>' +
        '</details>'
      ) : '<p class="empty-note">未探测到容器工作负载。</p>';
      const nh = (stateNode && typeof ibEvaluateNodeHealth === "function") ? ibEvaluateNodeHealth(stateNode) : null;
      const ndCls = (nh && nh.level === "danger") || n.freshness === "stale" ? " is-health-danger" : ((nh && nh.level === "warn") || n.freshness === "aging" ? " is-health-warn" : "");
      return '<article class="panel topo-node-detail' + ndCls + '"><div class="topo-cluster-head"><div><h3>' + esc(n.node_id) + ' <span class="badge badge--' + (n.freshness === "fresh" ? "completed" : (n.freshness === "aging" ? "draft" : "offline")) + '">' + esc(FRESH_LABELS[n.freshness] || n.freshness) + '</span></h3>' +
        (() => {
          const rdmaInfo = (hw.rdma_interfaces && hw.rdma_interfaces.length)
            ? (typeof formatBoundedList === "function" ? formatBoundedList(hw.rdma_interfaces, { maxVisible: 4, sep: "," }) : { text: hw.rdma_interfaces.join(","), fullText: hw.rdma_interfaces.join(",") })
            : null;
          const sub = String(n.host_ip || "") + ' · ' + (k8s.in_kubernetes ? ("K8s / " + k8s.runtime_name) : (k8s.runtime_name || "裸金属")) + ' · ' + String((hw.interconnect || "").toUpperCase()) + (rdmaInfo ? (" · RDMA " + rdmaInfo.text) : "") + ' · rev ' + String(n.revision_no || 0);
          const subFull = rdmaInfo ? sub.replace("RDMA " + rdmaInfo.text, "RDMA " + rdmaInfo.fullText) : sub;
          return '<p class="topo-cluster-sub" title="' + esc(subFull) + '">' + esc(sub) + '</p></div>';
        })() +
        (!admin ? "" : '<button class="btn btn--secondary btn--small" type="button" data-topo-refresh-node="' + esc(n.node_id) + '">重探节点</button>') + '</div>' + cRows + '</article>';
    }).join("") || '<p class="empty-note">暂无匹配节点数据。</p>');
    return;
  }
  const allEvents = (topoData && Array.isArray(topoData.recent_changes)) ? topoData.recent_changes : [];
  const winMs = topoChangeWindowFilter === "24h" ? 86400000 : (topoChangeWindowFilter === "7d" ? 7 * 86400000 : (topoChangeWindowFilter === "30d" ? 30 * 86400000 : 0));
  const nowMs = Date.now();
  const events = allEvents.filter((ev) => {
    const ct = String((ev && ev.change_type) || "");
    if (topoChangeTypeFilter === "service" && !ct.startsWith("service")) return false;
    if (topoChangeTypeFilter === "container" && !ct.startsWith("container")) return false;
    if (topoChangeTypeFilter === "discovered" && ct !== "topology_discovered") return false;
    if (winMs > 0) {
      const t = new Date(ev && ev.ts ? ev.ts : 0).getTime();
      if (!Number.isNaN(t) && nowMs - t > winMs) return false;
    }
    return true;
  });
  if (ui.topoChangesMeta) ui.topoChangesMeta.textContent = events.length === allEvents.length ? ("共 " + allEvents.length + " 条") : ("显示 " + events.length + " / " + allEvents.length);
  if (!events.length) { ui.topoSubpanel.innerHTML = '<p class="empty-note">' + (allEvents.length ? "当前筛选条件下无变更记录。" : "暂无拓扑变更记录。") + '</p>'; return; }
  const histHtml = typeof renderTopoChangesHistogramSvg === "function" ? renderTopoChangesHistogramSvg(events) : "";
  const renderChange = (ev) =>
    '<article class="ev-card" data-cat="node"><div class="ev-cat-bar"></div><div class="ev-body"><div class="ev-top"><div class="ev-title-group"><span class="ev-type-badge">' + esc(CHANGE_TYPE_LABELS[ev.change_type] || ev.change_type) + '</span><span class="ev-summary">' + esc(ev.summary) + '</span></div><time class="ev-time">' + esc(formatClock(ev.ts)) + '</time></div><div class="ev-meta"><span>节点 ' + esc(ev.node_id) + '</span><span>' + esc(ev.entity_id) + '</span></div></div></article>';
  const byNode = new Map();
  events.forEach((ev) => {
    const nid = String(ev.node_id || "未知节点");
    if (!byNode.has(nid)) byNode.set(nid, []);
    byNode.get(nid).push(ev);
  });
  ui.topoSubpanel.innerHTML = histHtml + '<div class="topo-change-list">' + Array.from(byNode.entries()).map(([nid, items], gIdx) => {
    const head = items.slice(0, 6);
    const rest = items.slice(6);
    const more = rest.length
      ? '<details class="ui-disclosure-more"><summary>展开其余 ' + esc(rest.length) + ' 条变更</summary><div class="topo-change-list">' + rest.map(renderChange).join("") + '</div></details>'
      : "";
    return '<details class="topo-group-disclosure"' + (gIdx === 0 ? " open" : "") + '>' +
      '<summary class="topo-group-summary"><span class="topo-group-title">节点 ' + esc(nid) + '</span><span class="topo-group-meta">' + esc(items.length) + ' 条变更 · 最近 ' + esc(formatClock(items[0].ts)) + '</span></summary>' +
      '<div class="topo-change-list">' + head.map(renderChange).join("") + more + '</div>' +
    '</details>';
  }).join("") + '</div>';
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
  const showChanges = topoSubView === "changes";
  if (ui.topoClusterTabs) ui.topoClusterTabs.hidden = !showGraph;
  if (ui.topoGraphControls) ui.topoGraphControls.hidden = showChanges;
  if (ui.topoArchSelect) ui.topoArchSelect.hidden = !showGraph;
  if (ui.topoChangesControls) ui.topoChangesControls.hidden = !showChanges;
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
  if (typeof setActiveHandoff === "function") setActiveHandoff("compose", { from: "topology", node_id: nodeId || "", model_id: model || "" });
  setView("compose");
  showToast("已将拓扑入口带入单次压测", "ok");
}

function wireTopologyEvents() {
  initTopologyUi();
  if (ui.btnRefreshTopology) ui.btnRefreshTopology.addEventListener("click", () => { void handleRefreshAllTopologies(); });
  if (ui.topoClusterTabs) {
    ui.topoClusterTabs.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-topo-model]") : null;
      if (!btn) return;
      topoModelFilter = btn.getAttribute("data-topo-model") || "all";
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
  if (ui.topoSearch) {
    ui.topoSearch.addEventListener("input", () => {
      topoSearchQuery = ui.topoSearch.value || "";
      if (topoSubView === "graph") { renderTopoGraphPanel(); renderTopoInspector(); }
      else if (topoSubView === "nodes") { renderTopoSubpanel(); }
    });
  }
  if (ui.topoChangeTypeFilter) {
    ui.topoChangeTypeFilter.addEventListener("change", () => {
      topoChangeTypeFilter = ui.topoChangeTypeFilter.value || "all";
      renderTopoSubpanel();
    });
  }
  if (ui.topoChangeWindowFilter) {
    ui.topoChangeWindowFilter.addEventListener("change", () => {
      topoChangeWindowFilter = ui.topoChangeWindowFilter.value || "all";
      renderTopoSubpanel();
    });
  }
  if (ui.topoArchSelect) {
    ui.topoArchSelect.addEventListener("change", () => {
      topoArchFilter = ui.topoArchSelect.value || "all";
      renderTopoGraphPanel();
      renderTopoInspector();
    });
  }
  const viewEl = $("view-topology");
  if (viewEl) {
    viewEl.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const cmp = el.closest("[data-topo-compose-url]");
      if (cmp) {
        ev.stopPropagation();
        applyTopologyToCompose(cmp.getAttribute("data-topo-compose-url"), cmp.getAttribute("data-topo-compose-node"), cmp.getAttribute("data-topo-compose-model"), cmp.getAttribute("data-topo-compose-cluster"));
        return;
      }
      const tStudy = el.closest("[data-topo-study-node]");
      if (tStudy) {
        const nid = String(tStudy.getAttribute("data-topo-study-node") || "");
        const u = String(tStudy.getAttribute("data-topo-study-url") || "");
        const pool = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
        const match = pool.find((s) => (s.effective_entry_urls || s.entry_urls || []).some((x) => String(x).replace(/\/+$/, "") === u.replace(/\/+$/, "")) || (s.member_node_ids || []).includes(nid));
        if (typeof navigateToCreateStudy === "function") navigateToCreateStudy({ service_id: match ? match.service_id : "" });
        return;
      }
      const cp = el.closest("[data-topo-copy]");
      if (cp) { copyTextWithToast(cp.getAttribute("data-topo-copy"), "端点 URL"); return; }
      if (el.closest("[data-topo-open-services]")) { setView("services"); return; }
      const sel = el.closest("[data-topo-select]");
      if (sel) { topoSelectedInstanceId = sel.getAttribute("data-topo-select"); renderTopoGraphPanel(); renderTopoInspector(); return; }
      if (el.closest("[data-topo-jump-aging]")) { topoSubView = "nodes"; renderTopologyView(); return; }
      const rfa = el.closest("[data-topo-refresh-aging]");
      if (rfa) {
        const list = ((topoData && Array.isArray(topoData.nodes)) ? topoData.nodes : []).filter((n) => n && (n.freshness === "aging" || n.freshness === "stale"));
        if (!list.length) return;
        rfa.disabled = true; setBtnLabel(rfa, "重探中…");
        Promise.allSettled(list.map((n) => fetchJson("/v1/nodes/" + encodeURIComponent(n.node_id) + "/topology/refresh", { method: "POST" })))
          .then((res) => {
            const ok = res.filter((x) => x.status === "fulfilled").length;
            showToast("老化节点重探完成：" + ok + " / " + list.length + " 成功", ok === list.length ? "ok" : "error");
            return loadGlobalTopology();
          })
          .finally(() => { if (rfa.isConnected) { rfa.disabled = false; setBtnLabel(rfa, "一键重探老化节点"); } });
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
