"use strict";
// Offline mirror instance metrics table and lazy series rendering.
function buildSparklineSvg(points, field, color) {
  const vals = (points || []).map((p) => Number(p[field])).filter((v) => Number.isFinite(v));
  if (vals.length < 2) return '<span class="empty-note">样本不足</span>';
  const min = Math.min.apply(null, vals);
  const max = Math.max.apply(null, vals);
  const span = max - min || 1;
  const w = 220;
  const h = 44;
  const coords = vals.map((v, idx) => {
    const x = (idx / (vals.length - 1)) * (w - 8) + 4;
    const y = h - 4 - ((v - min) / span) * (h - 8);
    return x.toFixed(1) + "," + y.toFixed(1);
  }).join(" ");
  return '<svg class="offline-sparkline" viewBox="0 0 ' + w + ' ' + h + '" width="' + w + '" height="' + h + '" aria-hidden="true">' +
    '<polyline fill="none" stroke="' + color + '" stroke-width="1.8" points="' + coords + '" /></svg>';
}
function renderInstanceMetricsTable() {
  const m = offlineState.metrics;
  const tbody = $("offline-instance-tbody");
  const pagerInfo = $("offline-metrics-pager-info");
  const prevBtn = $("btn-offline-metrics-prev");
  const nextBtn = $("btn-offline-metrics-next");
  if (!tbody) return;
  if (!m.batchId || !m.items.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty-note">当前批次暂无分实例指标记录。</td></tr>';
    if (pagerInfo) pagerInfo.textContent = "0 条记录";
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    return;
  }
  const fmt = (v, d) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(d));
  tbody.innerHTML = m.items.map((row) => {
    const key = [row.service_id || "", row.instance_id || "", row.node_id || "", row.role || ""].join("|");
    const isExp = Boolean(m.expanded[key]);
    const series = m.seriesCache[key];
    let detailRow = "";
    if (isExp) {
      const content = !series
        ? '<span class="empty-note">正在按需加载时序曲线…</span>'
        : (series.error
          ? '<span class="empty-note">曲线加载失败：' + esc(series.error) + '</span>'
          : '<div class="offline-series-grid">' +
              '<div><span>输出吞吐 (tok/s)</span>' + buildSparklineSvg(series.points, "output_tok_s", "var(--accent)") + '</div>' +
              '<div><span>TTFT P99 (ms)</span>' + buildSparklineSvg(series.points, "ttft_p99_ms", "var(--warn-solid)") + '</div>' +
              '<div><span>KV Cache (%)</span>' + buildSparklineSvg(series.points, "kv_cache_pct", "var(--success-solid)") + '</div>' +
            '</div>');
      detailRow = '<tr class="offline-series-row"><td colspan="7">' + content + '</td></tr>';
    }
    return '<tr>' +
      '<td><button class="btn btn--ghost btn--small" type="button" data-expand-instance="' + esc(key) + '" data-inst-id="' + esc(row.instance_id || "") + '" data-svc-id="' + esc(row.service_id || "") + '" data-node-id="' + esc(row.node_id || "") + '" data-role="' + esc(row.role || "") + '">' + (isExp ? "收起" : "曲线") + '</button></td>' +
      '<td><strong>' + esc(row.instance_id || "—") + '</strong><br><small>' + esc(row.service_id || "") + '</small></td>' +
      '<td>' + esc(row.node_id || "—") + ' · ' + esc(row.role || "—") + '</td>' +
      '<td>' + fmt(row.output_tok_s_avg, 1) + '</td>' +
      '<td>' + fmt(row.ttft_p99_ms_p95, 1) + '</td>' +
      '<td>' + fmt(row.kv_cache_pct_max, 1) + '%</td>' +
      '<td>' + fmt(row.running_reqs_max, 0) + ' / ' + fmt(row.waiting_reqs_max, 0) + '</td>' +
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
  m.expanded[key] = !m.expanded[key];
  renderInstanceMetricsTable();
  if (!m.expanded[key] || m.seriesCache[key]) return;
  const instId = btn.getAttribute("data-inst-id") || "";
  const qs = new URLSearchParams({ max_points: "300" });
  if (btn.getAttribute("data-svc-id")) qs.set("service_id", btn.getAttribute("data-svc-id"));
  if (btn.getAttribute("data-node-id")) qs.set("node_id", btn.getAttribute("data-node-id"));
  if (btn.getAttribute("data-role")) qs.set("role", btn.getAttribute("data-role"));
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(m.batchId) + "/metrics/instances/" + encodeURIComponent(instId) + "/series?" + qs.toString());
    m.seriesCache[key] = { points: Array.isArray(data.points) ? data.points : [] };
  } catch (err) {
    m.seriesCache[key] = { error: friendlyError(err), points: [] };
  }
  renderInstanceMetricsTable();
}
