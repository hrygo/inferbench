"use strict";
// Isolated read-only offline compute node & long-term telemetry view (snapshot-anchored timeline).

let _offNodeActiveId = "";
let _offNodeWindow = "all";
let _offNodeGran = "auto";
let _offNodeZoomRange = null;
let _offNodeDetailSeq = 0;
let _offNodesViewSeq = 0;

function setOfflineActiveNodeId(nodeId) {
  _offNodeActiveId = String(nodeId || "");
}

function _selectOfflineNodeRowDom(nodeId) {
  const listEl = $("offline-nodes-table-body");
  if (!listEl) return;
  listEl.querySelectorAll("tr[data-off-node-row]").forEach((tr) => {
    const active = tr.getAttribute("data-off-node-row") === nodeId;
    tr.classList.toggle("is-selected", active);
    tr.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function _resolveOfflineNodeRowMetrics(n) {
  const rt = n && n.runtime_summary && typeof n.runtime_summary === "object" ? n.runtime_summary : {};
  const cards = Array.isArray(n && n.cards) ? n.cards : (rt.sample && Array.isArray(rt.sample.cards) ? rt.sample.cards : []);
  let hbm = rt.hbm_peak_pct !== undefined ? rt.hbm_peak_pct : (rt.hbm_pct !== undefined ? rt.hbm_pct : n && n.hbm_peak_pct);
  let util = rt.card_util_avg_pct !== undefined ? rt.card_util_avg_pct : (rt.util_avg_pct !== undefined ? rt.util_avg_pct : n && n.card_util_avg_pct);
  if ((hbm === undefined || hbm === null) && cards.length) {
    const hv = cards.map((c) => _offNum(c && c.hbm_pct)).filter(Number.isFinite);
    if (hv.length) hbm = Math.max.apply(null, hv);
  }
  if ((util === undefined || util === null) && cards.length) {
    const uv = cards.map((c) => _offNum(c && c.util_pct)).filter(Number.isFinite);
    if (uv.length) util = uv.reduce((a, b) => a + b, 0) / uv.length;
  }
  return { hbm, util };
}

function _offTempPill(tempC) {
  const n = _offNum(tempC);
  if (!Number.isFinite(n)) return '<span class="off-temp-pill is-neutral">—</span>';
  const tone = n >= 88 ? "is-danger" : (n >= 80 ? "is-warn" : "is-ok");
  return '<span class="off-temp-pill ' + tone + '">' + Math.round(n) + '°C</span>';
}

async function loadOfflineNodesView() {
  const viewSeq = ++_offNodesViewSeq;
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  if (viewSeq !== _offNodesViewSeq) return;
  if (state.offline && state.offline.pendingNodeId) {
    _offNodeActiveId = String(state.offline.pendingNodeId);
    state.offline.pendingNodeId = "";
  }
  const listEl = $("offline-nodes-table-body");
  const detailEl = $("offline-node-detail");
  if (!sid) {
    if (listEl) {
      listEl.innerHTML = '<tr><td colspan="6"><div class="offline-empty-state"><span>请先在「导入镜像」上传或选择一个快照。</span>' +
        '<button class="btn btn--secondary btn--small" type="button" data-off-goto-center="1">前往导入镜像</button></div></td></tr>';
    }
    if (detailEl) detailEl.innerHTML = "";
    return;
  }
  try {
    const resp = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/nodes");
    if (viewSeq !== _offNodesViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const nodes = Array.isArray(resp.nodes) ? resp.nodes : [];
    if (!nodes.length) {
      if (listEl) listEl.innerHTML = '<tr><td colspan="6"><div class="offline-empty-state">该快照不包含节点记录。</div></td></tr>';
      if (detailEl) detailEl.innerHTML = "";
      return;
    }
    if (!_offNodeActiveId || !nodes.some((n) => n.node_id === _offNodeActiveId)) {
      _offNodeActiveId = String(nodes[0].node_id);
    }
    if (listEl) {
      listEl.innerHTML = nodes.map((n) => {
        const active = n.node_id === _offNodeActiveId;
        const { hbm, util } = _resolveOfflineNodeRowMetrics(n);
        return '<tr tabindex="0" aria-selected="' + (active ? "true" : "false") + '" class="' + (active ? "is-selected" : "") + '" data-off-node-row="' + _offEsc(n.node_id) + '">' +
          '<td><span class="off-code-chip" title="' + _offEsc(n.node_id) + '">' + _offEsc(n.node_id) + '</span></td>' +
          '<td><span class="off-mono-text off-cell-nowrap" title="' + _offEsc(n.host_ip || "—") + '">' + _offEsc(n.host_ip || "—") + '</span></td>' +
          '<td><span class="off-cell-wrap">' + _offEsc(n.vendor || "—") + ' · <b>' + _offEsc(n.card_count || 0) + '</b> 卡</span></td>' +
          '<td>' + _offPercentBar(hbm) + '</td>' +
          '<td>' + _offPercentBar(util) + '</td>' +
          '<td>' + _offStatusPill(n.status || "unknown") + '</td></tr>';
      }).join("");
    }
    _offNodeZoomRange = null;
    await loadOfflineNodeDetail(sid, _offNodeActiveId);
  } catch (err) {
    if (viewSeq !== _offNodesViewSeq) return;
    if (detailEl) detailEl.innerHTML = '<div class="offline-preview-error">加载离线节点失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadOfflineNodeDetail(sid, nodeId, customRange) {
  const detailEl = $("offline-node-detail");
  if (!detailEl || !sid || !nodeId) return;
  const reqSeq = ++_offNodeDetailSeq;
  const isZoomed = Boolean(customRange && customRange.since && customRange.until);
  _offNodeZoomRange = isZoomed ? customRange : null;
  const params = new URLSearchParams({ window: _offNodeWindow, granularity: _offNodeGran, limit: "360" });
  if (isZoomed) {
    params.set("since_ts_ns", String(customRange.since));
    params.set("until_ts_ns", String(customRange.until));
    params.set("granularity", "raw");
  }
  try {
    const [obs, tel, evResp] = await Promise.all([
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/nodes/" + encodeURIComponent(nodeId) + "/observability"),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/nodes/" + encodeURIComponent(nodeId) + "/telemetry?" + params.toString()),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/events?node_id=" + encodeURIComponent(nodeId) + "&limit=50")
    ]);
    if (reqSeq !== _offNodeDetailSeq) return;
    const rt = obs.runtime || {};
    const sample = rt.sample || {};
    const cards = Array.isArray(sample.cards) ? sample.cards : [];
    const windows = Array.isArray(obs.highlight_windows) ? obs.highlight_windows : [];
    const points = Array.isArray(tel.points) ? tel.points : [];
    const events = Array.isArray(evResp.events) ? evResp.events : [];
    const isRaw = tel.granularity === "raw";

    const hbmVals = cards.map((c) => _offNum(c && c.hbm_pct)).filter((v) => Number.isFinite(v));
    const utilVals = cards.map((c) => _offNum(c && c.util_pct)).filter((v) => Number.isFinite(v));
    const hbmPeakNum = hbmVals.length ? Math.max.apply(null, hbmVals) : null;
    const hbmPeak = hbmPeakNum !== null ? hbmPeakNum.toFixed(1) + "%" : "—";
    const utilAvg = utilVals.length ? (utilVals.reduce((a, b) => a + b, 0) / utilVals.length).toFixed(1) + "%" : "—";
    const kvKey = isRaw ? "engine_kv_cache_usage_pct" : "engine_kv_cache_usage_pct_max";
    const kvVals = points.map((p) => _offNum(p && p[kvKey])).filter((v) => Number.isFinite(v));
    const kvPeakNum = kvVals.length ? Math.max.apply(null, kvVals) : null;
    const kvPeak = kvPeakNum !== null ? kvPeakNum.toFixed(1) + "%" : "—";
    const kpiCls = (t) => (t === "danger" ? " is-danger" : (t === "warn" ? " is-warn" : ""));
    const valCls = (t) => (t === "danger" ? "is-danger-val" : (t === "warn" ? "is-warn-val" : (t === "ok" ? "is-ok-val" : "")));
    const hbmT = typeof _offKpiTone === "function" ? _offKpiTone("hbm", hbmPeakNum) : "neutral";
    const kvT = typeof _offKpiTone === "function" ? _offKpiTone("kv", kvPeakNum) : "neutral";
    const evT = events.some((e) => ["critical", "error"].includes(String(e.severity || "").toLowerCase())) ? "danger" : (events.some((e) => ["warn", "warning"].includes(String(e.severity || "").toLowerCase())) ? "warn" : "ok");

    const chartHtml = renderOfflineSvgChart(
      points,
      [
        { key: isRaw ? "hbm_peak_pct" : "hbm_peak_pct_max", label: isRaw ? "HBM 峰值%" : "桶内 HBM 峰值%", color: "var(--warn-solid)" },
        { key: isRaw ? "card_util_avg_pct" : "card_util_avg_pct_avg", label: isRaw ? "卡利用率%" : "桶内卡利用率均值%", color: "var(--accent)" },
        { key: isRaw ? "engine_kv_cache_usage_pct" : "engine_kv_cache_usage_pct_max", label: isRaw ? "KV Cache%" : "桶内 KV 峰值%", color: "var(--success-solid)" }
      ],
      isRaw ? "ts_ns" : "bucket_ts_ns",
      { yMode: "percent", unit: "%" }
    );
    const zoomBanner = isZoomed
      ? '<div class="off-zoom-bar"><span>当前处于 <strong>5s 异常切片视图</strong>：' +
          _offEsc(_offFmtNs(customRange.since)) + ' ~ ' + _offEsc(_offFmtNs(customRange.until)) +
          (customRange.label ? '（' + _offEsc(customRange.label) + '）' : '') +
        '</span><button class="btn btn--secondary btn--small" type="button" data-off-zoom-reset="1">退出切片 · 返回全窗口</button></div>'
      : "";

    const declaredCards = Number(rt.card_count || (obs.node && obs.node.card_count) || 0);
    const cardsMetaTxt = cards.length > 0 ? (cards.length + " 张加速卡") : (declaredCards > 0 ? ("声明 " + declaredCards + " 张 · 未采集单卡明细") : "未采集单卡明细");
    const cardHtml = cards.length
      ? '<div class="off-card-grid">' + cards.map((c) => {
          const hp = _offNum(c && c.hbm_pct);
          const up = _offNum(c && c.util_pct);
          return '<div class="off-hw-card">' +
            '<div class="off-hw-card-head"><strong>Card ' + _offEsc(c.card_index) + '</strong>' + _offTempPill(c.temp_c) + '</div>' +
            '<div class="off-hw-gauge-body">' +
              '<div class="off-hw-gauge-col">' + _offRadialGauge(Number.isFinite(hp) ? hp : null, 46) + '<span>HBM</span></div>' +
              '<div class="off-hw-util-col"><span>算力利用率</span>' + (Number.isFinite(up) ? _offPercentBar(up) : '<b>—</b>') + '</div>' +
            '</div>' +
          '</div>';
        }).join("") + '</div>'
      : '<div class="off-chart-empty">' + _offEsc(declaredCards > 0 ? ("该节点声明 " + declaredCards + " 张加速卡，当前快照未含末态单卡明细") : "无末态单卡矩阵") + '</div>';

    const winChips = windows.length
      ? '<div class="off-chip-bar">' + windows.map((w) => {
          const reasonText = (w.reasons || []).join(", ");
          const scopeTag = w.scope === "node" ? "本节点" : "集群";
          return '<button class="off-anomaly-chip" type="button" data-off-zoom-s="' + _offEsc(w.start_ts_ns) +
            '" data-off-zoom-e="' + _offEsc(w.end_ts_ns) + '" data-off-zoom-label="' + _offEsc(reasonText) + '">' +
            '<b>' + _offEsc(scopeTag) + '</b> ' + _offEsc(reasonText) + ' · ' +
            '<span>' + _offEsc(_offFmtNs(w.start_ts_ns).slice(5, 16)) + '</span></button>';
        }).join("") + '</div>'
      : '<div class="off-chart-empty">该节点无关联的高亮异常窗口</div>';

    const evHtml = events.length
      ? '<div class="off-event-timeline">' + events.slice(0, 15).map((e) =>
          '<div class="off-event-row">' +
            _offStatusPill(e.severity || "info") +
            '<span class="off-event-title">' + _offEsc(e.title || e.event_type || "—") + '</span>' +
            '<span class="off-event-time">' + _offEsc(_offFmtNs(e.ts_ns)) + '</span>' +
          '</div>'
        ).join("") + '</div>' +
        (events.length > 15 ? '<div class="off-panel-note">仅显示最新 15 / 共 ' + _offEsc(events.length) + ' 条事件</div>' : "")
      : '<div class="off-chart-empty">无告警事件</div>';

    detailEl.innerHTML =
      '<div class="off-detail-head">' +
        '<div class="off-detail-title"><h4>节点详情</h4><span class="off-code-chip">' + _offEsc(nodeId) + '</span>' +
        '<span class="off-status-pill off-status-pill--neutral">' + _offEsc(tel.granularity || "auto") + ' · ' + _offEsc(tel.total_points || 0) + ' 点</span></div>' +
        '<div class="filter-bar filter-bar--compact">' +
          ["all", "30d", "7d", "24h"].map((w) => '<button type="button" data-off-node-win="' + w + '" aria-pressed="' + (!isZoomed && w === _offNodeWindow ? "true" : "false") + '">' + (w === "all" ? "全快照" : w) + '</button>').join("") +
        '</div>' +
      '</div>' +
      '<div class="off-kpi-grid">' +
        '<div class="off-kpi-card' + kpiCls(hbmT) + '"><span>末态 HBM 峰值</span><b class="' + valCls(hbmT) + '">' + _offEsc(hbmPeak) + '</b></div>' +
        '<div class="off-kpi-card"><span>末态卡利用率均值</span><b>' + _offEsc(utilAvg) + '</b></div>' +
        '<div class="off-kpi-card' + kpiCls(kvT) + '"><span>窗口 KV Cache 峰值</span><b class="' + valCls(kvT) + '">' + _offEsc(kvPeak) + '</b></div>' +
        '<div class="off-kpi-card' + kpiCls(evT) + '"><span>加速卡 / 告警事件</span><b class="' + valCls(evT) + '">' + _offEsc((cards.length || declaredCards || 0) + ' / ' + events.length) + '</b></div>' +
      '</div>' +
      zoomBanner +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>长期运行指标</h4><span class="off-panel-meta">锚定快照结束时刻 · 虚线为 85% 警戒线</span></div>' +
        chartHtml +
        (windows.length ? '<div class="off-sub-block"><span class="off-sub-label">异常切片快速缩放（5s raw）</span>' + winChips + '</div>' : '') +
      '</div>' +
      '<div class="off-two-col">' +
        '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>末态单卡矩阵</h4><span class="off-panel-meta">' + _offEsc(cardsMetaTxt) + '</span></div>' +
          cardHtml +
        '</div>' +
        '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>离线告警事件</h4><span class="off-panel-meta">共 ' + _offEsc(events.length) + ' 条</span></div>' +
          evHtml +
        '</div>' +
      '</div>';
  } catch (err) {
    if (reqSeq !== _offNodeDetailSeq) return;
    detailEl.innerHTML = '<div class="offline-preview-error">加载节点详情失败：' + _offEsc(err.message || err) + '</div>';
  }
}

function wireOfflineNodesUi() {
  const tbody = $("offline-nodes-table-body");
  if (tbody) {
    const activateRow = (tr) => {
      const nid = tr.getAttribute("data-off-node-row") || "";
      if (!nid) return;
      _offNodeActiveId = nid;
      _offNodeZoomRange = null;
      _selectOfflineNodeRowDom(nid);
      void loadOfflineNodeDetail(state.offline.activeSnapshotId, nid);
    };
    tbody.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      if (target.closest("[data-off-goto-center]")) {
        if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
        return;
      }
      const tr = target.closest("tr[data-off-node-row]");
      if (tr) activateRow(tr);
    });
    tbody.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const tr = ev.target instanceof Element ? ev.target.closest("tr[data-off-node-row]") : null;
      if (tr) { ev.preventDefault(); activateRow(tr); }
    });
  }
  const detailEl = $("offline-node-detail");
  if (detailEl) {
    detailEl.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      const winBtn = target.closest("[data-off-node-win]");
      if (winBtn) {
        _offNodeWindow = winBtn.getAttribute("data-off-node-win") || "all";
        _offNodeZoomRange = null;
        void loadOfflineNodeDetail(state.offline.activeSnapshotId, _offNodeActiveId);
        return;
      }
      const zBtn = target.closest("[data-off-zoom-s]");
      if (zBtn) {
        const s = Number(zBtn.getAttribute("data-off-zoom-s") || 0);
        const e = Number(zBtn.getAttribute("data-off-zoom-e") || 0);
        const label = zBtn.getAttribute("data-off-zoom-label") || "";
        if (s && e) void loadOfflineNodeDetail(state.offline.activeSnapshotId, _offNodeActiveId, { since: s, until: e, label });
        return;
      }
      if (target.closest("[data-off-zoom-reset]")) {
        _offNodeZoomRange = null;
        void loadOfflineNodeDetail(state.offline.activeSnapshotId, _offNodeActiveId);
      }
    });
  }
}
