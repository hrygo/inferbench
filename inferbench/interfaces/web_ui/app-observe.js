"use strict";
// Real-time observability renderer: live mission control, pure-SVG sparklines,
// stage gate check pills, and 24h rolling soak drift diagnostics (zero external deps).

const LIVE_RUN_CACHE = new Map();
const LIVE_TELEMETRY_CACHE = new Map();

function formatCompactElapsed(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad = (v) => String(v).padStart(2, "0");
  return h > 0 ? (h + ":" + pad(m) + ":" + pad(rem)) : (pad(m) + ":" + pad(rem));
}

function ingestLiveProgressEvent(ev) {
  if (!ev || !ev.experiment_id) return;
  const key = String(ev.experiment_id);
  const prev = LIVE_RUN_CACHE.get(key) || {};
  LIVE_RUN_CACHE.set(key, Object.assign({}, prev, ev, { _ts: Date.now() }));
  if (typeof renderLedger === "function" && state.view === "runs") {
    renderLedger();
  }
}

function ingestTelemetrySampleEvent(ev) {
  if (!ev || !ev.run_id) return;
  const key = String(ev.run_id);
  const arr = LIVE_TELEMETRY_CACHE.get(key) || [];
  const baseTs = arr.length ? (arr[0].elapsed_sec || 0) : 0;
  const nextElapsed = arr.length ? ((arr[arr.length - 1].elapsed_sec || 0) + 3) : baseTs;
  arr.push({
    elapsed_sec: nextElapsed,
    hbm_peak_pct: ev.hbm_peak_pct,
    host_ram_pct: ev.host_ram_pct,
    engine_cache_hit_rate: ev.engine_cache_hit_rate,
    current_tps: ev.current_tps,
    ttft_p95_ms: ev.ttft_p95_ms
  });
  if (arr.length > 180) LIVE_TELEMETRY_CACHE.set(key, arr.filter((_, i) => i % 2 === 0));
  else LIVE_TELEMETRY_CACHE.set(key, arr);
}

function getLiveExperimentSummary(expId) {
  return LIVE_RUN_CACHE.get(String(expId || "")) || null;
}

function renderStageGateChecks(checks) {
  if (!Array.isArray(checks) || !checks.length) return "";
  return '<div class="gate-check-row">' + checks.map((c) => {
    const ok = Boolean(c.passed);
    const actual = c.actual === null || c.actual === undefined ? "—" : String(c.actual);
    return '<span class="gate-pill ' + (ok ? "gate-pill--pass" : "gate-pill--fail") + '" title="阈值 ' + esc(c.threshold || "") + '">' +
      iconSvg(ok ? "ic-check" : "ic-alert", "ui-icon--xs") +
      '<span>' + esc(c.name) + ' ' + esc(actual) + '</span>' +
    '</span>';
  }).join("") + '</div>';
}

