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
function _offFmtNs(ns) {
  const v = Number(ns || 0);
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
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
  return (n / (1024 * 1024)).toFixed(2) + " MiB";
}
function _offFmtNum(val, suffix, digits) {
  if (val === null || val === undefined || val === "") return "—";
  const n = Number(val);
  if (!Number.isFinite(n)) return "—";
  const dec = typeof digits === "number" ? digits : 2;
  const text = Number.isInteger(n) && dec === 0 ? String(n) : n.toFixed(dec).replace(/\.?0+$/, "");
  return text + (suffix || "");
}

function renderOfflineSvgChart(points, seriesDefs, timeKey, options) {
  if (!Array.isArray(points) || !points.length) {
    return '<div class="muted-note">当前时间窗口无有效指标采样点</div>';
  }
  const opts = options || {};
  const isCountMode = opts.yMode === "count" || (opts.yMode !== "percent" && seriesDefs.every((sd) => Boolean(sd.autoScale)));
  const unit = opts.unit !== undefined ? String(opts.unit) : (isCountMode ? "" : "%");
  const w = 760, h = 188, padL = 48, padR = 16, padT = 16, padB = 28;
  const xs = points.map((p) => Number(p[timeKey] || p.bucket_ts_ns || p.ts_ns || 0));
  const minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs);
  const spanX = Math.max(1, maxX - minX);
  let maxY = isCountMode ? 1 : 100;
  let observedMax = 0;
  seriesDefs.forEach((sd) => {
    points.forEach((p) => {
      const v = Number(p[sd.key]);
      if (Number.isFinite(v) && v > observedMax) observedMax = v;
    });
  });
  if (isCountMode) {
    maxY = observedMax > 0 ? Math.max(1, Math.ceil(observedMax * 1.15)) : 1;
  } else if (observedMax > 100 && seriesDefs.some((sd) => sd.autoScale)) {
    maxY = Math.ceil(observedMax * 1.1);
  }
  const sx = (x) => padL + ((x - minX) / spanX) * (w - padL - padR);
  const sy = (y) => h - padB - (Math.max(0, Math.min(maxY, y)) / maxY) * (h - padT - padB);
  const paths = seriesDefs.map((sd) => {
    const segs = [];
    points.forEach((p, idx) => {
      const val = p[sd.key];
      if (val === null || val === undefined || !Number.isFinite(Number(val))) return;
      segs.push((segs.length ? "L" : "M") + sx(xs[idx]).toFixed(1) + "," + sy(Number(val)).toFixed(1));
    });
    return segs.length ? '<path d="' + segs.join(" ") + '" fill="none" stroke="' + sd.color + '" stroke-width="2" />' : "";
  }).join("");

  const midY = maxY / 2;
  const yMidPx = sy(midY).toFixed(1);
  const grid =
    '<line x1="' + padL + '" y1="' + padT + '" x2="' + (w - padR) + '" y2="' + padT + '" stroke="currentColor" stroke-opacity="0.12" stroke-dasharray="3,3" />' +
    '<line x1="' + padL + '" y1="' + yMidPx + '" x2="' + (w - padR) + '" y2="' + yMidPx + '" stroke="currentColor" stroke-opacity="0.14" stroke-dasharray="3,3" />' +
    '<line x1="' + padL + '" y1="' + (h - padB) + '" x2="' + (w - padR) + '" y2="' + (h - padB) + '" stroke="currentColor" stroke-opacity="0.28" />';
  const fmtTick = (v) => (isCountMode ? _offFmtNum(v, unit, v < 10 ? 1 : 0) : Math.round(v) + unit);
  const legend = seriesDefs.map((sd) => '<span class="off-legend-item"><i style="background:' + sd.color + '"></i>' + _offEsc(sd.label) + '</span>').join("");
  Object.keys(_offChartRegistry).forEach((oldId) => {
    if (!document.querySelector('.off-chart-wrap[data-off-chart-id="' + oldId + '"]')) {
      delete _offChartRegistry[oldId];
    }
  });
  const chartId = "off_ch_" + (++_offChartSeq);
  _offChartRegistry[chartId] = { points, seriesDefs, xs, minX, spanX, padL, padR, w, h, padT, padB, unit };

  return '<div class="off-chart-wrap" data-off-chart-id="' + chartId + '">' +
    '<div class="off-chart-legend">' + legend + '</div>' +
    '<svg viewBox="0 0 ' + w + ' ' + h + '" class="off-svg-chart" role="img" aria-label="离线长期趋势图">' +
      grid +
      '<text x="4" y="' + (padT + 4) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(fmtTick(maxY)) + '</text>' +
      '<text x="4" y="' + (Number(yMidPx) + 4) + '" font-size="10" fill="currentColor" opacity="0.65">' + _offEsc(fmtTick(midY)) + '</text>' +
      '<text x="4" y="' + (h - padB) + '" font-size="10" fill="currentColor" opacity="0.7">0' + _offEsc(unit) + '</text>' +
      '<text x="' + padL + '" y="' + (h - 8) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(_offFmtNs(minX).slice(5, 16)) + '</text>' +
      '<text x="' + (w - padR - 78) + '" y="' + (h - 8) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(_offFmtNs(maxX).slice(5, 16)) + '</text>' +
      paths +
      '<line class="off-chart-cursor" x1="0" y1="' + padT + '" x2="0" y2="' + (h - padB) + '" stroke="currentColor" stroke-opacity="0.45" stroke-dasharray="2,2" visibility="hidden" />' +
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
  if (cursor) {
    cursor.setAttribute("x1", snapX.toFixed(1));
    cursor.setAttribute("x2", snapX.toFixed(1));
    cursor.setAttribute("visibility", "visible");
  }
  const rows = meta.seriesDefs.map((sd) => {
    const val = pt[sd.key];
    return '<div><span style="color:' + sd.color + '">●</span> ' + _offEsc(sd.label) + '：<strong>' + _offEsc(_offFmtNum(val, meta.unit, 2)) + '</strong></div>';
  }).join("");
  tip.innerHTML = '<div><strong>' + _offEsc(_offFmtNs(meta.xs[bestIdx])) + '</strong></div>' + rows;
  tip.hidden = false;
  const wrapRect = wrap.getBoundingClientRect();
  const leftPx = Math.min(wrapRect.width - tip.offsetWidth - 8, Math.max(8, ev.clientX - wrapRect.left + 12));
  tip.style.left = leftPx + "px";
  tip.style.top = "26px";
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
    const resp = await fetchJson("/v1/mirrors/batches?limit=200");
    const items = Array.isArray(resp.items) ? resp.items : [];
    state.offline.snapshots = items.map(_mirrorBatchToSnapshot);
    if (!state.offline.activeSnapshotId || !state.offline.snapshots.some((s) => s.snapshot_id === state.offline.activeSnapshotId)) {
      const active = items.find((b) => b.is_active) || items[0];
      state.offline.activeSnapshotId = active ? String(active.batch_id) : "";
    }
    return state.offline.snapshots;
  } catch (_) {
    return [];
  }
}
async function selectOfflineSnapshot(snapshotId) {
  const sid = String(snapshotId || "");
  state.offline.activeSnapshotId = sid;
  state.offline.cache = {};
  if (sid) {
    try { await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/activate", { method: "POST" }); } catch (_) {}
    if (typeof refreshAll === "function") { try { await refreshAll(); } catch (_) {} }
  }
  await loadOfflineSnapshots();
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
  } else if (tabName === "compare") {
    void populateOfflineCompare();
  } else if (tabName === "metrics") {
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
  if (!l || !r) { out.innerHTML = '<div class="muted-note">请先选择两个镜像批次。</div>'; return; }
  out.innerHTML = '<div class="muted-note">正在对比…</div>';
  try {
    const data = await fetchJson("/v1/mirrors/compare?left=" + encodeURIComponent(l) + "&right=" + encodeURIComponent(r));
    out.innerHTML = _renderMirrorDiffHtml(data);
  } catch (err) {
    out.innerHTML = '<div class="muted-note">对比失败：' + _offEsc(err && err.message ? err.message : err) + '</div>';
  }
}
function _renderMirrorDiffHtml(data) {
  if (!data || typeof data !== "object") return '<div class="muted-note">无对比结果</div>';
  const summary = data.summary || {};
  const changes = data.changes || {};
  const parts = [];
  parts.push('<div class="off-kv-strip"><span>左侧 <strong>' + _offEsc(data.left_id || data.left_snapshot_id || "") + '</strong></span><span>右侧 <strong>' + _offEsc(data.right_id || data.right_snapshot_id || "") + '</strong></span></div>');
  const summaryKeys = Object.keys(summary || {});
  if (summaryKeys.length) {
    parts.push('<table class="data-table"><thead><tr><th>指标</th><th>左侧</th><th>右侧</th><th>变化</th></tr></thead><tbody>' + summaryKeys.map((k) => {
      const row = summary[k] || {};
      const left = row.left !== undefined ? row.left : row.left_value;
      const right = row.right !== undefined ? row.right : row.right_value;
      const delta = row.delta !== undefined ? row.delta : row.diff;
      return '<tr><td>' + _offEsc(k) + '</td><td>' + _offEsc(left === undefined ? "—" : left) + '</td><td>' + _offEsc(right === undefined ? "—" : right) + '</td><td>' + _offEsc(delta === undefined ? "—" : delta) + '</td></tr>';
    }).join("") + '</tbody></table>');
  }
  const changeKeys = Object.keys(changes || {});
  if (changeKeys.length) {
    parts.push('<div class="offline-section-card"><h3>差异明细</h3>' + changeKeys.map((k) => {
      const block = changes[k];
      const rows = Array.isArray(block) ? block : (Array.isArray(block && block.items) ? block.items : []);
      if (!rows.length) return '';
      return '<details><summary>' + _offEsc(k) + '（' + _offEsc(rows.length) + '）</summary><pre class="detail-env-cmd" translate="no">' + _offEsc(JSON.stringify(rows, null, 2)) + '</pre></details>';
    }).join("") + '</div>');
  }
  return parts.join("") || '<pre class="detail-env-cmd">' + _offEsc(JSON.stringify(data, null, 2)) + '</pre>';
}
function refreshOfflineReadonlyContext() {
  return loadOfflineSnapshots().then(() => {
    if (state.view !== "offline") return;
    const activeTab = document.querySelector("[data-offline-detail-tab].is-active");
    const tab = activeTab ? activeTab.getAttribute("data-offline-detail-tab") : "";
    if (tab) showOfflineReadonlyTab(tab);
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
    if (target.closest("#btn-offline-compare-run")) { void runOfflineCompare(); }
  });
  view.addEventListener("mousemove", (ev) => {
    if (ev.target instanceof Element && ev.target.closest(".off-chart-wrap")) _handleOfflineChartHover(ev);
  });
  if (typeof wireOfflineNodesUi === "function") wireOfflineNodesUi();
  if (typeof wireOfflineServicesUi === "function") wireOfflineServicesUi();
}
