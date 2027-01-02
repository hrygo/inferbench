"use strict";
// Unified offline mirror read-only views (nodes/services/topology/diff) embedded in #offline.

if (typeof state === "object" && state && !state.offline) {
  state.offline = { activeSnapshotId: "", snapshots: [], overview: null, cache: {}, pendingNodeId: "" };
}
let _offChartSeq = 0;
const _offChartRegistry = Object.create(null);

function _offEsc(val) {
  if (typeof escapeHtml === "function") return escapeHtml(val);
  return String(val === undefined || val === null ? "" : val)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function _offNum(val) {
  if (val === null || val === undefined || typeof val === "boolean") return NaN;
  if (typeof val === "string" && val.trim() === "") return NaN;
  const n = Number(val);
  return Number.isFinite(n) ? n : NaN;
}
function _offFmtNs(ns) {
  const v = _offNum(ns);
  if (!Number.isFinite(v) || v <= 0) return "—";
  const d = new Date(v / 1e6);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n) => (n < 10 ? "0" + n : String(n));
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
}
function _offFmtIso(iso) {
  if (!iso) return "—";
  const ms = Date.parse(String(iso));
  if (!Number.isFinite(ms)) return String(iso).slice(0, 19);
  return _offFmtNs(ms * 1e6);
}
function _offFmtBytes(bytes) {
  const n = _offNum(bytes);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return Math.round(n) + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
  if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + " MiB";
  return (n / (1024 * 1024 * 1024)).toFixed(2) + " GiB";
}
function _offFmtNum(val, suffix, digits) {
  const n = _offNum(val);
  if (!Number.isFinite(n)) return "—";
  const dec = typeof digits === "number" ? digits : 2;
  const text = Number.isInteger(n) && dec === 0 ? String(n) : n.toFixed(dec).replace(/\.?0+$/, "");
  return text + (suffix || "");
}
function _offStatusPill(status) {
  const raw = String(status || "—").trim();
  const key = raw.toLowerCase();
  let tone = "neutral";
  if (["online", "active", "healthy", "ok", "ready", "completed", "succeeded", "verified"].includes(key)) tone = "ok";
  else if (["warning", "warn", "degraded", "stale", "pending", "running"].includes(key)) tone = "warn";
  else if (["error", "critical", "failed", "offline", "unhealthy", "down", "aborted"].includes(key)) tone = "danger";
  else if (["info", "readonly", "inferred"].includes(key)) tone = "accent";
  return '<span class="off-status-pill off-status-pill--' + tone + '"><i class="off-status-dot"></i>' + _offEsc(raw) + '</span>';
}
function _offKpiTone(kind, val) {
  const n = _offNum(val);
  if (!Number.isFinite(n)) return "neutral";
  if (typeof ibMetricTone === "function" && ["hbm", "kv", "temp", "ram", "retracted", "queue"].includes(kind)) {
    return ibMetricTone(kind, n);
  }
  if (kind === "hbm") return n >= 92 ? "danger" : (n >= 85 ? "warn" : "ok");
  if (kind === "kv") return n >= 95 ? "danger" : (n >= 80 ? "warn" : "ok");
  if (kind === "temp") return n >= 88 ? "danger" : (n >= 80 ? "warn" : "ok");
  if (kind === "retracted") return n > 0 ? "danger" : "ok";
  if (kind === "alerts") return n > 0 ? "warn" : "ok";
  return "neutral";
}
function _offPercentBar(pct) {
  const n = _offNum(pct);
  if (!Number.isFinite(n)) return "—";
  const clamped = Math.max(0, Math.min(100, n));
  const tone = clamped >= 92 ? "is-danger" : (clamped >= 80 ? "is-warn" : "is-ok");
  return '<div class="off-micro-meter">' +
    '<span class="off-micro-val">' + clamped.toFixed(1) + '%</span>' +
    '<span class="off-micro-track off-micro-track--thresh"><i class="off-micro-fill ' + tone + '" style="width:' + clamped.toFixed(1) + '%"></i></span>' +
  '</div>';
}
function _offRadialGauge(pct, size) {
  const s = size || 44;
  const r = (s - 8) / 2;
  const c = 2 * Math.PI * r;
  const n = _offNum(pct);
  const valid = Number.isFinite(n);
  const clamped = valid ? Math.max(0, Math.min(100, n)) : 0;
  const offset = c * (1 - clamped / 100);
  const tone = clamped >= 92 ? "var(--danger-solid)" : (clamped >= 85 ? "var(--warn-solid)" : "var(--accent)");
  return '<div class="off-radial-gauge" style="width:' + s + 'px;height:' + s + 'px">' +
    '<svg viewBox="0 0 ' + s + ' ' + s + '" aria-hidden="true">' +
      '<circle class="off-radial-track" cx="' + (s / 2) + '" cy="' + (s / 2) + '" r="' + r.toFixed(1) + '" />' +
      (valid ? '<circle class="off-radial-fill" cx="' + (s / 2) + '" cy="' + (s / 2) + '" r="' + r.toFixed(1) + '" stroke="' + tone + '" stroke-dasharray="' + c.toFixed(1) + '" stroke-dashoffset="' + offset.toFixed(1) + '" />' : '') +
    '</svg>' +
    '<span>' + (valid ? Math.round(clamped) + '%' : '—') + '</span>' +
  '</div>';
}

