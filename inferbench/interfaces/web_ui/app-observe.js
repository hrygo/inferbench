"use strict";
// Real-time experiment observability renderer: live mission control, dual-track
// sliding-window loadgen metrics, hardware/engine SVG sparklines, stage bands,
// alert annotations, baseline/cooldown padding, and soak drift diagnostics.

const LIVE_RUN_CACHE = new Map();
const LIVE_TELEMETRY_CACHE = new Map();
const LIVE_PROGRESS_CACHE = new Map();
const LIVE_TELEMETRY_CONTEXT_CACHE = new Map();
let runObsPadSec = 0;
let telemetrySeq = 0;
let liveFlushPending = false;
const LIVE_DIRTY_LEDGER = new Set();
const LIVE_DIRTY_PROGRESS = new Set();
const LIVE_DIRTY_TELEMETRY = new Map();

function renderLiveRunTelemetry(containerEl, runId, expId, extraContext) {
  if (!containerEl || !runId) return;
  const slot = containerEl.querySelector("[data-telemetry-slot]");
  if (!slot) return;
  const key = String(runId);
  const context = Object.assign(
    {},
    LIVE_TELEMETRY_CONTEXT_CACHE.get(key) || {},
    extraContext || {}
  );
  context.padSec = runObsPadSec;
  const html = renderTelemetryCharts(LIVE_TELEMETRY_CACHE.get(key) || [], context);
  if (typeof morphDomHtml === "function") morphDomHtml(slot, html);
  else slot.innerHTML = html;
  wireRunTelemetryControls(containerEl, runId, expId, context);
}

function wireRunTelemetryControls(containerEl, runId, expId, fallback) {
  const slot = containerEl && containerEl.querySelector("[data-telemetry-slot]");
  if (!slot) return;
  slot.querySelectorAll("[data-run-pad]").forEach((btn) => {
    btn.onclick = () => {
      runObsPadSec = Number(btn.getAttribute("data-run-pad") || 0);
      void fetchAndRenderRunTelemetry(runId, expId, containerEl, fallback);
    };
  });
}

function formatCompactElapsed(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad = (v) => String(v).padStart(2, "0");
  return h > 0 ? (h + ":" + pad(m) + ":" + pad(rem)) : (pad(m) + ":" + pad(rem));
}

function scheduleLiveFlush() {
  if (liveFlushPending) return;
  liveFlushPending = true;
  const run = () => { liveFlushPending = false; flushLiveDomUpdates(); };
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(run);
  else if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
  else setTimeout(run, 16);
}

function currentDetailRunId() {
  const data = typeof lastDetailData !== "undefined" ? lastDetailData : null;
  const runs = data && Array.isArray(data.runs) ? data.runs : [];
  const last = runs.length ? runs[runs.length - 1] : null;
  return last && last.run_id ? String(last.run_id) : "";
}

function flushLiveDomUpdates() {
  if (typeof document !== "undefined" && document.hidden) return false;
  const ledgerIds = Array.from(LIVE_DIRTY_LEDGER);
  LIVE_DIRTY_LEDGER.clear();
  if (state.view === "runs" && typeof patchLedgerLiveNote === "function") ledgerIds.forEach((id) => patchLedgerLiveNote(id));
  const progressIds = Array.from(LIVE_DIRTY_PROGRESS);
  LIVE_DIRTY_PROGRESS.clear();
  const telemetryEntries = Array.from(LIVE_DIRTY_TELEMETRY.entries());
  LIVE_DIRTY_TELEMETRY.clear();
  const active = String(state.activeDetailExpId || "");
  if (!active || !ui.detailPanel || !ui.detailPanel.open || !ui.detailObserve) return true;
  const data = typeof lastDetailData !== "undefined" ? lastDetailData : null;
  const stages = data && Array.isArray(data.stages) ? data.stages : [];
  const planStages = data && data.plan && Array.isArray(data.plan.stages) ? data.plan.stages : [];
  if (progressIds.includes(active)) {
    const missionEl = ui.detailObserve.querySelector("[data-live-mission-slot]");
    const latest = LIVE_RUN_CACHE.get(active) || null;
    if (missionEl && latest && typeof patchLiveMissionControl === "function") {
      const liveStages = data && data.live && Array.isArray(data.live.stages) ? data.live.stages : stages;
      const liveObj = Object.assign({}, latest, {
        active_stage_name: latest.stage_name || latest.active_stage_name || "",
        elapsed_sec: latest.elapsed_sec,
        progress: latest,
        stages: liveStages
      });
      patchLiveMissionControl(missionEl, liveObj, stages, planStages);
    }
  }
  const currentRun = currentDetailRunId();
  const dirtyRuns = new Set();
  telemetryEntries.forEach((runs, expId) => {
    if (String(expId) === active) runs.forEach((runId) => dirtyRuns.add(String(runId)));
  });
  if (progressIds.includes(active) && currentRun) dirtyRuns.add(currentRun);
  if (currentRun && dirtyRuns.has(currentRun)) {
    renderLiveRunTelemetry(ui.detailObserve, currentRun, active, {
      progressSeries: LIVE_PROGRESS_CACHE.get(currentRun) || [],
      stages
    });
  }
  return true;
}

