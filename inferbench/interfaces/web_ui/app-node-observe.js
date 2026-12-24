"use strict";
// Non-experiment fleet/node real-time observability drawer (zero external deps).
// Renders live telemetry summary, multi-window sparklines, per-card matrix,
// noise-filtered inference processes & grouped models, sampler controls, and aggregated alert timeline.

const NODE_OBS_STATE = {
  openNodeId: "",
  window: "1h",
  seq: 0,
  lastTelemetry: null,
  lastObs: null
};
let nodeObsLiveRefreshTimer = 0;
let nodeObsLiveRefreshDue = 0;
let clusterOverviewRefreshTimer = 0;
let clusterOverviewRefreshDue = 0;

const _NOISE_PROC_RE = /^(docker-proxy|containerd|containerd-shim|kube-proxy|sshd|systemd|supervisord|node|npm|python-http|envoy-admin)$/i;
const _WEB_UI_NAME_RE = /(frontend|console|web[-_]?\d*$|dashboard|argus|grafana|prometheus|kibana|jaeger|portal)/i;
const _KNOWN_INFERENCE_ENGINES = new Set([
  "vllm", "vllm-ascend", "vllm_ascend", "sglang", "sglang_router", "mindie",
  "tgi", "trtllm", "tensorrt-llm", "lmdeploy", "ollama", "xinference",
  "llama.cpp", "llama_cpp", "router", "coordinator", "mooncake", "nixl", "dynamo"
]);

function isMeaningfulInferenceProcess(proc) {
  if (!proc || typeof proc !== "object") return false;
  const eng = String(proc.engine_hint || proc.engine || "").trim().toLowerCase();
  const pname = String(proc.process_name || proc.name || "").trim();
  const pnameLower = pname.toLowerCase();
  if (!eng || eng === "unknown" || eng === "none" || eng === "n/a") return false;
  if (_NOISE_PROC_RE.test(pnameLower)) return false;
  if (eng === "nginx_gateway" || eng === "nginx") {
    const flags = proc.key_flags && typeof proc.key_flags === "object" ? Object.keys(proc.key_flags) : [];
    if (_WEB_UI_NAME_RE.test(pnameLower) && !flags.length) return false;
  }
  if (_KNOWN_INFERENCE_ENGINES.has(eng)) return true;
  if (eng === "nginx_gateway") return !_WEB_UI_NAME_RE.test(pnameLower);
  return true;
}

function groupOnlineModels(models) {
  const mods = Array.isArray(models) ? models : [];
  const valid = mods.filter((m) => {
    if (!m || typeof m !== "object") return false;
    const names = Array.isArray(m.models) ? m.models.map((x) => String(x || "").trim()).filter(Boolean) : [];
    return Boolean(m.ok || names.length);
  });
  const byModel = new Map();
  valid.forEach((m) => {
    const names = Array.isArray(m.models) ? m.models.map((x) => String(x || "").trim()).filter(Boolean) : [];
    const port = m.port !== undefined && m.port !== null ? String(m.port) : "";
    const keys = names.length ? names : ["在线推理端点"];
    keys.forEach((name) => {
      if (!byModel.has(name)) byModel.set(name, { model: name, ports: [], ok: false });
      const entry = byModel.get(name);
      if (port && !entry.ports.includes(port)) entry.ports.push(port);
      if (m.ok) entry.ok = true;
    });
  });
  return Array.from(byModel.values()).map((g) => {
    g.ports.sort((a, b) => Number(a) - Number(b));
    return g;
  });
}

function _parseEventAlert(ev) {
  const rawTitle = String((ev && (ev.title || ev.event_type)) || "事件").trim();
  const sevRaw = String((ev && ev.severity) || "info").toLowerCase();
  const sev = sevRaw === "critical" || sevRaw === "error" ? "critical" : (sevRaw === "warn" || sevRaw === "warning" ? "warn" : "info");
  const tsMs = ev && ev.ts_ns ? Math.round(Number(ev.ts_ns) / 1e6) : null;

  let baseTitle = rawTitle;
  let metricNum = null;
  let metricUnit = "";
  let isDelta = false;
  let metricRaw = "";

  const m = rawTitle.match(/^(.*?)\s*[（(]\s*([+-]?\d+(?:\.\d+)?)\s*(%|°C|℃|ms|s|次|条)?\s*[)）]\s*$/);
  if (m && m[1].trim()) {
    baseTitle = m[1].trim();
    const numStr = m[2];
    const parsed = Number(numStr);
    if (Number.isFinite(parsed)) {
      metricNum = parsed;
      metricUnit = m[3] || "";
      isDelta = numStr.startsWith("+") || numStr.startsWith("-");
      metricRaw = numStr + metricUnit;
    }
  }
  return { rawTitle, baseTitle, sev, tsMs, metricNum, metricUnit, isDelta, metricRaw, seqNo: ev && ev.seq_no };
}

function _formatSpanDuration(ms) {
  if (!Number.isFinite(ms) || ms < 1000) return "";
  const sec = Math.round(ms / 1000);
  if (sec < 60) return sec + "s";
  const min = Math.round(sec / 60);
  if (min < 60) return min + "m";
  const hr = Math.floor(min / 60);
  const rem = min % 60;
  return rem ? (hr + "h " + rem + "m") : (hr + "h");
}

