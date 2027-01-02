"use strict";
// Isolated read-only offline frozen cluster topology and pruned revision history view.
// Delegates pure Option B host-grouped swimlane rendering to InferBenchTopoSwimlane.

let _offTopoViewSeq = 0;

function _offTopoSwimlaneApi() {
  if (typeof InferBenchTopoSwimlane !== "undefined" && InferBenchTopoSwimlane) return InferBenchTopoSwimlane;
  if (typeof window !== "undefined" && window.InferBenchTopoSwimlane) return window.InferBenchTopoSwimlane;
  return null;
}

function _ensureOfflineTopologyDelegation(host) {
  if (!host || host.dataset.offTopoWired) return;
  host.dataset.offTopoWired = "1";
  const handleAction = (target) => {
    if (!target) return false;
    if (target.closest("[data-off-goto-center]")) {
      if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
      return true;
    }
    const jumpBtn = target.closest("[data-off-jump-node]");
    if (jumpBtn) {
      const nid = jumpBtn.getAttribute("data-off-jump-node") || "";
      if (!nid) return false;
      if (typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(nid);
      if (typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab("nodes");
      return true;
    }
    return false;
  };
  host.addEventListener("click", (ev) => {
    handleAction(ev.target instanceof Element ? ev.target : null);
  });
  host.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;
    if (target.closest("button, a, input, select, textarea")) return;
    const interactive = target.closest("[data-off-jump-node], [data-off-goto-center]");
    if (interactive && interactive.tagName !== "BUTTON") {
      ev.preventDefault();
      handleAction(interactive);
    }
  });
}

function _offTopoNodeHealth(nodeRec) {
  if (!nodeRec || typeof nodeRec !== "object") return { level: "neutral", label: "" };
  const st = String(nodeRec.status || "").toLowerCase();
  const rt = nodeRec.runtime_summary && typeof nodeRec.runtime_summary === "object" ? nodeRec.runtime_summary : {};
  let level = ["online", "active", "healthy", "ok"].includes(st) ? "ok" : (["offline", "down", "unhealthy", "failed"].includes(st) ? "danger" : (["degraded", "stale"].includes(st) ? "warn" : "neutral"));
  const hbmT = typeof _offKpiTone === "function" ? _offKpiTone("hbm", rt.hbm_peak_pct) : "neutral";
  const tempT = typeof _offKpiTone === "function" ? _offKpiTone("temp", rt.card_temp_max_c) : "neutral";
  if (hbmT === "danger" || tempT === "danger") level = "danger";
  else if (level !== "danger" && (hbmT === "warn" || tempT === "warn")) level = "warn";
  const hbmNum = typeof _offNum === "function" ? _offNum(rt.hbm_peak_pct) : Number(rt.hbm_peak_pct);
  const label = Number.isFinite(hbmNum) ? ("HBM " + Math.round(hbmNum) + "%") : (level === "danger" ? "异常" : (level === "warn" ? "预警" : ""));
  return { level, label };
}

function _offTopoHostMeta(nodeId, items, nodeById) {
  const api = _offTopoSwimlaneApi();
  const nodeRec = nodeById && nodeById.get ? nodeById.get(String(nodeId || "")) : null;
  const nh = _offTopoNodeHealth(nodeRec);
  const rt = nodeRec && nodeRec.runtime_summary && typeof nodeRec.runtime_summary === "object" ? nodeRec.runtime_summary : {};
  const rawCards = Number((nodeRec && (nodeRec.card_count || nodeRec.gpu_count || nodeRec.device_count)) || rt.card_count || 0);
  const actualCards = api ? api.resolveActualCardCount(rawCards, items) : (Number.isFinite(rawCards) && rawCards > 0 ? Math.floor(rawCards) : 0);
  const tempVal = typeof _offNum === "function" ? _offNum(rt.card_temp_max_c) : Number(rt.card_temp_max_c);
  const hbmT = typeof _offKpiTone === "function" ? _offKpiTone("hbm", rt.hbm_peak_pct) : (nh.level === "danger" ? "danger" : (nh.level === "warn" ? "warn" : "neutral"));
  const bits = [];
  if (nh.label) bits.push(nh.label);
  if (Number.isFinite(tempVal) && tempVal > 0 && !nh.label.includes("°C")) bits.push(Math.round(tempVal) + "°C");
  const pillText = nh.level === "danger" ? ((bits.length ? bits.join(" · ") + " " : "") + "告警")
    : (nh.level === "warn" ? ((bits.length ? bits.join(" · ") + " " : "") + "预警") : bits.join(" · "));
  const ip = String((nodeRec && nodeRec.host_ip) || (items && items[0] && items[0].host_ip) || "");
  return {
    nodeId: String(nodeId || "unknown"),
    ip,
    level: nh.level,
    pillText,
    hbmTone: hbmT,
    hbmBadgeText: nh.label,
    actualCards,
    reasons: [],
  };
}