function ingestLiveProgressEvent(ev) {
  if (!ev || !ev.experiment_id) return;
  const key = String(ev.experiment_id);
  const prev = LIVE_RUN_CACHE.get(key) || {};
  const stageChanged = Boolean(ev.stage_name && prev.stage_name && String(ev.stage_name) !== String(prev.stage_name));
  const merged = Object.assign({}, prev, ev, { _ts: Date.now() });
  if (stageChanged) {
    merged.atom_id = ev.atom_id ? String(ev.atom_id) : "";
    merged.atom_title = ev.atom_title ? String(ev.atom_title) : "";
    merged.stage_label = ev.stage_label ? String(ev.stage_label) : "";
  } else if (Object.prototype.hasOwnProperty.call(ev, "atom_id")) {
    merged.atom_id = ev.atom_id ? String(ev.atom_id) : "";
  }
  LIVE_RUN_CACHE.set(key, merged);
  if (ev.run_id) {
    const rk = String(ev.run_id);
    const pArr = LIVE_PROGRESS_CACHE.get(rk) || [];
    pArr.push(Object.assign({ ts_ns: Date.now() * 1e6 }, ev));
    if (pArr.length > 240) pArr.splice(0, pArr.length - 240);
    LIVE_PROGRESS_CACHE.set(rk, pArr);
  }
  LIVE_DIRTY_LEDGER.add(key);
  LIVE_DIRTY_PROGRESS.add(key);
  if (ev.run_id) {
    let runs = LIVE_DIRTY_TELEMETRY.get(key);
    if (!runs) { runs = new Set(); LIVE_DIRTY_TELEMETRY.set(key, runs); }
    runs.add(String(ev.run_id));
  }
  scheduleLiveFlush();
}

function ingestTelemetrySampleEvent(ev) {
  if (!ev || !ev.run_id) return;
  const key = String(ev.run_id);
  const arr = LIVE_TELEMETRY_CACHE.get(key) || [];
  const nextElapsed = arr.length ? ((arr[arr.length - 1].elapsed_sec || 0) + 2) : 0;
  arr.push({
    elapsed_sec: nextElapsed,
    ts_ns: ev.ts_ns,
    hbm_peak_pct: ev.hbm_peak_pct,
    card_util_avg_pct: ev.card_util_avg_pct,
    card_util_imbalance_pct: ev.card_util_imbalance_pct,
    card_temp_max_c: ev.card_temp_max_c,
    card_power_total_w: ev.card_power_total_w,
    host_ram_pct: ev.host_ram_pct,
    cpu_util_pct: ev.cpu_util_pct,
    engine_kv_cache_usage_pct: ev.engine_kv_cache_usage_pct,
    engine_cache_hit_rate: ev.engine_cache_hit_rate,
    engine_running_requests: ev.engine_running_requests,
    engine_queue_depth: ev.engine_queue_depth,
    engine_retracted_total: ev.engine_retracted_total
  });
  if (arr.length > 240) LIVE_TELEMETRY_CACHE.set(key, arr.filter((_, i) => i % 2 === 0));
  else LIVE_TELEMETRY_CACHE.set(key, arr);
  if (ev.experiment_id) {
    const expKey = String(ev.experiment_id);
    let runs = LIVE_DIRTY_TELEMETRY.get(expKey);
    if (!runs) { runs = new Set(); LIVE_DIRTY_TELEMETRY.set(expKey, runs); }
    runs.add(key);
    scheduleLiveFlush();
  }
}