function aggregateObsEvents(events) {
  const list = Array.isArray(events) ? events : [];
  const groups = new Map();
  const sevRank = { critical: 0, warn: 1, info: 2 };

  list.forEach((ev) => {
    const p = _parseEventAlert(ev);
    const key = p.sev + "::" + p.baseTitle;
    if (!groups.has(key)) {
      groups.set(key, {
        key,
        severity: p.sev,
        title: p.baseTitle,
        count: 0,
        latestTs: p.tsMs,
        earliestTs: p.tsMs,
        latestMetric: p.metricNum,
        latestMetricRaw: p.metricRaw,
        metricUnit: p.metricUnit,
        isDelta: p.isDelta,
        sumDelta: 0,
        minVal: p.metricNum,
        maxVal: p.metricNum,
        hasNum: false,
        items: []
      });
    }
    const g = groups.get(key);
    g.count += 1;
    if (p.tsMs !== null) {
      if (g.latestTs === null || p.tsMs > g.latestTs) {
        g.latestTs = p.tsMs;
        if (p.metricNum !== null) {
          g.latestMetric = p.metricNum;
          g.latestMetricRaw = p.metricRaw;
        }
      }
      if (g.earliestTs === null || p.tsMs < g.earliestTs) g.earliestTs = p.tsMs;
    }
    if (p.metricNum !== null) {
      g.hasNum = true;
      if (!g.metricUnit && p.metricUnit) g.metricUnit = p.metricUnit;
      if (p.isDelta) {
        g.isDelta = true;
        g.sumDelta += p.metricNum;
      }
      if (g.minVal === null || p.metricNum < g.minVal) g.minVal = p.metricNum;
      if (g.maxVal === null || p.metricNum > g.maxVal) g.maxVal = p.metricNum;
    }
    g.items.push(p);
  });

  const result = Array.from(groups.values());
  result.forEach((g) => {
    g.items.sort((a, b) => (b.tsMs || 0) - (a.tsMs || 0));
  });
  result.sort((a, b) => {
    const sr = (sevRank[a.severity] ?? 9) - (sevRank[b.severity] ?? 9);
    if (sr !== 0) return sr;
    return (b.latestTs || 0) - (a.latestTs || 0);
  });
  return result;
}

function scheduleNodeObserveLiveRefresh() {
  if (nodeObsLiveRefreshTimer) return;
  const delay = Math.max(0, nodeObsLiveRefreshDue - Date.now());
  nodeObsLiveRefreshDue = Date.now() + 1500;
  nodeObsLiveRefreshTimer = window.setTimeout(() => {
    nodeObsLiveRefreshTimer = 0;
    const dlg = $("node-observe-dialog");
    if (dlg && dlg.open && NODE_OBS_STATE.openNodeId) void refreshNodeObserveDialog();
  }, delay);
}

function scheduleClusterOverviewStripRefresh() {
  if (clusterOverviewRefreshTimer) return;
  const delay = Math.max(0, clusterOverviewRefreshDue - Date.now());
  clusterOverviewRefreshDue = Date.now() + 1000;
  clusterOverviewRefreshTimer = window.setTimeout(() => {
    clusterOverviewRefreshTimer = 0;
    void fetchAndRenderClusterOverviewStrip();
  }, delay);
}

function fmtMetricPct(val, digits) {
  return val !== null && val !== undefined && Number.isFinite(Number(val))
    ? formatNumber(val, digits === undefined ? 1 : digits) + "%"
    : "—";
}

function fmtMetricUnit(val, unit, digits) {
  return val !== null && val !== undefined && Number.isFinite(Number(val))
    ? formatNumber(val, digits === undefined ? 1 : digits) + unit
    : "—";
}

const COLLECTOR_STATUS_LABELS = {
  error: "错误",
  degraded: "降级",
  timeout: "超时",
  unavailable: "不可用",
  missing: "缺失"
};

function formatCollectorText(text) {
  const safe = esc(String(text || ""));
  return safe.replace(
    /(\b(?:INFERBENCH_[A-Z0-9_]+|[A-Z][A-Z0-9_]{3,}|PATH)\b|\/(?:[A-Za-z0-9._*-]+\/)*[A-Za-z0-9._*-]+|\b(?:hy-smi|npu-smi|nvidia-smi|rocm-smi)\b)/g,
    '<code class="node-tel-code">$1</code>'
  );
}

function parseCollectorError(raw) {
  const text = String(raw || "").trim().replace(/\s+/g, " ");
  if (!text) return { summary: "未返回可识别的加速卡指标", detail: "", action: "" };

  let head = text;
  let action = "";
  const semiMatch = text.match(/[；;]\s*/);
  if (semiMatch && semiMatch.index !== undefined && semiMatch.index > 0) {
    head = text.slice(0, semiMatch.index).trim();
    action = text.slice(semiMatch.index + semiMatch[0].length).trim();
  }

  let summary = head;
  let detail = "";
  const colonMatch = head.match(/[：:]\s*/);
  if (colonMatch && colonMatch.index !== undefined && colonMatch.index > 0) {
    const left = head.slice(0, colonMatch.index).trim();
    const right = head.slice(colonMatch.index + colonMatch[0].length).trim();
    if (left.length <= 48 && right) {
      summary = left;
      detail = right;
    }
  }

  return { summary, detail, action };
}