function _buildOfflineSwimlaneHtml(clusters, instances, edges, nodeById) {
  const api = _offTopoSwimlaneApi();
  if (!api || !Array.isArray(instances) || !instances.length) return "";
  const instKey = (it, idx) => String(it.instance_id || it.id || (String(it.node_id || "n") + ":" + idx));
  const instKeyMap = new Map();
  const instMap = new Map();
  instances.forEach((it, idx) => {
    const key = instKey(it, idx);
    instKeyMap.set(it, key);
    instMap.set(key, it);
  });
  const pick = (ids) => (Array.isArray(ids) ? ids : []).map((id) => instMap.get(String(id))).filter(Boolean);
  const used = new Set();
  const groups = [];
  (Array.isArray(clusters) ? clusters : []).forEach((cl) => {
    let routers = pick(cl.router_ids), prefills = pick(cl.prefill_ids), decodes = pick(cl.decode_ids), unified = pick(cl.unified_ids);
    if (!routers.length && !prefills.length && !decodes.length && !unified.length) {
      pick(cl.member_instance_ids).forEach((it) => {
        const b = api.roleBucket(it);
        if (b === "router") routers.push(it);
        else if (b === "prefill") prefills.push(it);
        else if (b === "decode") decodes.push(it);
        else unified.push(it);
      });
    }
    const all = routers.concat(prefills, decodes, unified);
    if (!all.length) return;
    all.forEach((it) => used.add(it));
    const memberIds = new Set(all.map((it) => instKeyMap.get(it)).filter(Boolean));
    const memberNodes = new Set(all.map((it) => String(it.node_id || "")).filter(Boolean));
    const hasRdma = (Array.isArray(edges) ? edges : []).some((e) => {
      if (!e) return false;
      const belongs = (e.cluster_id && String(e.cluster_id) === String(cl.cluster_id || "")) ||
        memberIds.has(String(e.source_id || "")) || memberIds.has(String(e.target_id || "")) ||
        (memberNodes.has(String(e.source_id || "")) && memberNodes.has(String(e.target_id || "")));
      return belongs && /rdma|kv|mooncake|nixl/i.test(String(e.protocol || e.kind || ""));
    });
    const archLbl = (cl.architecture && String(cl.architecture)) || "";
    groups.push({
      title: cl.name || cl.cluster_id || "逻辑集群",
      archLabel: archLbl,
      backend: cl.transfer_backend || "",
      subtitle: all.length + " 实例 · " + memberNodes.size + " 节点",
      hasRdma,
      routers,
      prefills,
      decodes,
      unified,
    });
  });
  const rest = instances.filter((it) => !used.has(it));
  if (rest.length) {
    const r = [], p = [], d = [], u = [];
    rest.forEach((it) => {
      const b = api.roleBucket(it);
      if (b === "router") r.push(it);
      else if (b === "prefill") p.push(it);
      else if (b === "decode") d.push(it);
      else u.push(it);
    });
    const restIds = new Set(rest.map((it) => instKeyMap.get(it)).filter(Boolean));
    const hasRdma = (Array.isArray(edges) ? edges : []).some((e) =>
      e && (restIds.has(String(e.source_id || "")) || restIds.has(String(e.target_id || ""))) &&
      /rdma|kv|mooncake|nixl/i.test(String(e.protocol || e.kind || ""))
    );
    groups.push({
      title: groups.length ? "未归属集群实例" : "冻结集群拓扑",
      subtitle: rest.length + " 实例",
      backend: "",
      hasRdma,
      routers: r,
      prefills: p,
      decodes: d,
      unified: u,
    });
  }

  const jumpAttrs = (nid) => ({
    "data-off-jump-node": nid,
    role: "button",
    tabindex: "0",
    "aria-label": "查看节点 " + nid,
  });
  const lanesHtml = groups.map((g) => api.renderClusterStageHtml(g, {
    escFn: _offEsc,
    showStageHeader: true,
    stageRole: g.title + " 冻结拓扑泳道",
    hostInfoFn: (nid, its) => _offTopoHostMeta(nid, its, nodeById),
    hostAttrsFn: (nid) => ({ className: "off-topo-host-jump", headAttrs: jumpAttrs(nid) }),
    cardAttrsFn: (inst) => ({ className: "off-topo-host-jump", attrs: jumpAttrs(inst.node_id || "") }),
  })).join("");

  return '<div class="off-topo-canvas-wrap off-topo-swim-wrap">' +
    '<div class="off-topo-legend">' +
      '<span><i style="background:var(--accent)"></i>Prefill / 主路径</span>' +
      '<span><i style="background:var(--success-solid)"></i>Decode</span>' +
      '<span><i style="background:var(--cyan, #0284C7)"></i>Unified / Router</span>' +
      '<span><i style="background:var(--success-solid);border-radius:50%"></i>健康</span>' +
      '<span><i style="background:var(--warn-solid);border-radius:50%"></i>预警</span>' +
      '<span><i style="background:var(--danger-solid);border-radius:50%"></i>告警</span>' +
      '<span class="off-topo-legend-hint">点击或回车宿主机头栏 / 路由卡 / 实例卡可跳转节点详情</span>' +
    '</div>' + lanesHtml + '</div>';
}

