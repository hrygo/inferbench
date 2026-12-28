"use strict";
// Pure native SVG chart renderers for A/B/N Study scorecard views.

(function (globalScope) {
  function studyEsc(value) {
    if (typeof esc === "function") return esc(value);
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function renderStudyParetoSvgHtml(card) {
    const views = (card && Array.isArray(card.pareto_views)) ? card.pareto_views : [];
    if (!views.length || !(views[0].points || []).length) {
      return '<p class="study-muted">尚无可用于绘制帕累托前沿的遥测指标（需至少完成一个实验臂）。</p>';
    }
    const view = views[0], axes = view.axes || [], points = view.points || [];
    const mx = axes[0] ? axes[0].metric : "", my = axes[1] ? axes[1].metric : mx;
    const valsX = points.map((p) => Number((p.metrics || {})[mx])).filter(Number.isFinite);
    const valsY = points.map((p) => Number((p.metrics || {})[my])).filter(Number.isFinite);
    if (!valsX.length || !valsY.length) return '<p class="study-muted">暂无有效帕累托坐标点。</p>';
    const W = 580, H = 240, pad = { l: 52, r: 28, t: 24, b: 36 };
    const minX = Math.min(...valsX), maxX = Math.max(...valsX), minY = Math.min(...valsY), maxY = Math.max(...valsY);
    const sx = (v) => pad.l + ((v - minX) / ((maxX - minX) || 1)) * (W - pad.l - pad.r);
    const sy = (v) => H - pad.b - ((v - minY) / ((maxY - minY) || 1)) * (H - pad.t - pad.b);
    const grid = [0.25, 0.5, 0.75, 1].map((f) => {
      const y = pad.t + (1 - f) * (H - pad.t - pad.b);
      return '<line class="pareto-grid" x1="' + pad.l + '" y1="' + y.toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + y.toFixed(1) + '" />';
    }).join("");
    const dots = points.map((p) => {
      const m = p.metrics || {}, x = Number(m[mx]), y = Number(m[my]);
      if (!Number.isFinite(x) || !Number.isFinite(y)) return "";
      const cx = sx(x).toFixed(1), cy = sy(y).toFixed(1);
      const cls = "pareto-point" + (p.ghost ? " pareto-point--ghost" : (p.hollow ? " pareto-point--hollow" : ""));
      return '<circle class="' + cls + '" cx="' + cx + '" cy="' + cy + '" r="6" />' +
        '<text class="pareto-point-text" x="' + (Number(cx) + 9).toFixed(1) + '" y="' + (Number(cy) + 4).toFixed(1) + '">' + studyEsc(p.label || p.arm_id) + (p.ghost ? " · 违例" : "") + '</text>';
    }).join("");
    return '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Ghost Pareto Overlay">' + grid +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + pad.t + '" x2="' + pad.l + '" y2="' + (H - pad.b) + '" />' +
      '<line class="pareto-axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '" />' +
      '<text class="pareto-tick" x="' + pad.l + '" y="' + (H - 22) + '">' + minX.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (W - pad.r) + '" y="' + (H - 22) + '" text-anchor="end">' + maxX.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (H - pad.b) + '" text-anchor="end">' + minY.toFixed(1) + '</text>' +
      '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (pad.t + 6) + '" text-anchor="end">' + maxY.toFixed(1) + '</text>' +
      '<text class="pareto-label" x="' + (W / 2) + '" y="' + (H - 8) + '" text-anchor="middle">' + studyEsc(mx) + '</text>' +
      '<text class="pareto-label" x="14" y="' + (H / 2) + '" text-anchor="middle" transform="rotate(-90 14 ' + (H / 2) + ')">' + studyEsc(my) + '</text>' + dots + '</svg>' +
      '<div class="pareto-legend"><span><i class="pareto-swatch"></i>有效臂</span><span><i class="pareto-swatch pareto-swatch--hollow"></i>待定臂</span><span><i class="pareto-swatch pareto-swatch--ghost"></i>违例 Ghost（虚线）</span></div>';
  }

  globalScope.InferBenchStudyCharts = {
    renderStudyParetoSvgHtml,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