function renderCollectorAlert(collectorState, collectorError, options) {
  const opts = options || {};
  const stateKey = String(collectorState || "").toLowerCase();
  const stateLabel = COLLECTOR_STATUS_LABELS[stateKey] || stateKey || "异常";
  const parsed = parseCollectorError(collectorError);
  const extraClass = opts.className ? " " + opts.className : "";
  const role = opts.role || "status";
  const hasDetail = Boolean(parsed.detail);
  const detailHtml = hasDetail
    ? (opts.inlineDetail
      ? '<p class="node-tel-error-paths">' + formatCollectorText(parsed.detail) + '</p>'
      : '<details class="node-tel-error-detail"><summary>查看已检查路径 / 诊断详情</summary><p>' + formatCollectorText(parsed.detail) + '</p></details>')
    : "";
  const actionHtml = parsed.action
    ? '<p class="node-tel-error-action">' + formatCollectorText(parsed.action) + '</p>'
    : "";

  return '<div class="node-tel-error' + extraClass + '" role="' + esc(role) + '">' +
    '<div class="node-tel-error-head">' +
      '<span class="node-tel-error-title">' + iconSvg("ic-alert", "ui-icon--xs") + '<span>加速卡采集异常</span></span>' +
      '<span class="node-tel-error-pill" title="collector_status=' + esc(stateKey) + '">' + esc(stateLabel) + '</span>' +
    '</div>' +
    '<p class="node-tel-error-summary">' + formatCollectorText(parsed.summary) + '</p>' +
    actionHtml +
    detailHtml +
  '</div>';
}

function renderNodeCompactMetrics(node) {
  const s = node && node.telemetry_summary && typeof node.telemetry_summary === "object"
    ? node.telemetry_summary
    : null;
  if (!s || !s.ts_ns) return "";
  const isNum = (v) => v !== null && v !== undefined && Number.isFinite(Number(v));
  const mk = (k, fmt, pct, cls) => ({ k, v: fmt, pct: isNum(pct) ? Math.min(100, Math.max(0, Number(pct))) : null, cls });
  const gpuItems = [
    isNum(s.hbm_peak_pct) ? mk("HBM", formatNumber(s.hbm_peak_pct, 1) + "%", s.hbm_peak_pct, s.hbm_peak_pct >= 92 ? "is-danger" : (s.hbm_peak_pct >= 85 ? "is-warn" : "")) : null,
    isNum(s.card_util_avg_pct) ? mk("算力", formatNumber(s.card_util_avg_pct, 0) + "%", s.card_util_avg_pct, "is-cyan") : null,
    isNum(s.engine_kv_cache_usage_pct) ? mk("KV", formatNumber(s.engine_kv_cache_usage_pct, 0) + "%", s.engine_kv_cache_usage_pct, s.engine_kv_cache_usage_pct >= 92 ? "is-danger" : (s.engine_kv_cache_usage_pct >= 80 ? "is-warn" : "")) : null,
    isNum(s.card_temp_max_c) ? mk("温度", formatNumber(s.card_temp_max_c, 0) + "°C", null, s.card_temp_max_c >= 88 ? "is-danger" : (s.card_temp_max_c >= 80 ? "is-warn" : "")) : null
  ].filter(Boolean);
  const ramHigh = isNum(s.host_ram_pct) && Number(s.host_ram_pct) >= 85;
  const collectorState = String(s.collector_status || "").toLowerCase();
  const collectorBad = Boolean(collectorState) && collectorState !== "ok";
  const collectorErr = String(s.collector_error || "").trim();
  if (!gpuItems.length) {
    const hostParts = [
      isNum(s.host_ram_pct) ? ("RAM " + formatNumber(s.host_ram_pct, 0) + "%") : "",
      isNum(s.cpu_util_pct) ? ("CPU " + formatNumber(s.cpu_util_pct, 0) + "%") : ""
    ].filter(Boolean);
    const label = collectorBad ? "加速卡采集异常" : "待加速卡遥测";
    const detail = collectorErr || (collectorBad ? ("collector_status=" + collectorState) : "");
    const tone = (collectorBad || ramHigh) ? " is-warn" : "";
    const hostTone = ramHigh ? " is-ram-high" : "";
    return '<div class="node-tel-fallback' + tone + '" title="' + esc(detail || label) + '" aria-label="' + esc(label + (detail ? "：" + detail : "")) + '">' +
      '<span class="node-tel-fallback-label">' + (collectorBad ? iconSvg("ic-alert", "ui-icon--xs") : "") + '<span>' + esc(label) + '</span></span>' +
      (hostParts.length ? '<span class="node-tel-fallback-host' + hostTone + '">' + esc(hostParts.join(" · ")) + '</span>' : "") +
    '</div>';
  }
  const items = ramHigh
    ? gpuItems.concat([mk("RAM", formatNumber(s.host_ram_pct, 0) + "%", s.host_ram_pct, "is-warn")])
    : gpuItems;
  return '<div class="node-tel-inline" style="--metric-cols:' + Math.min(items.length, 4) + '" aria-label="加速卡关键指标">' +
    items.map((it) =>
      '<span class="node-tel-kv ' + it.cls + '">' +
        '<span class="node-tel-kv-top"><small>' + esc(it.k) + '</small><strong>' + esc(it.v) + '</strong></span>' +
        (it.pct !== null ? '<span class="node-tel-bar" aria-hidden="true"><i style="width:' + it.pct + '%"></i></span>' : '') +
      '</span>'
    ).join("") +
  '</div>';
}