function renderOfflineSvgChart(points, seriesDefs, timeKey, options) {
  if (!Array.isArray(points) || !points.length) {
    return '<div class="off-chart-empty">当前时间窗口无有效指标采样点</div>';
  }
  const opts = options || {};
  const isCountMode = opts.yMode === "count" || (opts.yMode !== "percent" && seriesDefs.every((sd) => Boolean(sd.autoScale)));
  const unit = opts.unit !== undefined ? String(opts.unit) : (isCountMode ? "" : "%");
  const w = 720, h = 204, padL = 50, padR = 18, padT = 16, padB = 30;
  const xs = points.map((p) => {
    const t = _offNum(p && (p[timeKey] !== undefined ? p[timeKey] : (p.bucket_ts_ns !== undefined ? p.bucket_ts_ns : p.ts_ns)));
    return Number.isFinite(t) ? t : 0;
  });
  const minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs);
  const spanX = Math.max(1, maxX - minX);
  let maxY = isCountMode ? 1 : 100;
  let observedMax = 0;
  const seriesStats = seriesDefs.map((sd) => {
    const vals = [];
    points.forEach((p) => {
      const v = _offNum(p && p[sd.key]);
      if (Number.isFinite(v)) {
        vals.push(v);
        if (v > observedMax) observedMax = v;
      }
    });
    const avg = vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
    const peak = vals.length ? Math.max.apply(null, vals) : null;
    return { avg, peak };
  });
  if (isCountMode) {
    maxY = observedMax > 0 ? Math.max(1, Math.ceil(observedMax * 1.15)) : 1;
  } else if (observedMax > 100 && seriesDefs.some((sd) => sd.autoScale)) {
    maxY = Math.ceil(observedMax * 1.1);
  }
  const sx = (x) => padL + ((x - minX) / spanX) * (w - padL - padR);
  const sy = (y) => h - padB - (Math.max(0, Math.min(maxY, y)) / maxY) * (h - padT - padB);
  const baseY = h - padB;
  const chartId = "off_ch_" + (++_offChartSeq);

  const gradDefs = seriesDefs.map((sd, idx) =>
    '<linearGradient id="' + chartId + '_g' + idx + '" x1="0" y1="0" x2="0" y2="1">' +
      '<stop offset="0%" stop-color="' + sd.color + '" stop-opacity="' + (idx === 0 ? "0.22" : "0.08") + '" />' +
      '<stop offset="100%" stop-color="' + sd.color + '" stop-opacity="0.0" />' +
    '</linearGradient>'
  ).join("");

  const paths = seriesDefs.map((sd, idx) => {
    const segs = [];
    let firstX = null, lastX = null, lastY = null;
    points.forEach((p, pIdx) => {
      const nVal = _offNum(p && p[sd.key]);
      if (!Number.isFinite(nVal)) return;
      const xStr = sx(xs[pIdx]).toFixed(1);
      const yStr = sy(nVal).toFixed(1);
      if (firstX === null) firstX = xStr;
      lastX = xStr;
      lastY = yStr;
      segs.push((segs.length ? "L" : "M") + xStr + "," + yStr);
    });
    if (!segs.length) return "";
    const areaPath = idx === 0 && firstX !== null && lastX !== null
      ? '<path d="' + segs.join(" ") + ' L' + lastX + ',' + baseY + ' L' + firstX + ',' + baseY + ' Z" fill="url(#' + chartId + '_g0)" />'
      : "";
    const endDot = lastX !== null && lastY !== null
      ? '<circle cx="' + lastX + '" cy="' + lastY + '" r="3" fill="' + sd.color + '" stroke="var(--surface-card)" stroke-width="1.5" />'
      : "";
    return areaPath + '<path d="' + segs.join(" ") + '" fill="none" stroke="' + sd.color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />' + endDot;
  }).join("");

  const yTicks = [1, 0.75, 0.5, 0.25, 0].map((frac) => {
    const val = maxY * frac;
    const py = sy(val).toFixed(1);
    const fmt = isCountMode ? _offFmtNum(val, unit, val < 10 ? 1 : 0) : Math.round(val) + unit;
    const lineCls = frac === 0 ? "off-chart-axis" : "off-chart-grid";
    const dash = frac === 0 ? "" : ' stroke-dasharray="3,3"';
    return '<line x1="' + padL + '" y1="' + py + '" x2="' + (w - padR) + '" y2="' + py + '" class="' + lineCls + '"' + dash + ' />' +
      (frac === 1 || frac === 0.5 || frac === 0
        ? '<text x="' + (padL - 8) + '" y="' + (Number(py) + 3.5) + '" text-anchor="end" class="off-chart-tick">' + _offEsc(fmt) + '</text>'
        : '');
  }).join("");

  const threshLine = !isCountMode && maxY === 100
    ? '<line x1="' + padL + '" y1="' + sy(85).toFixed(1) + '" x2="' + (w - padR) + '" y2="' + sy(85).toFixed(1) + '" class="off-chart-thresh" stroke-dasharray="4,3" />'
    : "";

  const midXTs = minX + spanX / 2;
  const xTicks =
    '<text x="' + padL + '" y="' + (h - 8) + '" text-anchor="start" class="off-chart-tick">' + _offEsc(_offFmtNs(minX).slice(5, 16)) + '</text>' +
    '<text x="' + ((padL + w - padR) / 2).toFixed(1) + '" y="' + (h - 8) + '" text-anchor="middle" class="off-chart-tick">' + _offEsc(_offFmtNs(midXTs).slice(5, 16)) + '</text>' +
    '<text x="' + (w - padR) + '" y="' + (h - 8) + '" text-anchor="end" class="off-chart-tick">' + _offEsc(_offFmtNs(maxX).slice(5, 16)) + '</text>';

  const snapDots = seriesDefs.map((sd, idx) =>
    '<circle class="off-chart-snap-dot" data-series-idx="' + idx + '" cx="0" cy="0" r="4" fill="' + sd.color + '" stroke="var(--surface-card)" stroke-width="2" visibility="hidden" />'
  ).join("");

  const legend = seriesDefs.map((sd, idx) => {
    const st = seriesStats[idx];
    const statStr = st.peak !== null
      ? '<em>均值 ' + _offEsc(_offFmtNum(st.avg, unit, 1)) + ' · 峰值 ' + _offEsc(_offFmtNum(st.peak, unit, 1)) + '</em>'
      : '';
    return '<span class="off-legend-item"><i style="background:' + sd.color + '"></i><span>' + _offEsc(sd.label) + '</span>' + statStr + '</span>';
  }).join("");

  if (typeof document !== "undefined" && document.querySelector) {
    Object.keys(_offChartRegistry).forEach((oldId) => {
      if (!document.querySelector('.off-chart-wrap[data-off-chart-id="' + oldId + '"]')) {
        delete _offChartRegistry[oldId];
      }
    });
  }
  _offChartRegistry[chartId] = { points, seriesDefs, xs, minX, spanX, maxY, padL, padR, w, h, padT, padB, unit };

  return '<div class="off-chart-wrap" data-off-chart-id="' + chartId + '">' +
    '<div class="off-chart-legend">' + legend + '</div>' +
    '<svg viewBox="0 0 ' + w + ' ' + h + '" class="off-svg-chart" role="img" aria-label="离线长期趋势图">' +
      '<defs>' + gradDefs + '</defs>' +
      yTicks +
      threshLine +
      xTicks +
      paths +
      '<line class="off-chart-cursor" x1="0" y1="' + padT + '" x2="0" y2="' + baseY + '" stroke-dasharray="3,2" visibility="hidden" />' +
      snapDots +
    '</svg>' +
    '<div class="off-chart-tooltip" hidden></div>' +
  '</div>';
}

