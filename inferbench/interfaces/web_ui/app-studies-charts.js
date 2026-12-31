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

  function _fmtDistinctTicks(lo, hi) {
    for (const d of [1, 2, 3]) {
      const a = lo.toFixed(d), b = hi.toFixed(d);
      if (a !== b || lo === hi) return [a, b];
    }
    return [lo.toFixed(3), hi.toFixed(3)];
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
    const W = 344, H = 218, pad = { l: 54, r: 18, t: 20, b: 40 };
    const rawMinX = Math.min(...valsX), rawMaxX = Math.max(...valsX);
    const rawMinY = Math.min(...valsY), rawMaxY = Math.max(...valsY);
    const baseSpanX = (rawMaxX - rawMinX) || Math.max(0.5, Math.abs(rawMinX) * 0.05);
    const baseSpanY = (rawMaxY - rawMinY) || Math.max(0.5, Math.abs(rawMinY) * 0.05);
    const minX = rawMinX - baseSpanX * 0.22, maxX = rawMaxX + baseSpanX * 0.22;
    const minY = rawMinY - baseSpanY * 0.22, maxY = rawMaxY + baseSpanY * 0.22;
    const [tickMinX, tickMaxX] = _fmtDistinctTicks(minX, maxX);
    const [tickMinY, tickMaxY] = _fmtDistinctTicks(minY, maxY);
    const midY = (minY + maxY) / 2;
    const midYTxt = Math.abs(maxY - minY) < 0.4 ? midY.toFixed(2) : midY.toFixed(1);
    const spanX = (maxX - minX) || 1, spanY = (maxY - minY) || 1;
    const sx = (v) => pad.l + ((v - minX) / spanX) * (W - pad.l - pad.r);
    const sy = (v) => H - pad.b - ((v - minY) / spanY) * (H - pad.t - pad.b);
    const plotBg = '<rect x="' + pad.l + '" y="' + pad.t + '" width="' + (W - pad.l - pad.r) + '" height="' + (H - pad.t - pad.b) + '" rx="4" fill="var(--surface-subtle)" fill-opacity="0.7" />' +
      '<text x="' + (W - pad.r - 6) + '" y="' + (H - pad.b - 6) + '" text-anchor="end" font-size="9.5" font-weight="600" fill="var(--success)" opacity="0.88">更优方向 ↘</text>';
    const grid = [0.25, 0.5, 0.75].map((f) => {
      const y = pad.t + (1 - f) * (H - pad.t - pad.b);
      return '<line class="pareto-grid" x1="' + pad.l + '" y1="' + y.toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + y.toFixed(1) + '" />';
    }).join("");
    const isFront = (p) => Boolean(p.frontier || p.on_front || p.pareto_front);
    const frontierPts = points
      .filter((p) => isFront(p) && !p.ghost)
      .map((p) => [sx(metricVal(p, mx)), sy(metricVal(p, my))])
      .filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y))
      .sort((a, b) => a[0] - b[0]);
    const frontierLine = frontierPts.length >= 2
      ? '<polyline fill="none" stroke="var(--accent)" stroke-width="1.75" stroke-dasharray="4 3" opacity="0.85" points="' + frontierPts.map(([x, y]) => x.toFixed(1) + "," + y.toFixed(1)).join(" ") + '" />'
      : "";
    const dots = points.map((p) => {
      const x = metricVal(p, mx), y = metricVal(p, my);
      if (!Number.isFinite(x) || !Number.isFinite(y)) return "";
      const cx = sx(x), cy = sy(y);
      const isCtrl = p.role === "control" || p.arm_id === (card && card.baseline_arm_id);
      const flip = cx > (W - pad.r - 68);
      const tx = (cx + (flip ? -10 : 10)).toFixed(1);
      const anchor = flip ? "end" : "start";
      const cls = "pareto-point" + (p.ghost ? " pareto-point--ghost" : (p.hollow ? " pareto-point--hollow" : ""));
      const idAttr = ' data-arm-id="' + studyEsc(p.arm_id || p.label) + '"';
      const marker = isCtrl
        ? '<rect class="' + cls + '" x="' + (cx - 5.5).toFixed(1) + '" y="' + (cy - 5.5).toFixed(1) + '" width="11" height="11" rx="2"' + idAttr + ' />'
        : '<circle class="' + cls + '" cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="5.5"' + idAttr + ' />';
      const halo = isFront(p) && !p.ghost
        ? '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="9.5" fill="none" stroke="var(--accent)" stroke-width="1.25" opacity="0.52" />'
        : "";
      const lbl = studyEsc(p.label || p.arm_id) + (p.ghost ? " · 违例" : (isCtrl ? " (基线)" : ""));
      const ty = cy < pad.t + 16 ? cy + 15 : (cy > H - pad.b - 14 ? cy - 10 : cy + 4);
      return '<g' + idAttr + '>' + halo + marker +
        '<text class="pareto-point-text" x="' + tx + '" y="' + ty.toFixed(1) + '" text-anchor="' + anchor + '">' + lbl + '</text>' +
        '<title>' + studyEsc((p.label || p.arm_id) + " | " + _axisTitle(mx) + "=" + x.toFixed(2) + " | " + _axisTitle(my) + "=" + y.toFixed(2) + (isFront(p) ? " | 帕累托前沿" : "")) + '</title></g>';
    }).join("");
    const sloLim = axes[1] ? (typeof axes[1].slo_threshold === "number" ? axes[1].slo_threshold : (typeof axes[1].slo_limit === "number" ? axes[1].slo_limit : null)) : null;
    const sloLine = (sloLim !== null && sloLim >= minY && sloLim <= maxY)
      ? '<line x1="' + pad.l + '" y1="' + sy(sloLim).toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + sy(sloLim).toFixed(1) + '" stroke="var(--danger)" stroke-dasharray="3 3" stroke-width="1.2" /><text x="' + (pad.l + 4) + '" y="' + (sy(sloLim) - 4).toFixed(1) + '" font-size="9" fill="var(--danger)">SLO ' + sloLim + '</text>'
      : "";
    return '<div class="study-chart-card"><h4>帕累托前沿对比（吞吐 × 延迟）</h4>' +
      '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="帕累托前沿对比图">' + plotBg + grid + sloLine + frontierLine +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + pad.t + '" x2="' + pad.l + '" y2="' + (H - pad.b) + '" />' +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '" />' +
      '<text class="pareto-tick" x="' + pad.l + '" y="' + (H - 25) + '">' + tickMinX + '</text>' +
      '<text class="pareto-tick" x="' + (W - pad.r) + '" y="' + (H - 25) + '" text-anchor="end">' + tickMaxX + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (H - pad.b + 4) + '" text-anchor="end">' + tickMinY + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + ((pad.t + H - pad.b) / 2 + 4).toFixed(1) + '" text-anchor="end">' + midYTxt + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (pad.t + 5) + '" text-anchor="end">' + tickMaxY + '</text>' +
      '<text class="pareto-label" x="' + ((pad.l + W - pad.r) / 2).toFixed(1) + '" y="' + (H - 8) + '" text-anchor="middle">' + studyEsc(_axisTitle(mx)) + '</text>' +
      '<text class="pareto-label" x="12" y="' + ((pad.t + H - pad.b) / 2).toFixed(1) + '" text-anchor="middle" transform="rotate(-90 12 ' + ((pad.t + H - pad.b) / 2).toFixed(1) + ')">' + studyEsc(_axisTitle(my)) + '</text>' +
      dots + '</svg>' +
      '<div class="pareto-legend"><span><i class="pareto-swatch"></i>达标/前沿</span><span><i class="pareto-swatch pareto-swatch--hollow"></i>待判定/不可比</span><span><i class="pareto-swatch pareto-swatch--ghost"></i>门禁违例</span></div></div>';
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
    const noiseFloor = Number((card && card.verdict_detail && card.verdict_detail.noise_floor_pct) || 3);
    const tierSeen = cands.map((r) => r.ci_tier || "").find(Boolean) || "single_run_point";
    const ciTitleSuffix = tierSeen === "replicate_bootstrap_95" ? "（95% 置信区间）" : (tierSeen === "replicate_minmax_2" ? "（双轮样本极差）" : "（单次点估计）");
    const items = [];
    const hasUtility = Boolean(card && card.scoring_policy && card.scoring_policy.mode === "weighted_utility");
    cands.forEach((r) => {
      if (hasUtility && r.utility_delta != null && Number.isFinite(Number(r.utility_delta))) {
        const dS = Number(r.utility_delta);
        const uci = Array.isArray(r.utility_delta_ci) && r.utility_delta_ci.length === 2 ? r.utility_delta_ci : null;
        const lo = uci ? Number(uci[0]) : dS;
        const hi = uci ? Number(uci[1]) : dS;
        const crosses = uci ? (lo <= 0 && hi >= 0) : false;
        const tone = (Math.abs(dS) < 0.5 || crosses) ? "flat" : (dS > 0 ? "good" : "bad");
        items.push({ armId: r.arm_id || r.label, label: (r.label || r.arm_id) + " · 综合分 Δ", pct: dS, lo, hi, hasRange: Boolean(uci), tone, basis: r.p_holm != null ? "Holm 校正 95% CI" : "single_run_point", unit: "pt" });
      }
      metrics.forEach(([mk, mLbl, lowerGood]) => {
        const bv = Number((base.metrics || {})[mk]);
        const cv = Number((r.metrics || {})[mk]);
        if (!Number.isFinite(bv) || bv === 0 || !Number.isFinite(cv)) return;
        const pct = ((cv - bv) / Math.abs(bv)) * 100;
        const ci = (r.ci && r.ci[mk]) || {};
        const hasRange = typeof ci.delta_pct_low === "number" && typeof ci.delta_pct_high === "number";
        const lo = hasRange ? ci.delta_pct_low : pct;
        const hi = hasRange ? ci.delta_pct_high : pct;
        const ciCrossesZero = hasRange && lo <= 0 && hi >= 0;
        const tone = (Math.abs(pct) < 0.5 || ciCrossesZero) ? "flat" : ((lowerGood ? pct < 0 : pct > 0) ? "good" : "bad");
        items.push({ armId: r.arm_id || r.label, label: (r.label || r.arm_id) + " · " + mLbl, pct, lo, hi, hasRange, tone, basis: ci.delta_ci_basis || ci.tier || "" });
      });
    });
    if (!items.length) {
      return '<div class="study-chart-card"><h4>相对基线变化 Δ%</h4><p class="study-muted">暂无可比较的吞吐或延迟指标。</p></div>';
    }
    const maxAbs = Math.max(noiseFloor + 2, 10, ...items.map((it) => Math.max(Math.abs(it.pct), Math.abs(it.lo), Math.abs(it.hi)))) * 1.15;
    const estWidth = (s) => Array.from(String(s || "")).reduce((acc, ch) => acc + (ch.charCodeAt(0) > 127 ? 11.2 : 6.6), 0);
    const maxLblW = Math.max(64, ...items.map((it) => estWidth(it.label)));
    const rowH = 34, padL = Math.min(144, Math.max(84, Math.ceil(maxLblW + 14))), padR = 54, padT = 26, padB = 24;
    const W = Math.max(340, padL + 204 + padR);
    const H = padT + padB + items.length * rowH;
    const midX = padL + (W - padL - padR) / 2;
    const sx = (v) => midX + (v / maxAbs) * ((W - padL - padR) / 2);
    const bandX = sx(-noiseFloor), bandW = Math.max(2, sx(noiseFloor) - bandX);
    const noiseBand = '<rect x="' + bandX.toFixed(1) + '" y="' + (padT - 4) + '" width="' + bandW.toFixed(1) + '" height="' + (H - padT - padB + 8) + '" fill="var(--border-subtle)" fill-opacity="0.72" />';
    const bars = items.map((it, idx) => {
      const y = padT + idx * rowH + 9;
      const cy = y + 8;
      const x1 = sx(Math.min(0, it.pct)), x2 = sx(Math.max(0, it.pct));
      const fill = it.tone === "good" ? "var(--success-solid)" : (it.tone === "bad" ? "var(--danger-solid)" : "var(--ink-tertiary)");
      const ink = it.tone === "good" ? "var(--success)" : (it.tone === "bad" ? "var(--danger)" : "var(--ink-secondary)");
      const hasWhisker = it.hasRange && Math.abs(it.hi - it.lo) > 0.05;
      const whisker = hasWhisker
        ? '<line x1="' + sx(it.lo).toFixed(1) + '" y1="' + cy + '" x2="' + sx(it.hi).toFixed(1) + '" y2="' + cy + '" stroke="var(--ink-primary)" stroke-width="1.35" />' +
          '<line x1="' + sx(it.lo).toFixed(1) + '" y1="' + (cy - 4.5) + '" x2="' + sx(it.lo).toFixed(1) + '" y2="' + (cy + 4.5) + '" stroke="var(--ink-primary)" stroke-width="1.25" />' +
          '<line x1="' + sx(it.hi).toFixed(1) + '" y1="' + (cy - 4.5) + '" x2="' + sx(it.hi).toFixed(1) + '" y2="' + (cy + 4.5) + '" stroke="var(--ink-primary)" stroke-width="1.25" />'
        : "";
      const unitSuffix = it.unit || "%";
      const txt = Math.abs(it.pct) < 0.05 ? ("0.0" + unitSuffix) : ((it.pct > 0 ? "+" : "") + it.pct.toFixed(1) + unitSuffix);
      const basisTxt = it.basis === "paired_replicate_bootstrap" ? "配对 Bootstrap 95% CI" : (it.basis === "replicate_minmax_2" ? "双轮极差" : (it.basis === "Holm 校正 95% CI" ? it.basis : "单次点估计"));
      const tip = it.label + "：" + txt + (hasWhisker ? ("（" + basisTxt + ": " + it.lo.toFixed(1) + unitSuffix + " ~ " + it.hi.toFixed(1) + unitSuffix + "）") : ("（" + basisTxt + "）"));
      return '<g data-arm-id="' + studyEsc(it.armId) + '">' +
        '<text x="' + (padL - 7) + '" y="' + (cy + 4) + '" text-anchor="end" font-size="11" fill="var(--ink-primary)">' + studyEsc(it.label) + '</text>' +
        '<rect x="' + x1.toFixed(1) + '" y="' + y + '" width="' + Math.max(3, x2 - x1).toFixed(1) + '" height="16" rx="3" fill="' + fill + '" opacity="0.88" />' +
        whisker +
        '<text x="' + (W - padR + 7) + '" y="' + (cy + 4) + '" font-size="11" fill="' + ink + '" font-weight="600">' + studyEsc(txt) + '</text>' +
        '<title>' + studyEsc(tip) + '</title></g>';
    }).join("");
    const legendTxt = "灰带 ±" + noiseFloor.toFixed(0) + "% 噪声带 · " + (tierSeen === "single_run_point" ? "建议 ≥3 轮复测以输出 95% CI" : "区间跨 0% 无统计显著差异");
    return '<div class="study-chart-card"><h4>相对基线 ' + studyEsc(base.label || base.arm_id) + ' 变化 Δ%' + studyEsc(ciTitleSuffix) + '</h4>' +
      '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="相对基线变化与置信区间图">' +
      noiseBand +
      '<line x1="' + midX.toFixed(1) + '" y1="' + (padT - 4) + '" x2="' + midX.toFixed(1) + '" y2="' + (H - padB + 4) + '" stroke="var(--border-strong)" stroke-width="1.2" stroke-dasharray="3 2" />' +
      '<text x="' + midX.toFixed(1) + '" y="' + (padT - 10) + '" text-anchor="middle" font-size="10" fill="var(--ink-secondary)">0% 基线</text>' +
      '<text x="' + padL + '" y="' + (H - 6) + '" font-size="10" fill="var(--ink-tertiary)">-' + maxAbs.toFixed(0) + '%</text>' +
      '<text x="' + (W - padR) + '" y="' + (H - 6) + '" text-anchor="end" font-size="10" fill="var(--ink-tertiary)">+' + maxAbs.toFixed(0) + '%</text>' +
      bars + '</svg>' +
      '<div class="pareto-legend"><span class="study-muted">' + studyEsc(legendTxt) + '</span></div></div>';
  }

  function renderStudyParetoSvgHtml(card) {
    return '<div class="study-dual-charts">' + _renderParetoSvg(card) + _renderCiDivergingSvg(card) + '</div>';
  }

  globalScope.InferBenchStudyCharts = {
    renderStudyParetoSvgHtml,
    renderStudyCiDivergingSvgHtml: _renderCiDivergingSvg,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