function getLiveExperimentSummary(expId) {
  return LIVE_RUN_CACHE.get(String(expId || "")) || null;
}

function renderStageGateChecks(checks) {
  if (!Array.isArray(checks) || !checks.length) return "";
  const renderCheck = (c) => {
    const ok = Boolean(c.passed);
    const actual = c.actual === null || c.actual === undefined ? "—" : String(c.actual);
    const tip = String(c.name || "") + " " + actual + (c.threshold ? "（阈值 " + String(c.threshold) + "）" : "");
    return '<span class="gate-pill ' + (ok ? "gate-pill--pass" : "gate-pill--fail") + '" title="' + esc(tip) + '">' +
      iconSvg(ok ? "ic-check" : "ic-alert", "ui-icon--xs") +
      '<span>' + esc(c.name) + ' ' + esc(actual) + '</span>' +
    '</span>';
  };
  if (typeof renderArrayChips === "function") {
    return renderArrayChips(checks, {
      maxVisible: 6,
      wrapClass: "gate-check-row card-chip-list",
      renderItem: renderCheck,
      itemLabel: (c) => String(c.name || ""),
    });
  }
  return '<div class="gate-check-row">' + checks.map(renderCheck).join("") + '</div>';
}

function renderSparklineCard(title, valueText, points, opts) {
  const o = opts || {};
  const sparkKey = String(o.key || title || "spark");
  const valid = (points || []).map((v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v)));
  const nums = valid.filter((v) => v !== null);
  const tone = o.tone || "accent";
  if (nums.length < 2) {
    return '<div class="sparkline-card" data-tone="' + esc(tone) + '" data-spark-key="' + esc(sparkKey) + '">' +
      '<div class="sparkline-head"><span class="sparkline-title" title="' + esc(title) + '">' + esc(title) + '</span><strong class="sparkline-value" title="' + esc(valueText) + '">' + esc(valueText) + '</strong></div>' +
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
  const minRaw = Math.min.apply(null, nums);
  const maxRaw = Math.max.apply(null, nums);
  const isFlat = Math.abs(maxRaw - minRaw) < 1e-6;
  const footHtml = isFlat
    ? '<div class="sparkline-foot sparkline-foot--flat"><span>稳定 ' + esc(fmt(minRaw)) + '</span></div>'
    : '<div class="sparkline-foot"><span>' + esc(fmt(minRaw)) + '</span><span>' + esc(fmt(maxRaw)) + '</span></div>';
  const gid = "sg_" + sparkKey.replace(/[^a-zA-Z0-9_-]/g, "_");
  return '<div class="sparkline-card" data-tone="' + esc(tone) + '" data-spark-key="' + esc(sparkKey) + '">' +
    '<div class="sparkline-head"><span class="sparkline-title" title="' + esc(title) + '">' + esc(title) + '</span><strong class="sparkline-value" title="' + esc(valueText) + '">' + esc(valueText) + '</strong></div>' +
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
    footHtml +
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

  const planList = Array.isArray(planStages) ? planStages : [];
  const resolveChipDisplay = (s) => {
    const planStage = typeof findPlanStage === "function" ? findPlanStage(s, planList) : null;
    if (typeof InferBenchStageDisplay !== "undefined") {
      const disp = InferBenchStageDisplay.resolveStage(s, { planStage });
      return {
        label: disp.fullLabel,
        tooltip: disp.tooltip || disp.rawName || disp.title,
        renamed: disp.renamed,
        title: disp.title,
        stageLabel: disp.stageLabel,
        rawName: disp.rawName,
      };
    }
    if (typeof runStageTitleParts === "function") {
      const disp = runStageTitleParts(s, planStage);
      return {
        label: disp.title + (disp.stageLabel ? " · " + disp.stageLabel : ""),
        tooltip: disp.tooltip || disp.rawName || disp.title,
        renamed: disp.renamed,
        title: disp.title,
        stageLabel: disp.stageLabel,
        rawName: disp.rawName,
      };
    }
    const raw = String(s && s.stage_name || "");
    const label = raw.replace(/^\d+_/, "") || String(s && s.seq_no || "");
    return { label, tooltip: raw || label, renamed: false, title: label, stageLabel: "", rawName: raw };
  };

  const renderStepChip = (s) => {
    const st = String(s.status || "PENDING").toUpperCase();
    const cls = st === "COMPLETED" ? "is-done" : (st === "RUNNING" ? "is-active" : (st === "FAILED" ? "is-failed" : ""));
    const disp = resolveChipDisplay(s);
    return '<span class="stage-step-chip ' + cls + '" title="' + esc(disp.tooltip) + '">' +
      '<span class="step-seq">' + esc(s.seq_no || "") + '</span>' +
      '<span class="step-name">' + esc(disp.label) + '</span>' +
    '</span>';
  };
  const stepperHtml = stageList.length
    ? (typeof renderArrayChips === "function"
        ? renderArrayChips(stageList, {
            maxVisible: 8,
            wrapClass: "stage-stepper card-chip-list",
            renderItem: renderStepChip,
            itemLabel: (s) => resolveChipDisplay(s).label,
          })
        : '<div class="stage-stepper">' + stageList.map(renderStepChip).join("") + '</div>')
    : "";

  const winTps = prog.win_tps !== undefined && prog.win_tps !== null ? formatNumber(prog.win_tps, 1) : "—";
  const cumTps = prog.current_tps !== undefined && prog.current_tps !== null ? formatNumber(prog.current_tps, 1) : "—";
  const winTtft = prog.win_ttft_p95_ms !== undefined && prog.win_ttft_p95_ms !== null
    ? formatNumber(prog.win_ttft_p95_ms, 0) + " ms"
    : (prog.ttft_p95_ms !== undefined && prog.ttft_p95_ms !== null ? formatNumber(prog.ttft_p95_ms, 0) + " ms" : "—");
  const tpot = prog.win_tpot_p95_ms !== undefined && prog.win_tpot_p95_ms !== null
    ? formatNumber(prog.win_tpot_p95_ms, 1) + " ms"
    : (prog.tpot_p95_ms !== undefined && prog.tpot_p95_ms !== null ? formatNumber(prog.tpot_p95_ms, 1) + " ms" : "—");
  const inFlight = prog.in_flight !== undefined && prog.in_flight !== null ? String(prog.in_flight) : "—";

  const activeRaw = String(l.active_stage_name || "");
  let activeLabel = activeRaw || "运行中";
  let activeTooltip = activeRaw || "运行中";
  if (activeRaw) {
    const activeStage = stageList.find((s) => String(s.stage_name || "") === activeRaw) || { stage_name: activeRaw };
    const disp = resolveChipDisplay(activeStage);
    if (disp.renamed) {
      activeLabel = disp.label;
      activeTooltip = disp.tooltip;
    }
  }

  return '<section class="live-mission-card" aria-label="实时执行态势">' +
    '<div class="mission-top">' +
      '<div class="mission-stage-info">' +
        '<span class="badge badge--running" title="' + esc(activeTooltip) + '">' + esc(activeLabel) + '</span>' +
        '<strong class="mission-prog-text">' + esc(progLabel) + '</strong>' +
      '</div>' +
      '<div class="mission-kpis">' +
        '<span>瞬时/均值 TPS <strong>' + esc(winTps) + ' / ' + esc(cumTps) + '</strong></span>' +
        '<span>TTFT P95 <strong>' + esc(winTtft) + '</strong></span>' +
        '<span>TPOT P95 <strong>' + esc(tpot) + '</strong></span>' +
        '<span>并发中 <strong>' + esc(inFlight) + '</strong></span>' +
        '<span>ETA <strong>' + (prog.eta_sec !== undefined && prog.eta_sec !== null ? esc(formatCompactElapsed(prog.eta_sec)) : "—") + '</strong></span>' +
      '</div>' +
    '</div>' +
    '<div class="mission-bar" aria-hidden="true"><i style="width:' + pct + '%"></i></div>' +
    stepperHtml +
  '</section>';
}

