  "use strict";
  // Shared UI state, request helpers and formatting. Loaded first by index.html.

  const TOKEN_KEY = "inferbench_cluster_token";
  const TARGET_KEY = "inferbench_last_target_urls";
  const PAGE_SIZE = 12;
  const MAX_EVENT_CHARS = 8000;

  const $ = (id) => document.getElementById(id);
  const ui = {};
  const state = {
    connected: false,
    view: "overview",
    health: null,
    nodes: [],
    experiments: [],
    filter: "all",
    query: "",
    visibleLimit: PAGE_SIZE,
    selectedNode: "",
    lastDraftId: null,
    lastUpdated: null,
    lastRefreshErrorAt: 0,
    flow: freshFlow()
  };

  let catalogCache = { recipes: [], atoms: [], control_available_engines: [] };
  let eventSource = null;
  let eventCount = 0;
  let eventStatus = "idle";
  let refreshPromise = null;
  let refreshQueued = false;
  let refreshTimer = 0;
  let detailSeq = 0;
  let actionSeq = 0;
  let actionBusy = false;
  let actionContext = null;
  let manualRefreshBusy = false;
  let addNodeBusy = false;
  let addNodeArchTouched = false;

  const STAGE_METRICS = [
    ["ttft_p95_ms", "TTFT P95", "ms"],
    ["tpot_p95_ms", "TPOT P95", "ms"],
    ["agg_output_tps", "聚合 TPS", ""],
    ["cache_hit_rate", "缓存命中", "rate"],
    ["retracted_delta", "回退量", ""],
    ["error_count", "错误请求", ""]
  ];

  const INSIGHT_DEFS = [
    ["cold_vs_warm_speedup", "Cold/Warm 加速", "x"],
    ["best_goodput_rps", "最佳 goodput", "rps"],
    ["single_stream_tps_max", "单流 TPS 峰值", ""],
    ["bg_decode_itl_p95_ms", "BG ITL P95", "ms"],
    ["burst_prefill_ttft_p95_ms", "Burst TTFT P95", "ms"],
    ["tool_call_valid_rate", "ToolCall 合格率", "rate"]
  ];

  const EXP_LABELS = {
    DRAFT: "待确认",
    CONFIRMED: "已确认",
    RUNNING: "运行中",
    COMPLETED: "已完成",
    FAILED: "失败",
    ABORTED: "已中止",
    PENDING: "待执行",
    SKIPPED: "已跳过"
  };

  const NODE_LABELS = { online: "在线", offline: "离线", degraded: "降级" };

  function freshFlow() {
    return { draftCreated: false, confirmed: false, detailViewed: false, exported: false };
  }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  const esc = escapeHtml;

  function getToken() {
    try { return window.sessionStorage.getItem(TOKEN_KEY) || ""; } catch (err) { return ""; }
  }

  function setToken(token) {
    try {
      if (token) window.sessionStorage.setItem(TOKEN_KEY, token);
      else window.sessionStorage.removeItem(TOKEN_KEY);
    } catch (err) { /* storage may be blocked; connection still works for this page */ }
  }

  function getLastTargetsText() {
    try { return window.sessionStorage.getItem(TARGET_KEY) || ""; } catch (err) { return ""; }
  }

  function setLastTargetsText(text) {
    try {
      if (text) window.sessionStorage.setItem(TARGET_KEY, text);
      else window.sessionStorage.removeItem(TARGET_KEY);
    } catch (err) { /* optional convenience only */ }
  }

  function parseTargetUrls(value) {
    return String(value || "").split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean).map((item) => item.replace(/\/+$/, ""));
  }

  function invalidTargetUrl(urls) {
    for (const url of urls) {
      let parsed;
      try { parsed = new URL(url); } catch (err) { return url; }
      if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || !parsed.hostname) return url;
    }
    return "";
  }

  function parseListeningPorts(raw) {
    const text = String(raw || "").trim();
    if (!text) return { ports: [], error: "" };
    const tokens = text.split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean);
    const ports = [];
    for (const token of tokens) {
      if (!/^\d+$/.test(token)) return { ports: [], error: "推理服务端口格式无效：" + token + "（请填写 1–65535 的数字，多个用逗号分隔）。" };
      const port = Number(token);
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        return { ports: [], error: "推理服务端口超出范围：" + token + "（需在 1–65535 之间）。" };
      }
      if (!ports.includes(port)) ports.push(port);
    }
    return { ports, error: "" };
  }

  function authHeaders(extra) {
    const headers = Object.assign({}, extra || {});
    const token = getToken();
    if (token) headers["X-Cluster-Token"] = token;
    return headers;
  }

  function extractErrorMessage(text) {
    const raw = String(text || "").trim();
    if (!raw) return "";
    if (/^<!doctype|^<html/i.test(raw)) return "";
    try {
      const parsed = JSON.parse(raw);
      const detail = parsed && parsed.detail !== undefined ? parsed.detail : (parsed && parsed.error !== undefined ? parsed.error : parsed && parsed.message);
      if (typeof detail === "string") return detail;
      if (detail !== undefined) return JSON.stringify(detail);
    } catch (err) { /* plain text body */ }
    return raw.replace(/\s+/g, " ").slice(0, 320);
  }

  async function fetchJson(url, options, tokenOverride) {
    const merged = Object.assign({}, options || {});
    const headers = authHeaders(merged.headers);
    if (typeof tokenOverride === "string") headers["X-Cluster-Token"] = tokenOverride;
    merged.headers = headers;
    let resp;
    try {
      resp = await fetch(url, merged);
    } catch (cause) {
      const err = new Error("无法连接控制面。请检查 port-forward 或控制面状态后重试。");
      err.network = true;
      err.cause = cause;
      throw err;
    }
    if (!resp.ok) {
      let text = "";
      try { text = await resp.text(); } catch (err) { /* unreadable body */ }
      const err = new Error(extractErrorMessage(text) || ("请求失败（HTTP " + resp.status + "）"));
      err.status = resp.status;
      throw err;
    }
    if (resp.status === 204) return null;
    try { return await resp.json(); } catch (err) { throw new Error("控制面返回了无法解析的响应。"); }
  }

  function friendlyError(err) {
    const raw = String(err && err.message ? err.message : (err || "")).trim();
    if (err && (err.network || /failed to fetch|networkerror|load failed|network request failed/i.test(raw))) {
      return "无法连接控制面。请检查 port-forward 或控制面状态后重试。";
    }
    if (err && (err.status === 401 || err.status === 403)) {
      return "Token 无效或已失效，请检查 Cluster Token 后重试。";
    }
    if (!raw) return "请求失败，请稍后重试。";
    return raw.length > 320 ? raw.slice(0, 320) + "…" : raw;
  }

  function shortError(message) {
    const text = String(message || "未知错误");
    return text.length > 84 ? text.slice(0, 84) + "…" : text;
  }

  function asDate(value) {
    if (!value) return null;
    const date = value instanceof Date ? value : new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function pad2(value) { return String(value).padStart(2, "0"); }

  function formatDateTime(value) {
    const d = asDate(value);
    if (!d) return "—";
    return pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function formatFullTime(value) {
    const d = asDate(value);
    if (!d) return "—";
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function formatClock(value) {
    const d = asDate(value);
    if (!d) return "—";
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function formatRelative(value) {
    const d = asDate(value);
    if (!d) return "—";
    const diff = Date.now() - d.getTime();
    if (diff < 0) return "刚刚";
    if (diff < 60000) return Math.max(0, Math.round(diff / 1000)) + " 秒前";
    if (diff < 3600000) return Math.floor(diff / 60000) + " 分钟前";
    if (diff < 86400000) return Math.floor(diff / 3600000) + " 小时前";
    return formatDateTime(d);
  }

  function formatNumber(value, digits) {
    if (value === null || value === undefined || value === "") return "—";
    const n = typeof value === "number" ? value : Number(value);
    if (!Number.isFinite(n)) return String(value);
    return n.toLocaleString("zh-CN", { maximumFractionDigits: digits === undefined ? 1 : digits });
  }

  function formatDuration(seconds) {
    if (seconds === null || seconds === undefined || seconds === "") return "—";
    const n = Number(seconds);
    if (!Number.isFinite(n)) return String(seconds);
    if (n <= 0) return "0 秒";
    if (n < 1) return Math.max(1, Math.round(n * 1000)) + " ms";
    if (n < 60) return formatNumber(n, 1) + " 秒";
    if (n < 3600) {
      const mins = Math.floor(n / 60);
      const secs = Math.round(n % 60);
      return mins + " 分 " + secs + " 秒";
    }
    return (n / 3600).toFixed(1) + " 小时";
  }

  function formatSkew(value) {
    if (value === null || value === undefined || value === "") return "—";
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value);
    return (n > 0 ? "+" : "") + formatNumber(n, 1) + " ms";
  }

  function vendorLabel(vendor) {
    const v = String(vendor || "").toLowerCase();
    if (v === "hygon") return "海光";
    if (v === "ascend") return "昇腾";
    return vendor ? String(vendor) : "—";
  }

  function expStatusLabel(status) {
    const key = String(status || "").toUpperCase();
    return EXP_LABELS[key] || status || "未知";
  }

  function actorLabel(actor) {
    const value = String(actor || "").toLowerCase();
    if (value === "human") return "人工";
    if (value === "dsh_agent") return "DSH Agent";
    if (value === "scheduler") return "调度器";
    return actor ? String(actor) : "—";
  }

  function expTone(status) {
    switch (String(status || "").toUpperCase()) {
      case "DRAFT": return "draft";
      case "CONFIRMED":
      case "RUNNING": return "running";
      case "COMPLETED": return "completed";
      case "FAILED": return "failed";
      case "ABORTED": return "aborted";
      default: return "neutral";
    }
  }

  function expBadge(status) {
    const raw = String(status || "UNKNOWN");
    return '<span class="badge badge--' + expTone(raw) + '" title="' + esc(raw) + '">' + esc(expStatusLabel(raw)) + '</span>';
  }

  function nodeTone(status) {
    switch (String(status || "").toLowerCase()) {
      case "online": return "online";
      case "offline": return "offline";
      case "degraded": return "degraded";
      default: return "neutral";
    }
  }

  function nodeBadge(status) {
    const raw = String(status || "unknown").toLowerCase();
    return '<span class="badge badge--' + nodeTone(raw) + '" title="' + esc(raw) + '">' + esc(NODE_LABELS[raw] || raw) + '</span>';
  }

  function gateTone(verdict) {
    const v = String(verdict || "").toUpperCase();
    if (v === "PASS") return "completed";
    if (v === "WARN") return "draft";
    if (v === "FAIL") return "failed";
    return "neutral";
  }

  function errorText(value) {
    if (value === null || value === undefined || value === "") return "";
    if (typeof value === "string") return value;
    if (typeof value === "object") {
      const bits = [];
      if (value.type) bits.push(String(value.type));
      if (value.message) bits.push(String(value.message));
      if (bits.length) return bits.join("：");
      try { return JSON.stringify(value); } catch (err) { return String(value); }
    }
    return String(value);
  }

  function formatStageMetric(key, value) {
    if (value === null || value === undefined || value === "") return "—";
    const n = typeof value === "number" ? value : Number(value);
    if (!Number.isFinite(n)) return String(value);
    if (key === "cache_hit_rate") return (n * 100).toFixed(1) + "%";
    if (key === "ttft_p95_ms" || key === "tpot_p95_ms") return formatNumber(n, 1) + " ms";
    if (key === "agg_output_tps") return formatNumber(n, 1) + " tok/s";
    if (key === "retracted_delta" || key === "error_count") return formatNumber(n, 0);
    return formatNumber(n, 2);
  }

  function formatInsightValue(value, kind) {
    if (value === null || value === undefined || value === "") return "—";
    if (kind === "rate") {
      const n = Number(value);
      if (Number.isFinite(n)) return (n * 100).toFixed(1) + "%";
    }
    if (kind === "x") {
      const n = Number(value);
      if (Number.isFinite(n)) return formatNumber(n, 2) + "×";
    }
    if (kind === "rps") {
      const n = Number(value);
      if (Number.isFinite(n)) return formatNumber(n, 2) + " rps";
    }
    if (kind === "ms") {
      const n = Number(value);
      if (Number.isFinite(n)) return formatNumber(n, 1) + " ms";
    }
    if (typeof value === "object") {
      let text = "";
      try { text = JSON.stringify(value); } catch (err) { text = String(value); }
      return text.length > 140 ? text.slice(0, 137) + "…" : text;
    }
    return formatNumber(value, 2);
  }

  function insightHasValue(value) {
    return value !== null && value !== undefined && value !== "";
  }

  function renderInsightChips(insights) {
    if (!insights || typeof insights !== "object") return "";
    const out = [];
    const seen = new Set();
    for (const def of INSIGHT_DEFS) {
      if (!insightHasValue(insights[def[0]])) continue;
      seen.add(def[0]);
      out.push('<span class="insight-chip"><span>' + esc(def[1]) + '</span><strong>' + esc(formatInsightValue(insights[def[0]], def[2])) + '</strong></span>');
    }
    for (const key of Object.keys(insights)) {
      if (seen.has(key) || !insightHasValue(insights[key])) continue;
      out.push('<span class="insight-chip"><span>' + esc(key) + '</span><strong>' + esc(formatInsightValue(insights[key], "")) + '</strong></span>');
    }
    return out.join("");
  }

  function renderStageCard(stage, summary) {
    const st = String(stage.status || "UNKNOWN");
    const seqNo = stage.seq_no === null || stage.seq_no === undefined ? "—" : String(stage.seq_no).padStart(2, "0");
    const metrics = stage.metrics && typeof stage.metrics === "object" ? stage.metrics : {};
    const engine = stage.engine || metrics.engine || summary.engine || "—";
    const profile = stage.profile || metrics.profile || summary.profile || "—";
    const err = errorText(stage.error);

    let metricHtml = "";
    for (const def of STAGE_METRICS) {
      metricHtml += '<div class="stage-metric"><dt>' + esc(def[1]) + '</dt><dd>' + esc(formatStageMetric(def[0], metrics[def[0]])) + '</dd></div>';
    }

    let gateHtml = "";
    if (stage.gate_verdict) {
      gateHtml = '<span class="badge badge--' + gateTone(stage.gate_verdict) + '" title="' + esc(stage.gate_verdict) + '">门禁 ' + esc(stage.gate_verdict) + '</span>';
    }

    return '<article class="stage-card">' +
      '<div class="stage-head">' +
        '<div>' +
          '<div class="stage-title-row"><span class="stage-seq">' + esc(seqNo) + '</span><h3 class="stage-title">' + esc(stage.stage_name || "未命名阶段") + '</h3></div>' +
          '<p class="stage-sub">' + esc(stage.node_id || "—") + ' · ' + esc(engine) + ' / ' + esc(profile) + '</p>' +
        '</div>' +
        '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
      '</div>' +
      (err ? '<p class="stage-error">阶段错误：' + esc(err) + '</p>' : "") +
      '<dl class="stage-metric-grid">' + metricHtml + '</dl>' +
    '</article>';
  }

  function renderDetail(data) {
    const exp = data.experiment || {};
    const plan = data.plan || {};
    const runs = Array.isArray(data.runs) ? data.runs : [];
    const latestRun = runs.length ? runs[runs.length - 1] : null;
    const summary = latestRun && latestRun.summary && typeof latestRun.summary === "object" ? latestRun.summary : {};
    const stages = Array.isArray(summary.stages) ? summary.stages : [];
    const insights = summary.atomic_insights && typeof summary.atomic_insights === "object" ? summary.atomic_insights : {};
    const summaryErr = errorText(summary.error);
    const planStages = Array.isArray(plan.stages) ? plan.stages : [];
    const expId = exp.experiment_id || "";
    const overallVerdict = String(summary.overall_verdict || "").toUpperCase();
    const gateFailedStages = stages.filter((stage) => {
      const st = String(stage.status || "").toUpperCase();
      const gv = String(stage.gate_verdict || "").toUpperCase();
      return st === "FAILED" || gv === "FAIL";
    });
    const gateFailed = overallVerdict === "FAIL" || gateFailedStages.length > 0;

    ui.detailTitle.textContent = exp.name || expId || "实验运行详情";

    const meta = [];
    meta.push(expBadge(exp.status));
    if (expId) meta.push('<code>' + esc(expId) + '</code>');
    meta.push('<span>创建 ' + esc(formatFullTime(exp.created_at)) + '</span>');
    meta.push('<span>计划 v' + esc(plan.plan_version === undefined ? "—" : plan.plan_version) + ' · ' + (stages.length || planStages.length) + ' 阶段</span>');
    meta.push('<span>预计 ' + esc(formatDuration(plan.estimated_duration_sec)) + '</span>');
    meta.push('<span>操作者 ' + esc(actorLabel(exp.created_by)) + '</span>');
    if (latestRun && latestRun.status) meta.push('<span>运行 ' + esc(expStatusLabel(latestRun.status)) + '</span>');
    if (summary.overall_verdict) meta.push('<span>总门禁 ' + esc(summary.overall_verdict) + '</span>');
    ui.detailMeta.innerHTML = meta.join("");

    const chips = renderInsightChips(insights);
    if (chips) {
      ui.detailInsights.innerHTML = chips;
    } else if (!latestRun) {
      ui.detailInsights.innerHTML = '<p class="insight-empty">该实验还没有运行记录，暂无原子洞察。</p>';
    } else if (summaryErr) {
      ui.detailInsights.innerHTML = '<p class="insight-empty">本次运行在产出原子洞察前失败，原因见下方错误信息。</p>';
    } else if (gateFailed) {
      ui.detailInsights.innerHTML = '<p class="insight-empty">本次运行没有产出原子洞察；门禁失败原因见下方阶段结果。</p>';
    } else {
      ui.detailInsights.innerHTML = '<p class="insight-empty">本次运行暂无原子洞察指标。</p>';
    }

    const blocks = [];
    if (summaryErr) blocks.push('<p class="stage-error" role="alert">运行失败：' + esc(summaryErr) + '</p>');
    if (!summaryErr && gateFailed) {
      const parts = [];
      if (gateFailedStages.length) {
        parts.push(gateFailedStages.map((stage) => stage.stage_name || ("阶段 " + (stage.seq_no === undefined ? "?" : stage.seq_no))).join("、") + " 未通过门禁");
      } else {
        parts.push("总门禁判定为 FAIL");
      }
      const totalReq = Number(summary.total_requests);
      const okReq = Number(summary.ok_count);
      const errReq = Number(summary.error_count);
      if (Number.isFinite(totalReq) && totalReq > 0) parts.push("成功请求 " + (Number.isFinite(okReq) ? okReq : 0) + "/" + totalReq);
      if (Number.isFinite(errReq) && errReq > 0) parts.push("失败请求 " + errReq);
      blocks.push('<p class="stage-error" role="alert">门禁未通过：' + esc(parts.join("，")) + '。请查看下方阶段指标定位原因，再调整场景或推理端点后重新生成草稿。</p>');
    }
    if (stages.length) {
      for (const stage of stages) blocks.push(renderStageCard(stage, summary));
      if (summaryErr) blocks.push('<p class="empty-note">运行在产出完整阶段前失败；已返回的阶段结果见上方。</p>');
    } else if (!latestRun) {
      const names = planStages.map((s) => s.stage_name || "未命名阶段").join(" → ");
      const detail = planStages.length
        ? '计划包含 ' + planStages.length + ' 个阶段：' + names + '。'
        : "计划阶段尚不可见。";
      blocks.push('<p class="empty-note">该实验尚未运行。' + esc(detail) + '确认启动后，这里会按阶段呈现指标与门禁。</p>');
    } else if (summaryErr) {
      blocks.push('<p class="empty-note">本次运行没有返回阶段指标；请检查上方错误信息与节点连通性。</p>');
    } else {
      blocks.push('<p class="empty-note">本次运行没有返回阶段结果。</p>');
    }
    ui.detailStages.innerHTML = blocks.join("");
  }

  function renderHealthFromState() {
    if (!state.connected) {
      setHealthIdle("未连接");
      return;
    }
    const h = state.health || {};
    const isOk = String(h.status || "").toLowerCase() === "ok";
    ui.healthPill.className = "status-pill " + (isOk ? "status-pill--ok" : "status-pill--fail");
    if (isOk) {
      const nodeCount = h.node_count === undefined ? state.nodes.length : h.node_count;
      ui.healthPill.textContent = "已连接 · v" + (h.version || "?") + " · " + nodeCount + " 节点";
      ui.healthPill.removeAttribute("title");
      if (ui.sidebarHealthTitle) ui.sidebarHealthTitle.textContent = "控制面已连接";
      if (ui.sidebarHealthCopy) ui.sidebarHealthCopy.textContent = "协议 " + (h.protocol_version || "?") + " · " + nodeCount + " 个节点";
      if (ui.diagnosticsStatus) ui.diagnosticsStatus.textContent = "正常";
      if (ui.diagnosticsVersion) ui.diagnosticsVersion.textContent = "v" + (h.version || "—");
      if (ui.diagnosticsProtocol) ui.diagnosticsProtocol.textContent = String(h.protocol_version || "—");
      if (ui.diagnosticsCounts) ui.diagnosticsCounts.textContent = nodeCount + " 节点 / " + state.experiments.length + " 实验";
    } else {
      ui.healthPill.textContent = "服务降级 · " + (h.status || "unknown");
      ui.healthPill.title = "控制面报告的状态不是 ok";
      if (ui.sidebarHealthTitle) ui.sidebarHealthTitle.textContent = "控制面已降级";
      if (ui.sidebarHealthCopy) ui.sidebarHealthCopy.textContent = String(h.status || "unknown");
      if (ui.diagnosticsStatus) ui.diagnosticsStatus.textContent = "降级";
    }
  }

  function setHealthIdle(text) {
    ui.healthPill.className = "status-pill status-pill--idle";
    ui.healthPill.textContent = text;
    ui.healthPill.removeAttribute("title");
    if (ui.sidebarHealthTitle) ui.sidebarHealthTitle.textContent = text === "未连接" ? "等待连接" : text;
    if (ui.sidebarHealthCopy) ui.sidebarHealthCopy.textContent = "Cluster Token";
    if (ui.diagnosticsStatus) ui.diagnosticsStatus.textContent = text;
  }

  function setHealthFailure(message) {
    ui.healthPill.className = "status-pill status-pill--fail";
    ui.healthPill.textContent = "连接异常 · " + shortError(message);
    ui.healthPill.title = message;
    if (ui.sidebarHealthTitle) ui.sidebarHealthTitle.textContent = "连接异常";
    if (ui.sidebarHealthCopy) ui.sidebarHealthCopy.textContent = shortError(message);
    if (ui.diagnosticsStatus) ui.diagnosticsStatus.textContent = "连接异常";
  }

  function setFeedback(node, message, tone) {
    if (!node) return;
    node.classList.remove("is-error", "is-ok");
    if (tone === "error") node.classList.add("is-error");
    if (tone === "ok") node.classList.add("is-ok");
    node.textContent = message || "";
  }

  function showToast(message, tone) {
    if (!ui.toastRegion) return;
    while (ui.toastRegion.children.length >= 3) ui.toastRegion.firstElementChild.remove();
    const toast = document.createElement("div");
    toast.className = "toast" + (tone === "error" ? " toast--error" : (tone === "ok" ? " toast--ok" : ""));
    toast.textContent = message;
    ui.toastRegion.appendChild(toast);
    window.setTimeout(() => { toast.remove(); }, 5200);
  }

  function scrollToElement(node) {
    if (!node) return;
    const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    node.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
  }

  function logEventData(raw) {
    eventCount += 1;
    const text = String(raw === undefined || raw === null ? "" : raw);
    ui.eventsLog.textContent = (text + "\n" + ui.eventsLog.textContent).slice(0, MAX_EVENT_CHARS);
    setEventsCountText();
  }

  function setEventsCountText() {
    let suffix = "";
    if (eventStatus === "reconnecting") suffix = " · 重连中…";
    if (eventStatus === "open") suffix = " · 已连接";
    ui.eventsCount.textContent = eventCount + " 条" + suffix;
  }
