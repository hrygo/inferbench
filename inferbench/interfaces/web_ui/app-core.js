"use strict";
// Shared UI state, request helpers, formatters, dialog helpers and theme controller.

const TOKEN_KEY = "inferbench_cluster_token";
const TARGET_KEY = "inferbench_last_target_urls";
const THEME_KEY = "inferbench_theme";
const PAGE_SIZE = 12;

const $ = (id) => document.getElementById(id);
const ui = {};
const state = {
  connected: false,
  currentUser: "",
  currentUserId: "",
  currentRole: "",
  tokenKind: "",
  isAdmin: false,
  view: "overview",
  health: null,
  nodes: [],
  experiments: [],
  selectedExperiments: new Set(),
  filter: "all",
  nodeFilter: "all",
  query: "",
  sortBy: "created_at",
  sortDir: "desc",
  visibleLimit: PAGE_SIZE,
  selectedNode: "",
  atomCategory: "all",
  loadMode: "remote",
  engine: "auto",
  lastDraftId: null,
  activeDetailExpId: "",
  activeDetailStatus: "",
  lastUpdated: null,
  lastRefreshErrorAt: 0,
  serverBlueprint: null,
  flow: freshFlow()
};

let catalogCache = { categories: {}, recipes: [], atoms: [], control_available_engines: [], atom_engine_matrix: {} };
let eventSource = null;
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
  ["agg_output_tps", "聚合 TPS", "tps"],
  ["cache_hit_rate", "缓存命中率", "rate"],
  ["retracted_delta", "回退量", "int"],
  ["error_count", "错误请求", "int"]
];

const INSIGHT_DEFS = [
  ["cold_vs_warm_speedup", "冷热缓存加速", "x", "Warm 相对 Cold 加速比"],
  ["best_goodput_rps", "最佳有效吞吐", "rps", "达标 Goodput"],
  ["single_stream_tps_max", "单流峰值速度", "tps", "单并发生成速率"],
  ["bg_decode_itl_p95_ms", "后台解码 ITL P95", "ms", "并发干扰下字间延迟"],
  ["burst_prefill_ttft_p95_ms", "突发首字 TTFT P95", "ms", "突发请求首字延迟"],
  ["tool_call_valid_rate", "工具调用合格率", "rate", "ToolCall 解析通过率"]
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
const LOAD_MODE_LABELS = { remote: "远端控制面", local_agent: "节点本地 Agent" };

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
  } catch (err) { /* session storage blocked */ }
  if (!token) setCurrentPrincipal(null);
}

function isAdmin() {
  return Boolean(state.isAdmin);
}

function canControlExperiment(exp) {
  if (isAdmin()) return true;
  if (!exp || typeof exp !== "object") return false;
  const owner = String(exp.owner_name || "").trim();
  const me = String(state.currentUser || "").trim();
  return Boolean(owner && me && owner === me);
}

function setCurrentUser(name) {
  const value = String(name || "").trim();
  state.currentUser = value;
  const nameNode = $("sidebar-user-name");
  const avatarNode = $("sidebar-user-avatar");
  if (nameNode) {
    nameNode.textContent = value || "未命名用户";
    nameNode.title = value && Array.from(value).length > 8 ? value : "";
  }
  if (avatarNode) avatarNode.textContent = value ? Array.from(value)[0].toUpperCase() : "?";
  const box = $("sidebar-user");
  if (box) box.hidden = !value;
}

function setCurrentPrincipal(me) {
  const usersBtn = $("btn-open-users");
  const platBtn = $("btn-open-platform-upgrade");
  const roleNode = $("sidebar-user-role");
  const iconUse = $("sidebar-account-icon");
  if (!me || typeof me !== "object") {
    state.currentUserId = "";
    state.currentRole = "";
    state.tokenKind = "";
    state.isAdmin = false;
    setCurrentUser("");
    if (roleNode) roleNode.textContent = "普通用户";
    if (usersBtn) {
      usersBtn.hidden = true;
      usersBtn.dataset.role = "user";
    }
    if (platBtn) platBtn.hidden = true;
    if (iconUse) iconUse.setAttribute("href", "#ic-user");
    return;
  }
  const role = String(me.role || "user").toLowerCase();
  state.currentUserId = String(me.user_id || "");
  state.currentRole = role;
  state.tokenKind = String(me.token_kind || "");
  state.isAdmin = Boolean(me.is_admin || role === "admin");
  setCurrentUser(me.name || (state.isAdmin ? "管理员" : "当前用户"));
  if (roleNode) roleNode.textContent = state.isAdmin ? "管理员" : "普通用户";
  if (iconUse) iconUse.setAttribute("href", state.isAdmin ? "#ic-users" : "#ic-key");
  if (usersBtn) {
    usersBtn.hidden = false;
    usersBtn.dataset.role = state.isAdmin ? "admin" : "user";
    usersBtn.title = state.isAdmin ? "用户管理、令牌签发与远程接入" : "查看账号信息、远程接入与 Agent Skills";
    const lbl = usersBtn.querySelector(".btn-label");
    if (lbl) lbl.textContent = state.isAdmin ? "用户与令牌管理" : "账号与远程接入";
  }
  if (platBtn) platBtn.hidden = !state.isAdmin || String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
}

