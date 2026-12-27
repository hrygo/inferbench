"use strict";
// Offline mirror instance metrics table and lazy series rendering.
let _offSparkSeq = 0;

function _metricsNum(v) {
  if (typeof _offNum === "function") return _offNum(v);
  if (v === null || v === undefined || typeof v === "boolean") return NaN;
  if (typeof v === "string" && v.trim() === "") return NaN;
  const n = Number(v);
  return Number.isFinite(n) ? n : NaN;
}
function buildSparklineSvg(points, field, color) {
  const vals = (points || []).map((p) => _metricsNum(p && p[field])).filter((v) => Number.isFinite(v));
  if (vals.length < 2) return "";
  const min = Math.min.apply(null, vals);
  const max = Math.max.apply(null, vals);
  const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
  const isFlat = max === min;
  const span = isFlat ? 1 : (max - min);
  const w = 260;
  const h = 60;
  const padX = 5;
  const padY = 7;
  const toY = (v) => (isFlat ? h / 2 : h - padY - ((v - min) / span) * (h - padY * 2));
  let maxIdx = 0;
  const pts = vals.map((v, idx) => {
    if (v > vals[maxIdx]) maxIdx = idx;
    const x = (idx / (vals.length - 1)) * (w - padX * 2) + padX;
    const y = toY(v);
    return { x, y, str: x.toFixed(1) + "," + y.toFixed(1) };
  });
  const avgY = toY(avg);
  const line = pts.map((p) => p.str).join(" ");
  const area = padX + "," + (h - padY) + " " + line + " " + (w - padX) + "," + (h - padY);
  const gid = "off_sp_" + (++_offSparkSeq);
  const peakPt = pts[maxIdx];
  const lastPt = pts[pts.length - 1];
  return '<svg class="offline-sparkline" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="xMidYMid meet" aria-hidden="true">' +
    '<defs><linearGradient id="' + gid + '" x1="0" y1="0" x2="0" y2="1">' +
      '<stop offset="0%" stop-color="' + color + '" stop-opacity="0.22" />' +
      '<stop offset="100%" stop-color="' + color + '" stop-opacity="0.0" />' +
    '</linearGradient></defs>' +
    '<line x1="' + padX + '" y1="' + avgY.toFixed(1) + '" x2="' + (w - padX) + '" y2="' + avgY.toFixed(1) + '" stroke="var(--border-strong)" stroke-width="1" stroke-dasharray="3,3" />' +
    '<polygon fill="url(#' + gid + ')" points="' + area + '" />' +
    '<polyline fill="none" stroke="' + color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="' + line + '" />' +
    '<circle cx="' + peakPt.x.toFixed(1) + '" cy="' + peakPt.y.toFixed(1) + '" r="2.8" fill="var(--surface-card)" stroke="' + color + '" stroke-width="1.8" />' +
    '<circle cx="' + lastPt.x.toFixed(1) + '" cy="' + lastPt.y.toFixed(1) + '" r="3" fill="' + color + '" />' +
  '</svg>';
}
function _buildSparklineCard(points, field, label, unit, color) {
  const vals = (points || []).map((p) => _metricsNum(p && p[field])).filter((v) => Number.isFinite(v));
  if (vals.length < 2) {
    return '<div class="offline-series-card">' +
      '<div class="offline-series-head"><span class="offline-series-label">' + esc(label) + '</span><b>—</b></div>' +
      '<div class="offline-series-empty">采样点不足</div>' +
    '</div>';
  }
  const min = Math.min.apply(null, vals);
  const max = Math.max.apply(null, vals);
  const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
  const last = vals[vals.length - 1];
  const digits = unit === "%" ? 1 : (max >= 100 ? 0 : 1);
  return '<div class="offline-series-card">' +
    '<div class="offline-series-head">' +
      '<span class="offline-series-label"><i style="background:' + color + '"></i>' + esc(label) + '</span>' +
      '<b>' + last.toFixed(digits) + esc(unit) + '</b>' +
    '</div>' +
    buildSparklineSvg(points, field, color) +
    '<div class="offline-series-stats">' +
      '<span>最小 <b>' + min.toFixed(digits) + '</b></span>' +
      '<span>均值 <b>' + avg.toFixed(digits) + '</b></span>' +
      '<span>峰值 <b>' + max.toFixed(digits) + '</b></span>' +
    '</div>' +
  '</div>';
}
function _buildThroughputCell(val, maxVal) {
  const n = _metricsNum(val);
  if (!Number.isFinite(n)) return '<span>—</span>';
  const ratio = maxVal > 0 && n > 0 ? Math.max(4, Math.min(100, (n / maxVal) * 100)) : 0;
  return '<div class="off-micro-meter">' +
    '<span class="off-micro-val">' + n.toFixed(1) + '</span>' +
    '<span class="off-micro-track"><i class="off-micro-fill is-accent" style="width:' + ratio.toFixed(1) + '%"></i></span>' +
  '</div>';
}
function _buildLatencyCell(val) {
  const n = _metricsNum(val);
  if (!Number.isFinite(n)) return '<span>—</span>';
  const tone = n >= 800 ? "danger" : (n >= 200 ? "warn" : "ok");
  return '<span class="off-latency-val off-latency--' + tone + '"><i class="off-status-dot"></i>' + n.toFixed(1) + '</span>';
}
function _buildQueueRatioCell(runVal, waitVal) {
  const r = _metricsNum(runVal);
  const w = _metricsNum(waitVal);
  const rValid = Number.isFinite(r);
  const wValid = Number.isFinite(w);
  const rText = rValid ? r.toFixed(0) : "—";
  const wText = wValid ? w.toFixed(0) : "—";
  const rSafe = rValid ? Math.max(0, r) : 0;
  const wSafe = wValid ? Math.max(0, w) : 0;
  const total = rSafe + wSafe;
  const rPct = total > 0 ? (rSafe / total) * 100 : 0;
  const wPct = total > 0 ? (wSafe / total) * 100 : 0;
  const waitCls = wValid && w > 0 ? " is-waiting" : "";
  return '<div class="off-micro-meter">' +
    '<span class="off-pair-val"><b>' + rText + '</b><span class="off-pair-sep">/</span><span class="off-pair-wait' + waitCls + '">' + wText + '</span></span>' +
    '<span class="off-micro-track off-micro-track--split">' +
      '<i class="off-micro-fill is-accent" style="width:' + rPct.toFixed(1) + '%"></i>' +
      '<i class="off-micro-fill is-danger" style="width:' + wPct.toFixed(1) + '%"></i>' +
    '</span>' +
  '</div>';
}
function renderInstanceMetricsTable() {
  const m = offlineState.metrics;
  const tbody = $("offline-instance-tbody");
  const pagerInfo = $("offline-metrics-pager-info");
  const prevBtn = $("btn-offline-metrics-prev");
  const nextBtn = $("btn-offline-metrics-next");
  if (!tbody) return;
  if (!m.batchId || !m.items.length) {
    tbody.innerHTML = '<tr><td colspan="7"><div class="offline-empty-state"><span>当前批次暂无分实例指标记录。</span></div></td></tr>';
    if (pagerInfo) pagerInfo.textContent = "0 条记录";
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    return;
  }
  const maxTokS = m.items.reduce((acc, r) => {
    const v = _metricsNum(r && r.output_tok_s_avg);
    return Number.isFinite(v) && v > acc ? v : acc;
  }, 0);
  const kvBarFn = typeof _offPercentBar === "function" ? _offPercentBar : (v) => {
    const n = _metricsNum(v);
    return Number.isFinite(n) ? n.toFixed(1) + "%" : "—";
  };
  tbody.innerHTML = m.items.map((row) => {
    const key = [row.service_id || "", row.instance_id || "", row.node_id || "", row.role || ""].join("|");
    const isExp = Boolean(m.expanded[key]);
    const series = m.seriesCache[key];
    let detailRow = "";
    if (isExp) {
      const content = !series
        ? '<div class="offline-series-loading">正在按需加载时序曲线…</div>'
        : (series.error
          ? '<div class="offline-series-error">曲线加载失败：' + esc(series.error) + '</div>'
          : '<div class="offline-series-grid">' +
              _buildSparklineCard(series.points, "output_tok_s", "输出吞吐", " tok/s", "var(--accent)") +
              _buildSparklineCard(series.points, "ttft_p99_ms", "TTFT P99", " ms", "var(--warn-solid)") +
              _buildSparklineCard(series.points, "kv_cache_pct", "KV Cache", "%", "var(--success-solid)") +
            '</div>');
      detailRow = '<tr class="offline-series-row"><td colspan="7">' + content + '</td></tr>';
    }
    return '<tr class="' + (isExp ? "is-expanded" : "") + '">' +
      '<td><button class="btn btn--ghost btn--small off-expand-btn" type="button" aria-expanded="' + (isExp ? "true" : "false") + '" data-expand-instance="' + esc(key) + '" data-inst-id="' + esc(row.instance_id || "") + '" data-svc-id="' + esc(row.service_id || "") + '" data-node-id="' + esc(row.node_id || "") + '" data-role="' + esc(row.role || "") + '">' +
        (isExp ? "收起" : "曲线") + '</button></td>' +
      '<td><div class="off-cell-stack"><strong>' + esc(row.instance_id || "—") + '</strong><span>' + esc(row.service_id || "—") + '</span></div></td>' +
      '<td><div class="off-chip-inline"><span class="off-code-chip">' + esc(row.node_id || "—") + '</span><span class="off-status-pill off-status-pill--neutral">' + esc(row.role || "unified") + '</span></div></td>' +
      '<td>' + _buildThroughputCell(row.output_tok_s_avg, maxTokS) + '</td>' +
      '<td>' + _buildLatencyCell(row.ttft_p99_ms_p95) + '</td>' +
      '<td>' + kvBarFn(row.kv_cache_pct_max) + '</td>' +
      '<td>' + _buildQueueRatioCell(row.running_reqs_max, row.waiting_reqs_max) + '</td>' +
    '</tr>' + detailRow;
  }).join("");
  const totalPages = Math.max(1, Math.ceil(m.total / m.pageSize));
  if (pagerInfo) pagerInfo.textContent = "第 " + m.page + " / " + totalPages + " 页 · 共 " + m.total + " 个实例";
  if (prevBtn) prevBtn.disabled = m.page <= 1;
  if (nextBtn) nextBtn.disabled = m.page >= totalPages;
}
async function toggleInstanceSeries(btn) {
  const m = offlineState.metrics;
  const key = btn.getAttribute("data-expand-instance") || "";
  if (!key) return;
  const reqBatchId = m.batchId;
  if (!m.expanded[key] && !reqBatchId) return;
  m.expanded[key] = !m.expanded[key];
  renderInstanceMetricsTable();
  if (!m.expanded[key] || m.seriesCache[key] || !reqBatchId) return;
  if (!m._seriesReqSeq) m._seriesReqSeq = {};
  const reqSeq = (m._seriesReqSeq[key] || 0) + 1;
  m._seriesReqSeq[key] = reqSeq;
  const instId = btn.getAttribute("data-inst-id") || "";
  const qs = new URLSearchParams({ max_points: "300" });
  if (btn.getAttribute("data-svc-id")) qs.set("service_id", btn.getAttribute("data-svc-id"));
  if (btn.getAttribute("data-node-id")) qs.set("node_id", btn.getAttribute("data-node-id"));
  if (btn.getAttribute("data-role")) qs.set("role", btn.getAttribute("data-role"));
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(reqBatchId) + "/metrics/instances/" + encodeURIComponent(instId) + "/series?" + qs.toString());
    if (m.batchId !== reqBatchId || m._seriesReqSeq[key] !== reqSeq) return;
    m.seriesCache[key] = { points: Array.isArray(data.points) ? data.points : [] };
  } catch (err) {
    if (m.batchId !== reqBatchId || m._seriesReqSeq[key] !== reqSeq) return;
    m.seriesCache[key] = { error: friendlyError(err), points: [] };
  }
  renderInstanceMetricsTable();
}
