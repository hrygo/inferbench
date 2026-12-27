"use strict";
// Isolated read-only offline frozen cluster topology and pruned revision history view.

let _offTopoViewSeq = 0;

function _ensureOfflineTopologyDelegation(host) {
  if (!host || host.dataset.offTopoWired) return;
  host.dataset.offTopoWired = "1";
  host.addEventListener("click", (ev) => {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;
    if (target.closest("[data-off-goto-center]")) {
      if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
      return;
    }
    const jumpBtn = target.closest("[data-off-jump-node]");
    if (jumpBtn) {
      const nid = jumpBtn.getAttribute("data-off-jump-node") || "";
      if (!nid) return;
      if (typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(nid);
      if (typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab("nodes");
    }
  });
}

function _buildTopologyDiagramSvg(instances, edges) {
  if (!instances.length) return "";
  const nodeMap = new Map();
  instances.forEach((inst) => {
    const nid = String(inst.node_id || "unknown");
    if (!nodeMap.has(nid)) nodeMap.set(nid, { nodeId: nid, ip: inst.host_ip || "", items: [] });
    nodeMap.get(nid).items.push(inst);
  });
  const nodes = Array.from(nodeMap.values());
  const cols = Math.min(4, Math.max(1, nodes.length));
  const cardW = 216;
  const gapX = 28;
  const padX = 20;
  const padY = 20;
  const instH = 44;
  const instGap = 8;
  const headH = 40;
  const rowHeights = [];
  const positions = new Map();
  const nodeBoxes = [];

  nodes.forEach((nd, idx) => {
    const row = Math.floor(idx / cols);
    const h = headH + Math.max(1, nd.items.length) * (instH + instGap) + 10;
    rowHeights[row] = Math.max(rowHeights[row] || 0, h);
  });
  const rowTops = [];
  let curY = padY;
  for (let r = 0; r < rowHeights.length; r++) {
    rowTops[r] = curY;
    curY += rowHeights[r] + 34;
  }
  const svgW = padX * 2 + cols * cardW + (cols - 1) * gapX;
  const svgH = Math.max(150, curY);

  nodes.forEach((nd, idx) => {
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const x = padX + col * (cardW + gapX);
    const y = rowTops[row];
    const h = headH + Math.max(1, nd.items.length) * (instH + instGap) + 10;
    const box = { nodeId: nd.nodeId, ip: nd.ip, x, y, w: cardW, h, items: [] };
    positions.set(nd.nodeId, { x: x + cardW / 2, y: y + h / 2, top: y, bottom: y + h, left: x, right: x + cardW });
    nd.items.forEach((inst, j) => {
      const ix = x + 10;
      const iy = y + headH + j * (instH + instGap);
      const iw = cardW - 20;
      const iid = String(inst.instance_id || inst.id || (nd.nodeId + ":" + j));
      const par = inst.parallelism || {};
      const parStr = ["tp", "pp", "dp", "ep"].map((k) => (par[k + "_size"] > 1 ? k.toUpperCase() + par[k + "_size"] : "")).filter(Boolean).join("/") || "TP1";
      const role = String(inst.role || "unified").toLowerCase();
      const roleTone = role.includes("prefill") ? "var(--accent)" : (role.includes("decode") ? "var(--success-solid)" : "var(--warn-solid)");
      box.items.push({ x: ix, y: iy, w: iw, h: instH, engine: inst.engine || "engine", role: inst.role || "unified", parStr, roleTone });
      positions.set(iid, { x: ix + iw / 2, y: iy + instH / 2, left: ix, right: ix + iw, top: iy, bottom: iy + instH });
    });
    nodeBoxes.push(box);
  });

  const edgePaths = edges.map((e) => {
    const src = positions.get(String(e.source_id || ""));
    const dst = positions.get(String(e.target_id || ""));
    if (!src || !dst || src === dst) return "";
    const dx = dst.x - src.x;
    const dy = dst.y - src.y;
    const cx1 = src.x + dx * 0.35;
    const cy1 = src.y + (Math.abs(dy) < 10 ? -24 : dy * 0.15);
    const cx2 = dst.x - dx * 0.35;
    const cy2 = dst.y + (Math.abs(dy) < 10 ? -24 : -dy * 0.15);
    const dash = e.verified ? "" : ' stroke-dasharray="5,4"';
    const stroke = e.verified ? "var(--accent)" : "var(--ink-tertiary)";
    return '<path d="M' + src.x.toFixed(1) + ',' + src.y.toFixed(1) + ' C' + cx1.toFixed(1) + ',' + cy1.toFixed(1) + ' ' + cx2.toFixed(1) + ',' + cy2.toFixed(1) + ' ' + dst.x.toFixed(1) + ',' + dst.y.toFixed(1) +
      '" fill="none" stroke="' + stroke + '" stroke-width="1.8" stroke-opacity="0.72"' + dash + ' marker-end="url(#off-topo-arrow)" />';
  }).join("");

  const nodesSvg = nodeBoxes.map((b) => {
    const instSvg = b.items.map((it) =>
      '<g class="off-topo-inst">' +
        '<rect x="' + it.x + '" y="' + it.y + '" width="' + it.w + '" height="' + it.h + '" rx="7" class="off-topo-inst-bg" />' +
        '<rect x="' + it.x + '" y="' + it.y + '" width="4" height="' + it.h + '" rx="2" fill="' + it.roleTone + '" />' +
        '<text x="' + (it.x + 12) + '" y="' + (it.y + 17) + '" class="off-topo-inst-title">' + _offEsc(it.engine) + ' · ' + _offEsc(it.parStr) + '</text>' +
        '<text x="' + (it.x + 12) + '" y="' + (it.y + 33) + '" class="off-topo-inst-sub">' + _offEsc(it.role) + '</text>' +
      '</g>'
    ).join("");
    return '<g class="off-topo-node-group" data-off-jump-node="' + _offEsc(b.nodeId) + '" role="button" tabindex="0">' +
      '<rect x="' + b.x + '" y="' + b.y + '" width="' + b.w + '" height="' + b.h + '" rx="10" class="off-topo-node-bg" />' +
      '<text x="' + (b.x + 12) + '" y="' + (b.y + 19) + '" class="off-topo-node-title">' + _offEsc(b.nodeId) + '</text>' +
      '<text x="' + (b.x + 12) + '" y="' + (b.y + 33) + '" class="off-topo-node-ip">' + _offEsc(b.ip || "—") + '</text>' +
      instSvg +
    '</g>';
  }).join("");

  return '<div class="off-topo-canvas-wrap">' +
    '<div class="off-topo-legend">' +
      '<span><i style="background:var(--accent)"></i>Prefill / 主路径</span>' +
      '<span><i style="background:var(--success-solid)"></i>Decode</span>' +
      '<span><i style="background:var(--warn-solid)"></i>Unified / Router</span>' +
      '<span class="off-topo-legend-hint">点击任意节点卡片可跳转节点详情</span>' +
    '</div>' +
    '<svg viewBox="0 0 ' + svgW + ' ' + svgH + '" class="off-topo-svg" role="img" aria-label="离线集群冻结拓扑图">' +
      '<defs><marker id="off-topo-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">' +
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" /></marker></defs>' +
      edgePaths +
      nodesSvg +
    '</svg>' +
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
    const [topo, chgResp] = await Promise.all([
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/topology/global"),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/topology/changes?limit=100")
    ]);
    if (viewSeq !== _offTopoViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const clusters = Array.isArray(topo.clusters) ? topo.clusters : [];
    const instances = Array.isArray(topo.instances) ? topo.instances : [];
    const edges = Array.isArray(topo.edges) ? topo.edges : [];
    const changes = Array.isArray(chgResp.events) ? chgResp.events : (Array.isArray(chgResp.changes) ? chgResp.changes : []);
    const prunedInst = Number(topo.filtered_instance_count || 0);
    const prunedCtr = Number(topo.pruned_noise_container_count || 0);

    const diagramHtml = instances.length
      ? '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>冻结拓扑视图</h4><span class="off-panel-meta">' + instances.length + ' 实例 · ' + edges.length + ' 连接边</span></div>' +
          _buildTopologyDiagramSvg(instances, edges) +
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
      return '<tr>' +
        '<td><button class="off-link-btn" type="button" data-off-jump-node="' + _offEsc(i.node_id) + '">' + _offEsc(i.node_id) + '</button></td>' +
        '<td><span class="off-mono-text">' + _offEsc(i.host_ip || "—") + '</span></td>' +
        '<td>' + _offEsc(i.engine || "—") + '</td>' +
        '<td><span class="off-status-pill off-status-pill--neutral">' + _offEsc(i.role || "unified") + '</span></td>' +
        '<td><span class="off-code-chip">' + _offEsc(parStr) + '</span></td>' +
        '<td>' + _offEsc((i.models || []).join(", ") || "—") + '</td>' +
        '<td><span class="off-mono-text">' + _offEsc(ports) + '</span></td>' +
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
        '<div class="ledger-table-wrap"><table class="ledger-table"><thead><tr><th>节点</th><th>IP</th><th>引擎</th><th>角色</th><th>并行策略</th><th>模型</th><th>监听端口</th></tr></thead><tbody>' +
        (instRows || '<tr><td colspan="7"><div class="off-chart-empty">无合规实例</div></td></tr>') + '</tbody></table></div>' +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>跨节点拓扑连接边</h4><span class="off-panel-meta">' + edges.length + ' 条连接</span></div>' +
        '<div class="ledger-table-wrap"><table class="ledger-table"><thead><tr><th>源节点</th><th></th><th>目标节点</th><th>类型</th><th>协议</th><th>可信度</th></tr></thead><tbody>' +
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