function getLastTargetsText() {
  try { return window.sessionStorage.getItem(TARGET_KEY) || ""; } catch (err) { return ""; }
}

function setLastTargetsText(text) {
  try {
    if (text) window.sessionStorage.setItem(TARGET_KEY, text);
    else window.sessionStorage.removeItem(TARGET_KEY);
  } catch (err) { /* optional */ }
}

function parseTargetUrls(value) {
  return String(value || "").split(/[\s,，]+/).map((s) => s.trim()).filter(Boolean).map((s) => s.replace(/\/+$/, ""));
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
  const tokens = text.split(/[\s,，]+/).map((s) => s.trim()).filter(Boolean);
  const ports = [];
  for (const token of tokens) {
    if (!/^\d+$/.test(token)) {
      return { ports: [], error: "推理服务端口格式无效：" + token + "（请填写 1–65535 的数字，多个用逗号分隔）。" };
    }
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
  if (!raw || /^<!doctype|^<html/i.test(raw)) return "";
  try {
    const parsed = JSON.parse(raw);
    const d = parsed && parsed.detail !== undefined ? parsed.detail : (parsed && parsed.error !== undefined ? parsed.error : parsed && parsed.message);
    if (typeof d === "string") return d;
    if (Array.isArray(d)) { const ms = d.map((i) => (i && i.msg) ? String(i.msg) : String(i || "")).filter(Boolean); if (ms.length) return ms.join("；"); }
    if (d && typeof d === "object") {
      const m = (typeof errorText === "function" && errorText(d)) || String(d.message || d.error || d.code || "").trim();
      if (m) return d.hint ? (m + "（建议：" + String(d.hint) + "）") : m;
    }
    if (d !== undefined) return JSON.stringify(d);
  } catch (err) { /* plain text */ }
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
    const err = new Error("无法连接控制面，请确认服务可达或网络正常后重试。");
    err.network = true;
    err.cause = cause;
    throw err;
  }
  if (!resp.ok) {
    if (resp.status === 401 && typeof tokenOverride !== "string") {
      const hadToken = Boolean(getToken());
      setToken(""); state.connected = false; state.currentRole = "";
      if (hadToken) { try { window.dispatchEvent(new CustomEvent("inferbench:auth-expired")); } catch (err) {} }
    }
    let text = "";
    try { text = await resp.text(); } catch (err) { /* unreadable */ }
    const err = new Error(extractErrorMessage(text) || ("请求失败（HTTP " + resp.status + "）"));
    err.status = resp.status;
    throw err;
  }
  const encodedUser = resp.headers.get("X-InferBench-User");
  if (encodedUser) {
    try { setCurrentUser(decodeURIComponent(encodedUser)); } catch (err) { /* optional display metadata */ }
  }
  if (resp.status === 204) return null;
  try { return await resp.json(); } catch (err) { throw new Error("控制面返回了无法解析的响应。"); }
}

function friendlyError(err) {
  const raw = String(err && err.message ? err.message : (err || "")).trim();
  if (err && (err.network || /failed to fetch|networkerror|load failed|network request failed/i.test(raw))) {
    return "无法连接控制面，请确认服务可达或网络正常后重试。";
  }
  if (err && err.status === 401) {
    return "Token 无效或已失效，请检查个人访问 Token 后重试。";
  }
  if (err && err.status === 403) {
    return raw || "当前 Token 没有权限执行此操作。";
  }
  if (!raw) return "请求失败，请稍后重试。";
  return raw.length > 320 ? raw.slice(0, 320) + "…" : raw;
}

function shortError(message) {
  const text = String(message || "未知错误");
  return text.length > 240 ? text.slice(0, 240) + "…" : text;
}