function renderNodeTelemetryStrip(node, options) {
  const opts = options || {};
  const s = node && node.telemetry_summary && typeof node.telemetry_summary === "object"
    ? node.telemetry_summary
    : null;
  if (!s || !s.ts_ns) return "";
  const lvl = String(s.health_level || "ok").toLowerCase();
  const alertCount = Number(s.alert_count || 0);
  const items = [
    ["HBM", fmtMetricPct(s.hbm_peak_pct, 1), s.hbm_peak_pct >= 92 ? "is-danger" : (s.hbm_peak_pct >= 85 ? "is-warn" : "")],
    ["算力", fmtMetricPct(s.card_util_avg_pct, 0), ""],
    ["温度", fmtMetricUnit(s.card_temp_max_c, "°C", 0), s.card_temp_max_c >= 88 ? "is-danger" : (s.card_temp_max_c >= 80 ? "is-warn" : "")],
    ["KV", fmtMetricPct(s.engine_kv_cache_usage_pct, 0), s.engine_kv_cache_usage_pct >= 92 ? "is-danger" : (s.engine_kv_cache_usage_pct >= 80 ? "is-warn" : "")],
    ["RAM", fmtMetricPct(s.host_ram_pct, 0), s.host_ram_pct >= 85 ? "is-warn" : ""],
    ["CPU", fmtMetricPct(s.cpu_util_pct, 0), ""]
  ];
  const badges = [];
  if (!opts.hideAlerts && s.active_run_id) badges.push('<span class="node-tel-pill is-running">实验中</span>');
  if (s.model_endpoint_count > 0) badges.push('<span class="node-tel-pill">' + esc(s.model_endpoint_count) + ' 模型</span>');
  if (!opts.hideAlerts && (alertCount > 0 || lvl === "critical" || lvl === "warn")) {
    badges.push('<span class="node-tel-pill ' + (lvl === "critical" ? "is-danger" : "is-warn") + '">' + esc(alertCount || 1) + ' 告警</span>');
  }
  const collectorState = String(s.collector_status || "").toLowerCase();
  const collectorNote = collectorState && collectorState !== "ok"
    ? renderCollectorAlert(collectorState, s.collector_error, { role: "status" })
    : "";
  return '<div class="node-tel-strip" aria-label="节点实时指标">' +
    '<div class="node-tel-metrics">' +
      items.map(([k, v, cls]) => '<span class="node-tel-cell ' + cls + '"><small>' + esc(k) + '</small><strong>' + esc(v) + '</strong></span>').join("") +
    '</div>' +
    (badges.length ? '<div class="node-tel-badges">' + badges.join("") + '</div>' : "") +
    collectorNote +
  '</div>';
}

function computeBalancedGridCols(count) {
  const n = Math.max(0, Number(count) || 0);
  if (n <= 1) return 1;
  if (n <= 4) return n;
  if (n <= 6) return 3;
  if (n === 9) return 3;
  return 4;
}

function renderCardHardwareMatrix(cards) {
  const list = Array.isArray(cards) ? cards : [];
  if (!list.length) {
    return '<p class="empty-note">当前采样暂未返回单卡明细（待采集器推送）。</p>';
  }
  const sorted = list.slice().sort((a, b) => {
    const af = a && a.health_ok === false ? 0 : 1;
    const bf = b && b.health_ok === false ? 0 : 1;
    if (af !== bf) return af - bf;
    return Number(a && a.card_index) - Number(b && b.card_index);
  });
  const renderTile = (c) => {
    const idx = c.card_index !== undefined ? c.card_index : "—";
    const hbm = Number.isFinite(Number(c.hbm_pct)) ? Number(c.hbm_pct) : null;
    const util = Number.isFinite(Number(c.util_pct)) ? Number(c.util_pct) : null;
    const temp = Number.isFinite(Number(c.temp_c)) ? Number(c.temp_c) : null;
    const power = Number.isFinite(Number(c.power_w)) ? Number(c.power_w) : null;
    const ok = c.health_ok !== false;
    const hbmCls = hbm !== null && hbm >= 92 ? "is-danger" : (hbm !== null && hbm >= 85 ? "is-warn" : "");
    return '<article class="hw-card-tile' + (ok ? "" : " is-fault") + '">' +
      '<div class="hw-card-head"><strong>#' + esc(idx) + '</strong><span class="hw-health-dot ' + (ok ? "is-ok" : "is-bad") + '" title="' + (ok ? "健康" : "异常") + '"></span></div>' +
      '<div class="hw-meter-row"><span>HBM</span><strong>' + esc(fmtMetricPct(hbm, 1)) + '</strong></div>' +
      '<div class="hw-meter ' + hbmCls + '"><i style="width:' + (hbm !== null ? Math.min(100, Math.max(0, hbm)) : 0) + '%"></i></div>' +
      '<div class="hw-meter-row"><span>算力</span><strong>' + esc(fmtMetricPct(util, 0)) + '</strong></div>' +
      '<div class="hw-meter is-cyan"><i style="width:' + (util !== null ? Math.min(100, Math.max(0, util)) : 0) + '%"></i></div>' +
      '<div class="hw-card-foot"><span>' + esc(fmtMetricUnit(temp, "°C", 0)) + '</span><span>' + esc(fmtMetricUnit(power, "W", 0)) + '</span></div>' +
    '</article>';
  };
  const cols = computeBalancedGridCols(sorted.length);
  return '<div class="card-matrix-grid" data-cols="' + esc(cols) + '" style="--grid-cols:' + esc(cols) + '">' + sorted.map(renderTile).join("") + '</div>';
}

