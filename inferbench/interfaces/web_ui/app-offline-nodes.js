"use strict";
// Isolated read-only offline compute node & long-term telemetry view (snapshot-anchored timeline).

let _offNodeActiveId = "";
let _offNodeWindow = "all";
let _offNodeGran = "auto";

function setOfflineActiveNodeId(nodeId) {
  _offNodeActiveId = String(nodeId || "");
}

async function loadOfflineNodesView() {
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  if (state.offline && state.offline.pendingNodeId) {
    _offNodeActiveId = String(state.offline.pendingNodeId);
    state.offline.pendingNodeId = "";
  }
  const listEl = $("offline-nodes-table-body");
  const detailEl = $("offline-node-detail");
  if (!sid) {
    if (listEl) listEl.innerHTML = '<tr><td colspan="6">请先在「离线镜像中心」导入或选择一个快照。</td></tr>';
    if (detailEl) detailEl.innerHTML = "";
    return;
  }
  try {
    const resp = await fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/nodes");
    const nodes = Array.isArray(resp.nodes) ? resp.nodes : [];
    if (!nodes.length) {
      if (listEl) listEl.innerHTML = '<tr><td colspan="6">该快照不包含节点记录。</td></tr>';
      return;
    }
    if (!_offNodeActiveId || !nodes.some((n) => n.node_id === _offNodeActiveId)) {
      _offNodeActiveId = String(nodes[0].node_id);
    }
    if (listEl) {
      listEl.innerHTML = nodes.map((n) => {
        const active = n.node_id === _offNodeActiveId;
        const hbm = n.runtime_summary && n.runtime_summary.hbm_peak_pct !== undefined ? n.runtime_summary.hbm_peak_pct + "%" : "—";
        const util = n.runtime_summary && n.runtime_summary.card_util_avg_pct !== undefined ? n.runtime_summary.card_util_avg_pct + "%" : "—";
        return '<tr class="' + (active ? "is-selected" : "") + '" data-off-node-row="' + _offEsc(n.node_id) + '">' +
          '<td><code>' + _offEsc(n.node_id) + '</code></td>' +
          '<td><code>' + _offEsc(n.host_ip || "—") + '</code></td>' +
          '<td>' + _offEsc(n.vendor || "") + ' · ' + _offEsc(n.card_count || 0) + '卡</td>' +
          '<td>' + _offEsc(hbm) + '</td>' +
          '<td>' + _offEsc(util) + '</td>' +
          '<td>' + _offEsc(n.status || "") + '</td></tr>';
      }).join("");
    }
    await loadOfflineNodeDetail(sid, _offNodeActiveId);
  } catch (err) {
    if (detailEl) detailEl.innerHTML = '<div class="muted-note">加载离线节点失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadOfflineNodeDetail(sid, nodeId, customRange) {
  const detailEl = $("offline-node-detail");
  if (!detailEl || !sid || !nodeId) return;
  const params = new URLSearchParams({ window: _offNodeWindow, granularity: _offNodeGran, limit: "360" });
  if (customRange && customRange.since && customRange.until) {
    params.set("since_ts_ns", String(customRange.since));
    params.set("until_ts_ns", String(customRange.until));
    params.set("granularity", "raw");
  }
  try {
    const [obs, tel, evResp] = await Promise.all([
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/nodes/" + encodeURIComponent(nodeId) + "/observability"),
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/nodes/" + encodeURIComponent(nodeId) + "/telemetry?" + params.toString()),
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/events?node_id=" + encodeURIComponent(nodeId) + "&limit=50")
    ]);
    const rt = obs.runtime || {};
    const sample = rt.sample || {};
    const cards = Array.isArray(sample.cards) ? sample.cards : [];
    const windows = Array.isArray(obs.highlight_windows) ? obs.highlight_windows : [];
    const points = Array.isArray(tel.points) ? tel.points : [];
    const isRaw = tel.granularity === "raw";
    const chartHtml = renderOfflineSvgChart(
      points,
      [
        { key: isRaw ? "hbm_peak_pct" : "hbm_peak_pct_max", label: "HBM 峰值%", color: "#f59e0b" },
        { key: isRaw ? "card_util_avg_pct" : "card_util_avg_pct_avg", label: "卡利用率%", color: "#3b82f6" },
        { key: isRaw ? "engine_kv_cache_usage_pct" : "engine_kv_cache_usage_pct_max", label: "KV Cache%", color: "#10b981" }
      ],
      isRaw ? "ts_ns" : "bucket_ts_ns"
    );
    const cardHtml = cards.length
      ? '<div class="off-card-grid">' + cards.map((c) =>
          '<div class="off-hw-card"><strong>Card ' + _offEsc(c.card_index) + '</strong>' +
          '<span>HBM ' + _offEsc(c.hbm_pct === null ? "—" : c.hbm_pct + "%") + '</span>' +
          '<span>Util ' + _offEsc(c.util_pct === null ? "—" : c.util_pct + "%") + '</span>' +
          '<span>' + _offEsc(c.temp_c === null ? "—" : c.temp_c + "°C") + '</span></div>'
        ).join("") + '</div>'
      : '<div class="muted-note">无末态单卡矩阵</div>';
    const winChips = windows.length
      ? '<div class="off-chip-bar">' + windows.map((w) =>
          '<button class="btn btn--ghost btn--small" type="button" data-off-zoom-s="' + _offEsc(w.start_ts_ns) +
          '" data-off-zoom-e="' + _offEsc(w.end_ts_ns) + '">' + _offEsc((w.reasons || []).join(",")) + ' · ' +
          _offEsc(_offFmtNs(w.start_ts_ns).slice(5, 16)) + '</button>'
        ).join("") + '</div>'
      : '<div class="muted-note">无高亮异常窗口</div>';
    const events = Array.isArray(evResp.events) ? evResp.events : [];
    const evHtml = events.length
      ? '<ul class="off-event-list">' + events.slice(0, 15).map((e) =>
          '<li><span class="offline-badge">' + _offEsc(e.severity || "info") + '</span> ' +
          _offEsc(_offFmtNs(e.ts_ns)) + ' · ' + _offEsc(e.title || e.event_type || "") + '</li>'
        ).join("") + '</ul>'
      : '<div class="muted-note">无告警事件</div>';
    detailEl.innerHTML =
      '<div class="off-detail-head"><h3>节点 <code>' + _offEsc(nodeId) + '</code>（当前粒度：<code>' + _offEsc(tel.granularity) + '</code> · ' + _offEsc(tel.total_points || 0) + ' 点）</h3>' +
        '<div class="filter-bar filter-bar--compact">' +
          ["all", "30d", "7d", "24h"].map((w) => '<button type="button" data-off-node-win="' + w + '" aria-pressed="' + (w === _offNodeWindow ? "true" : "false") + '">' + (w === "all" ? "全快照" : w) + '</button>').join("") +
        '</div>' +
      '</div>' +
      '<h4>长期运行指标（锚定快照结束时刻）</h4>' + chartHtml +
      '<h4>高价值异常切片（点击缩放至 5s raw 明细）</h4>' + winChips +
      '<h4>末态单卡矩阵</h4>' + cardHtml +
      '<h4>离线告警事件</h4>' + evHtml;
  } catch (err) {
    detailEl.innerHTML = '<div class="muted-note">加载节点详情失败：' + _offEsc(err.message || err) + '</div>';
  }
}

function wireOfflineNodesUi() {
  const tbody = $("offline-nodes-table-body");
  if (tbody) {
    tbody.addEventListener("click", (ev) => {
      const tr = ev.target instanceof Element ? ev.target.closest("[data-off-node-row]") : null;
      if (!tr) return;
      _offNodeActiveId = tr.getAttribute("data-off-node-row") || "";
      void loadOfflineNodesView();
    });
  }
  const detail = $("offline-node-detail");
  if (detail) {
    detail.addEventListener("click", (ev) => {
      const t = ev.target instanceof Element ? ev.target : null;
      if (!t) return;
      const wBtn = t.closest("[data-off-node-win]");
      if (wBtn) {
        _offNodeWindow = wBtn.getAttribute("data-off-node-win") || "all";
        _offNodeGran = "auto";
        void loadOfflineNodeDetail(state.offline.activeSnapshotId, _offNodeActiveId);
        return;
      }
      const zBtn = t.closest("[data-off-zoom-s]");
      if (zBtn) {
        void loadOfflineNodeDetail(state.offline.activeSnapshotId, _offNodeActiveId, {
          since: zBtn.getAttribute("data-off-zoom-s"),
          until: zBtn.getAttribute("data-off-zoom-e")
        });
      }
    });
  }
}
