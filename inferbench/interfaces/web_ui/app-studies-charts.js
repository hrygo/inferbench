"use strict";
// Linked native SVG charts for A/B/N Study reports: Pareto Frontier + Diverging % Δ / 95% CI Forest Chart.

(function (globalScope) {
  const METRIC_LABELS = {
    goodput_tok_s_per_gpu: "单卡有效吞吐 (tok/s/GPU) ↑",
    s2b_tpot_p95_ms: "稳态生成延迟 TPOT P95 (ms) ↓",
    tpot_p95_ms: "生成延迟 TPOT P95 (ms) ↓",
    ttft_p95_ms: "首字延迟 TTFT P95 (ms) ↓",
    agg_output_tps: "聚合吞吐 (tok/s) ↑",
  };

  function studyEsc(value) {
    if (typeof esc === "function") return esc(value);
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function _axisTitle(metric) {
    return METRIC_LABELS[metric] || String(metric || "");
  }

  function _renderParetoSvg(card) {
    const views = (card && Array.isArray(card.pareto_views)) ? card.pareto_views : [];
    if (!views.length || !(views[0].points || []).length) {
      return '<p class="study-muted">尚无可用于绘制帕累托前沿的遥测指标（需至少完成一个方案臂）。</p>';
    }
    const view = views[0], axes = view.axes || [], points = view.points || [];
    const rowsById = {};
    ((card && Array.isArray(card.rows)) ? card.rows : []).forEach((r) => { rowsById[r.arm_id] = r; });
    const metricVal = (p, key) => {
      const pm = p.metrics || {};
      const rm = (rowsById[p.arm_id] && rowsById[p.arm_id].metrics) || {};
      const v = pm[key] != null ? pm[key] : rm[key];
      return v == null ? NaN : Number(v);
    };
    let mx = axes[0] ? axes[0].metric : "", my = axes[1] ? axes[1].metric : mx;
    let valsX = points.map((p) => metricVal(p, mx)).filter(Number.isFinite);
    if (!valsX.length && mx === "goodput_tok_s_per_gpu") {
      const fbX = points.map((p) => metricVal(p, "agg_output_tps")).filter(Number.isFinite);
      if (fbX.length) { mx = "agg_output_tps"; valsX = fbX; }
    }
    let valsY = points.map((p) => metricVal(p, my)).filter(Number.isFinite);
    if (!valsY.length && my === "s2b_tpot_p95_ms") {
      const fbY = points.map((p) => metricVal(p, "tpot_p95_ms")).filter(Number.isFinite);
      if (fbY.length) { my = "tpot_p95_ms"; valsY = fbY; }
    }
    if (!valsX.length || !valsY.length) return '<p class="study-muted">暂无有效帕累托坐标点。</p>';
    const W = 580, H = 264, pad = { l: 68, r: 108, t: 32, b: 46 };
    const minX = Math.min(...valsX), maxX = Math.max(...valsX), minY = Math.min(...valsY), maxY = Math.max(...valsY);
    const spanX = (maxX - minX) || 1, spanY = (maxY - minY) || 1;
    const sx = (v) => pad.l + ((v - minX) / spanX) * (W - pad.l - pad.r);
    const sy = (v) => H - pad.b - ((v - minY) / spanY) * (H - pad.t - pad.b);
    const grid = [0.25, 0.5, 0.75, 1].map((f) => {
      const y = pad.t + (1 - f) * (H - pad.t - pad.b);
      return '<line class="pareto-grid" x1="' + pad.l + '" y1="' + y.toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + y.toFixed(1) + '" />';
    }).join("");
    const frontierPts = points
      .filter((p) => p.on_front || p.pareto_front)
      .map((p) => [sx(metricVal(p, mx)), sy(metricVal(p, my))])
      .filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y))
      .sort((a, b) => a[0] - b[0]);
    const frontierLine = frontierPts.length >= 2
      ? '<polyline fill="none" stroke="var(--accent)" stroke-width="1.8" stroke-dasharray="5 3" points="' + frontierPts.map(([x, y]) => x.toFixed(1) + "," + y.toFixed(1)).join(" ") + '" />'
      : "";
    const dots = points.map((p) => {
      const x = metricVal(p, mx), y = metricVal(p, my);
      if (!Number.isFinite(x) || !Number.isFinite(y)) return "";
      const cx = sx(x), cy = sy(y);
      const isCtrl = p.role === "control" || p.arm_id === (card && card.baseline_arm_id);
      const flip = cx > (W - pad.r - 72);
      const tx = (cx + (flip ? -11 : 11)).toFixed(1);
      const anchor = flip ? "end" : "start";
      const cls = "pareto-point" + (p.ghost ? " pareto-point--ghost" : (p.hollow ? " pareto-point--hollow" : ""));
      const idAttr = ' data-arm-id="' + studyEsc(p.arm_id || p.label) + '"';
      const marker = isCtrl
        ? '<rect class="' + cls + '" x="' + (cx - 6).toFixed(1) + '" y="' + (cy - 6).toFixed(1) + '" width="12" height="12" rx="2"' + idAttr + ' />'
        : '<circle class="' + cls + '" cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="6"' + idAttr + ' />';
      const halo = (p.on_front || p.pareto_front) && !p.ghost
        ? '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="10" fill="none" stroke="var(--accent)" stroke-width="1.2" opacity="0.45" />'
        : "";
      const lbl = studyEsc(p.label || p.arm_id) + (p.ghost ? " · 违例" : (isCtrl ? " (基线)" : ""));
      return '<g' + idAttr + '>' + halo + marker +
        '<text class="pareto-point-text" x="' + tx + '" y="' + (cy + 4).toFixed(1) + '" text-anchor="' + anchor + '">' + lbl + '</text>' +
        '<title>' + studyEsc((p.label || p.arm_id) + " | " + mx + "=" + x.toFixed(2) + " | " + my + "=" + y.toFixed(2)) + '</title></g>';
    }).join("");
    const sloLine = (axes[1] && typeof axes[1].slo_limit === "number" && axes[1].slo_limit >= minY && axes[1].slo_limit <= maxY)
      ? '<line x1="' + pad.l + '" y1="' + sy(axes[1].slo_limit).toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + sy(axes[1].slo_limit).toFixed(1) + '" stroke="var(--danger)" stroke-dasharray="3 3" stroke-width="1.2" />'
      : "";
    return '<div class="study-chart-card"><h4>帕累托前沿对比（吞吐 × 延迟）</h4>' +
      '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="帕累托前沿对比图">' + grid + sloLine + frontierLine +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + pad.t + '" x2="' + pad.l + '" y2="' + (H - pad.b) + '" />' +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '" />' +
      '<text class="pareto-tick" x="' + pad.l + '" y="' + (H - 28) + '">' + minX.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (W - pad.r) + '" y="' + (H - 28) + '" text-anchor="end">' + maxX.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 8) + '" y="' + (H - pad.b) + '" text-anchor="end">' + minY.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 8) + '" y="' + (pad.t + 6) + '" text-anchor="end">' + maxY.toFixed(1) + '</text>' +
      '<text class="pareto-label" x="' + ((pad.l + W - pad.r) / 2).toFixed(1) + '" y="' + (H - 10) + '" text-anchor="middle">' + studyEsc(_axisTitle(mx)) + '</text>' +
      '<text class="pareto-label" x="16" y="' + ((pad.t + H - pad.b) / 2).toFixed(1) + '" text-anchor="middle" transform="rotate(-90 16 ' + ((pad.t + H - pad.b) / 2).toFixed(1) + ')">' + studyEsc(_axisTitle(my)) + '</text>' +
      dots + '</svg>' +
      '<div class="pareto-legend"><span><i class="pareto-swatch"></i>达标候选</span><span><i class="pareto-swatch pareto-swatch--hollow"></i>待判定/基线</span><span><i class="pareto-swatch pareto-swatch--ghost"></i>门禁违例</span></div></div>';
  }

  function _renderCiDivergingSvg(card) {
    const rows = (card && Array.isArray(card.rows)) ? card.rows : [];
    const baseId = card && card.baseline_arm_id;
    const base = rows.find((r) => r.arm_id === baseId) || rows[0];
    if (!base || rows.length < 2) {
      return '<div class="study-chart-card"><h4>相对基线变化与 95% 置信区间</h4><p class="study-muted">至少需要 2 个方案臂才能绘制相对变化分布图。</p></div>';
    }
    const cands = rows.filter((r) => r.arm_id !== base.arm_id);
    const metrics = [
      ["goodput_tok_s_per_gpu", "吞吐 ↑", false],
      ["ttft_p95_ms", "TTFT ↓", true],
      ["tpot_p95_ms", "TPOT ↓", true],
    ];
    const items = [];
    cands.forEach((r) => {
      metrics.forEach(([mk, mLbl, lowerGood]) => {
        const bv = Number((base.metrics || {})[mk]);
        const cv = Number((r.metrics || {})[mk]);
        if (!Number.isFinite(bv) || bv === 0 || !Number.isFinite(cv)) return;
        const pct = ((cv - bv) / Math.abs(bv)) * 100;
        const ci = (r.ci && r.ci[mk]) || {};
        const lo = (typeof ci.delta_pct_low === "number") ? ci.delta_pct_low : pct;
        const hi = (typeof ci.delta_pct_high === "number") ? ci.delta_pct_high : pct;
        items.push({ armId: r.arm_id || r.label, label: (r.label || r.arm_id) + " · " + mLbl, pct, lo, hi, good: lowerGood ? pct <= 0 : pct >= 0 });
      });
    });
    if (!items.length) {
      return '<div class="study-chart-card"><h4>相对基线变化与 95% 置信区间</h4><p class="study-muted">暂无可比较的吞吐或延迟指标。</p></div>';
    }
    const maxAbs = Math.max(10, ...items.map((it) => Math.max(Math.abs(it.pct), Math.abs(it.lo), Math.abs(it.hi)))) * 1.15;
    const rowH = 26, W = 500, padL = 112, padR = 58, padT = 26, padB = 28;
    const H = padT + padB + items.length * rowH;
    const midX = padL + (W - padL - padR) / 2;
    const sx = (v) => midX + (v / maxAbs) * ((W - padL - padR) / 2);
    const bars = items.map((it, idx) => {
      const y = padT + idx * rowH + 5;
      const cy = y + 7;
      const x1 = sx(Math.min(0, it.pct)), x2 = sx(Math.max(0, it.pct));
      const fill = it.good ? "var(--success-solid)" : "var(--danger-solid)";
      const hasWhisker = Math.abs(it.hi - it.lo) > 0.05;
      const whisker = hasWhisker
        ? '<line x1="' + sx(it.lo).toFixed(1) + '" y1="' + cy + '" x2="' + sx(it.hi).toFixed(1) + '" y2="' + cy + '" stroke="var(--ink-primary)" stroke-width="1.3" />' +
          '<line x1="' + sx(it.lo).toFixed(1) + '" y1="' + (cy - 4) + '" x2="' + sx(it.lo).toFixed(1) + '" y2="' + (cy + 4) + '" stroke="var(--ink-primary)" stroke-width="1.2" />' +
          '<line x1="' + sx(it.hi).toFixed(1) + '" y1="' + (cy - 4) + '" x2="' + sx(it.hi).toFixed(1) + '" y2="' + (cy + 4) + '" stroke="var(--ink-primary)" stroke-width="1.2" />'
        : "";
      const txt = (it.pct >= 0 ? "+" : "") + it.pct.toFixed(1) + "%";
      return '<g data-arm-id="' + studyEsc(it.armId) + '">' +
        '<text x="' + (padL - 8) + '" y="' + (cy + 4) + '" text-anchor="end" font-size="11" fill="var(--ink-secondary)">' + studyEsc(it.label) + '</text>' +
        '<rect x="' + x1.toFixed(1) + '" y="' + y + '" width="' + Math.max(2, x2 - x1).toFixed(1) + '" height="14" rx="2" fill="' + fill + '" opacity="0.78" />' +
        whisker +
        '<text x="' + (W - padR + 8) + '" y="' + (cy + 4) + '" font-size="11" fill="' + fill + '" font-weight="600">' + studyEsc(txt) + '</text></g>';
    }).join("");
    return '<div class="study-chart-card"><h4>相对基线 ' + studyEsc(base.label || base.arm_id) + ' 变化 Δ% 及 95% 区间</h4>' +
      '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="相对基线变化与置信区间图">' +
      '<line x1="' + midX.toFixed(1) + '" y1="' + (padT - 4) + '" x2="' + midX.toFixed(1) + '" y2="' + (H - padB + 4) + '" stroke="var(--border-strong)" stroke-width="1.2" stroke-dasharray="3 2" />' +
      '<text x="' + midX.toFixed(1) + '" y="' + (padT - 10) + '" text-anchor="middle" font-size="10" fill="var(--ink-tertiary)">0% 基线</text>' +
      '<text x="' + padL + '" y="' + (H - 8) + '" font-size="10" fill="var(--ink-tertiary)">-' + maxAbs.toFixed(0) + '%</text>' +
      '<text x="' + (W - padR) + '" y="' + (H - 8) + '" text-anchor="end" font-size="10" fill="var(--ink-tertiary)">+' + maxAbs.toFixed(0) + '%</text>' +
      bars + '</svg></div>';
  }

  function renderStudyParetoSvgHtml(card) {
    return '<div class="study-dual-charts">' + _renderParetoSvg(card) + _renderCiDivergingSvg(card) + '</div>';
  }

  globalScope.InferBenchStudyCharts = {
    renderStudyParetoSvgHtml,
    renderStudyCiDivergingSvgHtml: _renderCiDivergingSvg,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