function renderSparklineCard(title, valueText, points, opts) {
  const o = opts || {};
  const valid = (points || []).map((v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v)));
  const nums = valid.filter((v) => v !== null);
  const tone = o.tone || "accent";
  if (nums.length < 2) {
    return '<div class="sparkline-card" data-tone="' + esc(tone) + '">' +
      '<div class="sparkline-head"><span>' + esc(title) + '</span><strong>' + esc(valueText) + '</strong></div>' +
      '<div class="sparkline-empty">' + (nums.length === 1 ? "仅 1 个采样点" : "等待采样数据") + '</div>' +
    '</div>';
  }
  const w = 220;
  const h = 54;
  const padY = 5;
  let minV = o.min !== undefined ? Number(o.min) : Math.min.apply(null, nums);
  let maxV = o.max !== undefined ? Number(o.max) : Math.max.apply(null, nums);
  if (o.threshold !== undefined && Number(o.threshold) > maxV) maxV = Number(o.threshold) * 1.04;
  if (maxV <= minV) maxV = minV + 1;
  const span = maxV - minV;
  const xStep = valid.length > 1 ? w / (valid.length - 1) : w;
  const coords = [];
  valid.forEach((v, i) => {
    if (v === null) return;
    const x = +(i * xStep).toFixed(1);
    const y = +(h - padY - ((v - minV) / span) * (h - padY * 2)).toFixed(1);
    coords.push([x, y]);
  });
  const linePath = coords.map((pt, i) => (i === 0 ? "M" : "L") + pt[0] + " " + pt[1]).join(" ");
  const areaPath = linePath + " L" + coords[coords.length - 1][0] + " " + h + " L" + coords[0][0] + " " + h + " Z";
  const last = coords[coords.length - 1];
  let threshSvg = "";
  if (o.threshold !== undefined && Number.isFinite(Number(o.threshold))) {
    const ty = +(h - padY - ((Number(o.threshold) - minV) / span) * (h - padY * 2)).toFixed(1);
    threshSvg = '<line class="sparkline-threshold" x1="0" y1="' + ty + '" x2="' + w + '" y2="' + ty + '" />';
  }
  const fmt = o.unit ? ((x) => formatNumber(x, o.decimals !== undefined ? o.decimals : 1) + o.unit) : ((x) => formatNumber(x, 1));
  const gid = "sg_" + title.replace(/[^a-zA-Z0-9]/g, "") + "_" + tone;
  return '<div class="sparkline-card" data-tone="' + esc(tone) + '">' +
    '<div class="sparkline-head"><span>' + esc(title) + '</span><strong>' + esc(valueText) + '</strong></div>' +
    '<svg class="sparkline-svg" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none" aria-hidden="true">' +
      '<defs><linearGradient id="' + esc(gid) + '" x1="0" y1="0" x2="0" y2="1">' +
        '<stop offset="0%" stop-color="currentColor" stop-opacity="0.22" />' +
        '<stop offset="100%" stop-color="currentColor" stop-opacity="0.0" />' +
      '</linearGradient></defs>' +
      threshSvg +
      '<path class="sparkline-area" d="' + areaPath + '" fill="url(#' + esc(gid) + ')" />' +
      '<path class="sparkline-line" d="' + linePath + '" />' +
      '<circle class="sparkline-dot" cx="' + last[0] + '" cy="' + last[1] + '" r="2.6" />' +
    '</svg>' +
    '<div class="sparkline-foot"><span>' + esc(fmt(Math.min.apply(null, nums))) + '</span><span>' + esc(fmt(Math.max.apply(null, nums))) + '</span></div>' +
  '</div>';
}

function renderLiveMissionControl(live, stages, planStages) {
  const l = live || {};
  const prog = l.progress && typeof l.progress === "object" ? l.progress : {};
  const stageList = Array.isArray(l.stages) && l.stages.length
    ? l.stages
    : (Array.isArray(stages) && stages.length ? stages : (Array.isArray(planStages) ? planStages : []));
  const doneCount = stageList.filter((s) => String(s.status || "").toUpperCase() === "COMPLETED").length;
  const isDuration = prog.duration_sec !== null && prog.duration_sec !== undefined && Number(prog.duration_sec) > 0;
  let pct = 0;
  let progLabel = "准备中…";
  if (isDuration) {
    pct = Math.min(100, Math.round(((Number(prog.elapsed_sec || l.elapsed_sec || 0)) / Number(prog.duration_sec)) * 100));
    progLabel = formatCompactElapsed(prog.elapsed_sec || l.elapsed_sec || 0) + " / " + formatCompactElapsed(prog.duration_sec);
  } else if (prog.total) {
    pct = Math.min(100, Math.round(((Number(prog.completed || 0)) / Math.max(1, Number(prog.total))) * 100));
    progLabel = (prog.completed || 0) + " / " + prog.total + " 请求";
  } else if (stageList.length) {
    pct = Math.min(100, Math.round((doneCount / stageList.length) * 100));
    progLabel = doneCount + " / " + stageList.length + " 阶段";
  }

  const stepper = stageList.map((s) => {
    const st = String(s.status || "PENDING").toUpperCase();
    const cls = st === "COMPLETED" ? "is-done" : (st === "RUNNING" ? "is-active" : (st === "FAILED" ? "is-failed" : ""));
    return '<span class="stage-step-chip ' + cls + '" title="' + esc(s.stage_name || "") + '">' +
      '<span class="step-seq">' + esc(s.seq_no || "") + '</span>' +
      '<span class="step-name">' + esc(String(s.stage_name || "").replace(/^\d+_/, "")) + '</span>' +
    '</span>';
  }).join("");

  return '<section class="live-mission-card" aria-label="实时执行态势">' +
    '<div class="mission-top">' +
      '<div class="mission-stage-info">' +
        '<span class="badge badge--running">' + esc(l.active_stage_name || "运行中") + '</span>' +
        '<strong class="mission-prog-text">' + esc(progLabel) + '</strong>' +
      '</div>' +
      '<div class="mission-kpis">' +
        '<span>TPS <strong>' + (prog.current_tps !== undefined && prog.current_tps !== null ? esc(formatNumber(prog.current_tps, 1)) : "—") + '</strong></span>' +
        '<span>TTFT P95 <strong>' + (prog.ttft_p95_ms !== undefined && prog.ttft_p95_ms !== null ? esc(formatNumber(prog.ttft_p95_ms, 0) + " ms") : "—") + '</strong></span>' +
        '<span>ETA <strong>' + (prog.eta_sec !== undefined && prog.eta_sec !== null ? esc(formatCompactElapsed(prog.eta_sec)) : "—") + '</strong></span>' +
      '</div>' +
    '</div>' +
    '<div class="mission-bar" aria-hidden="true"><i style="width:' + pct + '%"></i></div>' +
    (stepper ? '<div class="stage-stepper">' + stepper + '</div>' : "") +
  '</section>';
}