function patchLiveMissionControl(missionEl, live, stages, planStages) {
  if (!missionEl) return false;
  const html = renderLiveMissionControl(live, stages, planStages);
  if (typeof morphDomHtml === "function") return morphDomHtml(missionEl, html);
  if (missionEl.__ibMissionHtml === html) return false;
  missionEl.innerHTML = html;
  missionEl.__ibMissionHtml = html;
  return true;
}

function renderTelemetryCharts(series, fallback) {
  const rows = Array.isArray(series) ? series : [];
  const fb = fallback && typeof fallback === "object" ? fallback : {};
  const soakWins = Array.isArray(fb.soakWindows) ? fb.soakWindows : [];
  const stageList = Array.isArray(fb.stages) ? fb.stages : [];
  const progRows = Array.isArray(fb.progressSeries) ? fb.progressSeries : [];
  const annotations = Array.isArray(fb.annotations) ? fb.annotations : [];
  const padSec = Number(fb.padSec || 0);

  if (fb.isStaticCompleted && rows.length < 2 && progRows.length < 2 && typeof renderCompletedRunStaticCurvesHtml === "function") {
    const staticHtml = renderCompletedRunStaticCurvesHtml(stageList, soakWins);
    if (staticHtml) return staticHtml;
  }
  if (!rows.length && !progRows.length && soakWins.length < 2 && stageList.length < 2) {
    return '<div class="sparkline-placeholder">' + iconSvg("ic-chart", "ui-icon--sm") + '<span>暂无时序遥测采样点</span></div>';
  }
  const isNum = (v) => v !== null && v !== undefined && Number.isFinite(Number(v));
  const lastFinite = (arr) => {
    for (let i = arr.length - 1; i >= 0; i--) {
      if (isNum(arr[i])) return Number(arr[i]);
    }
    return null;
  };
  const countFinite = (arr) => arr.reduce((c, v) => c + (isNum(v) ? 1 : 0), 0);

  const hbmPts = rows.map((r) => r.hbm_peak_pct);
  const utilPts = rows.map((r) => r.card_util_avg_pct);
  const tempPts = rows.map((r) => r.card_temp_max_c);
  const ramPts = rows.map((r) => r.host_ram_pct);
  const cpuPts = rows.map((r) => r.cpu_util_pct);
  const kvUsagePts = rows.map((r) => r.engine_kv_cache_usage_pct);
  const hitPts = rows.map((r) => (isNum(r.engine_cache_hit_rate) ? Number(r.engine_cache_hit_rate) * 100 : null));
  const queuePts = rows.map((r) => r.engine_queue_depth);

  const tpsPts = countFinite(progRows.map((p) => p.win_tps)) >= 2
    ? progRows.map((p) => p.win_tps)
    : (countFinite(progRows.map((p) => p.cum_tps)) >= 2
        ? progRows.map((p) => p.cum_tps)
        : soakWins.map((w) => w && w.agg_output_tps));
  const ttftPts = countFinite(progRows.map((p) => p.win_ttft_p95_ms)) >= 2
    ? progRows.map((p) => p.win_ttft_p95_ms)
    : (countFinite(progRows.map((p) => p.ttft_p95_ms)) >= 2
        ? progRows.map((p) => p.ttft_p95_ms)
        : soakWins.map((w) => w && w.ttft_p95_ms));
  const tpotPts = countFinite(progRows.map((p) => p.win_tpot_p95_ms)) >= 2
    ? progRows.map((p) => p.win_tpot_p95_ms)
    : progRows.map((p) => p.tpot_p95_ms);
  const inflightPts = progRows.map((p) => p.in_flight);

  const hbm = lastFinite(hbmPts);
  const util = lastFinite(utilPts);
  const temp = lastFinite(tempPts);
  const ram = lastFinite(ramPts);
  const cpu = lastFinite(cpuPts);
  const kvUse = lastFinite(kvUsagePts);
  const hit = lastFinite(hitPts);
  const queue = lastFinite(queuePts);
  const tps = lastFinite(tpsPts);
  const ttft = lastFinite(ttftPts);
  const tpot = lastFinite(tpotPts);
  const inflight = lastFinite(inflightPts);
  const lastRow = rows.length ? rows[rows.length - 1] : {};
  const toneOf = (kind, val, ctx) => {
    if (typeof ibMetricTone === "function") return ibMetricTone(kind, val, ctx);
    const n = Number(val);
    if (val === null || val === undefined || !Number.isFinite(n)) return "neutral";
    if (kind === "hbm") return n >= 92 ? "danger" : (n >= 85 ? "warn" : "ok");
    if (kind === "ram") return n >= 95 ? "danger" : (n >= 85 ? "warn" : "ok");
    if (kind === "kv") return ((ctx && ctx.queueDepth > 0 && n >= 92) || n >= 95) ? "danger" : (n >= 80 ? "warn" : "ok");
    if (kind === "temp") return n >= 88 ? "danger" : (n >= 80 ? "warn" : "ok");
    return "neutral";
  };
  const chartTone = (t, normal) => (t === "danger" ? "danger" : (t === "warn" ? "warn" : normal));
  const hbmT = toneOf("hbm", hbm, { livePct: lastRow.hbm_live_pct, baselinePct: lastRow.hbm_baseline_pct, staticReservedPct: lastRow.hbm_static_reserved_pct });
  const ramT = toneOf("ram", ram, { livePct: lastRow.ram_live_pct, baselinePct: lastRow.ram_baseline_pct, staticReservedPct: lastRow.ram_static_reserved_pct });
  const kvT = toneOf("kv", kvUse, { queueDepth: queue });
  const tempT = toneOf("temp", temp);

  const padToggle = '<div class="obs-toolbar-row">' +
    '<span class="obs-toolbar-label">硬件/引擎与发压双轨趋势</span>' +
    '<div class="obs-pad-seg" role="group" aria-label="前后基线扩展">' +
      '<button type="button" class="btn btn--ghost btn--small" data-run-pad="0" aria-pressed="' + (padSec === 0 ? "true" : "false") + '">仅实验区间</button>' +
      '<button type="button" class="btn btn--ghost btn--small" data-run-pad="300" aria-pressed="' + (padSec === 300 ? "true" : "false") + '">含前后 5m 基线</button>' +
    '</div>' +
  '</div>';

  const alertsHtml = annotations.length && typeof renderObsEventsList === "function"
    ? '<div class="obs-inline-alerts">' + renderObsEventsList(annotations.filter((a) => a.severity !== "info").slice(0, 6), "") + '</div>'
    : "";

  return padToggle +
    '<div class="sparkline-grid sparkline-grid--obs">' +
      renderSparklineCard("HBM 水位", hbm !== null ? formatNumber(hbm, 1) + "%" : "—", hbmPts, { tone: chartTone(hbmT, "accent"), min: 0, max: 100, unit: "%", decimals: 1, key: "detail-hbm" }) +
      renderSparklineCard("加速卡利用率", util !== null ? formatNumber(util, 1) + "%" : "—", utilPts, { tone: "cyan", min: 0, max: 100, unit: "%", decimals: 1, key: "detail-util" }) +
      renderSparklineCard("峰值温度", temp !== null ? formatNumber(temp, 1) + "°C" : "—", tempPts, { tone: chartTone(tempT, "success"), min: 0, threshold: 88, unit: "°C", decimals: 1, key: "detail-temp" }) +
      renderSparklineCard("主机 RAM / CPU", (ram !== null ? formatNumber(ram, 0) + "%" : "—") + " / " + (cpu !== null ? formatNumber(cpu, 0) + "%" : "—"), ramPts, { tone: chartTone(ramT, "accent"), min: 0, max: 100, unit: "%", decimals: 1, key: "detail-ram" }) +
      renderSparklineCard("KV Cache 占用", kvUse !== null ? formatNumber(kvUse, 1) + "%" : "—", kvUsagePts, { tone: chartTone(kvT, "accent"), min: 0, max: 100, unit: "%", decimals: 1, key: "detail-kv" }) +
      renderSparklineCard("前缀命中 / 排队", (hit !== null ? formatNumber(hit, 1) + "%" : "—") + " / " + (queue !== null ? formatNumber(queue, 0) : "—"), countFinite(hitPts) >= 2 ? hitPts : queuePts, { tone: "success", min: 0, unit: countFinite(hitPts) >= 2 ? "%" : "", decimals: 1, key: "detail-hit-queue" }) +
      renderSparklineCard("滑窗 TPS", tps !== null ? formatNumber(tps, 1) : "—", tpsPts, { tone: "success", min: 0, decimals: 1, key: "detail-tps" }) +
      renderSparklineCard("TTFT P95", ttft !== null ? formatNumber(ttft, 0) + " ms" : "—", ttftPts, { tone: "warn", min: 0, unit: " ms", decimals: 0, key: "detail-ttft" }) +
      renderSparklineCard("TPOT P95", tpot !== null ? formatNumber(tpot, 1) + " ms" : "—", tpotPts, { tone: "cyan", min: 0, threshold: 45, unit: " ms", decimals: 1, key: "detail-tpot" }) +
      renderSparklineCard("在途并发", inflight !== null ? formatNumber(inflight, 0) : "—", inflightPts, { tone: "accent", min: 0, decimals: 0, key: "detail-inflight" }) +
    '</div>' +
    alertsHtml;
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

  const recentWins = wins.slice(-12);
  const rawTbl = recentWins.length ? (
    '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr>' +
    '<th>窗口</th><th>耗时</th><th>请求 / 错误</th><th>TTFT P95</th><th>TPOT P95</th><th>TPS</th>' +
    '</tr></thead><tbody>' +
    recentWins.map((w) => '<tr>' +
      '<td>#' + esc((w.window_idx || 0) + 1) + '</td>' +
      '<td>' + esc(formatCompactElapsed(w.elapsed_sec || 0)) + '</td>' +
      '<td>' + esc(w.requests || 0) + ' / ' + esc(w.error_count || 0) + '</td>' +
      '<td>' + (w.ttft_p95_ms !== null && w.ttft_p95_ms !== undefined ? esc(formatNumber(w.ttft_p95_ms, 0) + " ms") : "—") + '</td>' +
      '<td>' + (w.tpot_p95_ms !== null && w.tpot_p95_ms !== undefined ? esc(formatNumber(w.tpot_p95_ms, 1) + " ms") : "—") + '</td>' +
      '<td>' + (w.agg_output_tps !== null && w.agg_output_tps !== undefined ? esc(formatNumber(w.agg_output_tps, 1)) : "—") + '</td>' +
    '</tr>').join("") +
    '</tbody></table></div>'
  ) : "";
  const tbl = rawTbl
    ? (recentWins.length > 4
      ? '<details class="obs-more-disclosure"' + (v !== "STABLE" ? " open" : "") + '><summary><span>滚动窗口明细（最近 ' + esc(recentWins.length) + ' 窗）</span></summary>' + rawTbl + '</details>'
      : rawTbl)
    : "";

  return '<section class="soak-drift-panel">' +
    '<div class="soak-drift-head"><h3 class="panel-mini-title">长稳滚动窗口诊断</h3><span class="badge badge--' + vTone + '">' + esc(vLabel) + '</span></div>' +
    '<div class="insight-grid">' + chips + '</div>' + tbl +
  '</section>';
}

