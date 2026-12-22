"use strict";
// Logical InferenceService view: cards, topology sync, registration modal & compose handoff.

const SVC_STATE = {
  items: [],
  filter: "all",
  loading: false,
  error: "",
};

const SVC_KIND_LABELS = {
  single_node: "单机单实例",
  multi_node: "多机分布式",
  pd_disagg: "PD分离",
  external_gateway: "外部网关",
};

const SVC_MODE_LABELS = {
  direct: "direct",
  gateway: "gateway",
  router: "router",
};

const SVC_SOURCE_LABELS = {
  auto_discovered: "自动发现",
  manual: "人工登记",
  imported: "外部导入",
};

function _svcEl(id) {
  return document.getElementById(id);
}

function _svcTopologyLabel(svc) {
  const kind = String(svc.target_kind || "single_node");
  const members = Array.isArray(svc.members) ? svc.members : [];
  if (kind === "external_gateway") return "外部网关";
  if (kind === "pd_disagg") return "PD分离";
  if (kind === "multi_node" || members.length > 1) return "多机TP";
  const m0 = members[0] || {};
  const devs = Array.isArray(m0.device_indices) ? m0.device_indices : [];
  const tp = Number((svc.parallelism && svc.parallelism.tp) || devs.length || 0);
  if (tp > 0) return "单机" + tp + "卡";
  return SVC_KIND_LABELS[kind] || kind;
}

function _svcDeviceAttributionHtml(svc) {
  const members = Array.isArray(svc.members) ? svc.members : [];
  if (!members.length) {
    return '<span class="meta-chip">未绑定节点</span>';
  }
  return members.map((m) => {
    const nid = String(m.node_id || "—");
    const role = m.role && m.role !== "unified" ? ("/" + String(m.role)) : "";
    const devs = Array.isArray(m.device_indices) ? m.device_indices : [];
    const src = String(m.device_source || m.attribution_source || "").toLowerCase();
    let devText = "未归属(整机锁)";
    if (devs.length > 0) {
      const srcLabel = src === "smi" ? "smi" : (src === "env" ? "env" : (src || "inferred"));
      devText = "卡[" + devs.join(",") + "] (" + srcLabel + ")";
    }
    return '<span class="meta-chip">' + esc(nid + role) + ' · ' + esc(devText) + '</span>';
  }).join("");
}

function _svcStatusBadge(status) {
  const st = String(status || "unknown").toLowerCase();
  if (st === "healthy" || st === "online" || st === "active") {
    return '<span class="badge badge--completed">' + esc(st) + '</span>';
  }
  if (st === "stale" || st === "degraded") {
    return '<span class="badge badge--draft">' + esc(st) + '</span>';
  }
  if (st === "archived" || st === "offline" || st === "unhealthy") {
    return '<span class="badge badge--failed">' + esc(st) + '</span>';
  }
  return '<span class="badge">' + esc(st) + '</span>';
}

function _svcFilteredItems() {
  const list = Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  if (SVC_STATE.filter === "auto") {
    return list.filter((s) => String(s.source || "") === "auto_discovered");
  }
  if (SVC_STATE.filter === "manual") {
    return list.filter((s) => String(s.source || "") === "manual" && String(s.target_kind || "") !== "external_gateway");
  }
  if (SVC_STATE.filter === "gateway") {
    return list.filter((s) => String(s.target_kind || "") === "external_gateway");
  }
  return list;
}

