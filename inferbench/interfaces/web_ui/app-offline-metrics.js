"use strict";
// Offline mirror instance metrics table, latency fallback badges, shared batch cache, and lazy series rendering.
let _offSparkSeq = 0;
let _offBatchesGen = 0;
let _offBatchesInflight = null;
let _offBatchesCache = null;
let _offBatchesCacheTs = 0;

function invalidateMirrorBatchesCache() {
  _offBatchesGen += 1;
  _offBatchesInflight = null;
  _offBatchesCache = null;
  _offBatchesCacheTs = 0;
}
function fetchMirrorBatchesShared(force) {
  const now = Date.now();
  if (!force && _offBatchesCache && (now - _offBatchesCacheTs) < 2000) {
    return Promise.resolve(_offBatchesCache);
  }
  if (!force && _offBatchesInflight) return _offBatchesInflight;
  const reqGen = _offBatchesGen;
  const p = fetchJson("/v1/mirrors/batches?limit=200").then((resp) => {
    if (reqGen === _offBatchesGen) {
      _offBatchesCache = resp;
      _offBatchesCacheTs = Date.now();
    }
    if (_offBatchesInflight === p) _offBatchesInflight = null;
    return resp;
  }).catch((err) => {
    if (_offBatchesInflight === p) _offBatchesInflight = null;
    throw err;
  });
  _offBatchesInflight = p;
  return p;
}
function _metricsNum(v) {
  if (typeof _offNum === "function") return _offNum(v);
  if (v === null || v === undefined || typeof v === "boolean") return NaN;
  if (typeof v === "string" && v.trim() === "") return NaN;
  const n = Number(v);
  return Number.isFinite(n) ? n : NaN;
}
function _calcSeriesStats(vals) {
  let min = vals[0], max = vals[0], sum = 0, maxIdx = 0;
  for (let i = 0; i < vals.length; i++) {
    const v = vals[i];
    if (v < min) min = v;
    if (v > max) { max = v; maxIdx = i; }
    sum += v;
  }
  return { min, max, avg: sum / vals.length, maxIdx };
}
function _pickRowLatency(item, p95Key, engP95Key, engAvgKey) {
  if (!item) return { val: NaN, basis: "none", tag: "", tip: "" };
  const p95 = _metricsNum(item[p95Key]);
  if (Number.isFinite(p95)) {
    return { val: p95, basis: "p95", tag: "P95", tip: "压测客户端请求级实测 P95" };
  }
  const engP95 = _metricsNum(item[engP95Key]);
  if (Number.isFinite(engP95)) {
    return { val: engP95, basis: "engine_p95", tag: "引擎P95", tip: "推理引擎直方图差分估算窗口 P95（无压测请求级 P95 时回退）" };
  }
  const engAvg = _metricsNum(item[engAvgKey]);
  if (Number.isFinite(engAvg)) {
    return { val: engAvg, basis: "engine_avg", tag: "均值", tip: "推理引擎采样窗口均值（无请求级或直方图 P95 时回退）" };
  }
  return { val: NaN, basis: "none", tag: "", tip: "" };
}
function _pickSeriesMetric(points, specs) {
  const list = Array.isArray(points) ? points : [];
  for (let i = 0; i < specs.length; i++) {
    const sp = specs[i];
    let validCnt = 0;
    for (let j = 0; j < list.length; j++) {
      if (Number.isFinite(_metricsNum(list[j] && list[j][sp.field]))) {
        validCnt += 1;
        if (validCnt >= 2) return sp;
      }
    }
  }
  for (let i = 0; i < specs.length; i++) {
    const sp = specs[i];
    if (list.some((p) => Number.isFinite(_metricsNum(p && p[sp.field])))) return sp;
  }
  return specs[0];
}
function buildSparklineSvg(points, field, color) {
  const vals = (points || []).map((p) => _metricsNum(p && p[field])).filter((v) => Number.isFinite(v));
  if (vals.length < 2) return "";
  const { min, max, avg, maxIdx } = _calcSeriesStats(vals);
  const isFlat = max === min;
  const span = isFlat ? 1 : (max - min);
  const w = 260;
  const h = 60;
  const padX = 5;
  const padY = 7;
  const toY = (v) => (isFlat ? h / 2 : h - padY - ((v - min) / span) * (h - padY * 2));
  const pts = vals.map((v, idx) => {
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
    const single = vals.length === 1 ? (vals[0].toFixed(unit === "%" ? 1 : (vals[0] >= 100 ? 0 : 1)) + unit) : "—";
    return '<div class="offline-series-card">' +
      '<div class="offline-series-head"><span class="offline-series-label">' + esc(label) + '</span><b>' + esc(single) + '</b></div>' +
      '<div class="offline-series-empty">采样点不足</div>' +
    '</div>';
  }
  const { min, max, avg } = _calcSeriesStats(vals);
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
function _buildPickedLatencyCell(picked, warnMs, dangerMs) {
  const n = picked && Number.isFinite(picked.val) ? picked.val : NaN;
  if (!Number.isFinite(n)) return '<span title="该窗口无请求级采样且引擎未上报延迟直方图/计数器">—</span>';
  const tone = n >= dangerMs ? "danger" : (n >= warnMs ? "warn" : "ok");
  const tipAttr = picked.tip ? ' title="' + esc(picked.tip) + '"' : "";
  const tagHtml = picked.tag ? '<em class="off-basis-tag is-' + esc(picked.basis) + '"' + tipAttr + '>' + esc(picked.tag) + '</em>' : "";
  return '<span class="off-latency-val off-latency--' + tone + '">' +
    '<i class="off-status-dot"></i>' + n.toFixed(1) + tagHtml +
  '</span>';
}
function _buildLatencyCell(val, warnMs, dangerMs) {
  return _buildPickedLatencyCell({ val: _metricsNum(val), basis: "", tag: "", tip: "" }, warnMs, dangerMs);
}
function _formatUnavailableSeriesReason(reason) {
  if (reason === "lightweight_profile") return "当前镜像为精简规格（lightweight），导出时未打包分实例时序明细宽表，仅展示窗口汇总指标。";
  if (reason === "wide_table_excluded") return "当前镜像在导出时已关闭分实例时序宽表（include_instance_wide_table=false），仅展示窗口汇总指标。";
  return "当前镜像批次缺少分实例时序宽表文件，无法回放曲线，仅展示窗口汇总指标。";
}
function renderMetricsCoverageBanner() {
  const bar = $("offline-metrics-coverage-bar");
  if (!bar) return;
  const m = offlineState.metrics;
  if (!m.batchId || !m.items.length) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const batch = (offlineState.batches || []).find((b) => b && b.batch_id === m.batchId) || null;
  let cov = batch && batch.metrics_coverage;
  let isPageScoped = false;
  if (!cov || typeof cov !== "object") {
    isPageScoped = Number(m.total || 0) > m.items.length;
    let ttftP95 = 0, ttftEngP95 = 0, ttftEngAvg = 0, tpotEngP95 = 0, tpotEngAvg = 0, ttftAny = 0, tpotAny = 0;
    m.items.forEach((it) => {
      const tf = _pickRowLatency(it, "ttft_p95_ms", "engine_ttft_win_p95_ms", "engine_ttft_win_avg_ms");
      const tp = _pickRowLatency(it, "tpot_p95_ms", "engine_tpot_win_p95_ms", "engine_tpot_win_avg_ms");
      if (tf.basis === "p95") ttftP95 += 1;
      else if (tf.basis === "engine_p95") ttftEngP95 += 1;
      else if (tf.basis === "engine_avg") ttftEngAvg += 1;
      if (tp.basis === "engine_p95") tpotEngP95 += 1;
      else if (tp.basis === "engine_avg") tpotEngAvg += 1;
      if (tf.basis !== "none") ttftAny += 1;
      if (tp.basis !== "none") tpotAny += 1;
    });
    cov = {
      total_instances: m.items.length,
      ttft_p95_count: ttftP95,
      ttft_engine_p95_count: ttftEngP95,
      ttft_engine_avg_count: ttftEngAvg,
      tpot_engine_p95_count: tpotEngP95,
      tpot_engine_avg_count: tpotEngAvg,
      ttft_any_count: ttftAny,
      tpot_any_count: tpotAny,
      has_wide_series: !batch || String(batch.profile || "standard").toLowerCase() !== "lightweight",
      profile: (batch && batch.profile) || "standard"
    };
  }
  const tot = Number(cov.total_instances || 0);
  const ttftAny = Number(cov.ttft_any_count || 0);
  const tpotAny = Number(cov.tpot_any_count || 0);
  const hasWide = cov.has_wide_series !== false;
  const hasFallback =
    Number(cov.ttft_engine_p95_count || 0) > 0 ||
    Number(cov.ttft_engine_avg_count || 0) > 0 ||
    Number(cov.tpot_engine_p95_count || 0) > 0 ||
    Number(cov.tpot_engine_avg_count || 0) > 0;
  if (tot <= 0 || (ttftAny === tot && tpotAny === tot && !hasFallback && hasWide)) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const notes = [];
  notes.push((isPageScoped ? "当前页延迟覆盖" : "延迟覆盖") + "：TTFT " + ttftAny + "/" + tot + " · TPOT " + tpotAny + "/" + tot);
  if (hasFallback) notes.push("无压测请求级 P95 的实例已自动回退展示「引擎P95」或「均值」口径标签");
  if (ttftAny < tot || tpotAny < tot) notes.push("显示「—」代表采样窗口内无活跃请求增量或引擎未暴露对应延迟指标");
  if (!hasWide) notes.push("当前批次未包含分实例时序宽表（历史曲线不可展开）");
  bar.hidden = false;
  bar.innerHTML = '<span class="offline-coverage-dot"></span><span>' + esc(notes.join("；")) + '。</span>';
}
function renderInstanceMetricsTable() {
  const m = offlineState.metrics;
  const tbody = $("offline-instance-tbody");
  const pagerInfo = $("offline-metrics-pager-info");
  const prevBtn = $("btn-offline-metrics-prev");
  const nextBtn = $("btn-offline-metrics-next");
  if (!tbody) return;
  if (tbody.classList && typeof tbody.classList.toggle === "function") {
    tbody.classList.toggle("is-loading", Boolean(m.loading));
  }
  renderMetricsCoverageBanner();
  if (m.loading && !m.items.length) {
    tbody.innerHTML = '<tr><td colspan="8"><div class="offline-empty-state"><span>正在加载分实例指标…</span></div></td></tr>';
    return;
  }
  if (!m.batchId || !m.items.length) {
    tbody.innerHTML = '<tr><td colspan="8"><div class="offline-empty-state"><span>当前批次暂无分实例指标记录。</span></div></td></tr>';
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
  const ttftSpecs = [
    { field: "ttft_p95_ms", label: "TTFT P95" },
    { field: "engine_ttft_win_p95_ms", label: "TTFT (引擎P95)" },
    { field: "engine_ttft_win_avg_ms", label: "TTFT (均值)" }
  ];
  const tpotSpecs = [
    { field: "tpot_p95_ms", label: "TPOT P95" },
    { field: "engine_tpot_win_p95_ms", label: "TPOT (引擎P95)" },
    { field: "engine_tpot_win_avg_ms", label: "TPOT (均值)" }
  ];
  tbody.innerHTML = m.items.map((row) => {
    const key = [row.service_id || "", row.instance_id || "", row.node_id || "", row.role || ""].join("|");
    const isExp = Boolean(m.expanded[key]);
    const series = m.seriesCache[key];
    let detailRow = "";
    if (isExp) {
      let content = "";
      if (!series) {
        content = '<div class="offline-series-loading">正在按需加载时序曲线…</div>';
      } else if (series.error) {
        content = '<div class="offline-series-error">曲线加载失败：' + esc(series.error) + '</div>';
      } else if (series.seriesAvailable === false) {
        content = '<div class="offline-series-empty">' + esc(_formatUnavailableSeriesReason(series.unavailableReason)) + '</div>';
      } else {
        const tfSpec = _pickSeriesMetric(series.points, ttftSpecs);
        const tpSpec = _pickSeriesMetric(series.points, tpotSpecs);
        content = '<div class="offline-series-grid">' +
          _buildSparklineCard(series.points, "output_tok_s", "输出吞吐", " tok/s", "var(--accent)") +
          _buildSparklineCard(series.points, tfSpec.field, tfSpec.label, " ms", "var(--warn-solid)") +
          _buildSparklineCard(series.points, tpSpec.field, tpSpec.label, " ms", "#0284C7") +
          _buildSparklineCard(series.points, "engine_kv_cache_usage_pct", "KV Cache", "%", "var(--success-solid)") +
        '</div>';
      }
      detailRow = '<tr class="offline-series-row"><td colspan="8">' + content + '</td></tr>';
    }
    const instText = String(row.instance_id || "—");
    const svcText = String(row.service_id || "—");
    const nodeText = String(row.node_id || "—");
    const roleText = String(row.role || "unified");
    const hostMeta = [row.host_ip || "", row.listen_port || row.port ? (":" + (row.listen_port || row.port)) : ""].filter(Boolean).join("");
    const ttftPicked = _pickRowLatency(row, "ttft_p95_ms", "engine_ttft_win_p95_ms", "engine_ttft_win_avg_ms");
    const tpotPicked = _pickRowLatency(row, "tpot_p95_ms", "engine_tpot_win_p95_ms", "engine_tpot_win_avg_ms");
    return '<tr class="' + (isExp ? "is-expanded" : "") + '">' +
      '<td><button class="btn btn--secondary btn--small off-expand-btn" type="button" aria-expanded="' + (isExp ? "true" : "false") + '" data-expand-instance="' + esc(key) + '" data-inst-id="' + esc(row.instance_id || "") + '" data-svc-id="' + esc(row.service_id || "") + '" data-node-id="' + esc(row.node_id || "") + '" data-role="' + esc(row.role || "") + '">' +
        (isExp ? "收起曲线" : "展开曲线") + '</button></td>' +
      '<td><div class="off-cell-stack"><strong class="off-cell-clamp" title="' + esc(instText) + '">' + esc(instText) + '</strong><span class="off-cell-clamp" title="' + esc(svcText + (hostMeta ? " · " + hostMeta : "")) + '">' + esc(svcText) + (hostMeta ? ' · <code class="off-inline-host">' + esc(hostMeta) + '</code>' : "") + '</span></div></td>' +
      '<td><div class="off-chip-inline"><span class="off-code-chip" title="' + esc(nodeText) + '">' + esc(nodeText) + '</span><span class="off-status-pill off-status-pill--neutral">' + esc(roleText) + '</span></div></td>' +
      '<td>' + _buildThroughputCell(row.output_tok_s_avg, maxTokS) + '</td>' +
      '<td>' + _buildPickedLatencyCell(ttftPicked, 200, 800) + '</td>' +
      '<td>' + _buildPickedLatencyCell(tpotPicked, 30, 60) + '</td>' +
      '<td>' + kvBarFn(row.kv_cache_pct_peak) + '</td>' +
      '<td>' + kvBarFn(row.hbm_pct_peak) + '</td>' +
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
  const qs = new URLSearchParams({ instance_id: instId, max_points: "300" });
  if (btn.getAttribute("data-svc-id")) qs.set("service_id", btn.getAttribute("data-svc-id"));
  if (btn.getAttribute("data-node-id")) qs.set("node_id", btn.getAttribute("data-node-id"));
  if (btn.getAttribute("data-role")) qs.set("role", btn.getAttribute("data-role"));
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(reqBatchId) + "/metrics/instances/series?" + qs.toString());
    if (m.batchId !== reqBatchId || m._seriesReqSeq[key] !== reqSeq) return;
    m.seriesCache[key] = {
      points: Array.isArray(data.points) ? data.points : [],
      seriesAvailable: data.series_available !== false,
      unavailableReason: data.unavailable_reason || ""
    };
  } catch (err) {
    if (m.batchId !== reqBatchId || m._seriesReqSeq[key] !== reqSeq) return;
    m.seriesCache[key] = { error: friendlyError(err), points: [] };
  }
  renderInstanceMetricsTable();
}