function renderNodeProcessesPanel(processes, models) {
  const validProcs = (Array.isArray(processes) ? processes : [])
    .filter(isMeaningfulInferenceProcess)
    .sort((a, b) => {
      const ae = String(a.engine_hint || "").localeCompare(String(b.engine_hint || ""));
      if (ae !== 0) return ae;
      return Number(a.port || 0) - Number(b.port || 0);
    });
  const modelGroups = groupOnlineModels(models);

  const modHtml = modelGroups.length
    ? '<div class="obs-model-groups">' + modelGroups.map((g) => {
        const portsHtml = typeof renderArrayChips === "function"
          ? renderArrayChips(g.ports.map((p) => ":" + p), {
              maxVisible: 4,
              chipClass: "cap-chip cap-chip--engine",
              wrapClass: "card-chip-list card-chip-list--end"
            })
          : g.ports.map((p) => '<span class="cap-chip cap-chip--engine">:' + esc(p) + '</span>').join("");
        return '<div class="obs-model-group">' +
          '<div class="obs-model-group-name"><span class="hw-health-dot ' + (g.ok ? "is-ok" : "is-bad") + '"></span><strong title="' + esc(g.model) + '">' + esc(g.model) + '</strong></div>' +
          portsHtml +
        '</div>';
      }).join("") + '</div>'
    : '<p class="empty-note">暂未探测到可用推理模型端点。</p>';

  const procMeta = validProcs.length ? (validProcs.length + " 个实例") : "无运行实例";
  if (!validProcs.length) {
    return '<div class="obs-subpanel"><div class="obs-section-head"><h3 class="panel-mini-title">在线模型与推理进程</h3><span class="obs-section-meta">' + esc(procMeta) + '</span></div>' + modHtml + '<p class="empty-note">当前未发现已识别的推理引擎进程。</p></div>';
  }
  const renderProc = (p) => {
    const flagEntries = p.key_flags && typeof p.key_flags === "object" ? Object.entries(p.key_flags) : [];
    const flagsHtml = flagEntries.length
      ? (typeof renderArrayChips === "function"
          ? renderArrayChips(flagEntries, {
              maxVisible: 6,
              wrapClass: "obs-flag-row card-chip-list",
              renderItem: ([k, v]) => '<span class="obs-flag-chip" title="' + esc(k + '=' + v) + '">' + esc(k) + '=' + esc(v) + '</span>',
              itemLabel: ([k, v]) => k + "=" + v,
            })
          : '<div class="obs-flag-row">' + flagEntries.map(([k, v]) => '<span class="obs-flag-chip" title="' + esc(k + '=' + v) + '">' + esc(k) + '=' + esc(v) + '</span>').join("") + '</div>')
      : "";
    const eng = String(p.engine_hint || "").trim();
    const pname = String(p.process_name || "").trim();
    const portTxt = p.port ? (":" + p.port) : "";
    return '<article class="obs-proc-card">' +
      '<div class="obs-proc-head">' +
        '<div class="obs-proc-id">' +
          '<span class="obs-engine-pill">' + esc(eng) + '</span>' +
          (portTxt ? '<code class="obs-proc-port">' + esc(portTxt) + '</code>' : "") +
          (pname ? '<strong class="obs-proc-name" title="' + esc(pname) + '">' + esc(pname) + '</strong>' : "") +
        '</div>' +
        '<span class="obs-proc-pid" title="PID ' + esc(p.pid) + '">PID ' + esc(p.pid) + '</span>' +
      '</div>' +
      flagsHtml +
    '</article>';
  };
  return '<div class="obs-subpanel"><div class="obs-section-head"><h3 class="panel-mini-title">在线模型与推理进程</h3><span class="obs-section-meta">' + esc(procMeta) + '</span></div>' + modHtml + '<div class="obs-proc-list">' + validProcs.map(renderProc).join("") + '</div></div>';
}

const _OBS_STAGE_LIFECYCLE_RE = /^阶段(启动|完成|开始|结束|跳过|失败)[：:]\s*(.+)$/;
const _OBS_RUN_LIFECYCLE_RE = /^实验运行(启动|开始|结束|完成|失败|中止)[：:]\s*(.+)$/;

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

function renderObsEventsList(events, emptyText) {
  const list = Array.isArray(events) ? events : [];
  if (!list.length) return '<p class="empty-note">' + esc(emptyText || "暂无告警或状态事件。") + '</p>';

  const groups = aggregateObsEvents(list);
  const critCount = groups.filter((g) => g.severity === "critical").length;
  const warnCount = groups.filter((g) => g.severity === "warn").length;
  const infoCount = groups.filter((g) => g.severity === "info").length;

  const summaryPills = [
    critCount ? '<span class="obs-agg-pill is-critical">危急 ' + critCount + '</span>' : "",
    warnCount ? '<span class="obs-agg-pill is-warn">告警 ' + warnCount + '</span>' : "",
    infoCount ? '<span class="obs-agg-pill is-info">提示 ' + infoCount + '</span>' : ""
  ].filter(Boolean).join("");

  const summaryBar =
    '<div class="obs-agg-summary">' +
      '<div class="obs-agg-pills">' + summaryPills + '</div>' +
      '<span class="obs-agg-total">已汇聚 ' + esc(groups.length) + ' 类 · 共 ' + esc(list.length) + ' 次</span>' +
    '</div>';

  const alertGroups = groups.filter((g) => g.severity === "critical" || g.severity === "warn");
  const infoGroups = groups.filter((g) => g.severity === "info");
  const lifecycleGroups = [];
  const routineInfoGroups = [];
  infoGroups.forEach((g) => {
    if (_OBS_STAGE_LIFECYCLE_RE.test(g.title) || _OBS_RUN_LIFECYCLE_RE.test(g.title)) lifecycleGroups.push(g);
    else routineInfoGroups.push(g);
  });

  const sections = [];
  if (alertGroups.length) {
    const visibleAlerts = alertGroups.slice(0, 4);
    const overflowAlerts = alertGroups.slice(4);
    sections.push('<div class="obs-events-list">' + visibleAlerts.map(_renderObsAggCard).join("") + '</div>');
    if (overflowAlerts.length) {
      sections.push(
        '<details class="obs-sev-group is-warn">' +
          '<summary class="obs-sev-group-head"><span class="obs-sev-group-title">其余告警记录</span><span class="obs-sev-group-meta">' + esc(overflowAlerts.length) + ' 类</span></summary>' +
          '<div class="obs-sev-group-body obs-events-list">' + overflowAlerts.map(_renderObsAggCard).join("") + '</div>' +
        '</details>'
      );
    }
  } else {
    sections.push('<div class="obs-calm-note">当前窗口无危急或告警事件，常规记录已按语义归并折叠。</div>');
  }

  if (lifecycleGroups.length) {
    sections.push(_buildLifecycleLedger(lifecycleGroups));
  }

  if (routineInfoGroups.length) {
    const routineHits = routineInfoGroups.reduce((s, g) => s + g.count, 0);
    sections.push(
      '<details class="obs-sev-group">' +
        '<summary class="obs-sev-group-head"><span class="obs-sev-group-title">其他常规提示</span><span class="obs-sev-group-meta">' + esc(routineInfoGroups.length) + ' 类 · ' + esc(routineHits) + ' 次</span></summary>' +
        '<div class="obs-sev-group-body obs-events-list">' + routineInfoGroups.map(_renderObsAggCard).join("") + '</div>' +
      '</details>'
    );
  }

  return summaryBar + '<div class="obs-events-stack">' + sections.join("") + '</div>';
}