function _svcEntryUrls(svc) {
  if (Array.isArray(svc.entry_urls) && svc.entry_urls.length) {
    return svc.entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (svc.entry_url) return [String(svc.entry_url)];
  const members = Array.isArray(svc.members) ? svc.members : [];
  return members.map((m) => String(m.endpoint_url || "")).filter(Boolean);
}

function renderServices() {
  const grid = _svcEl("services-grid");
  const empty = _svcEl("services-empty");
  const summary = _svcEl("services-summary");
  const navBadge = _svcEl("nav-services-badge");
  const all = Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const counts = {
    all: all.length,
    auto: all.filter((s) => String(s.source || "") === "auto_discovered").length,
    manual: all.filter((s) => String(s.source || "") === "manual" && String(s.target_kind || "") !== "external_gateway").length,
    gateway: all.filter((s) => String(s.target_kind || "") === "external_gateway").length,
  };
  document.querySelectorAll("[data-svc-count]").forEach((el) => {
    const key = el.getAttribute("data-svc-count");
    if (key && Object.prototype.hasOwnProperty.call(counts, key)) {
      el.textContent = String(counts[key]);
    }
  });
  document.querySelectorAll("[data-service-filter]").forEach((btn) => {
    const active = btn.getAttribute("data-service-filter") === SVC_STATE.filter;
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });
  if (navBadge) {
    navBadge.hidden = all.length === 0;
    navBadge.textContent = String(all.length);
  }
  if (!grid || !empty) return;
  if (summary) {
    if (SVC_STATE.loading) summary.textContent = "同步服务目录中…";
    else if (SVC_STATE.error) summary.textContent = "读取失败：" + SVC_STATE.error;
    else summary.textContent = "共 " + all.length + " 个逻辑服务 · 自动发现 " + counts.auto + " · 外部网关 " + counts.gateway;
  }
  const filtered = _svcFilteredItems();
  if (!filtered.length) {
    grid.innerHTML = "";
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  grid.innerHTML = filtered.map((svc) => {
    const sid = String(svc.service_id || "");
    const name = String(svc.display_name || svc.name || sid);
    const model = String(svc.model_name || svc.model || "—");
    const topoLabel = _svcTopologyLabel(svc);
    const accessMode = SVC_MODE_LABELS[String(svc.access_mode || "direct")] || String(svc.access_mode || "direct");
    const srcLabel = SVC_SOURCE_LABELS[String(svc.source || "")] || String(svc.source || "—");
    const urls = _svcEntryUrls(svc);
    const policy = String(svc.isolation_policy || "exclusive_nodes");
    const leases = Array.isArray(svc.active_leases) ? svc.active_leases : [];
    const leaseHtml = leases.length
      ? leases.map((l) => '<span class="meta-chip meta-chip--accent">租约: ' + esc(l.owner_name || l.holder || l.run_id || "active") + '</span>').join("")
      : '<span class="meta-chip">空闲</span>';
    const isManual = String(svc.source || "") === "manual" || String(svc.target_kind || "") === "external_gateway";
    const delBtn = isManual
      ? '<button class="btn btn--ghost btn--small" type="button" data-svc-delete="' + esc(sid) + '">移除</button>'
      : "";
    return '<article class="node-card service-card" role="listitem" data-service-id="' + esc(sid) + '">' +
      '<div class="node-card-head">' +
        '<div class="node-card-title">' +
          '<strong class="node-card-id">' + esc(name) + '</strong>' +
          '<span class="node-card-meta">' + esc(sid) + ' · ' + esc(srcLabel) + '</span>' +
        '</div>' +
        _svcStatusBadge(svc.status) +
      '</div>' +
      '<div class="atom-meta-row">' +
        '<span class="meta-chip meta-chip--accent">' + esc(topoLabel) + '</span>' +
        '<span class="meta-chip">' + esc(accessMode) + '</span>' +
        '<span class="meta-chip">' + esc(policy) + '</span>' +
        leaseHtml +
      '</div>' +
      '<dl class="diagnostics-list">' +
        '<div><dt>模型</dt><dd>' + esc(model) + '</dd></div>' +
        '<div><dt>入口地址</dt><dd>' + esc(urls.length ? urls.join(", ") : "—") + '</dd></div>' +
        '<div><dt>物理卡归属</dt><dd>' + _svcDeviceAttributionHtml(svc) + '</dd></div>' +
      '</dl>' +
      '<div class="node-card-actions">' +
        '<button class="btn btn--primary btn--small" type="button" data-svc-compose="' + esc(sid) + '">' +
          iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">以此服务发起压测</span>' +
        '</button>' +
        delBtn +
      '</div>' +
    '</article>';
  }).join("");
}

async function loadServices() {
  if (!state.connected) return false;
  SVC_STATE.loading = true;
  SVC_STATE.error = "";
  renderServices();
  try {
    const res = await fetchJson("/v1/services");
    const items = res && Array.isArray(res.services) ? res.services : (Array.isArray(res) ? res : []);
    SVC_STATE.items = items;
    SVC_STATE.error = "";
    return true;
  } catch (err) {
    SVC_STATE.error = friendlyError(err);
    return false;
  } finally {
    SVC_STATE.loading = false;
    renderServices();
  }
}

async function handleSyncServices() {
  const btn = _svcEl("btn-sync-services");
  const feedback = _svcEl("services-feedback");
  if (btn) btn.disabled = true;
  try {
    const res = await fetchJson("/v1/services/sync", { method: "POST", headers: { "X-Actor": "human" } });
    const c = Number((res && res.created) || 0);
    const u = Number((res && res.updated) || 0);
    const s = Number((res && res.marked_stale) || 0);
    const msg = "拓扑同步完成：新增 " + c + " · 更新 " + u + " · 过期 " + s;
    if (feedback) setFeedback(feedback, msg, "ok");
    showToast(msg, "ok");
    await loadServices();
  } catch (err) {
    const msg = "同步失败：" + friendlyError(err);
    if (feedback) setFeedback(feedback, msg, "error");
    showToast(msg, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function launchComposeFromService(serviceId) {
  const svc = (SVC_STATE.items || []).find((s) => String(s.service_id) === String(serviceId));
  if (!svc) return;
  const members = Array.isArray(svc.members) ? svc.members : [];
  const onlineIds = new Set(
    (state.nodes || [])
      .filter((n) => String(n.status || "").toLowerCase() === "online")
      .map((n) => String(n.node_id)),
  );
  const pickedMember = members.find((m) => onlineIds.has(String(m.node_id || "")));
  if (pickedMember && typeof selectNode === "function") {
    selectNode(String(pickedMember.node_id), { stayInView: true });
  }
  const urls = _svcEntryUrls(svc);
  if (ui.qpTarget && urls.length) ui.qpTarget.value = urls.join(", ");
  if (ui.qpModel && (svc.model_name || svc.model)) ui.qpModel.value = String(svc.model_name || svc.model);
  if (ui.qpName) ui.qpName.value = String(svc.display_name || svc.service_id) + "-bench";
  state.selectedServiceId = String(svc.service_id);
  if (typeof resetFlowForChoiceChange === "function") resetFlowForChoiceChange();
  if (typeof setView === "function") setView("compose");
  if (typeof syncJourney === "function") syncJourney();
  if (ui.composeStatus) {
    setFeedback(ui.composeStatus, "已载入逻辑服务 " + String(svc.display_name || svc.service_id) + " 的入口与模型。", "ok");
  }
  showToast("已带入服务配置", "ok");
}

function openAddServiceDialog() {
  const dlg = _svcEl("add-service-dialog");
  const errEl = _svcEl("add-service-error");
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  if (dlg && typeof dlg.showModal === "function") dlg.showModal();
}

async function handleCreateServiceSubmit(ev) {
  ev.preventDefault();
  const errEl = _svcEl("add-service-error");
  const btn = _svcEl("btn-add-service-submit");
  const dlg = _svcEl("add-service-dialog");
  const name = String((_svcEl("svc-name-input") || {}).value || "").trim();
  const kind = String((_svcEl("svc-kind-input") || {}).value || "external_gateway").trim();
  const mode = String((_svcEl("svc-mode-input") || {}).value || "gateway").trim();
  const model = String((_svcEl("svc-model-input") || {}).value || "").trim();
  const entryRaw = String((_svcEl("svc-entry-input") || {}).value || "").trim();
  const policy = String((_svcEl("svc-policy-input") || {}).value || "exclusive_nodes").trim();
  const membersRaw = String((_svcEl("svc-members-input") || {}).value || "").trim();

  if (!name) {
    if (errEl) { errEl.textContent = "请填写服务名称。"; errEl.hidden = false; }
    return;
  }
  const entryUrls = entryRaw.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  if (!entryUrls.length) {
    if (errEl) { errEl.textContent = "请至少填写一个入口 URL。"; errEl.hidden = false; }
    return;
  }
  const members = membersRaw
    ? membersRaw.split(",").map((s) => s.trim()).filter(Boolean).map((nid) => ({ node_id: nid, role: "unified" }))
    : [];
  const payload = {
    display_name: name,
    target_kind: kind,
    access_mode: mode,
    model_name: model || "unknown",
    entry_urls: entryUrls,
    isolation_policy: policy,
    source: "manual",
    members,
  };
  if (btn) btn.disabled = true;
  try {
    await fetchJson("/v1/services", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload),
    });
    if (dlg && dlg.open) dlg.close();
    showToast("已登记逻辑服务", "ok");
    await loadServices();
  } catch (err) {
    if (errEl) { errEl.textContent = friendlyError(err); errEl.hidden = false; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleDeleteService(serviceId) {
  const feedback = _svcEl("services-feedback");
  try {
    await fetchJson("/v1/services/" + encodeURIComponent(serviceId), {
      method: "DELETE",
      headers: { "X-Actor": "human" },
    });
    showToast("已移除服务 " + serviceId, "ok");
    await loadServices();
  } catch (err) {
    const msg = "移除失败：" + friendlyError(err);
    if (feedback) setFeedback(feedback, msg, "error");
    showToast(msg, "error");
  }
}

function wireServicesEvents() {
  const syncBtn = _svcEl("btn-sync-services");
  if (syncBtn) syncBtn.addEventListener("click", () => { void handleSyncServices(); });
  const addBtn = _svcEl("btn-open-add-service");
  if (addBtn) addBtn.addEventListener("click", openAddServiceDialog);
  const closeX = _svcEl("btn-add-service-x");
  const cancelBtn = _svcEl("btn-add-service-cancel");
  const dlg = _svcEl("add-service-dialog");
  if (closeX && dlg) closeX.addEventListener("click", () => dlg.close());
  if (cancelBtn && dlg) cancelBtn.addEventListener("click", () => dlg.close());
  const form = _svcEl("add-service-form");
  if (form) form.addEventListener("submit", (ev) => { void handleCreateServiceSubmit(ev); });
  const filterBar = _svcEl("service-filters");
  if (filterBar) {
    filterBar.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-service-filter]") : null;
      if (!btn) return;
      SVC_STATE.filter = btn.getAttribute("data-service-filter") || "all";
      renderServices();
    });
  }
  const grid = _svcEl("services-grid");
  if (grid) {
    grid.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const compBtn = el.closest("[data-svc-compose]");
      if (compBtn) {
        launchComposeFromService(compBtn.getAttribute("data-svc-compose"));
        return;
      }
      const delBtn = el.closest("[data-svc-delete]");
      if (delBtn) {
        void handleDeleteService(delBtn.getAttribute("data-svc-delete"));
      }
    });
  }
}