function parseErrorEnvelope(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "object") {
    if (value.layer || value.code || value.hint || value.message) {
      return {
        layer: String(value.layer || ""),
        code: String(value.code || ""),
        message: String(value.message || value.type || JSON.stringify(value)),
        retryable: Boolean(value.retryable),
        hint: String(value.hint || "")
      };
    }
    return { layer: "", code: "", message: JSON.stringify(value), retryable: false, hint: "" };
  }
  return { layer: "", code: "", message: String(value), retryable: false, hint: "" };
}

function errorText(value) {
  const env = parseErrorEnvelope(value);
  if (!env) return "";
  return env.code ? env.code + "：" + env.message : env.message;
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
    return secs ? (mins + " 分 " + secs + " 秒") : (mins + " 分钟");
  }
  return (n / 3600).toFixed(1) + " 小时";
}

function formatSkew(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value);
  return (n > 0 ? "+" : "") + formatNumber(n, 1) + " ms";
}

function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

function vendorLabel(vendor) {
  const v = String(vendor || "").toLowerCase();
  if (v === "hygon") return "海光";
  if (v === "ascend") return "昇腾";
  if (v === "nvidia") return "英伟达";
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
  if (kind === "signed_rate") {
    const n = Number(value);
    if (Number.isFinite(n)) return (n >= 0 ? "+" : "") + (n * 100).toFixed(1) + "%";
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
  if (kind === "tps") {
    const n = Number(value);
    if (Number.isFinite(n)) return formatNumber(n, 1) + " tok/s";
  }
  if (typeof value === "object") {
    try {
      const text = JSON.stringify(value);
      return text.length > 100 ? text.slice(0, 97) + "…" : text;
    } catch (err) { return String(value); }
  }
  return formatNumber(value, 2);
}

function setFeedback(node, message, tone) {
  if (!node) return;
  node.classList.remove("is-error", "is-ok");
  if (tone === "error") node.classList.add("is-error");
  if (tone === "ok") node.classList.add("is-ok");
  node.textContent = message || "";
}

function cleanCatalogTitle(title) {
  return String(title || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(title || "");
}

function showToast(message, tone) {
  if (!ui.toastRegion) return;
  while (ui.toastRegion.children.length >= 2) ui.toastRegion.firstElementChild.remove();
  const toast = document.createElement("div");
  toast.className = "toast" + (tone === "error" ? " toast--error" : (tone === "ok" ? " toast--ok" : ""));
  toast.textContent = message;
  toast.addEventListener("click", () => toast.remove());
  ui.toastRegion.appendChild(toast);
  window.setTimeout(() => { toast.remove(); }, 3200);
}

function fallbackCopyText(text) {
  // A modal <dialog> lives in the top layer and makes everything outside it inert.
  // Mount the scratch textarea inside the open dialog; a textarea appended to
  // <body> cannot hold a selection, so execCommand("copy") returns true but copies nothing.
  const host = document.querySelector("dialog[open]") || document.body;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;padding:0;border:0;opacity:0;pointer-events:none;";
  host.appendChild(ta);
  let ok = false;
  try {
    ta.focus({ preventScroll: true });
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    ok = document.execCommand("copy") === true;
  } catch (err) {
    ok = false;
  }
  ta.remove();
  return ok;
}

function copyTextWithToast(text, label) {
  if (!text) return;
  const msg = "已复制" + (label || "内容") + "到剪贴板。";
  const fail = () => showToast("复制失败，请手动选中复制。", "error");
  const fallback = () => { if (fallbackCopyText(text)) showToast(msg, "ok"); else fail(); };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => showToast(msg, "ok")).catch(fallback);
    return;
  }
  fallback();
}