function _handleOfflineChartHover(ev) {
  const wrap = ev.target instanceof Element ? ev.target.closest(".off-chart-wrap[data-off-chart-id]") : null;
  if (!wrap) return;
  const meta = _offChartRegistry[wrap.getAttribute("data-off-chart-id") || ""];
  if (!meta || !meta.points.length) return;
  const svg = wrap.querySelector("svg.off-svg-chart");
  const tip = wrap.querySelector(".off-chart-tooltip");
  const cursor = wrap.querySelector(".off-chart-cursor");
  if (!svg || !tip) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((ev.clientX - rect.left) / rect.width) * meta.w;
  const ratio = Math.max(0, Math.min(1, (svgX - meta.padL) / Math.max(1, meta.w - meta.padL - meta.padR)));
  const targetTs = meta.minX + ratio * meta.spanX;
  let bestIdx = 0;
  let bestDist = Infinity;
  for (let i = 0; i < meta.xs.length; i++) {
    const d = Math.abs(meta.xs[i] - targetTs);
    if (d < bestDist) { bestDist = d; bestIdx = i; }
  }
  const pt = meta.points[bestIdx];
  const snapX = meta.padL + ((meta.xs[bestIdx] - meta.minX) / meta.spanX) * (meta.w - meta.padL - meta.padR);
  const sy = (y) => meta.h - meta.padB - (Math.max(0, Math.min(meta.maxY, y)) / meta.maxY) * (meta.h - meta.padT - meta.padB);
  if (cursor) {
    cursor.setAttribute("x1", snapX.toFixed(1));
    cursor.setAttribute("x2", snapX.toFixed(1));
    cursor.setAttribute("visibility", "visible");
  }
  wrap.querySelectorAll(".off-chart-snap-dot").forEach((dot) => {
    const idx = Number(dot.getAttribute("data-series-idx") || 0);
    const sd = meta.seriesDefs[idx];
    const v = sd ? _offNum(pt && pt[sd.key]) : NaN;
    if (Number.isFinite(v)) {
      dot.setAttribute("cx", snapX.toFixed(1));
      dot.setAttribute("cy", sy(v).toFixed(1));
      dot.setAttribute("visibility", "visible");
    } else {
      dot.setAttribute("visibility", "hidden");
    }
  });
  const rows = meta.seriesDefs.map((sd) => {
    const val = pt[sd.key];
    return '<div class="off-tip-row"><i style="background:' + sd.color + '"></i><span>' + _offEsc(sd.label) + '</span><b>' + _offEsc(_offFmtNum(val, meta.unit, 2)) + '</b></div>';
  }).join("");
  tip.innerHTML = '<div class="off-tip-time">' + _offEsc(_offFmtNs(meta.xs[bestIdx])) + '</div>' + rows;
  tip.hidden = false;
  const wrapRect = wrap.getBoundingClientRect();
  const leftPx = Math.min(wrapRect.width - tip.offsetWidth - 8, Math.max(8, ev.clientX - wrapRect.left + 14));
  const topPx = Math.min(wrapRect.height - tip.offsetHeight - 8, Math.max(24, ev.clientY - wrapRect.top - 10));
  tip.style.left = leftPx + "px";
  tip.style.top = topPx + "px";
}
function _handleOfflineChartLeave(ev) {
  const wrap = ev.target instanceof Element ? ev.target.closest(".off-chart-wrap[data-off-chart-id]") : null;
  if (!wrap) return;
  const tip = wrap.querySelector(".off-chart-tooltip");
  const cursor = wrap.querySelector(".off-chart-cursor");
  if (tip) tip.hidden = true;
  if (cursor) cursor.setAttribute("visibility", "hidden");
  wrap.querySelectorAll(".off-chart-snap-dot").forEach((dot) => dot.setAttribute("visibility", "hidden"));
}