async function fetchAndRenderRunTelemetry(runId, expId, containerEl, fallback) {
  if (!runId || !containerEl) return;
  const key = String(runId);
  const reqSeq = ++telemetrySeq;
  const padSec = Number(runObsPadSec) || 0;
  try {
    const res = await fetchJson(
      "/v1/runs/" + encodeURIComponent(runId) +
      "/telemetry?limit=240&include_progress=true&pad_sec=" + encodeURIComponent(String(padSec))
    );
    if (reqSeq !== telemetrySeq) return;
    if (String(state.activeDetailExpId || "") !== String(expId)) return;
    if ((Number(runObsPadSec) || 0) !== padSec) return;
    const currentRun = currentDetailRunId();
    if (currentRun && currentRun !== key) return;
    const samples = Array.isArray(res && res.samples) ? res.samples : [];
    const progressSeries = Array.isArray(res && res.progress_series) ? res.progress_series : [];
    const annotations = Array.isArray(res && res.annotations) ? res.annotations : [];
    LIVE_TELEMETRY_CACHE.set(key, samples.slice());
    LIVE_PROGRESS_CACHE.set(key, progressSeries.slice());
    const context = Object.assign(
      {},
      LIVE_TELEMETRY_CONTEXT_CACHE.get(key) || {},
      fallback || {},
      { progressSeries, annotations }
    );
    LIVE_TELEMETRY_CONTEXT_CACHE.set(key, context);
    renderLiveRunTelemetry(containerEl, runId, expId, context);
  } catch (_err) {
    /* keep placeholder silently when run has no telemetry yet */
  }
}

function wireLiveRefreshVisibility() {
  if (typeof document === "undefined" || !document.addEventListener) return;
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) scheduleLiveFlush();
  });
}