function renderNodeObserveCharts(samples) {
  const rows = Array.isArray(samples) ? samples : [];
  if (!rows.length) {
    return '<div class="sparkline-placeholder">' + iconSvg("ic-chart", "ui-icon--sm") + '<span>当前时间窗口暂无节点遥测点</span></div>';
  }
  const isNum = (v) => v !== null && v !== undefined && Number.isFinite(Number(v));
  const lastOf = (arr) => {
    for (let i = arr.length - 1; i >= 0; i--) if (isNum(arr[i])) return Number(arr[i]);
    return null;
  };
  const hbmPts = rows.map((r) => r.hbm_peak_pct);
  const utilPts = rows.map((r) => r.card_util_avg_pct);
  const tempPts = rows.map((r) => r.card_temp_max_c);
  const ramPts = rows.map((r) => r.host_ram_pct);
  const cpuPts = rows.map((r) => r.cpu_util_pct);
  const kvPts = rows.map((r) => r.engine_kv_cache_usage_pct);
  const reqPts = rows.map((r) => r.engine_running_requests);
  const queuePts = rows.map((r) => r.engine_queue_depth);

  const hbm = lastOf(hbmPts);
  const util = lastOf(utilPts);
  const temp = lastOf(tempPts);
  const ram = lastOf(ramPts);
  const cpu = lastOf(cpuPts);
  const kv = lastOf(kvPts);
  const running = lastOf(reqPts);
  const queue = lastOf(queuePts);

  return '<div class="sparkline-grid sparkline-grid--obs">' +
    renderSparklineCard("HBM 水位", fmtMetricPct(hbm, 1), hbmPts, { tone: hbm !== null && hbm >= 92 ? "danger" : "accent", min: 0, max: 100, threshold: 92, unit: "%", decimals: 1 }) +
    renderSparklineCard("加速卡利用率", fmtMetricPct(util, 1), utilPts, { tone: "cyan", min: 0, max: 100, unit: "%", decimals: 1 }) +
    renderSparklineCard("峰值温度", fmtMetricUnit(temp, "°C", 1), tempPts, { tone: temp !== null && temp >= 85 ? "danger" : "warn", min: 0, threshold: 88, unit: "°C", decimals: 1 }) +
    renderSparklineCard("主机 RAM", fmtMetricPct(ram, 1), ramPts, { tone: ram !== null && ram >= 85 ? "warn" : "accent", min: 0, max: 100, threshold: 85, unit: "%", decimals: 1 }) +
    renderSparklineCard("主机 CPU", fmtMetricPct(cpu, 1), cpuPts, { tone: "success", min: 0, max: 100, unit: "%", decimals: 1 }) +
    renderSparklineCard("KV Cache", fmtMetricPct(kv, 1), kvPts, { tone: kv !== null && kv >= 92 ? "danger" : "warn", min: 0, max: 100, threshold: 80, unit: "%", decimals: 1 }) +
    renderSparklineCard("运行请求", running !== null ? formatNumber(running, 0) : "—", reqPts, { tone: "success", min: 0, decimals: 0 }) +
    renderSparklineCard("排队请求", queue !== null ? formatNumber(queue, 0) : "—", queuePts, { tone: queue !== null && queue > 0 ? "warn" : "cyan", min: 0, decimals: 0 }) +
  '</div>';
}

