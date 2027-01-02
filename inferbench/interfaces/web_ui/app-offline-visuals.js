"use strict";
// Unified Cobalt-Slate offline diagnostics, 8D radar, compare waterfall, and air-gap helpers (#offline / R10).
// Zero external deps, zero burgundy/magenta/purple/indigo, safe under isolated Node vm tests.

function _ovEsc(val) {
  if (typeof escapeHtml === "function") return escapeHtml(val);
  if (typeof esc === "function") return esc(val);
  return String(val === undefined || val === null ? "" : val)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _ovNum(val) {
  if (val === null || val === undefined || typeof val === "boolean") return NaN;
  if (typeof val === "string" && val.trim() === "") return NaN;
  const n = Number(val);
  return Number.isFinite(n) ? n : NaN;
}

function _ovIcon(id, cls) {
  if (typeof iconSvg === "function") return iconSvg(id, cls || "ui-icon--xs");
  return '<svg class="ui-icon ' + _ovEsc(cls || "ui-icon--xs") + '" viewBox="0 0 24 24" aria-hidden="true"><use href="#' + _ovEsc(id) + '"></use></svg>';
}

function renderAirGappedBannerHtml(isOffline, activeBatch) {
  if (!isOffline) return "";
  const batchTxt = activeBatch && activeBatch.batch_id
    ? ("已挂载只读快照 " + _ovEsc(activeBatch.bundle_label || activeBatch.batch_id))
    : "尚未挂载镜像快照，请先在「导入镜像」上传 .tar.gz";
  return '<div class="off-airgap-inner">' +
    '<span class="off-airgap-badge">' + _ovIcon("ic-lock", "ui-icon--xs") + '<span>离线只读模式</span></span>' +
    '<span class="off-airgap-copy">mirror.db 只读验签隔离运行，在线集群导出与写操作已锁定（接口返回 409）。' + batchTxt + '。</span>' +
  '</div>';
}

function _ovGateCard(label, status, valueTxt, hintTxt) {
  const tone = status === "PASS" ? "is-ok" : (status === "WARN" ? "is-warn" : (status === "FAIL" ? "is-danger" : "is-neutral"));
  const badge = status === "PASS" ? "通过" : (status === "WARN" ? "关注" : (status === "FAIL" ? "告警" : "待采集"));
  return '<div class="off-gate-card ' + tone + '">' +
    '<div class="off-gate-top"><span>' + _ovEsc(label) + '</span><em>' + _ovEsc(badge) + '</em></div>' +
    '<strong>' + _ovEsc(valueTxt) + '</strong>' +
    '<small>' + _ovEsc(hintTxt) + '</small>' +
  '</div>';
}

function renderOfflineDiagHeroHtml(batch, metricsItems, nodes, services) {
  const items = Array.isArray(metricsItems) ? metricsItems : [];
  const nodeList = Array.isArray(nodes) ? nodes : [];
  const svcList = Array.isArray(services) ? services : [];
  if (!batch || !batch.batch_id) {
    return '<div class="off-diag-empty">' +
      _ovIcon("ic-chart", "ui-icon--sm") +
      '<span>导入或激活一个镜像切片后，自动生成 S0/S1 六门禁与 8 维题集雷达诊断。</span>' +
    '</div>';
  }

  const hbmVals = items.map((r) => _ovNum(r && r.hbm_pct_peak)).filter(Number.isFinite);
  if (!hbmVals.length) {
    nodeList.forEach((n) => {
      const rt = n && n.runtime_summary ? n.runtime_summary : {};
      const v = _ovNum(rt.hbm_peak_pct !== undefined ? rt.hbm_peak_pct : n.hbm_peak_pct);
      if (Number.isFinite(v)) hbmVals.push(v);
    });
  }
  const hbmMax = hbmVals.length ? Math.max.apply(null, hbmVals) : NaN;
  const hbmStatus = !Number.isFinite(hbmMax) ? "PENDING" : (hbmMax >= 92 ? "FAIL" : (hbmMax >= 85 ? "WARN" : "PASS"));

  const kvVals = items.map((r) => _ovNum(r && r.kv_cache_pct_peak)).filter(Number.isFinite);
  if (!kvVals.length) {
    svcList.forEach((s) => {
      const sn = s && s.telemetry_snapshot ? s.telemetry_snapshot : {};
      const v = _ovNum(sn.engine_kv_cache_usage_pct !== undefined ? sn.engine_kv_cache_usage_pct : sn.kv_cache_pct_peak);
      if (Number.isFinite(v)) kvVals.push(v);
    });
  }
  const kvMax = kvVals.length ? Math.max.apply(null, kvVals) : NaN;
  const kvStatus = !Number.isFinite(kvMax) ? "PENDING" : (kvMax >= 95 ? "FAIL" : (kvMax >= 80 ? "WARN" : "PASS"));

  const cov = batch.metrics_coverage && typeof batch.metrics_coverage === "object" ? batch.metrics_coverage : null;
  const totalInst = cov ? Number(cov.total_instances || 0) : items.length;
  const ttftAny = cov
    ? Number(cov.ttft_any_count || 0)
    : items.filter((r) => r && (Number.isFinite(_ovNum(r.ttft_p95_ms)) || Number.isFinite(_ovNum(r.engine_ttft_win_p95_ms)) || Number.isFinite(_ovNum(r.engine_ttft_win_avg_ms)))).length;
  const covPct = totalInst > 0 ? Math.round((ttftAny / totalInst) * 100) : NaN;
  const covStatus = !Number.isFinite(covPct) ? "PENDING" : (covPct >= 80 ? "PASS" : (covPct >= 40 ? "WARN" : "FAIL"));

  const retVals = items.map((r) => _ovNum(r && r.retracted_delta)).filter(Number.isFinite);
  const retSum = retVals.length ? retVals.reduce((a, b) => a + b, 0) : NaN;
  const retStatus = !Number.isFinite(retSum) ? "PENDING" : (retSum > 0 ? "FAIL" : "PASS");

  const nodeCnt = Number((batch.counts && batch.counts.nodes) || nodeList.length || 0);
  const svcCnt = Number((batch.counts && batch.counts.services) || svcList.length || 0);
  const s0Status = nodeCnt > 0 ? "PASS" : (svcCnt > 0 ? "WARN" : "PENDING");
  const redacted = batch.auto_redact !== false && String(batch.sensitivity_mode || "redacted") !== "none";
  const schemaVer = String(batch.schema_version || "inferbench.mirror.v2");
  const gates = [
    _ovGateCard("S0 探活", s0Status, nodeCnt + " 节点 · " + svcCnt + " 服务", "来自镜像元数据与清单"),
    _ovGateCard("HBM 水位", hbmStatus, Number.isFinite(hbmMax) ? hbmMax.toFixed(1) + "%" : "未采集", "警戒 85% · 熔断 92%"),
    _ovGateCard("KV 占用", kvStatus, Number.isFinite(kvMax) ? kvMax.toFixed(1) + "%" : "未采集", "警戒 80% · 熔断 95%"),
    _ovGateCard("延迟覆盖", covStatus, Number.isFinite(covPct) ? covPct + "% (" + ttftAny + "/" + totalInst + ")" : "待导入", "含请求级 P95 与引擎回退"),
    _ovGateCard("退化增量", retStatus, Number.isFinite(retSum) ? String(Math.round(retSum)) : "未采集", "Retracted 累计增量"),
    _ovGateCard("脱敏验签", redacted ? "PASS" : "WARN", redacted ? "已校验" : "原始 IP", schemaVer),
  ];

  const passCnt = [s0Status, hbmStatus, kvStatus, covStatus, retStatus, redacted ? "PASS" : "WARN"].filter((s) => s === "PASS").length;
  const failCnt = [s0Status, hbmStatus, kvStatus, covStatus, retStatus].filter((s) => s === "FAIL").length;
  const verdict = failCnt > 0 ? "存在告警项" : (passCnt >= 4 ? "整体健康" : "数据待补齐");
  const verdictCls = failCnt > 0 ? "is-danger" : (passCnt >= 4 ? "is-ok" : "is-warn");

  return '<div class="off-diag-hero">' +
    '<div class="off-diag-head">' +
      '<div>' +
        '<div class="off-diag-title-row"><h3>批次只读诊断摘要</h3><span class="off-diag-verdict ' + verdictCls + '">' + _ovEsc(verdict) + ' · ' + passCnt + '/6 通过</span></div>' +
        '<span class="off-diag-sub">当前切片：' + _ovEsc(batch.bundle_label || batch.batch_id) + ' · 来源 ' + _ovEsc(batch.source_cluster_id || "未知") + '</span>' +
      '</div>' +
    '</div>' +
    '<div class="off-diag-grid">' +
      '<div class="off-gates-grid">' + gates.join("") + '</div>' +
      '<div class="off-radar-card">' + renderOfflineEightDimRadarSvg(batch, null) + '</div>' +
    '</div>' +
  '</div>';
}

const _OFF_RADAR_AXES = [
  ["general", "通用理解"],
  ["reasoning", "逻辑推理"],
  ["coding", "代码生成"],
  ["math", "数学演算"],
  ["long_context", "长上下文"],
  ["tool_call", "工具调用"],
  ["instruction", "指令遵循"],
  ["zh_knowledge", "中文知识"],
];

function _extractEightDimScores(batch, studySummary) {
  const sources = [
    studySummary && studySummary.dimension_scores,
    studySummary && studySummary.radar_scores,
    batch && batch.quality_radar,
    batch && batch.eval_8d_scores,
    batch && batch.summary && batch.summary.quality_radar,
  ];
  for (let i = 0; i < sources.length; i += 1) {
    const src = sources[i];
    if (!src || typeof src !== "object") continue;
    const vals = _OFF_RADAR_AXES.map(([k, lbl]) => {
      const raw = src[k] !== undefined ? src[k] : src[lbl];
      const n = _ovNum(raw);
      return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : NaN;
    });
    if (vals.some(Number.isFinite)) return vals;
  }
  return null;
}

function renderOfflineEightDimRadarSvg(batch, studySummary) {
  const cx = 136, cy = 104, rMax = 68;
  const n = _OFF_RADAR_AXES.length;
  const angleOf = (i) => (-Math.PI / 2) + (i * 2 * Math.PI) / n;
  const ptOf = (i, ratio) => {
    const a = angleOf(i);
    return [(cx + Math.cos(a) * rMax * ratio).toFixed(1), (cy + Math.sin(a) * rMax * ratio).toFixed(1)];
  };

  const rings = [0.25, 0.5, 0.75, 1].map((lvl) => {
    const pts = _OFF_RADAR_AXES.map((_, i) => ptOf(i, lvl).join(",")).join(" ");
    return '<polygon points="' + pts + '" class="off-radar-ring" />';
  }).join("");
  const spokes = _OFF_RADAR_AXES.map(([, lbl], i) => {
    const [ex, ey] = ptOf(i, 1);
    const [lx, ly] = ptOf(i, 1.24);
    const anchor = Math.abs(Math.cos(angleOf(i))) < 0.2 ? "middle" : (Math.cos(angleOf(i)) > 0 ? "start" : "end");
    return '<line x1="' + cx + '" y1="' + cy + '" x2="' + ex + '" y2="' + ey + '" class="off-radar-spoke" />' +
      '<text x="' + lx + '" y="' + (Number(ly) + 3.5).toFixed(1) + '" text-anchor="' + anchor + '" class="off-radar-label">' + _ovEsc(lbl) + '</text>';
  }).join("");

  const scores = _extractEightDimScores(batch, studySummary);
  let dataPoly = "";
  let caption = "当前快照未含 8D 题集分项（导入含质量门禁批次后自动绘出）";
  if (scores) {
    const pts = scores.map((v, i) => ptOf(i, (Number.isFinite(v) ? v : 0) / 100));
    dataPoly = '<polygon points="' + pts.map((p) => p.join(",")).join(" ") + '" class="off-radar-area" />' +
      pts.map((p, i) => Number.isFinite(scores[i])
        ? '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="3" class="off-radar-dot" />'
        : "").join("");
    const valid = scores.filter(Number.isFinite);
    const avg = valid.length ? (valid.reduce((a, b) => a + b, 0) / valid.length).toFixed(1) : "—";
    caption = "500 题 8 维质量覆盖 · 均值 " + avg + " / 100";
  }

  return '<div class="off-radar-head"><strong>500 题 8 维质量雷达</strong><span>' + (scores ? "实测" : "参考轮廓") + '</span></div>' +
    '<svg class="off-radar-svg" viewBox="0 0 272 208" role="img" aria-label="8 维质量雷达图">' +
      rings + spokes + dataPoly +
    '</svg>' +
    '<p class="off-radar-caption">' + _ovEsc(caption) + '</p>';
}

function renderMirrorCompareWaterfallSvg(data) {
  if (!data || typeof data !== "object") return "";
  const rows = [];
  const pushDelta = (label, rawDelta, unit) => {
    const d = _ovNum(rawDelta);
    if (!Number.isFinite(d)) return;
    rows.push({ label, delta: d, unit: unit || "" });
  };

  if (data.topology && typeof data.topology === "object") {
    pushDelta("逻辑集群", data.topology.clusters_delta, "");
    pushDelta("推理实例", data.topology.instances_delta, "");
    pushDelta("连接边", data.topology.edges_delta, "");
  }
  if (data.nodes && Array.isArray(data.nodes.metrics) && data.nodes.metrics.length) {
    const n0 = data.nodes.metrics[0];
    pushDelta("节点 HBM Δ", n0.hbm_peak_avg_delta, "%");
    pushDelta("卡利用率 Δ", n0.card_util_avg_delta, "%");
  }
  if (data.services && Array.isArray(data.services.metrics) && data.services.metrics.length) {
    const s0 = data.services.metrics[0];
    pushDelta("服务 KV Δ", s0.kv_cache_avg_delta, "%");
    pushDelta("缓存命中 Δ", s0.cache_hit_avg_delta, "%");
    pushDelta("排队峰值 Δ", s0.queue_depth_max_delta, "");
  }
  if (!rows.length && data.summary && typeof data.summary === "object") {
    Object.keys(data.summary).slice(0, 6).forEach((k) => {
      const s = data.summary[k] || {};
      pushDelta(k, s.delta !== undefined ? s.delta : s.diff, "");
    });
  }
  if (!rows.length) return "";

  const display = rows.slice(0, 7);
  const maxAbs = Math.max(1, ...display.map((r) => Math.abs(r.delta)));
  const rowH = 26, padTop = 18, padBot = 16;
  const h = padTop + display.length * rowH + padBot;
  const centerX = 330, halfW = 170;

  const bars = display.map((r, i) => {
    const y = padTop + i * rowH;
    const len = Math.max(r.delta === 0 ? 2 : 6, (Math.abs(r.delta) / maxAbs) * halfW);
    const x = r.delta >= 0 ? centerX : (centerX - len);
    const fill = r.delta > 0 ? "#2563EB" : (r.delta < 0 ? "#D97706" : "#64748B");
    const isLatencyLike = /HBM|KV|排队/i.test(r.label);
    const tone = r.delta === 0 ? "#64748B" : (isLatencyLike ? (r.delta > 0 ? "#DC2626" : "#059669") : fill);
    const valStr = (r.delta > 0 ? "+" : "") + (Number.isInteger(r.delta) ? r.delta : r.delta.toFixed(1)) + r.unit;
    const tx = r.delta >= 0 ? (x + len + 6) : (x - 6);
    const anchor = r.delta >= 0 ? "start" : "end";
    return '<text x="148" y="' + (y + 15) + '" text-anchor="end" class="off-wf-label">' + _ovEsc(r.label) + '</text>' +
      '<rect x="' + x.toFixed(1) + '" y="' + (y + 5) + '" width="' + len.toFixed(1) + '" height="12" rx="3" fill="' + tone + '" />' +
      '<text x="' + tx.toFixed(1) + '" y="' + (y + 15) + '" text-anchor="' + anchor + '" class="off-wf-val">' + _ovEsc(valStr) + '</text>';
  }).join("");

  return '<div class="off-waterfall-card">' +
    '<div class="off-panel-card-head"><h4>关键指标差值瀑布图（B 相对 A）</h4><span class="off-panel-meta">左侧负向 · 中线为 0 · 右侧正向</span></div>' +
    '<svg class="off-waterfall-svg" viewBox="0 0 560 ' + h + '" role="img" aria-label="双快照差值瀑布图">' +
      '<line x1="' + centerX + '" y1="' + (padTop - 4) + '" x2="' + centerX + '" y2="' + (h - padBot + 2) + '" class="off-wf-axis" />' +
      bars +
    '</svg>' +
  '</div>';
}

function renderSmartCompatAssistantHtml(data, allSnapshots) {
  if (!data || typeof data !== "object") return "";
  const leftMeta = data.left || {};
  const rightMeta = data.right || {};
  const nodes = data.nodes || {};
  const svcs = data.services || {};
  const nodeMetrics = Array.isArray(nodes.metrics) ? nodes.metrics : [];
  const svcMetrics = Array.isArray(svcs.metrics) ? svcs.metrics : [];
  const clusterDiff = Boolean(leftMeta.source_cluster && rightMeta.source_cluster && leftMeta.source_cluster !== rightMeta.source_cluster);
  if (!clusterDiff && (nodeMetrics.length > 0 || svcMetrics.length > 0)) return "";

  const reason = clusterDiff
    ? ("来源集群不一致（基准 " + leftMeta.source_cluster + " vs 对比 " + rightMeta.source_cluster + "），跨集群遥测仅适合做规模参考。")
    : "两个快照之间没有共同节点或服务交集，无法直接做同对象指标差值计算。";

  const list = Array.isArray(allSnapshots) ? allSnapshots : [];
  const byCluster = new Map();
  list.forEach((s) => {
    const id = String((s && (s.snapshot_id || s.batch_id)) || "");
    if (!id) return;
    const cl = String((s && (s.source_cluster || s.source_cluster_id)) || "default");
    if (!byCluster.has(cl)) byCluster.set(cl, []);
    byCluster.get(cl).push({ id, label: String((s && (s.display_name || s.bundle_label)) || id) });
  });
  const suggestions = [];
  byCluster.forEach((arr, cl) => {
    if (arr.length >= 2 && suggestions.length < 3) {
      suggestions.push({ cluster: cl, left: arr[0], right: arr[arr.length - 1] });
    }
  });
  const btns = suggestions.map((sg) =>
    '<button type="button" class="btn btn--secondary btn--small off-compat-pair-btn" data-compat-pair-left="' + _ovEsc(sg.left.id) + '" data-compat-pair-right="' + _ovEsc(sg.right.id) + '">' +
      '配对 ' + _ovEsc(sg.cluster) + '：' + _ovEsc(sg.left.label.slice(0, 14)) + ' / ' + _ovEsc(sg.right.label.slice(0, 14)) +
    '</button>'
  ).join("");

  return '<div class="ib-compat-assistant" role="status">' +
    '<strong>可比性配对助手</strong>' +
    '<p>' + _ovEsc(reason) + '</p>' +
    '<div class="ib-compat-assistant-actions">' +
      (btns || '<span class="off-code-chip">仅保留拓扑与增删改规模对比</span>') +
    '</div>' +
  '</div>';
}

function resolveOfflineParallelismLabel(inst, nodeRec) {
  const it = inst && typeof inst === "object" ? inst : {};
  const par = it.parallelism && typeof it.parallelism === "object" ? it.parallelism : {};
  const parParts = ["tp", "pp", "dp", "ep"].map((k) => {
    const v = Number(par[k + "_size"] || par[k] || 0);
    return Number.isFinite(v) && v > 1 ? (k.toUpperCase() + v) : "";
  }).filter(Boolean);
  const rawIdx = Array.isArray(it.physical_device_indices) && it.physical_device_indices.length
    ? it.physical_device_indices
    : (Array.isArray(it.allocated_devices) ? it.allocated_devices : []);
  const nums = rawIdx.map((x) => Number(x)).filter(Number.isFinite).sort((a, b) => a - b);
  let slotTxt = "";
  if (nums.length === 1) {
    slotTxt = "GPU " + nums[0];
  } else if (nums.length > 1) {
    const contiguous = nums.every((v, i) => i === 0 || v === nums[i - 1] + 1);
    slotTxt = contiguous ? ("GPU " + nums[0] + "–" + nums[nums.length - 1]) : ("GPU " + nums.join(","));
  }
  const tpNum = Number(par.tp_size || par.tp || 0);
  if (!parParts.length) {
    if (nums.length > 1) parParts.push("TP" + nums.length);
    else if (tpNum > 1) parParts.push("TP" + tpNum);
    else if (nodeRec && Number(nodeRec.card_count || 0) === 1) parParts.push("单卡");
    else parParts.push("TP1");
  }
  return slotTxt ? (slotTxt + " · " + parParts.join("·")) : parParts.join("·");
}

function renderBatchStorageSummaryHtml(batches, staged) {
  const list = Array.isArray(batches) ? batches : [];
  const activeCnt = list.filter((b) => b && b.is_active).length;
  const totalBytes = list.reduce((acc, b) => acc + (Number.isFinite(_ovNum(b && b.size_bytes)) ? Number(b.size_bytes) : (Number.isFinite(_ovNum(b && b.archive_bytes)) ? Number(b.archive_bytes) : 0)), 0);
  const fmtBytes = (n) => {
    if (typeof formatMirrorBytes === "function") return formatMirrorBytes(n);
    if (!n || n <= 0) return "未知";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
    return (n / (1024 * 1024)).toFixed(2) + " MiB";
  };
  const segs = list.slice(0, 6).map((b, i) => {
    const sz = Math.max(1, Number((b && (b.size_bytes || b.archive_bytes)) || 1));
    const share = totalBytes > 0 ? Math.max(8, (sz / totalBytes) * 100) : (100 / Math.max(1, Math.min(6, list.length)));
    const col = b && b.is_active ? "#2563EB" : (i % 2 === 0 ? "#0284C7" : "#64748B");
    return '<i style="width:' + share.toFixed(1) + '%;background:' + col + '" title="' + _ovEsc((b && (b.bundle_label || b.batch_id)) || "") + '"></i>';
  }).join("");
  const stagedHint = staged && staged.staged_token ? " · 含 1 个待提交暂存包" : "";
  return '<div class="off-batches-summary-row">' +
    '<span>共 <strong>' + list.length + '</strong> 个时间切片（活跃 ' + activeCnt + '）' + _ovEsc(stagedHint) + '</span>' +
    '<em>' + (totalBytes > 0 ? ("累计归档 " + _ovEsc(fmtBytes(totalBytes))) : "点击切换活跃切片") + '</em>' +
  '</div>' +
  (list.length ? '<div class="off-batches-bar" aria-hidden="true">' + segs + '</div>' : "");
}

if (typeof globalThis !== "undefined") {
  globalThis.__offlineVisuals = {
    renderAirGappedBannerHtml,
    renderOfflineDiagHeroHtml,
    renderOfflineEightDimRadarSvg,
    renderMirrorCompareWaterfallSvg,
    renderSmartCompatAssistantHtml,
    resolveOfflineParallelismLabel,
    renderBatchStorageSummaryHtml,
  };
}
