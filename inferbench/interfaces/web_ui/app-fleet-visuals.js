"use strict";
// Shared pure-SVG visualizations & client audit helpers for Overview, Nodes, Topology, and Activity.
// Zero external deps, Cobalt-Slate palette, safe under isolated Node vm tests.

function _fvEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _fvNum(value) {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function _fvPct(value, digits) {
  const n = _fvNum(value);
  return n === null ? "—" : n.toFixed(digits === undefined ? 1 : digits) + "%";
}

function _fvThresholds() {
  if (typeof IB_THRESHOLDS !== "undefined" && IB_THRESHOLDS) return IB_THRESHOLDS;
  return { hbmWarn: 85, hbmCritical: 92, tempWarn: 80, tempCritical: 88, kvWarn: 80, kvCriticalRaw: 95 };
}

function ibHbmToneHex(hbmPct, tempC, healthOk, online, vendor) {
  if (online === false) return "#CBD5E1";
  const th = _fvThresholds();
  const h = _fvNum(hbmPct);
  const t = _fvNum(tempC);
  if (healthOk === false || (h !== null && h >= th.hbmCritical) || (t !== null && t >= th.tempCritical)) {
    return "#DC2626";
  }
  if ((h !== null && h >= th.hbmWarn) || (t !== null && t >= th.tempWarn)) {
    return "#D97706";
  }
  const v = String(vendor || "").toLowerCase();
  if (v === "ascend") return "#0284C7";
  if (v === "hygon") return "#2563EB";
  return "#3B82F6";
}

function _resolveHeatmapSlots(node) {
  const online = String((node && node.status) || "").toLowerCase() === "online";
  const rawCards = Array.isArray(node && node.cards) ? node.cards : [];
  const tel = node && node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
  const countNum = _fvNum(node && (node.card_count !== undefined ? node.card_count : (tel && tel.card_count)));
  const totalCount = Math.max(0, rawCards.length || (countNum !== null ? Math.floor(countNum) : 0));
  if (!totalCount) return { online, totalCount: 0, slots: [], hasData: false, peakHbm: null, peakTemp: null };
  const visible = Math.min(16, totalCount);
  const vendor = String((node && node.vendor) || "").toLowerCase();
  const sumHbm = tel ? _fvNum(tel.hbm_peak_pct) : null;
  const sumTemp = tel ? _fvNum(tel.card_temp_max_c) : null;
  const slots = [];
  let hasData = false;
  let peakHbm = sumHbm;
  let peakTemp = sumTemp;
  for (let i = 0; i < visible; i += 1) {
    const card = rawCards[i];
    if (card && typeof card === "object") {
      const h = _fvNum(card.hbm_pct !== undefined ? card.hbm_pct : card.hbm_used_pct);
      const tp = _fvNum(card.temp_c);
      const ok = card.health_ok !== false;
      if (h !== null) { hasData = true; if (peakHbm === null || h > peakHbm) peakHbm = h; }
      if (tp !== null) { if (peakTemp === null || tp > peakTemp) peakTemp = tp; }
      slots.push({
        idx: card.card_index !== undefined ? card.card_index : i,
        hbm: h,
        temp: tp,
        ok,
        fill: ibHbmToneHex(h, tp, ok, online, vendor),
      });
    } else if (sumHbm !== null || sumTemp !== null) {
      hasData = true;
      slots.push({
        idx: i,
        hbm: sumHbm,
        temp: sumTemp,
        ok: true,
        fill: ibHbmToneHex(sumHbm, sumTemp, true, online, vendor),
      });
    } else {
      slots.push({ idx: i, hbm: null, temp: null, ok: true, fill: online ? "#DBEAFE" : "#E2E8F0" });
    }
  }
  return { online, totalCount, slots, hasData, peakHbm, peakTemp };
}

function renderNodeHbmHeatmapSvg(node, opts) {
  const o = opts || {};
  const compact = Boolean(o.compact);
  const info = _resolveHeatmapSlots(node);
  if (!info.totalCount) {
    return '<div class="ib-hbm-heatmap-wrap is-empty"><span class="ib-hbm-caption">无加速卡槽位</span></div>';
  }
  const cellW = compact ? 11 : 18;
  const cellH = compact ? 10 : 14;
  const gap = compact ? 3 : 4;
  const cols = compact ? Math.min(8, info.slots.length) : Math.min(8, info.slots.length);
  const rows = Math.ceil(info.slots.length / cols);
  const overflow = info.totalCount > info.slots.length ? info.totalCount - info.slots.length : 0;
  const extraW = overflow > 0 ? 24 : 0;
  const w = cols * cellW + Math.max(0, cols - 1) * gap + extraW;
  const h = rows * cellH + Math.max(0, rows - 1) * gap;
  const rects = info.slots.map((slot, idx) => {
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const x = col * (cellW + gap);
    const y = row * (cellH + gap);
    const tip = "#" + slot.idx + (slot.hbm !== null ? " HBM " + slot.hbm.toFixed(0) + "%" : "") +
      (slot.temp !== null ? " " + Math.round(slot.temp) + "°C" : "") + (slot.ok ? "" : " 异常");
    const opacity = info.hasData || !info.online ? "1" : "0.75";
    return '<rect x="' + x + '" y="' + y + '" width="' + cellW + '" height="' + cellH + '" rx="2.5" fill="' +
      slot.fill + '" fill-opacity="' + opacity + '"><title>' + _fvEsc(tip) + '</title></rect>';
  }).join("");
  const overflowSvg = overflow > 0
    ? '<text x="' + (w - extraW + 4) + '" y="' + (cellH - 1) + '" font-size="9" fill="var(--ink-tertiary)">+' + overflow + '</text>'
    : "";
  const caption = !info.online
    ? "离线 · " + info.totalCount + " 卡"
    : (info.peakHbm !== null
      ? "峰值 " + info.peakHbm.toFixed(0) + "%" + (info.peakTemp !== null ? " · " + Math.round(info.peakTemp) + "°C" : "")
      : "待采集 · " + info.totalCount + " 卡");
  const aria = (node && node.node_id ? String(node.node_id) + " " : "") + "卡槽热力 " + caption;
  return '<div class="ib-hbm-heatmap-wrap' + (compact ? " is-compact" : "") + '">' +
    '<svg class="ib-hbm-heatmap" role="img" aria-label="' + _fvEsc(aria) + '" viewBox="0 0 ' + w + ' ' + h + '" width="' + w + '" height="' + h + '">' +
      rects + overflowSvg +
    '</svg>' +
    '<span class="ib-hbm-caption">' + _fvEsc(caption) + '</span>' +
  '</div>';
}

function _aggregatePlatformStats(nodes) {
  const buckets = [
    { key: "hygon", label: "海光 BW1100", color: "var(--platform-hygon, #2563EB)", nodes: [] },
    { key: "ascend", label: "华为 910B3", color: "var(--platform-ascend, #0284C7)", nodes: [] },
    { key: "other", label: "其他平台", color: "#64748B", nodes: [] },
  ];
  (Array.isArray(nodes) ? nodes : []).forEach((n) => {
    const v = String((n && n.vendor) || "").toLowerCase();
    if (v === "hygon") buckets[0].nodes.push(n);
    else if (v === "ascend") buckets[1].nodes.push(n);
    else buckets[2].nodes.push(n);
  });
  return buckets.filter((b) => b.key !== "other" || b.nodes.length > 0).map((b) => {
    let onlineNodes = 0;
    let totalCards = 0;
    let onlineCards = 0;
    const hbmVals = [];
    const utilVals = [];
    const kvVals = [];
    b.nodes.forEach((n) => {
      const st = String(n.status || "").toLowerCase() === "online";
      const cards = Math.max(0, _fvNum(n.card_count) || 0);
      totalCards += cards;
      if (st) { onlineNodes += 1; onlineCards += cards; }
      const t = n.telemetry_summary && typeof n.telemetry_summary === "object" ? n.telemetry_summary : null;
      if (t) {
        const hv = _fvNum(t.hbm_peak_pct);
        const uv = _fvNum(t.card_util_avg_pct);
        const kv = _fvNum(t.engine_kv_cache_usage_pct);
        if (hv !== null) hbmVals.push(hv);
        if (uv !== null) utilVals.push(uv);
        if (kv !== null) kvVals.push(kv);
      }
    });
    const avg = (arr) => arr.length ? arr.reduce((a, x) => a + x, 0) / arr.length : null;
    const max = (arr) => arr.length ? Math.max.apply(null, arr) : null;
    return {
      key: b.key,
      label: b.label,
      color: b.color,
      nodeCount: b.nodes.length,
      onlineNodes,
      totalCards,
      onlineCards,
      hbmPeak: max(hbmVals),
      hbmAvg: avg(hbmVals),
      utilAvg: avg(utilVals),
      kvAvg: avg(kvVals),
    };
  });
}

function _renderPlatformBarsSvg(stats) {
  const rows = stats.length ? stats : [];
  const w = 440;
  const rowH = 38;
  const padT = 18;
  const padB = 22;
  const labelW = 92;
  const trackW = w - labelW - 56;
  const h = padT + rows.length * rowH + padB;
  const x85 = labelW + trackW * 0.85;
  const x92 = labelW + trackW * 0.92;
  const lines = rows.map((s, i) => {
    const y = padT + i * rowH;
    const peak = s.hbmPeak !== null ? Math.min(100, Math.max(0, s.hbmPeak)) : 0;
    const avg = s.hbmAvg !== null ? Math.min(100, Math.max(0, s.hbmAvg)) : 0;
    const barFill = peak >= 92 ? "#DC2626" : (peak >= 85 ? "#D97706" : s.color);
    const valTxt = s.hbmPeak !== null ? s.hbmPeak.toFixed(0) + "%" : (s.nodeCount ? "待采集" : "未接入");
    return '<g>' +
      '<text x="0" y="' + (y + 13) + '" font-size="11.5" font-weight="600" fill="var(--ink-primary)">' + _fvEsc(s.label) + '</text>' +
      '<text x="0" y="' + (y + 27) + '" font-size="10" fill="var(--ink-tertiary)">' + s.onlineCards + '/' + s.totalCards + ' 卡在线</text>' +
      '<rect class="ov-bar-track" x="' + labelW + '" y="' + (y + 7) + '" width="' + trackW + '" height="14" rx="7" />' +
      (s.hbmAvg !== null ? '<rect x="' + labelW + '" y="' + (y + 7) + '" width="' + (trackW * avg / 100).toFixed(1) + '" height="14" rx="7" fill="' + s.color + '" fill-opacity="0.32" />' : "") +
      (s.hbmPeak !== null ? '<rect x="' + labelW + '" y="' + (y + 11) + '" width="' + (trackW * peak / 100).toFixed(1) + '" height="6" rx="3" fill="' + barFill + '" />' : "") +
      '<text x="' + (labelW + trackW + 8) + '" y="' + (y + 18) + '" font-size="11" font-weight="600" fill="var(--ink-secondary)">' + _fvEsc(valTxt) + '</text>' +
    '</g>';
  }).join("");
  return '<svg class="ov-platform-svg" role="img" aria-label="双平台 HBM 峰值与均值水位对比" viewBox="0 0 ' + w + ' ' + h + '">' +
    '<line x1="' + x85.toFixed(1) + '" y1="8" x2="' + x85.toFixed(1) + '" y2="' + (h - padB + 2) + '" stroke="#D97706" stroke-width="1" stroke-dasharray="3 3" opacity="0.7" />' +
    '<line x1="' + x92.toFixed(1) + '" y1="8" x2="' + x92.toFixed(1) + '" y2="' + (h - padB + 2) + '" stroke="#DC2626" stroke-width="1" stroke-dasharray="3 3" opacity="0.7" />' +
    '<text x="' + x85.toFixed(1) + '" y="' + (h - 6) + '" text-anchor="middle" font-size="9.5" fill="#D97706">85%</text>' +
    '<text x="' + (x92 + 4).toFixed(1) + '" y="' + (h - 6) + '" text-anchor="start" font-size="9.5" fill="#DC2626">92%</text>' +
    lines +
  '</svg>';
}

function renderOverviewDualPlatformPanel(nodes, exps, services, overviewTel, topoSummary) {
  const nodeList = Array.isArray(nodes) ? nodes : [];
  const expList = Array.isArray(exps) ? exps : [];
  const admin = typeof isAdmin === "function" ? isAdmin() : true;
  if (!nodeList.length) {
    const steps = [
      ["01", "接入算力节点", "支持海光 BW1100 与华为 910B3"],
      ["02", "自动发现拓扑", "探测容器、端口与物理卡归属"],
      ["03", "编排首份压测", "零流量草稿复核后再启动"],
      ["04", "导出离线镜像", "归档曲线与报告供复盘"],
    ];
    return '<div class="panel ov-day0-card">' +
      '<div class="ov-day0-head"><strong>4 步开启集群评测</strong><span>接入首台在线算力节点后将自动激活双平台实时态势</span></div>' +
      '<div class="ov-day0-steps">' + steps.map(([n, t, d]) =>
        '<div class="ov-day0-step"><span class="ov-day0-num">' + n + '</span><strong>' + _fvEsc(t) + '</strong><small>' + _fvEsc(d) + '</small></div>'
      ).join("") + '</div>' +
      (admin
        ? '<div class="ov-day0-actions"><button class="btn btn--primary btn--small" type="button" data-hero-action="add-ssh">SSH 一键部署</button><button class="btn btn--secondary btn--small" type="button" data-hero-action="add-bootstrap">离线自举命令</button></div>'
        : '<p class="field-hint">当前账号为只读成员，请联系管理员接入算力节点。</p>') +
    '</div>';
  }

  const stats = _aggregatePlatformStats(nodeList);
  const telKv = overviewTel ? _fvNum(overviewTel.engine_kv_cache_usage_pct_avg) : null;
  const telUtil = overviewTel ? _fvNum(overviewTel.card_util_avg_pct) : null;
  const platformSummaryCards = stats.map((s) =>
    '<div class="ov-plat-stat" data-platform="' + _fvEsc(s.key) + '">' +
      '<span class="ov-plat-dot" style="background:' + s.color + '" aria-hidden="true"></span>' +
      '<div><strong>' + _fvEsc(s.label) + '</strong>' +
      '<span>' + s.onlineNodes + '/' + s.nodeCount + ' 节点 · 算力 ' + _fvEsc(_fvPct(s.utilAvg, 0)) + ' · KV ' + _fvEsc(_fvPct(s.kvAvg, 0)) + '</span></div>' +
    '</div>'
  ).join("");

  const alertNodes = nodeList.filter((n) => {
    if (String(n.status || "").toLowerCase() !== "online") return true;
    if (typeof ibEvaluateNodeHealth === "function") {
      const nh = ibEvaluateNodeHealth(n);
      return nh && (nh.level === "danger" || nh.level === "warn");
    }
    const ts = n.telemetry_summary;
    return Boolean(ts && (_fvNum(ts.alert_count) > 0 || ["warn", "critical", "danger"].includes(String(ts.health_level || "").toLowerCase())));
  });
  const draftCount = expList.filter((e) => String(e.status || "").toUpperCase() === "DRAFT").length;
  const runningCount = expList.filter((e) => ["RUNNING", "CONFIRMED"].includes(String(e.status || "").toUpperCase())).length;
  const agingCount = topoSummary ? (Number(topoSummary.aging_node_count || 0) + Number(topoSummary.stale_node_count || 0)) : 0;

  const actionItems = [];
  alertNodes.slice(0, 3).forEach((n) => {
    const isOff = String(n.status || "").toLowerCase() !== "online";
    const tone = isOff ? "is-danger" : "is-warn";
    let reason = isOff ? "节点离线 · 点击定位排查" : "阈值预警 · 点击打开实时观测";
    if (!isOff && typeof ibEvaluateNodeHealth === "function") {
      const nh = ibEvaluateNodeHealth(n);
      if (nh && nh.level === "danger") reason = (nh.reasons[0] || "严重告警") + " · 点击处置";
      else if (nh && nh.reasons.length) reason = nh.reasons[0] + " · 点击观测";
    }
    actionItems.push(
      '<button type="button" class="ov-action-item ' + tone + '" data-ov-drill-node="' + _fvEsc(n.node_id) + '">' +
        '<span class="ov-action-dot" aria-hidden="true"></span>' +
        '<span class="ov-action-copy"><strong>' + _fvEsc(n.node_id) + '</strong><small>' + _fvEsc(reason) + '</small></span>' +
        '<span class="ov-action-cta">定位</span>' +
      '</button>'
    );
  });
  if (draftCount > 0) {
    actionItems.push(
      '<button type="button" class="ov-action-item is-info" data-ov-drill-runs="draft">' +
        '<span class="ov-action-dot" aria-hidden="true"></span>' +
        '<span class="ov-action-copy"><strong>' + draftCount + ' 份待确认草稿</strong><small>零流量计划等待复核启动</small></span>' +
        '<span class="ov-action-cta">复核</span>' +
      '</button>'
    );
  }
  if (agingCount > 0) {
    actionItems.push(
      '<button type="button" class="ov-action-item is-warn" data-ov-drill-topo="nodes">' +
        '<span class="ov-action-dot" aria-hidden="true"></span>' +
        '<span class="ov-action-copy"><strong>' + agingCount + ' 台拓扑老化/过期</strong><small>建议前往节点与容器页签重探</small></span>' +
        '<span class="ov-action-cta">查看</span>' +
      '</button>'
    );
  }
  if (runningCount > 0) {
    actionItems.push(
      '<button type="button" class="ov-action-item is-running" data-ov-drill-runs="running">' +
        '<span class="ov-action-dot" aria-hidden="true"></span>' +
        '<span class="ov-action-copy"><strong>' + runningCount + ' 项实验运行中</strong><small>实时采集双轨延迟与显存曲线</small></span>' +
        '<span class="ov-action-cta">监控</span>' +
      '</button>'
    );
  }

  const actionBody = actionItems.length
    ? '<div class="ov-action-list">' + actionItems.join("") + '</div>'
    : '<div class="ov-action-calm"><strong>集群运行平稳</strong><span>当前无待处置告警、过期拓扑或待确认草稿。</span></div>';

  const svcCount = Array.isArray(services) ? services.length : 0;
  return '<div class="ov-command-grid">' +
    '<section class="panel ov-dual-platform" aria-label="双平台算力态势">' +
      '<div class="section-head section-head--tight"><h2>双平台算力态势</h2><span class="ov-plat-meta">服务 ' + svcCount + ' · 均值算力 ' + _fvEsc(_fvPct(telUtil, 0)) + ' · KV ' + _fvEsc(_fvPct(telKv, 0)) + '</span></div>' +
      _renderPlatformBarsSvg(stats) +
      '<div class="ov-plat-stats">' + platformSummaryCards + '</div>' +
    '</section>' +
    '<section class="panel ov-action-center" aria-label="行动与告警中心">' +
      '<div class="section-head section-head--tight"><h2>行动中心</h2><span class="ov-plat-meta">' + (actionItems.length ? (actionItems.length + ' 项待关注') : '一切就绪') + '</span></div>' +
      actionBody +
    '</section>' +
  '</div>';
}

function renderS0PreflightMatrixHtml(obs, topoNode) {
  const node = (obs && obs.node) || {};
  const nid = String(node.node_id || "");
  const cards = Array.isArray(obs && obs.cards) ? obs.cards : [];
  const pf = obs && obs.preflight && typeof obs.preflight === "object" ? obs.preflight : null;
  const hw = topoNode && topoNode.hardware && typeof topoNode.hardware === "object" ? topoNode.hardware : {};
  const k8s = topoNode && topoNode.k8s && typeof topoNode.k8s === "object" ? topoNode.k8s : {};
  const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
  const skew = _fvNum(node.clock_skew_ms);
  const faultCount = cards.filter((c) => c && c.health_ok === false).length;
  const cardModel = caps.card_model || hw.card_model || "—";
  const count = node.card_count !== undefined ? node.card_count : (cards.length || "—");
  const driver = (pf && (pf.driver_version || pf.firmware_version)) || caps.driver_version || "待 S0 采集";
  const runtime = k8s.in_kubernetes ? ("K8s / " + (k8s.runtime_name || "containerd")) : (k8s.runtime_name || "裸金属 / 待探测");
  const interconnect = (hw.interconnect || (pf && pf.interconnect) || "").toString().toUpperCase() || "待探测";
  const rdma = Array.isArray(hw.rdma_interfaces) && hw.rdma_interfaces.length ? " · RDMA " + hw.rdma_interfaces.length + " 口" : "";
  const checks = [
    ["加速卡", cardModel + " × " + count, cards.length ? "ok" : "neutral"],
    ["驱动 / 固件", driver, driver === "待 S0 采集" ? "neutral" : "ok"],
    ["时钟偏差", skew === null ? "—" : ((skew > 0 ? "+" : "") + skew.toFixed(1) + " ms"), skew !== null && Math.abs(skew) > 100 ? "danger" : (skew !== null && Math.abs(skew) > 50 ? "warn" : "ok")],
    ["卡健康 / ECC", cards.length ? (faultCount ? faultCount + " 卡异常" : cards.length + " 卡健康") : "待采集", faultCount ? "danger" : (cards.length ? "ok" : "neutral")],
    ["容器运行时", runtime, "neutral"],
    ["互联总线", interconnect + rdma, interconnect === "待探测" ? "neutral" : "ok"],
  ];
  let matrixHtml = "";
  const p2p = pf && Array.isArray(pf.p2p_matrix) && pf.p2p_matrix.length ? pf.p2p_matrix : null;
  if (p2p) {
    const n = Math.min(8, p2p.length);
    let maxBw = 1;
    for (let r = 0; r < n; r += 1) {
      for (let c = 0; c < n; c += 1) {
        const v = _fvNum(Array.isArray(p2p[r]) ? p2p[r][c] : null);
        if (v !== null && v > maxBw) maxBw = v;
      }
    }
    const sz = 22;
    const gap = 2;
    const off = 18;
    const dim = off + n * (sz + gap);
    const cells = [];
    for (let r = 0; r < n; r += 1) {
      cells.push('<text x="6" y="' + (off + r * (sz + gap) + 14) + '" font-size="9" fill="var(--ink-tertiary)">' + r + '</text>');
      cells.push('<text x="' + (off + r * (sz + gap) + 8) + '" y="12" font-size="9" fill="var(--ink-tertiary)">' + r + '</text>');
      for (let c = 0; c < n; c += 1) {
        const v = _fvNum(Array.isArray(p2p[r]) ? p2p[r][c] : null);
        const alpha = r === c ? 0.14 : (v !== null ? (0.18 + 0.78 * Math.min(1, v / maxBw)) : 0.08);
        const fill = r === c ? "#94A3B8" : "#2563EB";
        const tip = "GPU" + r + "→GPU" + c + (v !== null ? (": " + v.toFixed(1) + " GB/s") : "");
        cells.push('<rect x="' + (off + c * (sz + gap)) + '" y="' + (off + r * (sz + gap)) + '" width="' + sz + '" height="' + sz + '" rx="3" fill="' + fill + '" fill-opacity="' + alpha.toFixed(2) + '"><title>' + _fvEsc(tip) + '</title></rect>');
      }
    }
    matrixHtml = '<div class="s0-p2p-wrap"><svg class="s0-p2p-svg" role="img" aria-label="P2P 互联带宽矩阵" viewBox="0 0 ' + dim + ' ' + dim + '" width="' + dim + '" height="' + dim + '">' + cells.join("") + '</svg><span class="field-hint">P2P 双向带宽热力图（峰值 ' + maxBw.toFixed(0) + ' GB/s）</span></div>';
  }
  const admin = typeof isAdmin === "function" ? isAdmin() : true;
  const runBtn = nid && admin && String(node.status || "").toLowerCase() === "online"
    ? '<button class="btn btn--secondary btn--small" type="button" data-preflight="' + _fvEsc(nid) + '">运行 S0 预检</button>'
    : "";
  return '<section class="obs-section s0-preflight-panel">' +
    '<div class="obs-section-head"><h3 class="panel-mini-title">S0 硬件就绪与互联</h3>' + runBtn + '</div>' +
    '<div class="s0-check-grid">' + checks.map(([k, v, tone]) =>
      '<div class="s0-check-item is-' + tone + '"><span>' + _fvEsc(k) + '</span><strong title="' + _fvEsc(v) + '">' + _fvEsc(v) + '</strong></div>'
    ).join("") + '</div>' +
    matrixHtml +
  '</section>';
}

function renderActivityDensityHistogramSvg(items, nowMs) {
  const list = Array.isArray(items) ? items : [];
  const now = _fvNum(nowMs) !== null ? Number(nowMs) : Date.now();
  const parsedTs = list.map((it) => {
    const d = new Date(it && it.ts ? it.ts : 0);
    return Number.isNaN(d.getTime()) ? now : d.getTime();
  });
  const spanMs = parsedTs.length ? Math.max(0, now - Math.min.apply(null, parsedTs)) : 0;
  const use1h = spanMs > 0 && spanMs <= 3600 * 1000;
  const bucketCount = use1h ? 12 : 24;
  const bucketMs = use1h ? 5 * 60 * 1000 : 60 * 60 * 1000;
  const startMs = now - bucketCount * bucketMs;
  const cats = ["experiment", "node", "export", "system"];
  const colors = { experiment: "#1D4ED8", node: "#0284C7", export: "#059669", system: "#64748B" };
  const buckets = Array.from({ length: bucketCount }, () => ({ experiment: 0, node: 0, export: 0, system: 0, total: 0 }));
  let totalHits = 0;
  let coalescedSaved = 0;
  list.forEach((it, i) => {
    const hits = Math.max(1, Number((it && it.coalescedCount) || 1));
    totalHits += hits;
    coalescedSaved += hits - 1;
    const idx = Math.min(bucketCount - 1, Math.max(0, Math.floor((parsedTs[i] - startMs) / bucketMs)));
    const cat = cats.includes(it && it.cat) ? it.cat : "system";
    buckets[idx][cat] += hits;
    buckets[idx].total += hits;
  });
  const maxVal = Math.max(1, Math.max.apply(null, buckets.map((b) => b.total)));
  const w = 640;
  const h = 76;
  const padT = 8;
  const padB = 18;
  const chartH = h - padT - padB;
  const step = (w - 16) / bucketCount;
  const barW = Math.max(6, step - 4);
  const bars = buckets.map((b, idx) => {
    let curY = padT + chartH;
    const x = +(8 + idx * step + (step - barW) / 2).toFixed(1);
    const segs = cats.map((c) => {
      if (!b[c]) return "";
      const sh = Math.max(2, (b[c] / maxVal) * chartH);
      curY -= sh;
      return '<rect x="' + x + '" y="' + curY.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + sh.toFixed(1) + '" rx="1.5" fill="' + colors[c] + '"><title>' + c + ': ' + b[c] + '</title></rect>';
    }).join("");
    return segs || '<rect class="ib-density-empty-bar" x="' + x + '" y="' + (padT + chartH - 2) + '" width="' + barW.toFixed(1) + '" height="2" rx="1" />';
  }).join("");
  const startLabel = use1h ? "-60m" : "-24h";
  const midLabel = use1h ? "-30m" : "-12h";
  return '<div class="ib-density-card">' +
    '<div class="ib-density-head">' +
      '<strong>' + (use1h ? "近 1 小时事件密度" : "近 24 小时事件密度") + '</strong>' +
      '<div class="ib-density-legend">' +
        '<span><i style="background:#1D4ED8"></i>实验</span>' +
        '<span><i style="background:#0284C7"></i>节点</span>' +
        '<span><i style="background:#059669"></i>导出</span>' +
        '<span><i style="background:#64748B"></i>系统</span>' +
        '<em>总计 ' + totalHits + (coalescedSaved > 0 ? ' · 已折叠心跳 ' + coalescedSaved : '') + '</em>' +
      '</div>' +
    '</div>' +
    '<svg class="ib-density-svg" role="img" aria-label="事件密度直方图" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">' +
      bars +
      '<text x="8" y="' + (h - 4) + '" font-size="10" fill="var(--ink-tertiary)">' + startLabel + '</text>' +
      '<text x="' + (w / 2) + '" y="' + (h - 4) + '" text-anchor="middle" font-size="10" fill="var(--ink-tertiary)">' + midLabel + '</text>' +
      '<text x="' + (w - 8) + '" y="' + (h - 4) + '" text-anchor="end" font-size="10" fill="var(--ink-tertiary)">现在</text>' +
    '</svg>' +
  '</div>';
}

function renderTopoChangesHistogramSvg(events) {
  const list = Array.isArray(events) ? events : [];
  if (!list.length) return "";
  const map = new Map();
  list.forEach((ev) => {
    const d = new Date(ev && ev.ts ? ev.ts : 0);
    const key = Number.isNaN(d.getTime()) ? "未知" : (String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"));
    if (!map.has(key)) map.set(key, { service: 0, container: 0, discovered: 0, total: 0 });
    const b = map.get(key);
    const ct = String((ev && ev.change_type) || "");
    if (ct.startsWith("service")) b.service += 1;
    else if (ct.startsWith("container")) b.container += 1;
    else b.discovered += 1;
    b.total += 1;
  });
  const entries = Array.from(map.entries()).sort((a, b) => a[0].localeCompare(b[0])).slice(-14);
  const maxVal = Math.max(1, Math.max.apply(null, entries.map(([, b]) => b.total)));
  const w = 640;
  const h = 72;
  const padT = 8;
  const padB = 18;
  const chartH = h - padT - padB;
  const step = (w - 24) / Math.max(1, entries.length);
  const barW = Math.min(28, Math.max(10, step - 8));
  const bars = entries.map(([day, b], idx) => {
    const x = +(12 + idx * step + (step - barW) / 2).toFixed(1);
    let y = padT + chartH;
    const parts = [["service", "#1D4ED8"], ["container", "#0284C7"], ["discovered", "#059669"]].map(([k, col]) => {
      if (!b[k]) return "";
      const bh = Math.max(2, (b[k] / maxVal) * chartH);
      y -= bh;
      return '<rect x="' + x + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + bh.toFixed(1) + '" rx="2" fill="' + col + '"><title>' + _fvEsc(day + " " + k + ": " + b[k]) + '</title></rect>';
    }).join("");
    return parts + '<text x="' + (x + barW / 2).toFixed(1) + '" y="' + (h - 4) + '" text-anchor="middle" font-size="9.5" fill="var(--ink-tertiary)">' + _fvEsc(day) + '</text>';
  }).join("");
  return '<div class="ib-density-card ib-topo-hist-card">' +
    '<div class="ib-density-head"><strong>变更频次分布</strong>' +
      '<div class="ib-density-legend"><span><i style="background:#1D4ED8"></i>服务</span><span><i style="background:#0284C7"></i>容器</span><span><i style="background:#059669"></i>首次发现</span><em>共 ' + list.length + ' 条</em></div>' +
    '</div>' +
    '<svg class="ib-topo-hist-svg" role="img" aria-label="拓扑变更频次直方图" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">' + bars + '</svg>' +
  '</div>';
}

const _AUDIT_SECRET_KEY_RE = /(token|password|passwd|secret|authorization|cookie|api[-_]?key|private[-_]?key)/i;
function redactAuditPayload(value) {
  if (value === null || value === undefined) return value;
  if (typeof value === "string") {
    return value.replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]+/gi, "$1[REDACTED]");
  }
  if (Array.isArray(value)) return value.map(redactAuditPayload);
  if (typeof value !== "object") return value;
  const out = {};
  Object.keys(value).forEach((k) => {
    out[k] = _AUDIT_SECRET_KEY_RE.test(k) ? "[REDACTED]" : redactAuditPayload(value[k]);
  });
  return out;
}