function renderNodeObserveDrawer(obs, tel) {
  const node = obs && obs.node ? obs.node : {};
  const sampler = obs && obs.sampler_status ? obs.sampler_status : {};
  const lease = obs && obs.active_lease ? obs.active_lease : null;
  const gran = tel && tel.granularity ? tel.granularity : "raw";
  const samples = tel && Array.isArray(tel.samples) ? tel.samples : [];
  const events = tel && Array.isArray(tel.annotations) && tel.annotations.length
    ? tel.annotations
    : (obs && Array.isArray(obs.events) ? obs.events : []);
  const snap = obs && obs.snapshot && typeof obs.snapshot === "object" ? obs.snapshot : {};
  const snapSample = snap && snap.sample && typeof snap.sample === "object" ? snap.sample : {};
  const collectorState = String(snapSample.collector_status || "").toLowerCase();
  const collectorAlert = collectorState && collectorState !== "ok"
    ? renderCollectorAlert(collectorState, snapSample.collector_error, {
        className: "node-obs-collector-alert",
        role: "alert",
        inlineDetail: true
      })
    : "";

  const titleEl = $("node-obs-title");
  const metaEl = $("node-obs-meta");
  const bodyEl = $("node-obs-body");
  const samplerBtn = $("btn-node-obs-sampler");
  if (!bodyEl) return;

  if (titleEl) titleEl.textContent = (node.node_id || NODE_OBS_STATE.openNodeId) + " · 节点实时观测";
  if (metaEl) {
    const modeTag = lease ? ("实验中 · " + lease.run_id) : "非实验常驻态";
    const samplerTag = sampler.running ? ("采样中 " + (sampler.interval_sec || "—") + "s") : "采样未启动";
    metaEl.innerHTML = nodeBadge(node.status || "online") +
      '<span class="badge badge--neutral">' + esc(modeTag) + '</span>' +
      '<span class="badge badge--neutral">粒度 ' + esc(gran) + ' · ' + esc(samples.length) + ' 点</span>' +
      '<span class="badge badge--neutral">' + esc(samplerTag) + '</span>';
  }
  if (samplerBtn) {
    samplerBtn.hidden = typeof isAdmin === "function" && !isAdmin();
    samplerBtn.dataset.samplerRunning = sampler.running ? "1" : "0";
    setBtnLabel(samplerBtn, sampler.running ? "停止采样" : "启动采样");
  }

  const cards = Array.isArray(obs && obs.cards) ? obs.cards : [];
  const healthyCards = cards.filter((c) => c.health_ok !== false).length;
  const cardMeta = cards.length ? (healthyCards + " / " + cards.length + " 健康") : "待采集";
  const aggGroups = aggregateObsEvents(events);
  const eventMeta = events.length ? (aggGroups.length + " 类 · " + events.length + " 次") : "无异常";

  bodyEl.innerHTML =
    collectorAlert +
    '<section class="obs-section">' +
      '<div class="obs-section-head"><h3 class="panel-mini-title">硬件与推理引擎趋势</h3><span class="obs-section-meta">' + esc(gran) + ' · ' + esc(samples.length) + ' 点</span></div>' +
      '<div data-node-obs-charts="1">' + renderNodeObserveCharts(samples) + '</div>' +
    '</section>' +
    '<section class="obs-section">' +
      '<div class="obs-section-head"><h3 class="panel-mini-title">单卡硬件矩阵</h3><span class="obs-section-meta' + (cards.length && healthyCards < cards.length ? ' is-danger' : '') + '">' + esc(cardMeta) + '</span></div>' +
      renderCardHardwareMatrix(cards) +
    '</section>' +
    '<div class="obs-two-col">' +
      renderNodeProcessesPanel(obs ? obs.processes : [], obs ? obs.models : []) +
      '<div class="obs-subpanel"><div class="obs-section-head"><h3 class="panel-mini-title">节点事件与告警</h3><span class="obs-section-meta' + (events.length ? (aggGroups.some((g) => g.severity === "critical") ? ' is-danger' : ' is-warn') : '') + '">' + esc(eventMeta) + '</span></div>' + renderObsEventsList(events, "窗口内无告警或状态变更。") + '</div>' +
    '</div>';
}

async function openNodeObserveDialog(nodeId) {
  const dlg = $("node-observe-dialog");
  if (!dlg || !nodeId) return;
  NODE_OBS_STATE.openNodeId = String(nodeId);
  if (!dlg.open) dlg.showModal();
  await refreshNodeObserveDialog();
}

async function refreshNodeObserveDialog() {
  const nodeId = NODE_OBS_STATE.openNodeId;
  const dlg = $("node-observe-dialog");
  const bodyEl = $("node-obs-body");
  if (!nodeId || !dlg || !dlg.open) return;
  const seq = ++NODE_OBS_STATE.seq;
  if (bodyEl && !NODE_OBS_STATE.lastObs) {
    bodyEl.innerHTML = '<p class="empty-note">正在读取节点实时指标与历史曲线…</p>';
  }
  try {
    const [obs, tel] = await Promise.all([
      fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/observability"),
      fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/telemetry?window=" + encodeURIComponent(NODE_OBS_STATE.window) + "&limit=240")
    ]);
    if (seq !== NODE_OBS_STATE.seq || NODE_OBS_STATE.openNodeId !== nodeId) return;
    NODE_OBS_STATE.lastObs = obs;
    NODE_OBS_STATE.lastTelemetry = tel;
    renderNodeObserveDrawer(obs, tel);
  } catch (err) {
    if (seq !== NODE_OBS_STATE.seq) return;
    if (bodyEl) bodyEl.innerHTML = renderErrorCallout("读取节点观测失败", friendlyError(err));
  }
}

let fleetLiveRefreshTimer = 0;
function scheduleFleetLiveRefresh() {
  if (window.__fleetPointerDown) {
    window.__fleetRefreshPending = true;
    return;
  }
  if (fleetLiveRefreshTimer) return;
  fleetLiveRefreshTimer = window.setTimeout(() => {
    fleetLiveRefreshTimer = 0;
    if (window.__fleetPointerDown) {
      window.__fleetRefreshPending = true;
      return;
    }
    if (state.view === "nodes" && typeof renderFleet === "function") renderFleet();
  }, 1200);
}

