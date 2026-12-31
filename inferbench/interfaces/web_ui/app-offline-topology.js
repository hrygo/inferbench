"use strict";
// Isolated read-only offline frozen cluster topology and pruned revision history view.

let _offTopoViewSeq = 0;
let _offTopoSvgSeq = 0;

function _offTopoTrunc(str, maxLen) {
  const s = String(str === undefined || str === null ? "" : str);
  return s.length > maxLen ? s.slice(0, Math.max(1, maxLen - 1)) + "…" : s;
}

function _offTopoBoxAnchor(fromBox, toBox) {
  const dx = toBox.x - fromBox.x;
  const dy = toBox.y - fromBox.y;
  const hw = (fromBox.right - fromBox.left) / 2;
  const hh = (fromBox.bottom - fromBox.top) / 2;
  if (Math.abs(dx) < 1e-6 && Math.abs(dy) < 1e-6) return { x: fromBox.x, y: fromBox.y };
  const scaleX = Math.abs(dx) > 1e-6 ? hw / Math.abs(dx) : Infinity;
  const scaleY = Math.abs(dy) > 1e-6 ? hh / Math.abs(dy) : Infinity;
  const t = Math.min(1, scaleX, scaleY);
  return { x: fromBox.x + dx * t, y: fromBox.y + dy * t };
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

function _buildTopologyDiagramSvg(instances, edges, nodeById) {
  if (!instances.length) return "";
  const nodeMap = new Map();
  instances.forEach((inst) => {
    const nid = String(inst.node_id || "unknown");
    if (!nodeMap.has(nid)) nodeMap.set(nid, { nodeId: nid, ip: inst.host_ip || "", items: [] });
    nodeMap.get(nid).items.push(inst);
  });
  const nodes = Array.from(nodeMap.values());
  const cols = Math.min(4, Math.max(1, nodes.length));
  const cardW = 196;
  const gapX = 20;
  const padX = 12;
  const padY = 12;
  const instH = 36;
  const instGap = 6;
  const headH = 34;
  const rowHeights = [];
  const positions = new Map();
  const nodeBoxes = [];

  nodes.forEach((nd, idx) => {
    const row = Math.floor(idx / cols);
    const h = headH + Math.max(1, nd.items.length) * (instH + instGap) + 6;
    rowHeights[row] = Math.max(rowHeights[row] || 0, h);
  });
  const rowTops = [];
  let curY = padY;
  for (let r = 0; r < rowHeights.length; r++) {
    rowTops[r] = curY;
    curY += rowHeights[r] + 22;
  }
  const svgW = padX * 2 + cols * cardW + (cols - 1) * gapX;
  const svgH = Math.max(96, curY - 22 + padY);

  nodes.forEach((nd, idx) => {
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const x = padX + col * (cardW + gapX);
    const y = rowTops[row];
    const h = headH + Math.max(1, nd.items.length) * (instH + instGap) + 6;
    const box = { nodeId: nd.nodeId, ip: nd.ip, x, y, w: cardW, h, items: [] };
    positions.set(nd.nodeId, { x: x + cardW / 2, y: y + h / 2, top: y, bottom: y + h, left: x, right: x + cardW });
    nd.items.forEach((inst, j) => {
      const ix = x + 8;
      const iy = y + headH + j * (instH + instGap);
      const iw = cardW - 16;
      const iid = String(inst.instance_id || inst.id || (nd.nodeId + ":" + j));
      const par = inst.parallelism || {};
      const parStr = ["tp", "pp", "dp", "ep"].map((k) => (par[k + "_size"] > 1 ? k.toUpperCase() + par[k + "_size"] : "")).filter(Boolean).join("/") || "TP1";
      const role = String(inst.role || "unified").toLowerCase();
      const roleTone = role.includes("prefill") ? "var(--accent)" : (role.includes("decode") ? "var(--success-solid)" : "var(--indigo)");
      box.items.push({ x: ix, y: iy, w: iw, h: instH, engine: inst.engine || "engine", role: inst.role || "unified", parStr, roleTone });
      positions.set(iid, { x: ix + iw / 2, y: iy + instH / 2, left: ix, right: ix + iw, top: iy, bottom: iy + instH });
    });
    nodeBoxes.push(box);
  });

  const seq = ++_offTopoSvgSeq;
  const markerVerifiedId = "off-topo-arrow-v-" + seq;
  const markerInferredId = "off-topo-arrow-i-" + seq;

  const edgePaths = edges.map((e) => {
    const src = positions.get(String(e.source_id || ""));
    const dst = positions.get(String(e.target_id || ""));
    if (!src || !dst || src === dst) return "";
    const p1 = _offTopoBoxAnchor(src, dst);
    const p2 = _offTopoBoxAnchor(dst, src);
    const dx = p2.x - p1.x;
    const dy = p2.y - p1.y;
    const cx1 = p1.x + dx * 0.35;
    const cy1 = p1.y + (Math.abs(dy) < 12 ? -20 : dy * 0.15);
    const cx2 = p2.x - dx * 0.35;
    const cy2 = p2.y + (Math.abs(dy) < 12 ? -20 : -dy * 0.15);
    const isVerified = Boolean(e.verified);
    const dash = isVerified ? "" : ' stroke-dasharray="5,4"';
    const stroke = isVerified ? "var(--accent)" : "var(--ink-tertiary)";
    const markerId = isVerified ? markerVerifiedId : markerInferredId;
    return '<path class="off-topo-edge" d="M' + p1.x.toFixed(1) + ',' + p1.y.toFixed(1) + ' C' + cx1.toFixed(1) + ',' + cy1.toFixed(1) + ' ' + cx2.toFixed(1) + ',' + cy2.toFixed(1) + ' ' + p2.x.toFixed(1) + ',' + p2.y.toFixed(1) +
      '" fill="none" stroke="' + stroke + '" stroke-width="1.6" stroke-opacity="0.78"' + dash + ' marker-end="url(#' + markerId + ')" />';
  }).join("");

  const nodesSvg = nodeBoxes.map((b) => {
    const instSvg = b.items.map((it) => {
      const fullTitle = it.engine + " · " + it.parStr;
      return '<g class="off-topo-inst">' +
        '<rect x="' + it.x + '" y="' + it.y + '" width="' + it.w + '" height="' + it.h + '" rx="6" class="off-topo-inst-bg" />' +
        '<rect x="' + it.x + '" y="' + it.y + '" width="3" height="' + it.h + '" rx="1.5" fill="' + it.roleTone + '" />' +
        '<text x="' + (it.x + 10) + '" y="' + (it.y + 14) + '" class="off-topo-inst-title"><title>' + _offEsc(fullTitle) + '</title>' + _offEsc(_offTopoTrunc(fullTitle, 24)) + '</text>' +
        '<text x="' + (it.x + 10) + '" y="' + (it.y + 28) + '" class="off-topo-inst-sub"><title>' + _offEsc(it.role) + '</title>' + _offEsc(_offTopoTrunc(it.role, 26)) + '</text>' +
      '</g>';
    }).join("");
    const nh = _offTopoNodeHealth(nodeById && nodeById.get ? nodeById.get(b.nodeId) : null);
    const hCls = nh.level === "danger" ? " is-health-danger" : (nh.level === "warn" ? " is-health-warn" : (nh.level === "ok" ? " is-health-ok" : ""));
    const dotFill = nh.level === "danger" ? "var(--danger-solid)" : (nh.level === "warn" ? "var(--warn-solid)" : (nh.level === "ok" ? "var(--success-solid)" : "var(--ink-tertiary)"));
    const tagTxt = nh.label ? ('<text x="' + (b.x + b.w - 20) + '" y="' + (b.y + 15) + '" text-anchor="end" class="off-topo-node-ip" fill="' + (nh.level === "danger" ? "var(--danger)" : (nh.level === "warn" ? "var(--warn)" : "var(--ink-tertiary)")) + '">' + _offEsc(nh.label) + '</text>') : "";
    return '<g class="off-topo-node-group" data-off-jump-node="' + _offEsc(b.nodeId) + '" role="button" tabindex="0" aria-label="查看节点 ' + _offEsc(b.nodeId) + '">' +
      '<rect x="' + b.x + '" y="' + b.y + '" width="' + b.w + '" height="' + b.h + '" rx="8" class="off-topo-node-bg' + hCls + '" />' +
      '<circle cx="' + (b.x + b.w - 11) + '" cy="' + (b.y + 12) + '" r="3.5" fill="' + dotFill + '" />' +
      tagTxt +
      '<text x="' + (b.x + 10) + '" y="' + (b.y + 15) + '" class="off-topo-node-title"><title>' + _offEsc(b.nodeId) + '</title>' + _offEsc(_offTopoTrunc(b.nodeId, nh.label ? 15 : 22)) + '</text>' +
      '<text x="' + (b.x + 10) + '" y="' + (b.y + 27) + '" class="off-topo-node-ip"><title>' + _offEsc(b.ip || "—") + '</title>' + _offEsc(_offTopoTrunc(b.ip || "—", 28)) + '</text>' +
      instSvg +
    '</g>';
  }).join("");

  return '<div class="off-topo-canvas-wrap">' +
    '<div class="off-topo-legend">' +
      '<span><i style="background:var(--accent)"></i>Prefill / 主路径</span>' +
      '<span><i style="background:var(--success-solid)"></i>Decode</span>' +
      '<span><i style="background:var(--indigo)"></i>Unified / Router</span>' +
      '<span><i style="background:var(--success-solid);border-radius:50%"></i>健康</span>' +
      '<span><i style="background:var(--warn-solid);border-radius:50%"></i>预警</span>' +
      '<span><i style="background:var(--danger-solid);border-radius:50%"></i>告警</span>' +
      '<span class="off-topo-legend-hint">点击或回车选中节点卡片可跳转节点详情</span>' +
    '</div>' +
    '<div class="off-topo-stage">' +
      '<svg width="' + svgW + '" height="' + svgH + '" viewBox="0 0 ' + svgW + ' ' + svgH + '" class="off-topo-svg" role="img" aria-label="离线集群冻结拓扑图">' +
        '<defs>' +
          '<marker id="' + markerVerifiedId + '" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">' +
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" /></marker>' +
          '<marker id="' + markerInferredId + '" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">' +
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="var(--ink-tertiary)" /></marker>' +
        '</defs>' +
        nodesSvg +
        edgePaths +
      '</svg>' +
    '</div>' +
  '</div>';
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
          _buildTopologyDiagramSvg(instances, edges, nodeById) +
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
      const par = i.parallelism || {};
      const parStr = ["tp", "pp", "dp", "ep"].map((k) => {
        const v = par[k + "_size"];
        return v && Number(v) > 1 ? k.toUpperCase() + v : "";
      }).filter(Boolean).join("/") || "TP1";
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
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>逻辑集群分布</h4><span class="off-panel-meta">' + clusters.length + ' 个集群</span></div>' +
        clusterHtml +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>合规推理实例</h4><span class="off-panel-meta">已剔除虚假监听 · 点击节点跳转详情</span></div>' +
        '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:15%" /><col style="width:13%" /><col style="width:10%" /><col style="width:10%" /><col style="width:10%" /><col style="width:28%" /><col style="width:14%" /></colgroup><thead><tr><th><span class="off-th-tip" title="宿主机算力节点 ID，点击可跳转至节点详情">节点</span></th><th><span class="off-th-tip" title="节点管理或内网 IP（脱敏模式下已匿名化）">IP</span></th><th><span class="off-th-tip" title="推理框架引擎类型（vLLM / SGLang 等）">引擎</span></th><th><span class="off-th-tip" title="实例在 PD/DP 拓扑中的角色">角色</span></th><th><span class="off-th-tip" title="张量/流水线/数据并行度（TP / PP / DP）">并行</span></th><th><span class="off-th-tip" title="该实例加载的推理模型名称">模型</span></th><th><span class="off-th-tip" title="实例对外暴露的推理服务监听端口">端口</span></th></tr></thead><tbody>' +
        (instRows || '<tr><td colspan="7"><div class="off-chart-empty">无合规实例</div></td></tr>') + '</tbody></table></div>' +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>跨节点拓扑连接边</h4><span class="off-panel-meta">' + edges.length + ' 条连接</span></div>' +
        '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:26%" /><col style="width:4%" /><col style="width:26%" /><col style="width:15%" /><col style="width:14%" /><col style="width:15%" /></colgroup><thead><tr><th><span class="off-th-tip" title="跨节点调用或 KV 传输的发起节点">源</span></th><th class="off-col-center"></th><th><span class="off-th-tip" title="跨节点调用或 KV 传输的接收节点">目标</span></th><th><span class="off-th-tip" title="拓扑连接边语义类型（路由转发 / KV 传输等）">类型</span></th><th><span class="off-th-tip" title="底层通信协议（HTTP / RDMA / NCCL 等）">协议</span></th><th class="off-col-center"><span class="off-th-tip" title="拓扑连接边验证状态（verified 已实测验证 / inferred 拓扑推断）">可信度</span></th></tr></thead><tbody>' +
        (edgeRows || '<tr><td colspan="6"><div class="off-chart-empty">无跨节点连接边</div></td></tr>') + '</tbody></table></div>' +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>窗口内拓扑变更事件</h4><span class="off-panel-meta">共 ' + changes.length + ' 条</span></div>' +
        chgHtml +
      '</div>';
  } catch (err) {
    if (viewSeq !== _offTopoViewSeq) return;
    host.innerHTML = '<div class="offline-preview-error">加载离线集群拓扑失败：' + _offEsc(err.message || err) + '</div>';
  }
}