function _mirrorBatchToSnapshot(b) {
  const display = b.bundle_label || b.display_name || b.batch_id || "";
  const stats = b.stats || b.summary || b.counts || {};
  return Object.assign({}, b, {
    snapshot_id: String(b.batch_id || b.snapshot_id || ""),
    display_name: display,
    source_cluster: b.source_cluster || "production",
    stats: stats,
    stats_json: stats,
    filter_summary: b.filter_summary || {},
    contains_real_ips: b.contains_real_ips !== false
  });
}
async function loadOfflineSnapshots() {
  if (!state.connected) return [];
  try {
    const resp = typeof fetchMirrorBatchesShared === "function"
      ? await fetchMirrorBatchesShared()
      : await fetchJson("/v1/mirrors/batches?limit=200");
    const items = Array.isArray(resp.items) ? resp.items : [];
    state.offline.snapshots = items.map(_mirrorBatchToSnapshot);
    const active = items.find((b) => b.is_active) || items[0];
    state.offline.activeSnapshotId = active ? String(active.batch_id) : "";
    return state.offline.snapshots;
  } catch (_) {
    return [];
  }
}
async function selectOfflineSnapshot(snapshotId) {
  const sid = String(snapshotId || "");
  state.offline.activeSnapshotId = sid;
  state.offline.cache = {};
  if (sid && typeof offlineState === "object" && offlineState.metrics) {
    Object.assign(offlineState.metrics, { batchId: sid, page: 1, expanded: {}, seriesCache: {} });
  }
  if (sid) {
    try {
      const act = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/activate", { method: "POST" });
      if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
      if (typeof syncHealthActiveMirrorBatch === "function" && act && act.batch_id) syncHealthActiveMirrorBatch(act);
      if (typeof offlineState === "object" && Array.isArray(offlineState.batches)) {
        offlineState.batches.forEach((b) => { if (b) b.is_active = b.batch_id === sid; });
      }
      if (typeof renderMirrorBanner === "function") renderMirrorBanner();
    } catch (_) {}
    if (typeof refreshAll === "function") void refreshAll();
  }
  await loadOfflineSnapshots();
  if (sid && (!state.offline.snapshots.length || state.offline.snapshots.some((s) => s.snapshot_id === sid))) {
    state.offline.activeSnapshotId = sid;
  }
  const activeBtn = document.querySelector("[data-offline-detail-tab].is-active");
  const tab = activeBtn ? activeBtn.getAttribute("data-offline-detail-tab") : "metrics";
  showOfflineReadonlyTab(tab || "metrics");
}
function showOfflineReadonlyTab(tabName) {
  const view = $("view-offline");
  if (!view) return;
  view.querySelectorAll("[data-offline-detail-tab]").forEach((btn) => {
    const active = btn.getAttribute("data-offline-detail-tab") === tabName;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  view.querySelectorAll("[data-offline-detail-pane]").forEach((pane) => {
    pane.hidden = pane.getAttribute("data-offline-detail-pane") !== tabName;
  });
  if (tabName === "nodes") {
    if (typeof loadOfflineNodesView === "function") void (async () => { await loadOfflineSnapshots(); await loadOfflineNodesView(); })();
  } else if (tabName === "services") {
    if (typeof loadOfflineServicesView === "function") void (async () => { await loadOfflineSnapshots(); await loadOfflineServicesView(); })();
  } else if (tabName === "topology") {
    if (typeof loadOfflineTopologyView === "function") void (async () => { await loadOfflineSnapshots(); await loadOfflineTopologyView(); })();
  } else if (tabName === "studies") {
    if (typeof loadOfflineStudiesView === "function") void loadOfflineStudiesView();
  } else if (tabName === "compare") {
    void populateOfflineCompare();
  } else if (tabName === "metrics") {
    const snapId = state.offline && state.offline.activeSnapshotId;
    if (snapId && typeof offlineState === "object" && offlineState.metrics && offlineState.metrics.batchId !== snapId) {
      Object.assign(offlineState.metrics, { batchId: snapId, page: 1, expanded: {}, seriesCache: {} });
    }
    if (typeof loadInstanceMetrics === "function") void loadInstanceMetrics();
  }
}
async function populateOfflineCompare() {
  const left = $("offline-compare-left");
  const right = $("offline-compare-right");
  if (!left || !right) return;
  const list = await loadOfflineSnapshots();
  const opts = list.map((s) => '<option value="' + _offEsc(s.snapshot_id) + '">' + _offEsc(s.display_name) + '</option>').join("");
  left.innerHTML = opts || '<option value="">暂无镜像批次</option>';
  right.innerHTML = opts || '<option value="">暂无镜像批次</option>';
  if (list.length > 1) right.value = list[list.length - 1].snapshot_id;
  if (list.length > 0 && !left.value) left.value = list[0].snapshot_id;
}
async function runOfflineCompare() {
  const left = $("offline-compare-left");
  const right = $("offline-compare-right");
  const out = $("offline-compare-result");
  if (!out) return;
  const l = left ? left.value : "";
  const r = right ? right.value : "";
  if (!l || !r) { out.innerHTML = '<div class="offline-empty-state">请先选择两个镜像批次。</div>'; return; }
  out.innerHTML = '<div class="offline-empty-state">正在计算双快照差异…</div>';
  try {
    const data = await fetchJson("/v1/mirrors/compare?left=" + encodeURIComponent(l) + "&right=" + encodeURIComponent(r));
    out.innerHTML = _renderMirrorDiffHtml(data);
  } catch (err) {
    out.innerHTML = '<div class="offline-preview-error">对比失败：' + _offEsc(err && err.message ? err.message : err) + '</div>';
  }
}
const _OFF_DIFF_LABELS = {
  nodes: "算力节点",
  services: "推理服务",
  experiments: "实验记录",
  studies: "对照专题",
  edges: "拓扑连接边",
  instances: "推理实例",
  events: "告警事件",
  instance_metrics: "分实例指标"
};
function _offRenderDiffRowsTable(rows) {
  if (!rows.length) return "";
  const first = rows[0];
  if (!first || typeof first !== "object" || Array.isArray(first)) {
    return '<pre class="detail-env-cmd" translate="no">' + _offEsc(JSON.stringify(rows, null, 2)) + '</pre>';
  }
  const allKeys = Array.from(new Set(rows.slice(0, 20).flatMap((r) => (r && typeof r === "object") ? Object.keys(r) : []))).slice(0, 6);
  if (!allKeys.length) return '<pre class="detail-env-cmd" translate="no">' + _offEsc(JSON.stringify(rows, null, 2)) + '</pre>';
  const head = allKeys.map((k) => '<th>' + _offEsc(k) + '</th>').join("");
  const body = rows.slice(0, 30).map((r) => {
    const cells = allKeys.map((k) => {
      const v = r ? r[k] : undefined;
      const text = v === undefined || v === null ? "—" : (typeof v === "object" ? JSON.stringify(v) : String(v));
      const shown = text.length > 120 ? text.slice(0, 120) + "…" : text;
      return '<td><span class="off-cell-clamp" title="' + _offEsc(text) + '">' + _offEsc(shown) + '</span></td>';
    }).join("");
    return '<tr>' + cells + '</tr>';
  }).join("");
  const more = rows.length > 30 ? '<div class="off-panel-note">仅展示前 30 / 共 ' + rows.length + ' 条变更</div>' : "";
  return '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><thead><tr>' + head + '</tr></thead><tbody>' + body + '</tbody></table></div>' + more;
}
function _offFormatDelta(delta) {
  if (delta === undefined || delta === null || delta === "") return '<span class="off-delta-pill is-neutral">—</span>';
  const n = _offNum(delta);
  if (Number.isFinite(n)) {
    if (n > 0) return '<span class="off-delta-pill is-up">+' + _offEsc(n) + '</span>';
    if (n < 0) return '<span class="off-delta-pill is-down">' + _offEsc(n) + '</span>';
    return '<span class="off-delta-pill is-neutral">0</span>';
  }
  return '<span class="off-delta-pill is-neutral">' + _offEsc(String(delta)) + '</span>';
}
function _offFormatDeltaPct(left, right) {
  const l = _offNum(left);
  const r = _offNum(right);
  if (!Number.isFinite(l) || !Number.isFinite(r) || l === 0) return "—";
  const pct = ((r - l) / Math.abs(l)) * 100;
  if (Math.abs(pct) < 0.05) return "0.0%";
  return (pct > 0 ? "+" : "") + pct.toFixed(1) + "%";
}
function _offFmtSnapshotRange(meta) {
  if (!meta || typeof meta !== "object") return "";
  const minNs = Number(meta.data_min_ts_ns);
  const maxNs = Number(meta.data_max_ts_ns);
  if (!Number.isFinite(minNs) || !Number.isFinite(maxNs) || minNs <= 0 || maxNs <= 0) return "";
  const fmt = (ns) => {
    try { return new Date(Math.floor(ns / 1e6)).toISOString().replace("T", " ").slice(0, 16); }
    catch (_) { return ""; }
  };
  const a = fmt(minNs), b = fmt(maxNs);
  return a && b ? (a + " ~ " + b) : "";
}
function _offRenderMetricDiffTable(title, rows, cols) {
  if (!Array.isArray(rows) || !rows.length) return "";
  const head = cols.map((c) => '<th>' + _offEsc(c[1]) + '</th>').join("");
  const body = rows.slice(0, 30).map((r) => '<tr>' + cols.map(([k, _lbl, fmt]) => {
    const val = r ? r[k] : null;
    if (fmt === "delta") return '<td>' + _offFormatDelta(val) + '</td>';
    if (fmt === "num") {
      const n = _offNum(val);
      return '<td class="off-mono-text">' + _offEsc(Number.isFinite(n) ? n.toFixed(2) : "—") + '</td>';
    }
    return '<td><strong>' + _offEsc(val === undefined || val === null || val === "" ? "—" : String(val)) + '</strong></td>';
  }).join("") + '</tr>').join("");
  return '<div class="off-panel-card">' +
    '<div class="off-panel-card-head"><h4>' + _offEsc(title) + '</h4><span class="off-panel-meta">' + rows.length + ' 项</span></div>' +
    '<div class="ledger-table-wrap"><table class="ledger-table off-data-table off-numeric-table"><thead><tr>' + head + '</tr></thead><tbody>' + body + '</tbody></table></div>' +
  '</div>';
}
function _renderMirrorDiffHtml(data) {
  if (!data || typeof data !== "object") return '<div class="offline-empty-state">无对比结果</div>';
  const parts = [];

  // Native compute_snapshot_diff() schema: { left, right, topology, nodes, services }
  const hasNative = Boolean(data.left && data.right && (data.topology || data.nodes || data.services));
  const leftMeta = hasNative ? (data.left || {}) : {};
  const rightMeta = hasNative ? (data.right || {}) : {};
  const leftLabel = leftMeta.display_name || leftMeta.snapshot_id || data.left_id || data.left_snapshot_id || "—";
  const rightLabel = rightMeta.display_name || rightMeta.snapshot_id || data.right_id || data.right_snapshot_id || "—";
  const leftRange = _offFmtSnapshotRange(leftMeta);
  const rightRange = _offFmtSnapshotRange(rightMeta);
  parts.push(
    '<div class="off-compare-meta">' +
      '<span>基准 (A)：<span class="off-code-chip" title="' + _offEsc(leftRange) + '">' + _offEsc(leftLabel) + '</span>' + (leftRange ? (' <small class="study-muted">' + _offEsc(leftRange) + '</small>') : '') + '</span>' +
      '<span class="off-compare-sep">⇄</span>' +
      '<span>对比 (B)：<span class="off-code-chip" title="' + _offEsc(rightRange) + '">' + _offEsc(rightLabel) + '</span>' + (rightRange ? (' <small class="study-muted">' + _offEsc(rightRange) + '</small>') : '') + '</span>' +
    '</div>'
  );

  if (hasNative) {
    const topo = data.topology || {};
    const nodes = data.nodes || {};
    const svcs = data.services || {};
    const nodeMetrics = Array.isArray(nodes.metrics) ? nodes.metrics : [];
    const svcMetrics = Array.isArray(svcs.metrics) ? svcs.metrics : [];
    const clusterDiff = Boolean(leftMeta.source_cluster && rightMeta.source_cluster && leftMeta.source_cluster !== rightMeta.source_cluster);
    if (clusterDiff || (nodeMetrics.length === 0 && svcMetrics.length === 0)) {
      if (typeof renderSmartCompatAssistantHtml === "function") {
        parts.push(renderSmartCompatAssistantHtml(data, state.offline && state.offline.snapshots));
      } else {
        const reason = clusterDiff
          ? ("来源集群不一致（基准 " + leftMeta.source_cluster + " vs 对比 " + rightMeta.source_cluster + "），跨集群遥测仅适合做规模参考。")
          : "两个快照之间没有共同节点或服务交集，无法直接做同对象指标差值计算。";
        parts.push(
          '<div class="ib-compat-assistant" role="status">' +
            '<strong>可比性配对提示</strong>' +
            '<p>' + _offEsc(reason) + '</p>' +
            '<div class="ib-compat-assistant-actions"><span class="off-code-chip">仅保留拓扑与增删改规模对比</span></div>' +
          '</div>'
        );
      }
    }
    if (typeof renderMirrorCompareWaterfallSvg === "function") {
      const wfHtml = renderMirrorCompareWaterfallSvg(data);
      if (wfHtml) parts.push(wfHtml);
    }

    const topoCards = [
      ["clusters", "推理集群", topo.clusters_left, topo.clusters_right, topo.clusters_delta],
      ["instances", "推理实例", topo.instances_left, topo.instances_right, topo.instances_delta],
      ["edges", "拓扑连接边", topo.edges_left, topo.edges_right, topo.edges_delta],
      ["nodes_delta", "节点增删", (nodes.added || []).length, (nodes.removed || []).length, (nodes.added || []).length - (nodes.removed || []).length],
      ["svcs_delta", "服务增删", (svcs.added || []).length, (svcs.removed || []).length, (svcs.added || []).length - (svcs.removed || []).length],
    ];
    const diffCards = topoCards.map(([_k, label, lv, rv, delta]) => {
      const lNum = _offNum(lv), rNum = _offNum(rv);
      const maxBar = Math.max(1, Number.isFinite(lNum) ? Math.abs(lNum) : 0, Number.isFinite(rNum) ? Math.abs(rNum) : 0);
      const lPct = Number.isFinite(lNum) ? Math.min(100, (Math.abs(lNum) / maxBar) * 100) : 0;
      const rPct = Number.isFinite(rNum) ? Math.min(100, (Math.abs(rNum) / maxBar) * 100) : 0;
      const isAddRem = label.includes("增删");
      return '<div class="off-diff-card">' +
        '<div class="off-diff-card-head"><span class="off-diff-card-label">' + _offEsc(label) + '</span>' + _offFormatDelta(delta) + '</div>' +
        '<div class="off-diff-bars">' +
          '<div class="off-diff-bar-row"><span>' + (isAddRem ? "新" : "A") + '</span><div class="off-diff-track"><i class="is-base" style="width:' + lPct.toFixed(1) + '%"></i></div><b>' + _offEsc(lv === undefined || lv === null ? "—" : lv) + '</b></div>' +
          '<div class="off-diff-bar-row"><span>' + (isAddRem ? "删" : "B") + '</span><div class="off-diff-track"><i class="is-target" style="width:' + rPct.toFixed(1) + '%"></i></div><b>' + _offEsc(rv === undefined || rv === null ? "—" : rv) + '</b></div>' +
        '</div>' +
      '</div>';
    }).join("");
    parts.push('<div class="off-diff-grid">' + diffCards + '</div>');

    if (nodeMetrics.length) {
      parts.push(_offRenderMetricDiffTable("节点遥测指标差值", nodeMetrics, [
        ["node_id", "节点 ID", "text"],
        ["hbm_peak_avg_left", "HBM A(%)", "num"],
        ["hbm_peak_avg_right", "HBM B(%)", "num"],
        ["hbm_peak_avg_delta", "HBM Δ", "delta"],
        ["card_util_avg_delta", "利用率 Δ", "delta"],
        ["kv_cache_avg_delta", "KV Δ", "delta"],
      ]));
    }
    if (svcMetrics.length) {
      parts.push(_offRenderMetricDiffTable("服务遥测指标差值", svcMetrics, [
        ["display_name", "服务名称", "text"],
        ["hbm_peak_avg_delta", "HBM Δ", "delta"],
        ["kv_cache_avg_delta", "KV Δ", "delta"],
        ["cache_hit_avg_delta", "缓存命中 Δ", "delta"],
        ["queue_depth_max_delta", "排队峰值 Δ", "delta"],
      ]));
    }

    const changeGroups = [
      ["新增节点", nodes.added],
      ["移除节点", nodes.removed],
      ["变更节点", nodes.changed],
      ["新增服务", svcs.added],
      ["移除服务", svcs.removed],
      ["变更服务", svcs.changed],
    ].filter(([, arr]) => Array.isArray(arr) && arr.length > 0);
    if (changeGroups.length) {
      const blocks = changeGroups.map(([lbl, arr]) =>
        '<details class="off-diff-details"><summary><span>' + _offEsc(lbl) + '</span><span class="off-status-pill off-status-pill--accent">' + arr.length + ' 项</span></summary>' +
        '<div class="off-diff-details-body">' + _offRenderDiffRowsTable(arr.map((x) => typeof x === "string" ? { id: x } : x)) + '</div></details>'
      ).join("");
      parts.push('<div class="off-panel-card"><div class="off-panel-card-head"><h4>结构性变更明细</h4><span class="off-panel-meta">点击展开查看逐项记录</span></div><div class="offline-diff-changes">' + blocks + '</div></div>');
    } else if (!clusterDiff) {
      parts.push('<div class="off-chart-empty">两个快照之间无节点或服务结构性增删改差异。</div>');
    }
    return parts.join("");
  }

  // Legacy compatibility fallback: { summary, changes }
  const summary = data.summary || {};
  const changes = data.changes || {};
  const summaryKeys = Object.keys(summary || {});
  if (summaryKeys.length) {
    const diffCards = summaryKeys.map((k) => {
      const row = summary[k] || {};
      const lv = row.left !== undefined ? row.left : row.left_value;
      const rv = row.right !== undefined ? row.right : row.right_value;
      const delta = row.delta !== undefined ? row.delta : row.diff;
      const lNum = _offNum(lv), rNum = _offNum(rv);
      const maxBar = Math.max(1, Number.isFinite(lNum) ? Math.abs(lNum) : 0, Number.isFinite(rNum) ? Math.abs(rNum) : 0);
      const lPct = Number.isFinite(lNum) ? Math.min(100, (Math.abs(lNum) / maxBar) * 100) : 0;
      const rPct = Number.isFinite(rNum) ? Math.min(100, (Math.abs(rNum) / maxBar) * 100) : 0;
      const label = _OFF_DIFF_LABELS[k] || k;
      return '<div class="off-diff-card">' +
        '<div class="off-diff-card-head"><span class="off-diff-card-label">' + _offEsc(label) + '</span>' + _offFormatDelta(delta) + '</div>' +
        '<div class="off-diff-bars">' +
          '<div class="off-diff-bar-row"><span>A</span><div class="off-diff-track"><i class="is-base" style="width:' + lPct.toFixed(1) + '%"></i></div><b>' + _offEsc(lv === undefined || lv === null ? "—" : lv) + '</b></div>' +
          '<div class="off-diff-bar-row"><span>B</span><div class="off-diff-track"><i class="is-target" style="width:' + rPct.toFixed(1) + '%"></i></div><b>' + _offEsc(rv === undefined || rv === null ? "—" : rv) + '</b></div>' +
        '</div>' +
      '</div>';
    }).join("");
    parts.push('<div class="off-diff-grid">' + diffCards + '</div>');
  }
  const changeKeys = Object.keys(changes || {});
  const detailBlocks = changeKeys.map((k) => {
    const block = changes[k];
    const rows = Array.isArray(block) ? block : (Array.isArray(block && block.items) ? block.items : []);
    if (!rows.length) return "";
    const label = _OFF_DIFF_LABELS[k] || k;
    return '<details class="off-diff-details"><summary><span>' + _offEsc(label) + '</span><span class="off-status-pill off-status-pill--accent">' + _offEsc(rows.length) + ' 项</span></summary><div class="off-diff-details-body">' + _offRenderDiffRowsTable(rows) + '</div></details>';
  }).filter(Boolean).join("");
  if (detailBlocks) {
    parts.push('<div class="off-panel-card"><div class="off-panel-card-head"><h4>结构性变更明细</h4><span class="off-panel-meta">点击展开查看逐项记录</span></div><div class="offline-diff-changes">' + detailBlocks + '</div></div>');
  }
  return parts.join("") || '<pre class="detail-env-cmd">' + _offEsc(JSON.stringify(data, null, 2)) + '</pre>';
}
function refreshOfflineReadonlyContext() {
  return loadOfflineSnapshots().then(() => {
    if (state.view !== "offline") return;
    const activeTab = document.querySelector("[data-offline-detail-tab].is-active");
    const tab = activeTab ? activeTab.getAttribute("data-offline-detail-tab") : "";
    if (tab && tab !== "metrics") showOfflineReadonlyTab(tab);
  });
}
function wireOfflineReadonlyUi() {
  const view = $("view-offline");
  if (!view || view.dataset.offlineReadonlyWired) return;
  view.dataset.offlineReadonlyWired = "1";
  view.addEventListener("click", (ev) => {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;
    const tab = target.closest("[data-offline-detail-tab]");
    if (tab) { showOfflineReadonlyTab(tab.getAttribute("data-offline-detail-tab") || "metrics"); return; }
    const pairBtn = target.closest("[data-compat-pair-left]");
    if (pairBtn) {
      const lEl = $("offline-compare-left"), rEl = $("offline-compare-right");
      if (lEl) lEl.value = pairBtn.getAttribute("data-compat-pair-left") || "";
      if (rEl) rEl.value = pairBtn.getAttribute("data-compat-pair-right") || "";
      void runOfflineCompare();
      return;
    }
    if (target.closest("#btn-offline-compare-run")) { void runOfflineCompare(); }
  });
  view.addEventListener("mousemove", (ev) => {
    if (ev.target instanceof Element && ev.target.closest(".off-chart-wrap")) _handleOfflineChartHover(ev);
  });
  view.addEventListener("mouseout", (ev) => {
    if (ev.target instanceof Element && ev.target.closest(".off-chart-wrap")) {
      const wrap = ev.target.closest(".off-chart-wrap");
      if (wrap && !(ev.relatedTarget instanceof Node && wrap.contains(ev.relatedTarget))) {
        _handleOfflineChartLeave(ev);
      }
    }
  });
  if (typeof wireOfflineNodesUi === "function") wireOfflineNodesUi();
  if (typeof wireOfflineServicesUi === "function") wireOfflineServicesUi();
  if (typeof wireOfflineStudiesUi === "function") wireOfflineStudiesUi();
}

function renderOfflineBatchesList() {
  const sumEl = $("offline-batches-summary");
  if (sumEl && typeof renderBatchStorageSummaryHtml === "function") {
    sumEl.innerHTML = renderBatchStorageSummaryHtml(offlineState.batches, offlineState.staged);
  }
  const listEl = $("offline-batches-list");
  if (!listEl) return;
  const active = getActiveMirrorBatch();
  const activeId = active ? active.batch_id : "";
  if (!offlineState.batches.length) {
    listEl.innerHTML = '<p class="empty-note">暂无已导入的离线镜像批次。请前往「导入镜像」上传 .tar.gz 包。</p>';
    return;
  }
  listEl.innerHTML = offlineState.batches.map((b) => {
    const isAct = b.batch_id === activeId || Boolean(b.is_active);
    return '<div class="offline-batch-row' + (isAct ? ' is-active' : '') + '">' +
      '<div class="offline-batch-main">' +
        '<strong>' + esc(b.bundle_label || b.batch_id) + (isAct ? ' <span class="badge badge--ok">当前活跃</span>' : '') + '</strong>' +
        '<span>批次 ' + esc(b.batch_id) + ' · 来源 ' + esc(b.source_cluster_id || "—") + ' · 快照 ' + esc(formatDateTime(b.snapshot_at)) + '</span>' +
      '</div>' +
      '<div class="offline-batch-actions">' +
        (offlineState.pendingDeleteBatchId === b.batch_id
          ? '<span class="offline-delete-confirm-note">确认删除该批次及其关联记录？</span>' +
            '<button class="btn btn--danger btn--small" type="button" data-confirm-delete-batch="' + esc(b.batch_id) + '">确认删除</button>' +
            '<button class="btn btn--ghost btn--small" type="button" data-cancel-delete-batch="1">取消</button>'
          : (isAct ? '' : '<button class="btn btn--secondary btn--small" type="button" data-activate-batch="' + esc(b.batch_id) + '">切换查看</button>') +
            '<button class="btn btn--ghost btn--small" type="button" data-delete-batch="' + esc(b.batch_id) + '">删除</button>') +
      '</div>' +
    '</div>';
  }).join("");
}

async function deleteMirrorBatchById(batchId) {
  if (!batchId) return;
  offlineState.pendingDeleteBatchId = "";
  try {
    const delRes = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId), { method: "DELETE" });
    if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
    const nextActiveId = (delRes && delRes.active_batch_id) ? String(delRes.active_batch_id) : "";
    if (Array.isArray(offlineState.batches)) {
      offlineState.batches = offlineState.batches.filter((b) => b && b.batch_id !== batchId);
      if (nextActiveId) offlineState.batches.forEach((b) => { if (b) b.is_active = b.batch_id === nextActiveId; });
    }
    if (typeof syncHealthActiveMirrorBatch === "function") {
      const nextObj = (offlineState.batches || []).find((b) => b && b.is_active) || null;
      syncHealthActiveMirrorBatch(nextObj);
    }
    if (state.offline) {
      if (state.offline.activeSnapshotId === batchId) state.offline.activeSnapshotId = nextActiveId;
      state.offline.cache = {};
    }
    if (offlineState.metrics.batchId === batchId) {
      Object.assign(offlineState.metrics, { batchId: nextActiveId, page: 1, expanded: {}, seriesCache: {} });
    }
    showToast("已删除镜像批次：" + batchId, "ok");
    await Promise.all([loadOfflineHistory(nextActiveId || undefined), typeof refreshOfflineReadonlyContext === "function" ? refreshOfflineReadonlyContext() : null]);
    if (typeof refreshAll === "function") void refreshAll();
  } catch (err) {
    const msg = /409|OFFLINE_MODE_UNSUPPORTED/i.test(String(err && (err.status || err.message || err)))
      ? "纯离线只读模式下已锁定写操作 (409)"
      : friendlyError(err);
    showToast("删除批次失败：" + msg, "error");
  }
}
