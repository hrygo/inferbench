"use strict";
// Pure formatting, filtering, and display-name resolution helpers for InferenceService selectors.
// Loaded before app-services.js.

const _SVC_SELECT_STATUS_RANK = {
  active: 0,
  healthy: 0,
  online: 0,
  degraded: 1,
  stale: 2,
  unknown: 3,
  offline: 4,
  unhealthy: 4,
};

function _svcHelperEscape(value) {
  if (typeof esc === "function") return esc(value);
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _svcHelperEntryUrls(svc) {
  if (typeof _svcEntryUrls === "function") return _svcEntryUrls(svc);
  if (Array.isArray(svc.effective_entry_urls) && svc.effective_entry_urls.length) {
    return svc.effective_entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (Array.isArray(svc.entry_urls) && svc.entry_urls.length) {
    return svc.entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (svc.entry_url) return [String(svc.entry_url)];
  return [];
}

function _svcHelperIsNoise(svc) {
  if (typeof _isNoiseService === "function") return _isNoiseService(svc);
  return !svc || typeof svc !== "object";
}

function getSelectableServices(services) {
  const fallback = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const list = Array.isArray(services) ? services : fallback;
  return list
    .filter((s) => {
      if (_svcHelperIsNoise(s)) return false;
      const st = String(s.status || "").toLowerCase();
      return st !== "archived" && st !== "stale";
    })
    .sort((a, b) => {
      const ra = _SVC_SELECT_STATUS_RANK[String(a.status || "active").toLowerCase()] ?? 3;
      const rb = _SVC_SELECT_STATUS_RANK[String(b.status || "active").toLowerCase()] ?? 3;
      if (ra !== rb) return ra - rb;
      const na = String(a.display_name || a.name || a.service_id || a.id || "");
      const nb = String(b.display_name || b.name || b.service_id || b.id || "");
      return na.localeCompare(nb);
    });
}

function _svcHelperHostPort(url) {
  return String(url || "").trim()
    .replace(/^https?:\/\//i, "")
    .replace(/\/+$/, "");
}

function _svcHelperNodesLabel(svc) {
  const nodes = Array.isArray(svc.member_node_ids) && svc.member_node_ids.length
    ? svc.member_node_ids.map((n) => String(n || "").trim()).filter(Boolean)
    : Array.from(new Set(
        (Array.isArray(svc.members) ? svc.members : [])
          .map((m) => String((m && m.node_id) || "").trim())
          .filter(Boolean)
      ));
  if (!nodes.length) return "";
  if (nodes.length === 1) return nodes[0];
  return nodes.slice(0, 2).join(",") + (nodes.length > 2 ? (" 等" + nodes.length + "节点") : "");
}

function _svcOptionBaseLabel(svc) {
  const sid = String(svc.service_id || svc.id || "").trim();
  const name = String(svc.display_name || svc.name || "").trim() || sid;
  const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  const title = models.length
    ? (models[0] + (models.length > 1 ? (" +" + (models.length - 1)) : ""))
    : name;
  const urls = _svcHelperEntryUrls(svc);
  const primary = _svcHelperHostPort(urls[0]);
  let label;
  if (primary) {
    label = title + " · " + primary + (urls.length > 1 ? (" (+" + (urls.length - 1) + ")") : "");
  } else {
    const nodesLabel = _svcHelperNodesLabel(svc);
    label = nodesLabel ? (title + " · " + nodesLabel) : title;
  }
  const st = String(svc.status || "active").toLowerCase();
  if (st && st !== "active" && st !== "healthy" && st !== "online") {
    const stLabel = (typeof SVC_STATUS_LABELS !== "undefined" && SVC_STATUS_LABELS[st]) || st;
    label += " [" + stLabel + "]";
  }
  return label;
}

function buildServiceSelectOptionsHtml(services, emptyLabel) {
  const items = getSelectableServices(services);
  const labels = items.map((s) => _svcOptionBaseLabel(s));
  const counts = {};
  labels.forEach((lbl) => { counts[lbl] = (counts[lbl] || 0) + 1; });
  return '<option value="">' + _svcHelperEscape(emptyLabel || "不限定 / 按臂指定") + '</option>' + items.map((s, idx) => {
    const sid = String(s.service_id || s.id || "").trim();
    const lbl = counts[labels[idx]] > 1 ? (labels[idx] + " (" + sid + ")") : labels[idx];
    return '<option value="' + _svcHelperEscape(sid) + '">' + _svcHelperEscape(lbl) + '</option>';
  }).join("");
}

function resolveServiceDisplayName(serviceId, services) {
  const sid = String(serviceId || "").trim();
  if (!sid) return "";
  const extra = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const pool = (Array.isArray(services) ? services : []).concat(extra);
  const hit = pool.find((s) => s && String(s.service_id || s.id || "") === sid);
  return hit ? String(hit.display_name || hit.name || sid) : sid;
}

function buildServiceHealthView(svc, nodesList) {
  const st = String((svc && svc.status) || "unknown").toLowerCase();
  if (st === "archived") {
    return { level: "archived", cardClass: " is-archived", alertTagHtml: "", telemetryRowHtml: "", reasons: [] };
  }
  const ev = typeof ibEvaluateServiceHealth === "function"
    ? ibEvaluateServiceHealth(svc, nodesList)
    : (() => {
        if (st === "offline" || st === "unhealthy" || st === "failed" || st === "error") {
          return { level: "danger", reasons: ["服务异常"], summary: {} };
        }
        if (st === "stale" || st === "degraded") {
          return { level: "warn", reasons: [st === "stale" ? "拓扑已过期" : "服务降级"], summary: {} };
        }
        if (st === "active" || st === "healthy" || st === "online") {
          return { level: "ok", reasons: [], summary: {} };
        }
        return { level: "neutral", reasons: [], summary: {} };
      })();
  const isStale = st === "stale" || st === "offline" || st === "unhealthy";
  let cardClass = "";
  if (ev.level === "danger") cardClass = " is-health-danger";
  else if (ev.level === "warn") cardClass = isStale ? " is-stale is-health-warn" : " is-health-warn";
  else if (ev.level === "ok") cardClass = " is-health-ok";
  else if (isStale) cardClass = " is-stale";

  let alertTagHtml = "";
  if (ev.level === "danger" || ev.level === "warn") {
    const label = ev.reasons.length ? ev.reasons[0] : (ev.level === "danger" ? "节点告警" : "阈值预警");
    const tip = ev.reasons.join(" · ") || label;
    const shortLbl = label.length > 18 ? (label.slice(0, 17) + "…") : label;
    const cls = ev.level === "danger" ? "svc-tag svc-tag--danger" : "svc-tag svc-tag--warn";
    alertTagHtml = '<span class="' + cls + '" title="' + _svcHelperEscape(tip) + '">' + _svcHelperEscape(shortLbl) + '</span>';
  }

  const sum = ev.summary || {};
  const chips = [];
  const mkChip = (label, tone, tip) => {
    const tc = tone === "danger" ? " is-danger" : (tone === "warn" ? " is-warn" : (tone === "ok" ? " is-ok" : ""));
    return '<span class="svc-metric-chip' + tc + '" title="' + _svcHelperEscape(tip) + '">' + _svcHelperEscape(label) + '</span>';
  };
  if (sum.hbmPeak !== null && sum.hbmPeak !== undefined && Number.isFinite(Number(sum.hbmPeak))) {
    chips.push(mkChip("HBM " + Number(sum.hbmPeak).toFixed(0) + "%", sum.hbmTone, "成员节点 HBM 峰值（≥85% 预警 / ≥92% 告警）"));
  }
  if (sum.tempMax !== null && sum.tempMax !== undefined && Number.isFinite(Number(sum.tempMax))) {
    chips.push(mkChip(Math.round(Number(sum.tempMax)) + "°C", sum.tempTone, "成员节点最高温度（≥80°C 预警 / ≥88°C 告警）"));
  }
  if (sum.kvMax !== null && sum.kvMax !== undefined && Number.isFinite(Number(sum.kvMax))) {
    chips.push(mkChip("KV " + Math.round(Number(sum.kvMax)) + "%", sum.kvTone, "成员节点 KV Cache 峰值（≥80% 预警 / ≥92%+排队 告警）"));
  }
  const telemetryRowHtml = chips.length
    ? '<div class="service-spec-row service-spec-row--chips"><dt>节点健康</dt><dd class="svc-health-metrics">' + chips.join("") + '</dd></div>'
    : "";

  return { level: ev.level, cardClass, alertTagHtml, telemetryRowHtml, reasons: ev.reasons };
}

function buildServiceTopologyBadgesHtml(svc) {
  if (!svc || typeof svc !== "object") return "";
  const badges = [];
  const snap = svc.discovered_snapshot && typeof svc.discovered_snapshot === "object" ? svc.discovered_snapshot : {};
  const members = Array.isArray(svc.members) ? svc.members : [];
  const roles = new Set();
  members.forEach((m) => { if (m && m.role) roles.add(String(m.role).toLowerCase()); });
  if (roles.has("prefill")) badges.push('<span class="svc-tag svc-role-badge is-prefill">Prefill</span>');
  if (roles.has("decode")) badges.push('<span class="svc-tag svc-role-badge is-decode">Decode</span>');
  if (roles.has("router")) badges.push('<span class="svc-tag svc-role-badge is-router">Router</span>');
  if (!roles.size && String(svc.target_kind || "") !== "gateway") {
    badges.push('<span class="svc-tag svc-role-badge is-standalone">Standalone</span>');
  }
  const par = svc.parallelism || snap.parallelism || (members[0] && members[0].parallelism) || null;
  if (par && typeof par === "object") {
    const bits = [];
    if (Number(par.tp_size) > 1) bits.push("TP" + par.tp_size);
    if (Number(par.pp_size) > 1) bits.push("PP" + par.pp_size);
    if (Number(par.dp_size) > 1) bits.push("DP" + par.dp_size);
    if (Number(par.ep_size) > 1) bits.push("EP" + par.ep_size);
    if (bits.length) badges.push('<span class="svc-tag svc-par-badge">' + _svcHelperEscape(bits.join("·")) + '</span>');
  }
  return badges.join("");
}

function buildServiceLockHtml(svc) {
  if (!svc || typeof svc !== "object") return '<span class="svc-tag svc-tag--idle">空闲</span>';
  const lockState = String(svc.lock_state || "").toLowerCase();
  const lockHolder = String(svc.lock_holder || "").trim();
  const leases = Array.isArray(svc.active_leases) ? svc.active_leases : [];
  if (lockState === "exclusive" || lockState === "scoped" || leases.length > 0) {
    const firstLease = leases[0] || {};
    const holder = lockHolder || String(firstLease.owner_name || firstLease.holder || firstLease.run_id || "active");
    const runId = String(firstLease.experiment_id || firstLease.run_id || "");
    const firstNode = Array.isArray(svc.members) && svc.members[0] ? String(svc.members[0].node_id || "") : "";
    const modeLabel = lockState === "scoped" ? "分卡锁" : "整机锁";
    return '<button type="button" class="svc-tag svc-tag--busy svc-lock-chip" data-svc-lock-jump="' + _svcHelperEscape(runId) + '" data-svc-lock-node="' + _svcHelperEscape(firstNode) + '" title="点击定位持锁实验或宿主机">' +
      _svcHelperEscape(modeLabel + " · " + holder) +
    '</button>';
  }
  return '<span class="svc-tag svc-tag--idle">空闲 · 无锁</span>';
}

function buildServiceMemberLinksHtml(svc) {
  const members = Array.isArray(svc && svc.members) ? svc.members : [];
  if (!members.length) {
    return '<span class="svc-attr-chip svc-attr-chip--muted">外部网关（无物理绑定）</span>';
  }
  const seen = new Set();
  const unique = [];
  members.forEach((m) => {
    const nid = String((m && m.node_id) || "").trim();
    if (!nid) return;
    const devs = Array.isArray(m.physical_device_indices) && m.physical_device_indices.length
      ? m.physical_device_indices
      : (Array.isArray(m.allocated_devices) ? m.allocated_devices : []);
    const key = nid + ":" + devs.join(",");
    if (seen.has(key)) return;
    seen.add(key);
    unique.push({ nid, devs, role: String(m.role || "") });
  });
  return '<div class="card-chip-list card-chip-list--end">' + unique.slice(0, 4).map((m) => {
    const devTxt = m.devs.length ? (" 卡[" + m.devs.slice(0, 4).join(",") + (m.devs.length > 4 ? "+" + (m.devs.length - 4) : "") + "]") : "";
    const txt = m.nid + devTxt;
    return '<button type="button" class="svc-attr-chip svc-host-btn" data-svc-jump-node="' + _svcHelperEscape(m.nid) + '" title="跳转到算力节点 ' + _svcHelperEscape(m.nid) + '">' + _svcHelperEscape(txt) + '</button>';
  }).join("") + (unique.length > 4 ? '<span class="svc-attr-chip svc-attr-chip--muted">+' + (unique.length - 4) + '</span>' : "") + '</div>';
}

function renderServicesEmptyActions(totalCount) {
  const box = typeof $ === "function" ? $("services-empty-actions") : null;
  if (!box) return;
  const admin = typeof isAdmin === "function" ? isAdmin() : true;
  if (totalCount > 0) {
    box.innerHTML = '<button class="btn btn--secondary btn--small" type="button" id="btn-reset-svc-filter">查看全部服务</button>';
    const btn = $("btn-reset-svc-filter");
    if (btn) btn.addEventListener("click", () => {
      if (typeof SVC_STATE !== "undefined") SVC_STATE.filter = "all";
      if (typeof renderServices === "function") renderServices();
    });
    return;
  }
  box.innerHTML =
    '<button class="btn btn--primary btn--small" type="button" id="btn-empty-sync-svc">从拓扑同步</button>' +
    (admin ? '<button class="btn btn--secondary btn--small" type="button" id="btn-empty-add-svc">登记服务</button>' : '<span class="field-hint">请联系管理员手工登记外部网关服务。</span>');
  const sb = $("btn-empty-sync-svc");
  if (sb) sb.addEventListener("click", () => { if (typeof handleSyncServices === "function") void handleSyncServices(); });
  const ab = $("btn-empty-add-svc");
  if (ab) ab.addEventListener("click", () => { if (typeof openAddServiceDialog === "function") openAddServiceDialog(); });
}

let _pendingFlushServiceId = "";
let _svcDialogsWired = false;

function openServiceFlushDialog(serviceId) {
  const list = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const svc = list.find((s) => String(s.service_id) === String(serviceId));
  if (!svc) return;
  _pendingFlushServiceId = String(svc.service_id);
  const dlg = typeof $ === "function" ? $("service-flush-dialog") : null;
  if (!dlg) return;
  const loadMode = String(svc.target_kind || "") === "gateway" ? "remote" : "local_agent";
  const leases = Array.isArray(svc.active_leases) ? svc.active_leases : [];
  const facts = [
    ["服务名", String(svc.display_name || svc.service_id)],
    ["服务 ID", String(svc.service_id)],
    ["执行通道", loadMode === "remote" ? "远端控制面" : "节点本地 Agent"],
    ["锁状态", leases.length ? ("存在 " + leases.length + " 个活跃租约（可能触发 409）") : (String(svc.lock_state || "idle") === "idle" ? "空闲 · 无锁" : String(svc.lock_state))],
  ];
  const factsEl = $("service-flush-facts");
  if (factsEl) factsEl.innerHTML = facts.map(([k, v]) => "<dt>" + _svcHelperEscape(k) + "</dt><dd>" + _svcHelperEscape(v) + "</dd>").join("");
  const errEl = $("service-flush-error");
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  const submit = $("btn-service-flush-submit");
  if (submit) { submit.disabled = false; submit.textContent = "确认清理缓存"; }
  if (!dlg.open && typeof dlg.showModal === "function") dlg.showModal();
}

async function confirmFlushServiceCache() {
  const sid = _pendingFlushServiceId;
  if (!sid) return;
  const dlg = $("service-flush-dialog");
  const errEl = $("service-flush-error");
  const submit = $("btn-service-flush-submit");
  const list = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const svcObj = list.find((s) => String(s.service_id) === sid);
  const loadMode = svcObj && String(svcObj.target_kind || "") === "gateway" ? "remote" : "local_agent";
  if (submit) { submit.disabled = true; submit.textContent = "清理中…"; }
  if (errEl) errEl.hidden = true;
  try {
    const res = await fetchJson("/v1/services/" + encodeURIComponent(sid) + "/flush-cache", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify({ load_mode: loadMode, verify_metrics: true, cooldown_sec: 0 }),
    });
    if (dlg && dlg.open) dlg.close();
    _pendingFlushServiceId = "";
    const st = String((res && res.status) || "ok");
    const eps = Number((res && res.endpoint_count) || 0);
    if (typeof showToast === "function") {
      if (st === "ok") showToast("服务 " + sid + " 缓存已清空（" + eps + " 端点）", "ok");
      else if (st === "unsupported") showToast("服务 " + sid + " 引擎暂不支持在线清缓存（已降级）", "warn");
      else showToast("服务 " + sid + " 缓存清理未完全通过（status=" + st + "）", "error");
    }
  } catch (err) {
    const msg = typeof friendlyError === "function" ? friendlyError(err) : String(err && err.message || err);
    if (errEl) { errEl.textContent = msg; errEl.hidden = false; }
    if (typeof showToast === "function") showToast("清理缓存失败：" + msg, "error");
  } finally {
    if (submit) { submit.disabled = false; submit.textContent = "确认清理缓存"; }
  }
}

function openServiceDetailDrawer(serviceId) {
  const list = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const svc = list.find((s) => String(s.service_id) === String(serviceId));
  const dlg = typeof $ === "function" ? $("service-detail-dialog") : null;
  if (!svc || !dlg) return;
  const sid = String(svc.service_id || "");
  const name = String(svc.display_name || svc.name || sid);
  const titleEl = $("svc-detail-title");
  const metaEl = $("svc-detail-meta");
  const actionsEl = $("svc-detail-actions");
  const bodyEl = $("svc-detail-body");
  if (titleEl) titleEl.textContent = name;
  if (metaEl) {
    metaEl.innerHTML =
      '<span class="svc-tag svc-tag--accent">' + _svcHelperEscape(sid) + '</span>' +
      buildServiceTopologyBadgesHtml(svc) +
      buildServiceLockHtml(svc);
  }
  if (actionsEl) {
    actionsEl.innerHTML =
      '<button class="btn btn--primary btn--small" type="button" data-svc-drawer-compose="' + _svcHelperEscape(sid) + '">以此服务发起压测</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-svc-drawer-study="' + _svcHelperEscape(sid) + '">发起对照</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-svc-drawer-topo="1">定位集群拓扑</button>' +
      '<span class="svc-action-sep" aria-hidden="true"></span>' +
      '<button class="btn btn--ghost btn--small" type="button" data-svc-drawer-flush="' + _svcHelperEscape(sid) + '">清理缓存</button>';
  }
  const urls = _svcHelperEntryUrls(svc);
  const models = Array.isArray(svc.models) ? svc.models.filter(Boolean) : [];
  const members = Array.isArray(svc.members) ? svc.members : [];
  const hv = buildServiceHealthView(svc, typeof state !== "undefined" ? state.nodes : []);
  const urlRows = urls.length
    ? urls.map((u) => '<div class="svc-drawer-ep"><code>' + _svcHelperEscape(u) + '</code><button class="btn btn--ghost btn--small" type="button" data-svc-copy-url="' + _svcHelperEscape(u) + '">复制</button></div>').join("")
    : '<p class="empty-note">暂无可用入口地址</p>';
  const memberRows = members.length
    ? members.map((m) => {
        const nid = String(m.node_id || "");
        const devs = Array.isArray(m.physical_device_indices) && m.physical_device_indices.length ? m.physical_device_indices.join(", ") : "—";
        return '<div class="svc-drawer-member"><div><strong>' + _svcHelperEscape(nid) + '</strong><span>角色 ' + _svcHelperEscape(m.role || "unified") + ' · 卡 [' + _svcHelperEscape(devs) + ']</span></div><button class="btn btn--secondary btn--small" type="button" data-svc-jump-node="' + _svcHelperEscape(nid) + '">定位节点</button></div>';
      }).join("")
    : '<p class="empty-note">外部网关模式，无绑定成员节点。</p>';
  if (bodyEl) {
    bodyEl.innerHTML =
      '<section class="obs-section"><h3 class="panel-mini-title">模型与入口端点</h3><p class="field-hint">模型：' + _svcHelperEscape(models.join(", ") || "—") + '</p>' + urlRows + '</section>' +
      '<section class="obs-section"><h3 class="panel-mini-title">成员节点与物理卡归属</h3>' + memberRows + '</section>' +
      (hv.telemetryRowHtml ? '<section class="obs-section"><h3 class="panel-mini-title">成员健康快照</h3><dl class="service-card-specs">' + hv.telemetryRowHtml + '</dl></section>' : "");
  }
  if (!dlg.open && typeof dlg.showModal === "function") dlg.showModal();
}

function wireServiceDetailAndFlushDialogs() {
  if (_svcDialogsWired || typeof document === "undefined") return;
  _svcDialogsWired = true;
  const fDlg = typeof $ === "function" ? $("service-flush-dialog") : null;
  if (fDlg) {
    if (typeof bindDialogLightDismiss === "function") bindDialogLightDismiss(fDlg, () => true);
    const fCancel = $("btn-service-flush-cancel");
    if (fCancel) fCancel.addEventListener("click", () => { _pendingFlushServiceId = ""; fDlg.close(); });
    const fSubmit = $("btn-service-flush-submit");
    if (fSubmit) fSubmit.addEventListener("click", () => { void confirmFlushServiceCache(); });
  }
  const dDlg = typeof $ === "function" ? $("service-detail-dialog") : null;
  if (dDlg) {
    if (typeof bindDialogLightDismiss === "function") bindDialogLightDismiss(dDlg, () => true);
    const dClose = $("btn-close-svc-detail");
    if (dClose) dClose.addEventListener("click", () => { dDlg.close(); });
    dDlg.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const cp = el.closest("[data-svc-copy-url]");
      if (cp && typeof copyTextWithToast === "function") { copyTextWithToast(cp.getAttribute("data-svc-copy-url"), "入口地址"); return; }
      const jmp = el.closest("[data-svc-jump-node]");
      if (jmp) {
        const nid = jmp.getAttribute("data-svc-jump-node") || "";
        dDlg.close();
        if (typeof setActiveHandoff === "function") setActiveHandoff("nodes", { from: "services", node_id: nid });
        if (typeof highlightNode === "function") highlightNode(nid);
        return;
      }
      const comp = el.closest("[data-svc-drawer-compose]");
      if (comp) { dDlg.close(); if (typeof launchComposeFromService === "function") launchComposeFromService(comp.getAttribute("data-svc-drawer-compose")); return; }
      const st = el.closest("[data-svc-drawer-study]");
      if (st) { dDlg.close(); if (typeof navigateToCreateStudy === "function") navigateToCreateStudy({ service_id: st.getAttribute("data-svc-drawer-study") }); return; }
      if (el.closest("[data-svc-drawer-topo]")) { dDlg.close(); if (typeof setView === "function") setView("topology"); return; }
      const fl = el.closest("[data-svc-drawer-flush]");
      if (fl) { dDlg.close(); openServiceFlushDialog(fl.getAttribute("data-svc-drawer-flush")); }
    });
  }
}