function scrollToElement(node) {
  if (!node) return;
  node.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// Native <dialog> progressive light-dismiss & smooth close fallback (Safari/Firefox)
let _supportsDisplayTransition;
function canTransitionDisplay() {
  if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
  if (!window.CSS || !window.CSS.supports || !window.CSS.supports("transition-behavior", "allow-discrete") || !document.body) {
    return false;
  }
  const probe = document.createElement("div");
  probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
  document.body.appendChild(probe);
  window.getComputedStyle(probe).display;
  probe.style.display = "none";
  _supportsDisplayTransition = window.getComputedStyle(probe).display === "block";
  probe.remove();
  return _supportsDisplayTransition;
}

function supportsTopLayerExit() {
  return Boolean(window.CSS && window.CSS.supports && window.CSS.supports("overlay", "auto") && canTransitionDisplay());
}

async function closeDialogSmooth(dialog) {
  if (!dialog || !dialog.open) return;
  if (!supportsTopLayerExit()) {
    dialog.setAttribute("data-closing", "");
    const animations = dialog.getAnimations ? dialog.getAnimations({ subtree: true }) : [];
    if (animations.length) {
      await Promise.race([
        Promise.allSettled(animations.map((a) => a.finished)),
        new Promise((r) => window.setTimeout(r, 320))
      ]);
    }
    if (!dialog.hasAttribute("data-closing")) return;
    dialog.removeAttribute("data-closing");
  }
  dialog.close();
}

function bindDialogLightDismiss(dialog, canCloseFn) {
  if (!dialog) return;
  const isOutside = (ev) => {
    const r = dialog.getBoundingClientRect();
    return ev.clientX < r.left || ev.clientX > r.right || ev.clientY < r.top || ev.clientY > r.bottom;
  };
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (ev) => {
    pressedOutside = isOutside(ev);
  });
  dialog.addEventListener("pointerup", (ev) => {
    if (!pressedOutside || !isOutside(ev)) return;
    if (typeof canCloseFn === "function" && !canCloseFn()) return;
    if (!("closedBy" in HTMLDialogElement.prototype)) void closeDialogSmooth(dialog);
  });
  dialog.addEventListener("cancel", (ev) => {
    if (typeof canCloseFn === "function" && !canCloseFn()) {
      ev.preventDefault();
      return;
    }
    if (!supportsTopLayerExit()) {
      ev.preventDefault();
      void closeDialogSmooth(dialog);
    }
  });
  dialog.querySelectorAll("[data-dialog-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (typeof canCloseFn === "function" && !canCloseFn()) return;
      void closeDialogSmooth(dialog);
    });
  });
}

function wirePasswordToggles() {
  document.querySelectorAll("[data-password-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-password-toggle");
      const input = targetId ? $(targetId) : null;
      if (!input) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.setAttribute("aria-label", show ? "隐藏密码/令牌" : "显示密码/令牌");
    });
  });
}

// Shared SVG sprite icon & icon-safe button label helpers
function iconSvg(id, extraClass) {
  const cls = "ui-icon" + (extraClass ? " " + extraClass : "");
  return '<svg class="' + cls + '" viewBox="0 0 24 24" aria-hidden="true"><use href="#' + esc(id) + '"></use></svg>';
}

function setBtnLabel(btn, text) {
  if (!btn) return;
  const lbl = btn.querySelector(".btn-label");
  if (lbl) lbl.textContent = text;
  else btn.textContent = text;
}

// 3-state theme controller synced with <meta name="color-scheme"> and cross-tab storage
const THEME_ICONS = {
  system: () => iconSvg("ic-theme-auto", "ui-icon--xs"),
  light: () => iconSvg("ic-theme-light", "ui-icon--xs"),
  dark: () => iconSvg("ic-theme-dark", "ui-icon--xs")
};
const THEME_LABELS = { system: "自动", light: "浅色", dark: "深色" };

function applyTheme(mode) {
  const m = mode === "light" || mode === "dark" ? mode : "system";
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (m === "system") {
    document.documentElement.removeAttribute("data-theme");
    if (meta) meta.setAttribute("content", "light dark");
  } else {
    document.documentElement.setAttribute("data-theme", m);
    if (meta) meta.setAttribute("content", m);
  }
  const btn = $("btn-theme-toggle");
  const icon = $("theme-toggle-icon");
  const lbl = $("theme-toggle-label");
  if (icon) icon.innerHTML = THEME_ICONS[m]();
  if (lbl) lbl.textContent = THEME_LABELS[m];
  if (btn) {
    const tip = "切换主题（当前：" + (m === "system" ? "跟随系统" : THEME_LABELS[m]) + "）";
    btn.setAttribute("aria-label", tip);
    btn.setAttribute("title", tip);
  }
}

function wireThemeToggle() {
  let saved = "system";
  try {
    const v = window.localStorage.getItem(THEME_KEY);
    if (v === "light" || v === "dark") saved = v;
  } catch (e) { /* blocked */ }
  applyTheme(saved);
  const btn = $("btn-theme-toggle");
  if (btn) {
    btn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "system";
      const next = cur === "system" ? "light" : (cur === "light" ? "dark" : "system");
      try {
        if (next === "system") window.localStorage.removeItem(THEME_KEY);
        else window.localStorage.setItem(THEME_KEY, next);
      } catch (e) { /* blocked */ }
      applyTheme(next);
    });
  }
  window.addEventListener("storage", (ev) => {
    if (ev.key === THEME_KEY) applyTheme(ev.newValue || "system");
  });
}

