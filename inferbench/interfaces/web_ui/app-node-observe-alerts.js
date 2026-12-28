"use strict";
// Aggregated alert cards and lifecycle ledger helpers for node observability.

function _renderObsAggCard(g) {
  const sevLabel = g.severity === "critical" ? "危急" : (g.severity === "warn" ? "告警" : "信息");
  const latestClock = g.latestTs ? formatClock(new Date(g.latestTs)) : "—";
  const spanTxt = g.latestTs && g.earliestTs && g.latestTs > g.earliestTs
    ? ("持续 " + _formatSpanDuration(g.latestTs - g.earliestTs))
    : "";

  let metricSummary = "";
  if (g.hasNum) {
    if (g.isDelta) {
      const sumSign = g.sumDelta >= 0 ? "+" : "";
      const sumTxt = sumSign + formatNumber(g.sumDelta, g.metricUnit === "%" ? 1 : 0) + g.metricUnit;
      metricSummary = g.count > 1
        ? ("累计 " + sumTxt + (g.latestMetricRaw ? (" · 最近 " + g.latestMetricRaw) : ""))
        : ("本次 " + (g.latestMetricRaw || sumTxt));
    } else {
      const digits = g.metricUnit === "%" ? 1 : 0;
      const latestTxt = g.latestMetric !== null ? (formatNumber(g.latestMetric, digits) + g.metricUnit) : g.latestMetricRaw;
      if (g.count > 1 && g.minVal !== null && g.maxVal !== null) {
        if (Math.abs(g.maxVal - g.minVal) < 0.05) {
          metricSummary = "持续 " + latestTxt;
        } else {
          metricSummary = "最新 " + latestTxt + " · 范围 " + formatNumber(g.minVal, digits) + "–" + formatNumber(g.maxVal, digits) + g.metricUnit;
        }
      } else {
        metricSummary = "当前 " + latestTxt;
      }
    }
  }

  const historyHtml = g.count > 1
    ? '<details class="obs-agg-history"><summary>查看最近 ' + Math.min(5, g.items.length) + ' 次触发</summary><ul>' +
        g.items.slice(0, 5).map((it) => {
          const clk = it.tsMs ? formatClock(new Date(it.tsMs)) : "—";
          return '<li><time>' + esc(clk) + '</time><span>' + esc(it.metricRaw || it.rawTitle) + (it.seqNo !== null && it.seqNo !== undefined ? (' · 阶段 ' + esc(it.seqNo)) : "") + '</span></li>';
        }).join("") +
      '</ul></details>'
    : "";

  return '<article class="obs-event-item obs-event-agg is-' + esc(g.severity) + '">' +
    '<div class="obs-agg-top">' +
      '<span class="obs-sev-pill">' + esc(sevLabel) + '</span>' +
      '<strong class="obs-agg-title" title="' + esc(g.title) + '">' + esc(g.title) + '</strong>' +
      (g.count > 1 ? '<span class="obs-agg-count" title="窗口内共触发 ' + esc(g.count) + ' 次">×' + esc(g.count) + '</span>' : "") +
    '</div>' +
    '<div class="obs-agg-meta">' +
      (metricSummary ? '<span class="obs-agg-metric">' + esc(metricSummary) + '</span>' : "") +
      '<span class="obs-agg-time">最近 ' + esc(latestClock) + (spanTxt ? (" · " + esc(spanTxt)) : "") + '</span>' +
    '</div>' +
    historyHtml +
  '</article>';
}

function _buildLifecycleLedger(lifecycleGroups) {
  const stageMap = new Map();
  const runRows = [];
  lifecycleGroups.forEach((g) => {
    const sm = g.title.match(_OBS_STAGE_LIFECYCLE_RE);
    if (sm) {
      const action = sm[1];
      let rawName = sm[2].trim();
      let verdict = "";
      const vm = rawName.match(/^(.*?)\s*[（(]\s*(PASS|FAIL|WARN|ERROR|SKIPPED|OK)\s*[)）]\s*$/i);
      if (vm) {
        rawName = vm[1].trim();
        verdict = vm[2].toUpperCase();
      }
      if (!stageMap.has(rawName)) {
        stageMap.set(rawName, { name: rawName, started: 0, finished: 0, verdict: "", latestTs: g.latestTs, count: 0 });
      }
      const entry = stageMap.get(rawName);
      entry.count += g.count;
      if (action === "启动" || action === "开始") entry.started += g.count;
      else entry.finished += g.count;
      if (verdict) entry.verdict = verdict;
      else if (action === "失败") entry.verdict = "FAIL";
      else if (action === "跳过") entry.verdict = "SKIPPED";
      if (g.latestTs !== null && (entry.latestTs === null || g.latestTs > entry.latestTs)) entry.latestTs = g.latestTs;
      return;
    }
    runRows.push(g);
  });

  const stageRows = Array.from(stageMap.values()).sort((a, b) => (b.latestTs || 0) - (a.latestTs || 0));
  const passCount = stageRows.filter((r) => r.verdict === "PASS" || r.verdict === "OK").length;
  const failCount = stageRows.filter((r) => r.verdict === "FAIL" || r.verdict === "ERROR").length;
  const totalEvents = lifecycleGroups.reduce((s, g) => s + g.count, 0);

  const summaryBits = [];
  if (stageRows.length) summaryBits.push(stageRows.length + " 阶段");
  if (passCount) summaryBits.push(passCount + " 通过");
  if (failCount) summaryBits.push(failCount + " 异常");
  if (runRows.length) summaryBits.push(runRows.reduce((s, r) => s + r.count, 0) + " 次运行记录");
  if (!summaryBits.length) summaryBits.push(totalEvents + " 条");

  const runHtml = runRows.length
    ? '<div class="obs-lifecycle-runs">' + runRows.map((r) => {
        const clk = r.latestTs ? formatClock(new Date(r.latestTs)) : "—";
        return '<div class="obs-stage-row obs-stage-row--run"><strong title="' + esc(r.title) + '">' + esc(r.title) + '</strong><span class="obs-stage-row-right">' +
          (r.count > 1 ? '<span class="obs-stage-pill">×' + esc(r.count) + '</span>' : "") +
          '<time>' + esc(clk) + '</time></span></div>';
      }).join("") + '</div>'
    : "";

  const stageHtml = stageRows.length
    ? '<div class="obs-stage-ledger">' + stageRows.map((r) => {
        const clk = r.latestTs ? formatClock(new Date(r.latestTs)) : "—";
        const pillCls = r.verdict === "PASS" || r.verdict === "OK"
          ? " is-pass"
          : (r.verdict === "FAIL" || r.verdict === "ERROR" ? " is-fail" : (r.verdict === "WARN" ? " is-warn" : ""));
        const pillTxt = r.verdict || (r.finished ? "完成" : "已启动");
        return '<div class="obs-stage-row"><strong title="' + esc(r.name) + '">' + esc(r.name) + '</strong><span class="obs-stage-row-right">' +
          '<span class="obs-stage-pill' + pillCls + '">' + esc(pillTxt) + '</span>' +
          '<time>' + esc(clk) + '</time></span></div>';
      }).join("") + '</div>'
    : "";

  return '<details class="obs-sev-group obs-sev-group--lifecycle">' +
    '<summary class="obs-sev-group-head"><span class="obs-sev-group-title">实验阶段与运行生命周期</span><span class="obs-sev-group-meta">' + esc(summaryBits.join(" · ")) + '</span></summary>' +
    '<div class="obs-sev-group-body">' + runHtml + stageHtml + '</div>' +
  '</details>';
}
