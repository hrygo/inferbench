"use strict";
// High-density 7-col runs ledger, inline 4-track curves, completed static charts, and derate triage (#runs / R05).
// Zero external deps, Cobalt-Slate palette, safe under isolated Node vm tests.

function _rlEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _rlNum(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function _rlHbmTone(hbmPct) {
  const n = _rlNum(hbmPct);
  if (n === null) return "";
  if (n >= 92) return "is-danger";
  if (n >= 85) return "is-warn";
  return "is-ok";
}

function renderRunsLedgerRowHtml(exp, opts) {
  const o = opts || {};
  const expId = String((exp && exp.experiment_id) || "");
  const name = String((exp && exp.name) || "未命名实验");
  const status = String((exp && exp.status) || "UNKNOWN");
  const up = status.toUpperCase();
  const imported = Boolean(o.imported);
  const controllable = Boolean(o.controllable);
  const actions = [];
  if (up === "DRAFT" && controllable) {
    actions.push('<button class="btn btn--accent btn--small" type="button" data-confirm="' + _rlEsc(expId) + '">确认启动</button>');
    actions.push('<button class="btn btn--ghost btn--small" type="button" data-abort="' + _rlEsc(expId) + '">放弃</button>');
  } else if ((up === "CONFIRMED" || up === "RUNNING") && controllable) {
    actions.push('<button class="btn btn--danger-ghost btn--small" type="button" data-abort="' + _rlEsc(expId) + '">中止</button>');
  } else if (imported || (up !== "DRAFT" && up !== "CONFIRMED" && up !== "RUNNING")) {
    actions.push('<button class="btn btn--ghost btn--small" type="button" data-clone="' + _rlEsc(expId) + '">复用</button>');
  }
  actions.push('<button class="btn btn--secondary btn--small" type="button" data-detail="' + _rlEsc(expId) + '">详情</button>');

  const mp = exp && exp.metrics_preview && typeof exp.metrics_preview === "object" ? exp.metrics_preview : null;
  const ttft = mp ? _rlNum(mp.ttft_p95_ms) : null;
  const tpot = mp ? _rlNum(mp.tpot_p95_ms) : null;
  const tps = mp ? (_rlNum(mp.goodput_rps) !== null ? null : _rlNum(mp.agg_output_tps)) : null;
  const gp = mp ? _rlNum(mp.goodput_rps) : null;
  const hbm = mp ? _rlNum(mp.hbm_peak_pct) : null;
  const hasPreview = Boolean(mp || Number(exp.stage_count || 0) > 0);
  const trackBtn = hasPreview
    ? '<button type="button" class="runs-track-toggle" data-run-toggle-tracks="' + _rlEsc(expId) + '" aria-expanded="' + (o.expanded ? "true" : "false") + '">' + (o.expanded ? "收起曲线" : "4 轨曲线") + '</button>'
    : "";
  const liveNote = o.liveNoteText ? ('<span class="exp-live-note">' + _rlEsc(o.liveNoteText) + '</span>') : "";
  const originTag = typeof originBadgeHtml === "function" ? originBadgeHtml(exp) : "";
  const badge = typeof expBadge === "function" ? expBadge(status) : ('<span class="badge">' + _rlEsc(status) + '</span>');
  const verdict = exp && exp.overall_verdict ? String(exp.overall_verdict).toUpperCase() : "";
  const gTone = typeof gateTone === "function" ? gateTone(verdict) : (verdict === "PASS" ? "completed" : (verdict === "WARN" ? "draft" : "failed"));
  const verdictHtml = verdict && verdict !== "UNKNOWN" ? '<span class="badge badge--' + _rlEsc(gTone) + ' runs-verdict-badge">' + _rlEsc(verdict) + '</span>' : "";
  const dt = typeof formatDateTime === "function" ? formatDateTime(exp.created_at) : String((exp && exp.created_at) || "");
  const dtFull = typeof formatFullTime === "function" ? formatFullTime(exp.created_at) : dt;
  const owner = exp.owner_name ? exp.owner_name : (exp.created_by && typeof actorLabel === "function" ? actorLabel(exp.created_by) : "");
  const tpsTxt = gp !== null ? (gp.toFixed(1) + " rps") : (tps !== null ? (tps.toFixed(0) + " tok/s") : "—");
  const hbmHtml = hbm !== null ? ('<span class="runs-hbm-pill ' + _rlHbmTone(hbm) + '">HBM ' + hbm.toFixed(0) + '%</span>') : "";

  return '<tr data-experiment-id="' + _rlEsc(expId) + '" data-status="' + _rlEsc(status) + '" data-origin="' + (imported ? "imported" : "local") + '" data-row-detail="' + _rlEsc(expId) + '">' +
    '<td class="col-select"><label class="ledger-select-hit"><input type="checkbox" class="ledger-select-cb ledger-row-check" data-select-exp="' + _rlEsc(expId) + '" data-exp-id="' + _rlEsc(expId) + '" aria-label="选择实验 ' + _rlEsc(name) + '"' + (o.checked ? " checked" : "") + ' /></label></td>' +
    '<td><div class="exp-main"><span class="exp-name-row"><span class="exp-name">' + _rlEsc(name) + '</span>' + originTag + trackBtn + '</span>' +
      '<span class="exp-id"><code>' + _rlEsc(expId) + '</code><span>v' + _rlEsc(exp.resource_version) + '</span>' + (owner ? '<span>' + _rlEsc(owner) + '</span>' : "") + (Array.isArray(exp.target_nodes) && exp.target_nodes.length ? '<span>目标 ' + _rlEsc(exp.target_nodes.join(",")) + '</span>' : "") + liveNote + '</span></div></td>' +
    '<td><div class="runs-status-cell">' + badge + verdictHtml + '</div></td>' +
    '<td class="runs-num-cell">' + (ttft !== null ? (ttft.toFixed(0) + " ms") : "—") + '</td>' +
    '<td class="runs-num-cell">' + (tpot !== null ? (tpot.toFixed(1) + " ms") : "—") + '</td>' +
    '<td class="runs-num-cell"><div class="runs-tps-hbm"><span>' + _rlEsc(tpsTxt) + '</span>' + hbmHtml + '</div></td>' +
    '<td><div class="runs-time-actions"><span class="exp-time" title="' + _rlEsc(dtFull) + '">' + _rlEsc(dt) + '</span><div class="exp-actions">' + actions.join("") + '</div></div></td>' +
  '</tr>';
}

function _miniBarSvg(label, value, maxVal, unit, color) {
  const v = _rlNum(value);
  const pct = v !== null && maxVal > 0 ? Math.min(100, Math.max(4, (v / maxVal) * 100)) : 0;
  const txt = v !== null ? (v.toFixed(unit === "ms" ? 1 : 0) + " " + unit) : "未采集";
  return '<div class="runs-track-card">' +
    '<div class="runs-track-head"><span>' + _rlEsc(label) + '</span><strong>' + _rlEsc(txt) + '</strong></div>' +
    '<svg viewBox="0 0 140 12" class="runs-track-svg" aria-hidden="true">' +
      '<rect x="0" y="3" width="140" height="6" rx="3" class="runs-track-bg"/>' +
      (pct > 0 ? '<rect x="0" y="3" width="' + (pct * 1.4).toFixed(1) + '" height="6" rx="3" fill="' + color + '"/>' : "") +
    '</svg>' +
  '</div>';
}

function renderInlineFourTrackRowHtml(exp) {
  const expId = String((exp && exp.experiment_id) || "");
  const mp = exp && exp.metrics_preview && typeof exp.metrics_preview === "object" ? exp.metrics_preview : {};
  const hbm = _rlNum(mp.hbm_peak_pct);
  const hbmCol = hbm !== null && hbm >= 92 ? "#DC2626" : (hbm !== null && hbm >= 85 ? "#D97706" : "#2563EB");
  const tpsVal = _rlNum(mp.goodput_rps) !== null ? mp.goodput_rps : mp.agg_output_tps;
  const tpsUnit = _rlNum(mp.goodput_rps) !== null ? "rps" : "tok/s";
  return '<tr class="runs-tracks-row" data-tracks-for="' + _rlEsc(expId) + '"><td colspan="7">' +
    '<div class="runs-inline-tracks">' +
      _miniBarSvg("TTFT P95", mp.ttft_p95_ms, 2000, "ms", "#2563EB") +
      _miniBarSvg("TPOT P95", mp.tpot_p95_ms, 100, "ms", "#0284C7") +
      _miniBarSvg(_rlNum(mp.goodput_rps) !== null ? "Goodput" : "聚合吞吐", tpsVal, tpsUnit === "rps" ? 50 : 2000, tpsUnit, "#059669") +
      _miniBarSvg("HBM 峰值", hbm, 100, "%", hbmCol) +
    '</div>' +
  '</td></tr>';
}

function renderCompletedRunStaticCurvesHtml(stages, soakWindows) {
  const list = Array.isArray(stages) && stages.length ? stages : (Array.isArray(soakWindows) ? soakWindows : []);
  if (!list.length) return "";
  const metrics = list.map((s, i) => {
    const m = s && s.metrics && typeof s.metrics === "object" ? s.metrics : (s || {});
    return {
      lbl: "S" + String(i + 1).padStart(2, "0"),
      ttft: _rlNum(m.ttft_p95_ms),
      tpot: _rlNum(m.tpot_p95_ms),
      tps: _rlNum(m.agg_output_tps),
      hbm: _rlNum(m.hbm_peak_pct),
    };
  });
  const renderPanel = (title, key, unit, color) => {
    const vals = metrics.map((x) => x[key]).filter((v) => v !== null);
    if (!vals.length) return "";
    const maxV = Math.max(1, Math.max.apply(null, vals));
    const w = 220;
    const h = 48;
    const step = (w - 16) / Math.max(1, metrics.length);
    const barW = Math.min(26, Math.max(6, step - 4));
    const bars = metrics.map((x, idx) => {
      const v = x[key];
      if (v === null) return "";
      const bh = Math.max(4, (v / maxV) * 30);
      const bx = 8 + idx * step + (step - barW) / 2;
      return '<rect x="' + bx.toFixed(1) + '" y="' + (38 - bh).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + bh.toFixed(1) + '" rx="2" fill="' + color + '" fill-opacity="0.82"><title>' + _rlEsc(x.lbl + ": " + v.toFixed(1) + " " + unit) + '</title></rect>';
    }).join("");
    const lastV = vals[vals.length - 1];
    return '<div class="runs-static-card"><div class="sparkline-head"><span class="sparkline-title">' + _rlEsc(title) + '</span><strong class="sparkline-value">' + lastV.toFixed(1) + _rlEsc(unit) + '</strong></div>' +
      '<svg viewBox="0 0 ' + w + ' ' + h + '" class="runs-static-svg" role="img" aria-label="' + _rlEsc(title) + ' 阶段分布">' + bars + '</svg>' +
      '<div class="sparkline-foot"><span>' + metrics[0].lbl + '</span><span>' + metrics[metrics.length - 1].lbl + '（静态阶段汇总）</span></div></div>';
  };
  const cards = [
    renderPanel("TTFT P95", "ttft", "ms", "#2563EB"),
    renderPanel("TPOT P95", "tpot", "ms", "#0284C7"),
    renderPanel("聚合吞吐", "tps", "tok/s", "#059669"),
    renderPanel("HBM 峰值", "hbm", "%", "#D97706"),
  ].filter(Boolean);
  if (!cards.length) return "";
  return '<div class="runs-static-curves"><div class="sparkline-grid sparkline-grid--obs">' + cards.join("") + '</div></div>';
}

function computeSafeDerateCap(data) {
  const planStages = (data && data.plan && Array.isArray(data.plan.stages)) ? data.plan.stages : [];
  const concs = planStages.map((s) => _rlNum(s && s.concurrency)).filter((v) => v !== null && v > 0);
  if (!concs.length) return 4;
  const peak = Math.max.apply(null, concs);
  if (peak <= 1) return 1;
  return Math.max(1, Math.floor(peak * 0.6));
}

function renderRunFailureTriageHtml(data) {
  const exp = (data && data.experiment) || {};
  const runs = data && Array.isArray(data.runs) ? data.runs : [];
  const latest = runs.length ? runs[runs.length - 1] : {};
  const summary = latest && latest.summary && typeof latest.summary === "object" ? latest.summary : {};
  const statusUp = String(exp.status || "").toUpperCase();
  const verdict = String(summary.overall_verdict || "").toUpperCase();
  const hasFail = statusUp === "FAILED" || verdict === "FAIL" || Boolean(summary.error);
  if (!hasFail) return "";
  const errStr = typeof summary.error === "object" ? JSON.stringify(summary.error) : String(summary.error || "");
  const hbmPeak = _rlNum(summary.hbm_peak_pct);
  const retracted = _rlNum(summary.retracted_delta) || 0;
  let cause = "阶段门禁未通过或执行异常";
  let advice = "建议适当降低峰值并发后克隆复跑并复核错误请求。";
  if ((hbmPeak !== null && hbmPeak >= 92) || /oom|hbm|memory/i.test(errStr)) {
    cause = "显存高水位 / OOM 熔断风险" + (hbmPeak !== null ? "（峰值 " + hbmPeak.toFixed(1) + "%）" : "");
    advice = "建议按安全上限降载并发至 60%，避免 KV Cache 膨胀触发熔断。";
  } else if (retracted > 0 || /retract|evict/i.test(errStr)) {
    cause = "KV Cache 发生抢占驱逐（增量 " + retracted + "）";
    advice = "建议降低并发或缩短 Prompt 阶梯上限以消除抢占。";
  } else if (/timeout|connection|502|503/i.test(errStr)) {
    cause = "推理端点超时或连接波动";
    advice = "建议确认服务健康后以更保守并发重新验证。";
  }
  const cap = computeSafeDerateCap(data);
  return '<div class="runs-triage-card" role="region" aria-label="失败根因分诊与降载复跑">' +
    '<div class="runs-triage-main"><strong>根因分诊：' + _rlEsc(cause) + '</strong><span>' + _rlEsc(advice) + '</span></div>' +
    '<button type="button" class="btn btn--primary btn--small" data-drawer-clone-derate="' + cap + '">一键降载复跑 (c ≤ ' + cap + ')</button>' +
  '</div>';
}

function applyMaxConcurrencyCapToOverrides(stages, atomMap, maxCap) {
  const cap = Math.max(1, Math.floor(Number(maxCap) || 1));
  const overrides = {};
  const byAtom = new Map();
  let truncatedCount = 0;
  (Array.isArray(stages) ? stages : []).forEach((s) => {
    if (!s || s.profile === "env_probe" || s.profile === "cache_cleanup") return;
    const aid = s.extra_params && s.extra_params.atom_id ? String(s.extra_params.atom_id) : "";
    if (!aid) return;
    if (!byAtom.has(aid)) byAtom.set(aid, []);
    byAtom.get(aid).push(s);
  });
  byAtom.forEach((list, aid) => {
    const atom = atomMap && typeof atomMap.get === "function" ? atomMap.get(aid) : null;
    const needCap = list.some((s) => Number(s.concurrency || 1) > cap);
    if (!needCap) return;
    if (list.length === 1) {
      const orig = Number(list[0].concurrency || 1);
      const nextC = Math.min(orig, cap);
      if (nextC < orig) truncatedCount += 1;
      overrides[aid] = { concurrency: nextC };
    } else {
      overrides[aid] = {
        stages: list.map((s) => {
          const orig = Number(s.concurrency || 1);
          const nextC = Math.min(orig, cap);
          if (nextC < orig) truncatedCount += 1;
          const row = {
            concurrency: nextC,
            num_requests: Math.max(1, Number(s.num_requests || 1)),
            prompt_tokens: Math.max(0, Number(s.prompt_tokens || 0)),
            max_tokens: Math.max(0, Number(s.max_tokens || 0)),
          };
          if (s.stage_name && atom && Array.isArray(atom.stage_templates)) {
            const matched = atom.stage_templates.find((t) => t.stage_suffix && String(s.stage_name).endsWith(t.stage_suffix));
            if (matched && matched.stage_suffix) row.template_suffix = matched.stage_suffix;
          }
          return row;
        }),
      };
    }
  });
  return { overrides, truncatedCount };
}

function syncRunsBulkBarHtml(selectedIds, allExps) {
  const ids = selectedIds instanceof Set ? Array.from(selectedIds) : (Array.isArray(selectedIds) ? selectedIds : []);
  const exps = Array.isArray(allExps) ? allExps : [];
  const completedCount = exps.filter((e) => ids.includes(String(e.experiment_id)) && String(e.status || "").toUpperCase() === "COMPLETED").length;
  return { count: ids.length, completedCount, canCreateStudy: completedCount >= 2 };
}

if (typeof globalThis !== "undefined") {
  globalThis.__runsLedger = {
    renderRunsLedgerRowHtml,
    renderInlineFourTrackRowHtml,
    renderCompletedRunStaticCurvesHtml,
    computeSafeDerateCap,
    renderRunFailureTriageHtml,
    applyMaxConcurrencyCapToOverrides,
    syncRunsBulkBarHtml,
  };
}
