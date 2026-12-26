"use strict";
// Isolated read-only offline frozen cluster topology and pruned revision history view.

async function loadOfflineTopologyView() {
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  const host = $("offline-topology-content");
  if (!host) return;
  if (!sid) {
    host.innerHTML = '<div class="offline-empty-state">请先在「离线镜像中心」导入或选择一个快照。</div>';
    return;
  }
  try {
    const [topo, chgResp] = await Promise.all([
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/topology/global"),
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/topology/changes?limit=100")
    ]);
    const clusters = Array.isArray(topo.clusters) ? topo.clusters : [];
    const instances = Array.isArray(topo.instances) ? topo.instances : [];
    const edges = Array.isArray(topo.edges) ? topo.edges : [];
    const changes = Array.isArray(chgResp.events) ? chgResp.events : [];
    const prunedInst = Number(topo.filtered_instance_count || 0);
    const prunedCtr = Number(topo.pruned_noise_container_count || 0);

    const clusterHtml = clusters.length
      ? clusters.map((c) =>
          '<div class="off-topo-cluster"><strong>' + _offEsc(c.cluster_id || "cluster") + '</strong>' +
          '<span>模型：' + _offEsc((c.models || []).join(", ") || "—") + '</span>' +
          '<span>成员实例：' + _offEsc((c.member_instance_ids || []).length) + '</span></div>'
        ).join("")
      : '<div class="muted-note">无聚合集群</div>';

    const instRows = instances.map((i) => {
      const par = i.parallelism || {};
      const parStr = ["tp", "pp", "dp", "ep"].map((k) => {
        const v = par[k + "_size"];
        return v && Number(v) > 1 ? k.toUpperCase() + v : "";
      }).filter(Boolean).join("/") || "TP1";
      return '<tr><td><code>' + _offEsc(i.node_id) + '</code></td><td><code>' + _offEsc(i.host_ip || "—") +
        '</code></td><td>' + _offEsc(i.engine || "") + '</td><td>' + _offEsc(i.role || "") +
        '</td><td>' + _offEsc(parStr) + '</td><td>' + _offEsc((i.models || []).join(", ") || "—") +
        '</td><td><code>' + _offEsc((i.listen_ports || []).join(",")) + '</code></td></tr>';
    }).join("");

    const edgeRows = edges.map((e) =>
      '<tr><td><code>' + _offEsc(e.source_id) + '</code></td><td>→</td><td><code>' + _offEsc(e.target_id) +
      '</code></td><td>' + _offEsc(e.kind || "") + '</td><td>' + _offEsc(e.protocol || "") +
      '</td><td>' + (e.verified ? "已验证" : "推断") + '</td></tr>'
    ).join("");

    const chgHtml = changes.length
      ? '<ul class="off-event-list">' + changes.map((c) =>
          '<li><code>' + _offEsc(String(c.ts || "").slice(0, 19)) + '</code> · <code>' + _offEsc(c.node_id) +
          '</code> · ' + _offEsc(c.change_type || "") + ' · ' + _offEsc(c.summary || "") + '</li>'
        ).join("") + '</ul>'
      : '<div class="muted-note">窗口内无拓扑变更事件</div>';

    host.innerHTML =
      '<div class="off-kv-strip">' +
        '<span>冻结集群 <strong>' + _offEsc(clusters.length) + '</strong></span>' +
        '<span>合规实例 <strong>' + _offEsc(instances.length) + '</strong></span>' +
        '<span>拓扑边 <strong>' + _offEsc(edges.length) + '</strong></span>' +
        '<span>已过滤虚假实例 <strong>' + _offEsc(prunedInst) + '</strong></span>' +
        '<span>已剪枝噪音容器 <strong>' + _offEsc(prunedCtr) + '</strong></span>' +
      '</div>' +
      '<h4>逻辑集群</h4><div class="off-topo-clusters">' + clusterHtml + '</div>' +
      '<h4>合规推理实例（已剔除虚假监听）</h4>' +
      '<table class="data-table"><thead><tr><th>节点</th><th>IP</th><th>引擎</th><th>角色</th><th>并行</th><th>模型</th><th>端口</th></tr></thead><tbody>' +
      (instRows || '<tr><td colspan="7">无合规实例</td></tr>') + '</tbody></table>' +
      '<h4>跨节点拓扑连接边</h4>' +
      '<table class="data-table"><thead><tr><th>源</th><th></th><th>目标</th><th>类型</th><th>协议</th><th>可信度</th></tr></thead><tbody>' +
      (edgeRows || '<tr><td colspan="6">无跨节点连接边</td></tr>') + '</tbody></table>' +
      '<h4>窗口内拓扑变更事件</h4>' + chgHtml;
  } catch (err) {
    host.innerHTML = '<div class="muted-note">加载离线集群拓扑失败：' + _offEsc(err.message || err) + '</div>';
  }
}