function renderTelemetryCharts(series, fallback) {
  const rows = Array.isArray(series) ? series : [];
  const fb = fallback && typeof fallback === "object" ? fallback : {};
  const soakWins = Array.isArray(fb.soakWindows) ? fb.soakWindows : [];
  const stageList = Array.isArray(fb.stages) ? fb.stages : [];
  if (!rows.length && soakWins.length < 2 && stageList.length < 2) {
    return '<div class="sparkline-placeholder">' + iconSvg("ic-chart", "ui-icon--sm") + '<span>暂无时序遥测采样点</span></div>';
  }
  const isNum = (v) => v !== null && v !== undefined && Number.isFinite(Number(v));
  const countFinite = (arr) => arr.reduce((c, v) => c + (isNum(v) ? 1 : 0), 0);
  const pickSeries = (primary, fbSoak, fbStages) => {
    if (countFinite(primary) >= 2) return primary;
    if (countFinite(fbSoak) >= 2) return fbSoak;
    if (countFinite(fbStages) >= 2) return fbStages;
    return primary;
  };
  const lastFinite = (arr) => {
    for (let i = arr.length - 1; i >= 0; i--) {
      if (isNum(arr[i])) return Number(arr[i]);
    }
    return null;
  };
  const hbmPts = rows.length ? rows.map((r) => r.hbm_peak_pct) : stageList.map((s) => s && s.telemetry && s.telemetry.hbm_peak_pct);
  const ramPts = rows.map((r) => r.host_ram_pct);
  const kvPts = rows.map((r) => (r.engine_cache_hit_rate !== null && r.engine_cache_hit_rate !== undefined ? Number(r.engine_cache_hit_rate) * 100 : null));
  const hasKv = countFinite(kvPts) >= 2;
  const tpsPts = pickSeries(
    rows.map((r) => r.current_tps),
    soakWins.map((w) => w && w.agg_output_tps),
    stageList.map((s) => s && s.metrics && s.metrics.agg_output_tps)
  );
  const ttftPts = pickSeries(
    rows.map((r) => r.ttft_p95_ms),
    soakWins.map((w) => w && w.ttft_p95_ms),
    stageList.map((s) => s && s.metrics && s.metrics.ttft_p95_ms)
  );
  const hbm = lastFinite(hbmPts);
  const ram = lastFinite(ramPts);
  const kv = lastFinite(kvPts);
  const tps = lastFinite(tpsPts);
  const ttft = lastFinite(ttftPts);
  return '<div class="sparkline-grid">' +
    renderSparklineCard("HBM 水位", hbm !== null ? formatNumber(hbm, 1) + "%" : "—", hbmPts, { tone: hbm !== null && hbm >= 90 ? "danger" : "accent", min: 0, max: 100, threshold: 92, unit: "%", decimals: 1 }) +
    renderSparklineCard("主机 RAM", ram !== null ? formatNumber(ram, 1) + "%" : "—", ramPts, { tone: "cyan", min: 0, max: 100, threshold: 85, unit: "%", decimals: 1 }) +
    renderSparklineCard(hasKv ? "KV 缓存命中率" : "吞吐 TPS", hasKv ? (kv !== null ? formatNumber(kv, 1) + "%" : "—") : (tps !== null ? formatNumber(tps, 1) : "—"), hasKv ? kvPts : tpsPts, { tone: "success", min: 0, unit: hasKv ? "%" : "", decimals: 1 }) +
    renderSparklineCard("TTFT P95", ttft !== null ? formatNumber(ttft, 0) + " ms" : "—", ttftPts, { tone: "warn", min: 0, unit: " ms", decimals: 0 }) +
  '</div>';
}