function ingestNodeTelemetryEvent(ev) {
  if (!ev || !ev.node_id) return;
  const nid = String(ev.node_id);
  const target = state.nodes.find((n) => String(n.node_id) === nid);
  if (target) {
    target.telemetry_summary = Object.assign({}, target.telemetry_summary || {}, ev);
    if (state.view === "nodes" && typeof renderFleet === "function") {
      scheduleFleetLiveRefresh();
    }
  }
  const dlg = $("node-observe-dialog");
  if (dlg && dlg.open && NODE_OBS_STATE.openNodeId === nid && NODE_OBS_STATE.lastTelemetry) {
    const samples = Array.isArray(NODE_OBS_STATE.lastTelemetry.samples) ? NODE_OBS_STATE.lastTelemetry.samples : [];
    samples.push(ev);
    if (samples.length > 240) samples.splice(0, samples.length - 240);
    NODE_OBS_STATE.lastTelemetry.samples = samples;
    const slot = dlg.querySelector("[data-node-obs-charts]");
    if (slot) {
      const chartsHtml = renderNodeObserveCharts(samples);
      if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(slot, chartsHtml);
      else slot.innerHTML = chartsHtml;
    }
  }
  if (dlg && dlg.open && NODE_OBS_STATE.openNodeId === nid) scheduleNodeObserveLiveRefresh();
  scheduleClusterOverviewStripRefresh();
}

async function fetchAndRenderClusterOverviewStrip() {
  const host = $("overview-telemetry-strip");
  if (!host || !state.connected) return;
  try {
    const data = await fetchJson("/v1/observability/overview");
    if (!data) return;
    const hbmText = data.hbm_total_gib
      ? (formatNumber(data.hbm_used_gib, 0) + " / " + formatNumber(data.hbm_total_gib, 0) + " GiB")
      : "—";
    const alertTotal = data.alerts_1h ? Number(data.alerts_1h.total || 0) : 0;
    const alertTone = data.alerts_1h && data.alerts_1h.critical > 0 ? "is-danger" : (alertTotal > 0 ? "is-warn" : "is-ok");
    host.hidden = false;
    const stripHtml =
      '<div class="cluster-obs-item"><span>集群 HBM 已用</span><strong>' + esc(hbmText) + '</strong></div>' +
      '<div class="cluster-obs-item"><span>平均算力利用</span><strong>' + esc(fmtMetricPct(data.card_util_avg_pct, 1)) + '</strong></div>' +
      '<div class="cluster-obs-item"><span>平均 KV 水位</span><strong>' + esc(fmtMetricPct(data.engine_kv_cache_usage_pct_avg, 1)) + '</strong></div>' +
      '<div class="cluster-obs-item ' + alertTone + '"><span>1h 告警</span><strong>' + esc(alertTotal) + '</strong></div>';
    if (typeof setHtmlIfChanged === "function") setHtmlIfChanged(host, stripHtml);
    else host.innerHTML = stripHtml;
  } catch (err) {
    host.hidden = false;
    host.innerHTML = '<div class="cluster-obs-item is-danger" role="alert"><span>集群实时遥测</span><strong>' +
      esc("读取失败：" + friendlyError(err)) + '</strong></div>';
  }
}

function wireNodeObserveEvents() {
  const dlg = $("node-observe-dialog");
  if (!dlg) return;
  bindDialogLightDismiss(dlg, () => true);
  const closeBtn = $("btn-close-node-obs");
  if (closeBtn) closeBtn.addEventListener("click", () => { void closeDialogSmooth(dlg); });
  dlg.addEventListener("close", () => {
    NODE_OBS_STATE.seq += 1;
    NODE_OBS_STATE.openNodeId = "";
    NODE_OBS_STATE.lastObs = null;
    NODE_OBS_STATE.lastTelemetry = null;
  });
  const winBar = $("node-obs-window-bar");
  if (winBar) {
    winBar.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-obs-window]") : null;
      if (!btn) return;
      NODE_OBS_STATE.window = btn.getAttribute("data-obs-window") || "1h";
      winBar.querySelectorAll("[data-obs-window]").forEach((b) => {
        b.setAttribute("aria-pressed", b === btn ? "true" : "false");
      });
      void refreshNodeObserveDialog();
    });
  }
  const refBtn = $("btn-node-obs-refresh");
  if (refBtn) refBtn.addEventListener("click", () => { void refreshNodeObserveDialog(); });
  const samplerBtn = $("btn-node-obs-sampler");
  if (samplerBtn) {
    samplerBtn.addEventListener("click", async () => {
      const nid = NODE_OBS_STATE.openNodeId;
      if (!nid) return;
      const isRunning = samplerBtn.dataset.samplerRunning === "1";
      samplerBtn.disabled = true;
      try {
        const path = "/v1/nodes/" + encodeURIComponent(nid) + "/telemetry/sampler/" + (isRunning ? "stop" : "start");
        await fetchJson(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: isRunning ? "{}" : JSON.stringify({ interval_sec: 5.0 }) });
        showToast(isRunning ? "已停止节点后台采样" : "已启动节点后台采样 (5s)", "ok");
        await refreshNodeObserveDialog();
      } catch (err) {
        showToast("采样控制失败：" + friendlyError(err), "error");
      } finally {
        samplerBtn.disabled = false;
      }
    });
  }
}