function _csvCell(v) {
  const s = String(v === null || v === undefined ? "" : v).replace(/\r?\n/g, " ");
  return /[",]/.test(s) ? ('"' + s.replace(/"/g, '""') + '"') : s;
}

function buildRedactedActivityExport(items, format) {
  const list = Array.isArray(items) ? items : [];
  const rows = list.map((it) => {
    let rawObj = null;
    try { rawObj = it && it.raw ? redactAuditPayload(JSON.parse(it.raw)) : null; } catch (_e) { rawObj = null; }
    const summary = typeof resolveEventSummary === "function" ? resolveEventSummary(it) : String((it && (it.summary || it.message || it.label)) || "");
    return {
      ts: String((it && it.ts) || ""),
      seq: it && it.seq !== undefined ? it.seq : "",
      category: String((it && it.cat) || "system"),
      type: String((it && it.type) || ""),
      label: String((it && it.label) || ""),
      summary: redactAuditPayload(summary),
      actor: String((it && it.actor) || ""),
      node_id: String((it && it.nodeId) || ""),
      experiment_id: String((it && it.experimentId) || ""),
      coalesced_count: Math.max(1, Number((it && it.coalescedCount) || 1)),
      payload: rawObj,
    };
  });
  if (format === "csv") {
    const cols = ["ts", "seq", "category", "type", "label", "summary", "actor", "node_id", "experiment_id", "coalesced_count"];
    const lines = [cols.join(",")].concat(rows.map((r) => cols.map((c) => _csvCell(r[c])).join(",")));
    return "\uFEFF" + lines.join("\n") + "\n";
  }
  return rows.map((r) => JSON.stringify(r)).join("\n") + (rows.length ? "\n" : "");
}

function downloadRedactedActivityFile(items, format) {
  const fmt = format === "csv" ? "csv" : "jsonl";
  const content = buildRedactedActivityExport(items, fmt);
  if (typeof Blob === "undefined" || typeof URL === "undefined" || typeof document === "undefined") return content;
  const mime = fmt === "csv" ? "text/csv;charset=utf-8" : "application/x-ndjson;charset=utf-8";
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "inferbench-activity-redacted." + fmt;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  if (typeof showToast === "function") showToast("已导出脱敏动态审计文件（" + fmt.toUpperCase() + "）", "ok");
  return content;
}

function renderOverviewRecentRunRow(exp, canCtrlFn) {
  const id = String((exp && exp.experiment_id) || "");
  const st = String((exp && exp.status) || "UNKNOWN");
  const stUpper = st.toUpperCase();
  const mp = exp && exp.metrics_preview && typeof exp.metrics_preview === "object" ? exp.metrics_preview : null;
  const mpParts = [];
  if (mp) {
    const ttft = _fvNum(mp.ttft_p95_ms);
    const tpot = _fvNum(mp.tpot_p95_ms);
    const gp = _fvNum(mp.goodput_rps);
    const tps = _fvNum(mp.agg_output_tps);
    if (ttft !== null) mpParts.push("TTFT " + ttft.toFixed(0) + "ms");
    if (tpot !== null) mpParts.push("TPOT " + tpot.toFixed(1) + "ms");
    if (gp !== null) mpParts.push("Goodput " + gp.toFixed(1) + "rps");
    else if (tps !== null) mpParts.push(tps.toFixed(0) + "tok/s");
  }
  const mpHtml = mpParts.length ? '<span class="ov-run-metrics">' + _fvEsc(mpParts.join(" · ")) + '</span>' : "";
  const verdict = exp && exp.overall_verdict ? String(exp.overall_verdict).toUpperCase() : "";
  const gTone = typeof gateTone === "function" ? gateTone(verdict) : (verdict === "PASS" ? "completed" : (verdict === "WARN" ? "draft" : "failed"));
  const verdictBadge = verdict && verdict !== "UNKNOWN" ? '<span class="badge badge--' + _fvEsc(gTone) + ' ov-run-verdict">' + _fvEsc(verdict) + '</span>' : "";
  const canCtrl = typeof canCtrlFn === "function" ? canCtrlFn(exp) : false;
  const quickBtn = stUpper === "DRAFT" && canCtrl
    ? '<button class="btn btn--accent btn--small" type="button" data-overview-confirm="' + _fvEsc(id) + '">启动</button>' : '<span></span>';
  const badge = typeof expBadge === "function" ? expBadge(st) : ('<span class="badge">' + _fvEsc(st) + '</span>');
  const dt = typeof formatDateTime === "function" ? formatDateTime(exp.created_at) : String((exp && exp.created_at) || "");
  const chev = typeof iconSvg === "function" ? iconSvg("ic-chevron-right", "ui-icon--xs") : "";
  return '<div class="overview-run" data-status="' + _fvEsc(stUpper) + '">' +
    '<button class="overview-run-main" type="button" data-overview-detail="' + _fvEsc(id) + '">' +
      '<span class="overview-run-name" title="' + _fvEsc((exp && exp.name) || "未命名实验") + '">' + _fvEsc((exp && exp.name) || "未命名实验") + '</span>' +
      '<span class="overview-run-id" title="' + _fvEsc(id) + '">' + _fvEsc(id) + mpHtml + '</span>' +
    '</button>' +
    verdictBadge + badge +
    '<span class="overview-run-time">' + _fvEsc(dt) + '</span>' +
    quickBtn +
    '<span class="overview-run-chevron" aria-hidden="true">' + chev + '</span>' +
  '</div>';
}

function wireOverviewCommandGridEvents(container) {
  if (!container || (container.dataset && container.dataset.ovWired === "1")) return;
  if (container.dataset) container.dataset.ovWired = "1";
  container.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const heroBtn = el.closest("[data-hero-action]");
    if (heroBtn) {
      const act = heroBtn.getAttribute("data-hero-action");
      if (typeof openAddNodeDialog === "function") {
        if (act === "add-ssh") openAddNodeDialog(null, "ssh");
        else if (act === "add-bootstrap") openAddNodeDialog(null, "bootstrap");
      }
      return;
    }
    const ndBtn = el.closest("[data-ov-drill-node]");
    if (ndBtn) {
      const nid = ndBtn.getAttribute("data-ov-drill-node") || "";
      if (typeof setActiveHandoff === "function") setActiveHandoff("nodes", { from: "overview", filter: "alert", observe: nid });
      if (typeof state !== "undefined") state.nodeFilter = "alert";
      if (typeof renderFleet === "function") renderFleet();
      if (typeof setView === "function") setView("nodes");
      if (nid) {
        if (typeof highlightNode === "function") highlightNode(nid);
        if (typeof openNodeObserveDialog === "function") void openNodeObserveDialog(nid);
      }
      return;
    }
    const runBtn = el.closest("[data-ov-drill-runs]");
    if (runBtn) {
      const flt = runBtn.getAttribute("data-ov-drill-runs") || "all";
      if (typeof state !== "undefined") { state.filter = flt; state.query = ""; }
      if (typeof ui !== "undefined" && ui.expSearch) ui.expSearch.value = "";
      if (typeof renderLedger === "function") renderLedger();
      if (typeof setActiveHandoff === "function") setActiveHandoff("runs", { from: "overview", filter: flt });
      if (typeof setView === "function") setView("runs");
      return;
    }
    const topoBtn = el.closest("[data-ov-drill-topo]");
    if (topoBtn) {
      const tab = topoBtn.getAttribute("data-ov-drill-topo") || "nodes";
      if (typeof topoSubView !== "undefined") topoSubView = tab;
      if (typeof setActiveHandoff === "function") setActiveHandoff("topology", { from: "overview", tab });
      if (typeof setView === "function") setView("topology");
    }
  });
}

if (typeof globalThis !== "undefined") {
  globalThis.__fleetVisuals = {
    ibHbmToneHex,
    renderNodeHbmHeatmapSvg,
    renderOverviewDualPlatformPanel,
    renderOverviewRecentRunRow,
    wireOverviewCommandGridEvents,
    renderS0PreflightMatrixHtml,
    renderActivityDensityHistogramSvg,
    renderTopoChangesHistogramSvg,
    redactAuditPayload,
    buildRedactedActivityExport,
    downloadRedactedActivityFile,
  };
}