function renderSoakDriftSection(soakWindows, soakDrift) {
  const wins = Array.isArray(soakWindows) ? soakWindows : [];
  if (!wins.length && !soakDrift) return "";
  const d = soakDrift || {};
  const v = String(d.stability_verdict || "STABLE").toUpperCase();
  const vLabel = v === "STABLE" ? "运行平稳" : (v === "DRIFT_WARN" ? "轻度漂移" : "性能退化");
  const vTone = v === "STABLE" ? "completed" : (v === "DRIFT_WARN" ? "draft" : "failed");
  const chips = [
    ["TTFT 漂移", (Number(d.ttft_p95_drift_pct || 0) >= 0 ? "+" : "") + formatNumber(d.ttft_p95_drift_pct || 0, 1) + "%"],
    ["TPOT 漂移", (Number(d.tpot_p95_drift_pct || 0) >= 0 ? "+" : "") + formatNumber(d.tpot_p95_drift_pct || 0, 1) + "%"],
    ["峰值错误率", formatNumber(Number(d.error_rate_max || 0) * 100, 2) + "%"],
    ["统计窗口", String(d.window_count || wins.length)]
  ].map(([k, val]) => '<div class="insight-chip"><span>' + esc(k) + '</span><strong>' + esc(val) + '</strong></div>').join("");

  const tbl = wins.length ? (
    '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr>' +
    '<th>窗口</th><th>耗时</th><th>请求 / 错误</th><th>TTFT P95</th><th>TPOT P95</th><th>TPS</th>' +
    '</tr></thead><tbody>' +
    wins.slice(-12).map((w) => '<tr>' +
      '<td>#' + esc((w.window_idx || 0) + 1) + '</td>' +
      '<td>' + esc(formatCompactElapsed(w.elapsed_sec || 0)) + '</td>' +
      '<td>' + esc(w.requests || 0) + ' / ' + esc(w.error_count || 0) + '</td>' +
      '<td>' + (w.ttft_p95_ms !== null && w.ttft_p95_ms !== undefined ? esc(formatNumber(w.ttft_p95_ms, 0) + " ms") : "—") + '</td>' +
      '<td>' + (w.tpot_p95_ms !== null && w.tpot_p95_ms !== undefined ? esc(formatNumber(w.tpot_p95_ms, 1) + " ms") : "—") + '</td>' +
      '<td>' + (w.agg_output_tps !== null && w.agg_output_tps !== undefined ? esc(formatNumber(w.agg_output_tps, 1)) : "—") + '</td>' +
    '</tr>').join("") +
    '</tbody></table></div>'
  ) : "";

  return '<section class="soak-drift-panel">' +
    '<div class="soak-drift-head"><h3 class="panel-mini-title">长稳滚动窗口诊断</h3><span class="badge badge--' + vTone + '">' + esc(vLabel) + '</span></div>' +
    '<div class="insight-grid">' + chips + '</div>' + tbl +
  '</section>';
}

async function fetchAndRenderRunTelemetry(runId, expId, containerEl, fallback) {
  if (!runId || !containerEl) return;
  try {
    const res = await fetchJson("/v1/runs/" + encodeURIComponent(runId) + "/telemetry?limit=180");
    if (state.activeDetailExpId !== expId) return;
    const samples = Array.isArray(res && res.samples) ? res.samples : [];
    const target = containerEl.querySelector("[data-telemetry-slot]");
    if (target) target.innerHTML = renderTelemetryCharts(samples, fallback);
  } catch (_err) {
    /* keep placeholder silently when run has no telemetry yet */
  }
}