async function loadOfflineTopologyView() {
  const viewSeq = ++_offTopoViewSeq;
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  if (viewSeq !== _offTopoViewSeq) return;
  const host = $("offline-topology-content");
  if (!host) return;
  _ensureOfflineTopologyDelegation(host);
  if (!sid) {
    host.innerHTML = '<div class="offline-empty-state"><span>请先在「导入镜像」上传或选择一个快照。</span>' +
      '<button class="btn btn--secondary btn--small" type="button" data-off-goto-center="1">前往导入镜像</button></div>';
    return;
  }
  try {
    const [topo, chgResp, nodesResp] = await Promise.all([
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/topology/global"),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/topology/changes?limit=100"),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/nodes").catch(() => ({ nodes: [] })),
    ]);
    if (viewSeq !== _offTopoViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const nodeById = new Map(((nodesResp && Array.isArray(nodesResp.nodes)) ? nodesResp.nodes : []).map((n) => [String(n.node_id || ""), n]));
    const clusters = Array.isArray(topo.clusters) ? topo.clusters : [];
    const instances = Array.isArray(topo.instances) ? topo.instances : [];
    const edges = Array.isArray(topo.edges) ? topo.edges : [];
    const changes = Array.isArray(chgResp.events) ? chgResp.events : (Array.isArray(chgResp.changes) ? chgResp.changes : []);
    const prunedInst = Number(topo.filtered_instance_count || 0);
    const prunedCtr = Number(topo.pruned_noise_container_count || 0);

    const diagramHtml = instances.length
      ? '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>冻结拓扑视图</h4><span class="off-panel-meta">' + instances.length + ' 实例 · ' + edges.length + ' 连接边</span></div>' +
          _buildOfflineSwimlaneHtml(clusters, instances, edges, nodeById) +
        '</div>'
      : "";

    const clusterHtml = clusters.length
      ? '<div class="off-topo-clusters">' + clusters.map((c) =>
          '<div class="off-topo-cluster">' +
            '<div class="off-topo-cluster-head"><strong>' + _offEsc(c.cluster_id || "cluster") + '</strong>' +
            '<span class="off-status-pill off-status-pill--accent">' + _offEsc((c.member_instance_ids || []).length) + ' 实例</span></div>' +
            '<div class="off-topo-cluster-meta">模型：<span>' + _offEsc((c.models || []).join(", ") || "—") + '</span></div>' +
          '</div>'
        ).join("") + '</div>'
      : '<div class="off-chart-empty">无聚合逻辑集群</div>';

    const instRows = instances.map((i) => {
      const nodeRec = nodeById && nodeById.get ? nodeById.get(String(i.node_id || "")) : null;
      const par = i.parallelism || {};
      const parStr = typeof resolveOfflineParallelismLabel === "function"
        ? resolveOfflineParallelismLabel(i, nodeRec)
        : (["tp", "pp", "dp", "ep"].map((k) => {
            const v = par[k + "_size"];
            return v && Number(v) > 1 ? k.toUpperCase() + v : "";
          }).filter(Boolean).join("/") || "TP1");
      const ports = (i.listen_ports || []).join(", ") || "—";
      const modelsStr = (i.models || []).join(", ") || "—";
      return '<tr>' +
        '<td><button class="off-link-btn" type="button" data-off-jump-node="' + _offEsc(i.node_id) + '" title="' + _offEsc(i.node_id) + '">' + _offEsc(i.node_id) + '</button></td>' +
        '<td><span class="off-mono-text off-cell-nowrap" title="' + _offEsc(i.host_ip || "—") + '">' + _offEsc(i.host_ip || "—") + '</span></td>' +
        '<td>' + _offEsc(i.engine || "—") + '</td>' +
        '<td><span class="off-status-pill off-status-pill--neutral">' + _offEsc(i.role || "unified") + '</span></td>' +
        '<td><span class="off-code-chip">' + _offEsc(parStr) + '</span></td>' +
        '<td><span class="off-mono-text off-cell-clamp" title="' + _offEsc(modelsStr) + '">' + _offEsc(modelsStr) + '</span></td>' +
        '<td><span class="off-mono-text off-cell-wrap" title="' + _offEsc(ports) + '">' + _offEsc(ports) + '</span></td>' +
      '</tr>';
    }).join("");

    const edgeRows = edges.map((e) =>
      '<tr>' +
        '<td><span class="off-code-chip">' + _offEsc(e.source_id) + '</span></td>' +
        '<td class="off-arrow-cell">→</td>' +
        '<td><span class="off-code-chip">' + _offEsc(e.target_id) + '</span></td>' +
        '<td>' + _offEsc(e.kind || "—") + '</td>' +
        '<td><span class="off-mono-text">' + _offEsc(e.protocol || "—") + '</span></td>' +
        '<td>' + _offStatusPill(e.verified ? "verified" : "inferred") + '</td>' +
      '</tr>'
    ).join("");

    const chgHtml = changes.length
      ? '<div class="off-event-timeline">' + changes.map((c) =>
          '<div class="off-event-row">' +
            '<span class="off-status-pill off-status-pill--accent">' + _offEsc(c.change_type || "change") + '</span>' +
            '<span class="off-code-chip">' + _offEsc(c.node_id || "—") + '</span>' +
            '<span class="off-event-title">' + _offEsc(c.summary || "—") + '</span>' +
            '<span class="off-event-time">' + _offEsc(typeof _offFmtIso === "function" ? _offFmtIso(c.ts) : String(c.ts || "").slice(0, 19)) + '</span>' +
          '</div>'
        ).join("") + '</div>'
      : '<div class="off-chart-empty">窗口内无拓扑变更事件</div>';

    host.innerHTML =
      '<div class="off-kpi-grid off-kpi-grid--5">' +
        '<div class="off-kpi-card"><span>冻结逻辑集群</span><b>' + _offEsc(clusters.length) + '</b></div>' +
        '<div class="off-kpi-card"><span>合规推理实例</span><b>' + _offEsc(instances.length) + '</b></div>' +
        '<div class="off-kpi-card"><span>跨节点连接边</span><b>' + _offEsc(edges.length) + '</b></div>' +
        '<div class="off-kpi-card"><span>已过滤虚假实例</span><b>' + _offEsc(prunedInst) + '</b></div>' +
        '<div class="off-kpi-card"><span>已剪枝噪音容器</span><b>' + _offEsc(prunedCtr) + '</b></div>' +
      '</div>' +
      diagramHtml +
      '<details class="off-panel-card off-topo-fold"' + (clusters.length <= 4 ? ' open' : '') + '>' +
        '<summary class="off-panel-card-head"><h4>逻辑集群分布</h4><span class="off-panel-meta">' + clusters.length + ' 个集群</span></summary>' +
        clusterHtml +
      '</details>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>合规推理实例</h4><span class="off-panel-meta">已剔除虚假监听 · 点击节点跳转详情</span></div>' +
        '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:15%" /><col style="width:13%" /><col style="width:10%" /><col style="width:10%" /><col style="width:14%" /><col style="width:24%" /><col style="width:14%" /></colgroup><thead><tr><th><span class="off-th-tip" title="宿主机算力节点 ID，点击可跳转至节点详情">节点</span></th><th><span class="off-th-tip" title="节点管理或内网 IP（脱敏模式下已匿名化）">IP</span></th><th><span class="off-th-tip" title="推理框架引擎类型（vLLM / SGLang 等）">引擎</span></th><th><span class="off-th-tip" title="实例在 PD/DP 拓扑中的角色">角色</span></th><th><span class="off-th-tip" title="物理卡槽位与并行度（TP / PP / DP / EP）">卡槽 · 并行</span></th><th><span class="off-th-tip" title="该实例加载的推理模型名称">模型</span></th><th><span class="off-th-tip" title="实例对外暴露的推理服务监听端口">端口</span></th></tr></thead><tbody>' +
        (instRows || '<tr><td colspan="7"><div class="off-chart-empty">无合规实例</div></td></tr>') + '</tbody></table></div>' +
      '</div>' +
      '<details class="off-panel-card off-topo-fold"' + (edges.length <= 4 ? ' open' : '') + '>' +
        '<summary class="off-panel-card-head"><h4>跨节点拓扑连接边</h4><span class="off-panel-meta">' + edges.length + ' 条连接</span></summary>' +
        '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:26%" /><col style="width:4%" /><col style="width:26%" /><col style="width:15%" /><col style="width:14%" /><col style="width:15%" /></colgroup><thead><tr><th><span class="off-th-tip" title="跨节点调用或 KV 传输的发起节点">源</span></th><th class="off-col-center"></th><th><span class="off-th-tip" title="跨节点调用或 KV 传输的接收节点">目标</span></th><th><span class="off-th-tip" title="拓扑连接边语义类型（路由转发 / KV 传输等）">类型</span></th><th><span class="off-th-tip" title="底层通信协议（HTTP / RDMA / NCCL 等）">协议</span></th><th class="off-col-center"><span class="off-th-tip" title="拓扑连接边验证状态（verified 已实测验证 / inferred 拓扑推断）">可信度</span></th></tr></thead><tbody>' +
        (edgeRows || '<tr><td colspan="6"><div class="off-chart-empty">无跨节点连接边</div></td></tr>') + '</tbody></table></div>' +
      '</details>' +
      '<details class="off-panel-card off-topo-fold"' + (changes.length <= 4 ? ' open' : '') + '>' +
        '<summary class="off-panel-card-head"><h4>窗口内拓扑变更事件</h4><span class="off-panel-meta">共 ' + changes.length + ' 条</span></summary>' +
        chgHtml +
      '</details>';
    const api = _offTopoSwimlaneApi();
    if (api) api.observeTrunkAlignment(host);
  } catch (err) {
    if (viewSeq !== _offTopoViewSeq) return;
    host.innerHTML = '<div class="offline-preview-error">加载离线集群拓扑失败：' + _offEsc(err.message || err) + '</div>';
  }
}