function setHtmlIfChanged(el, html) {
  if (!el) return false;
  const next = String(html === undefined || html === null ? "" : html);
  if (el.dataset.lastHtml === next) return false;
  el.innerHTML = next;
  el.dataset.lastHtml = next;
  return true;
}

function formatBoundedList(items, options) {
  const opts = options || {};
  const arr = (Array.isArray(items) ? items : (items === null || items === undefined || items === "" ? [] : [items]))
    .map((v) => String(v === null || v === undefined ? "" : v).trim())
    .filter(Boolean);
  const sep = opts.sep !== undefined ? String(opts.sep) : ", ";
  const empty = opts.empty !== undefined ? String(opts.empty) : "—";
  const maxVisible = Math.max(1, Number(opts.maxVisible || 3));
  if (!arr.length) return { text: empty, fullText: empty, total: 0, overflowCount: 0 };
  const fullText = arr.join(sep);
  if (arr.length <= maxVisible) return { text: fullText, fullText, total: arr.length, overflowCount: 0 };
  const overflowCount = arr.length - maxVisible;
  const text = arr.slice(0, maxVisible).join(sep) + " +" + overflowCount;
  return { text, fullText, total: arr.length, overflowCount };
}

function renderArrayChips(items, options) {
  const opts = options || {};
  const raw = Array.isArray(items) ? items : (items === null || items === undefined ? [] : [items]);
  const list = raw.filter((v) => v !== null && v !== undefined && v !== "");
  const emptyHtml = opts.emptyHtml !== undefined ? String(opts.emptyHtml) : "";
  if (!list.length) return emptyHtml;
  const maxVisible = Math.max(1, Number(opts.maxVisible || 4));
  const chipClass = String(opts.chipClass || "meta-chip");
  const wrapClass = String(opts.wrapClass || "card-chip-list");
  const expandable = opts.expandable !== false;
  const renderItem = typeof opts.renderItem === "function" ? opts.renderItem : null;

  const toChipHtml = (item, idx) => {
    if (renderItem) {
      const rendered = renderItem(item, idx);
      if (typeof rendered === "string") return rendered;
      if (rendered && typeof rendered === "object") {
        const txt = String(rendered.text !== undefined ? rendered.text : "");
        const ttl = String(rendered.title !== undefined ? rendered.title : txt);
        const cls = rendered.cls ? (chipClass + " " + rendered.cls) : chipClass;
        return '<span class="' + esc(cls) + '" title="' + esc(ttl) + '">' + esc(txt) + '</span>';
      }
    }
    const txt = String(item);
    return '<span class="' + esc(chipClass) + '" title="' + esc(txt) + '">' + esc(txt) + '</span>';
  };

  const toLabel = (item, idx) => {
    if (typeof opts.itemLabel === "function") return String(opts.itemLabel(item, idx) || "");
    if (renderItem) {
      const r = renderItem(item, idx);
      if (r && typeof r === "object") return String(r.title || r.text || "");
    }
    return String(item);
  };

  const visibleHtml = list.slice(0, maxVisible).map((it, idx) => toChipHtml(it, idx)).join("");
  if (list.length <= maxVisible) {
    return '<div class="' + esc(wrapClass) + '">' + visibleHtml + '</div>';
  }
  const rest = list.slice(maxVisible);
  const moreLabel = "+" + rest.length;
  const restTitle = "另有 " + rest.length + " 项：" + rest.map((it, idx) => toLabel(it, maxVisible + idx)).filter(Boolean).join("、");
  if (!expandable) {
    return '<div class="' + esc(wrapClass) + '">' + visibleHtml +
      '<span class="card-array-more card-array-more--static" title="' + esc(restTitle) + '">' + esc(moreLabel) + '</span></div>';
  }
  const hiddenHtml = rest.map((it, idx) => toChipHtml(it, maxVisible + idx)).join("");
  return '<div class="' + esc(wrapClass) + '" data-array-wrap="1">' +
    visibleHtml +
    '<span class="card-chip-extra" data-array-extra="1" hidden>' + hiddenHtml + '</span>' +
    '<button class="card-array-more" type="button" data-array-toggle="1" data-more-label="' + esc(moreLabel) + '" aria-expanded="false" title="' + esc(restTitle) + '">' + esc(moreLabel) + '</button>' +
  '</div>';
}

