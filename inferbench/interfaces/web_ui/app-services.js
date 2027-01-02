"use strict";
// Logical InferenceService view: cards, topology sync, registration modal & compose handoff.

const SVC_STATE = {
  items: [],
  filter: "all",
  loading: false,
  error: "",
  editingId: "",
  deletingId: "",
};

const SVC_KIND_LABELS = {
  direct: "单机直连",
  router: "路由/分布式",
  gateway: "外部网关",
};

const SVC_POLICY_LABELS = {
  exclusive_nodes: "整机独占",
  device_scoped: "按卡隔离",
  shared_readonly: "共享只读",
};

const SVC_SOURCE_LABELS = {
  discovered: "自动发现",
  composite: "人工登记",
  external_gateway: "外部网关",
};

const SVC_STATUS_LABELS = {
  active: "运行中",
  healthy: "运行中",
  online: "在线",
  stale: "已过期",
  degraded: "降级",
  archived: "已归档",
  offline: "离线",
  unhealthy: "异常",
  unknown: "待探测",
};

const SVC_ATTR_SRC_LABELS = {
  smi: "SMI",
  device_mount: "挂载",
  env: "环境变量",
  k8s_limit_count: "K8s配额",
  inferred: "推断",
};

function _svcEl(id) {
  return document.getElementById(id);
}

function _svcPolicyLabel(policy) {
  const key = String(policy || "exclusive_nodes").trim();
  return SVC_POLICY_LABELS[key] || key;
}

function _svcTopologyLabel(svc) {
  const kind = String(svc.target_kind || "direct");
  const members = Array.isArray(svc.members) ? svc.members : [];
  const arch = String(svc.architecture || "");
  if (kind === "gateway") return "外部网关";
  if (arch === "pd_dp_disaggregated") return "PD+DP分离";
  if (arch === "pd_disaggregated") return "PD分离";
  if (members.length > 1) return "多机分布式";
  const m0 = members[0] || {};
  const devs = Array.isArray(m0.physical_device_indices) ? m0.physical_device_indices : [];
  const tp = Number(devs.length || (svc.dp_size > 1 ? devs.length : 0));
  if (tp > 0) return "单机" + tp + "卡";
  return SVC_KIND_LABELS[kind] || kind;
}

function _svcDeviceAttributionHtml(svc) {
  const members = Array.isArray(svc.members) ? svc.members : [];
  const fmtMember = (m) => {
    const nid = String(m.node_id || "—");
    const role = m.role && m.role !== "unified" ? ("/" + String(m.role)) : "";
    const devs = Array.isArray(m.physical_device_indices) ? m.physical_device_indices : [];
    const src = String(m.device_attribution_source || "").toLowerCase();
    if (devs.length > 0) {
      const srcLabel = SVC_ATTR_SRC_LABELS[src] || src || "推断";
      const bounded = typeof formatBoundedList === "function"
        ? formatBoundedList(devs, { maxVisible: 4, sep: "," })
        : { text: devs.join(","), fullText: devs.join(",") };
      return {
        text: nid + role + " · 卡[" + bounded.text + "] · " + srcLabel,
        title: nid + role + " · 卡[" + bounded.fullText + "] · " + srcLabel,
        cls: "svc-attr-chip--pinned card-chip--mono",
      };
    }
    return {
      text: nid + role + " · 整机锁",
      title: nid + role + " · 未归属卡号，默认整机锁",
      cls: "svc-attr-chip--fallback",
    };
  };
  if (typeof renderArrayChips === "function") {
    return renderArrayChips(members, {
      maxVisible: 3,
      chipClass: "svc-attr-chip",
      wrapClass: "card-chip-list card-chip-list--end",
      emptyHtml: '<span class="svc-attr-chip svc-attr-chip--muted">未绑定节点</span>',
      renderItem: fmtMember,
      itemLabel: (m) => fmtMember(m).title,
    });
  }
  if (!members.length) {
    return '<span class="svc-attr-chip svc-attr-chip--muted">未绑定节点</span>';
  }
  return members.map((m) => {
    const item = fmtMember(m);
    return '<span class="svc-attr-chip ' + item.cls + '" title="' + esc(item.title) + '">' + esc(item.text) + '</span>';
  }).join("");
}

function _svcStatusBadge(status) {
  const st = String(status || "unknown").toLowerCase();
  const label = SVC_STATUS_LABELS[st] || st;
  if (st === "healthy" || st === "online" || st === "active") {
    return '<span class="badge badge--completed" title="状态: ' + esc(st) + '">' + esc(label) + '</span>';
  }
  if (st === "stale" || st === "degraded") {
    return '<span class="badge badge--draft" title="状态: ' + esc(st) + '">' + esc(label) + '</span>';
  }
  if (st === "archived") {
    return '<span class="badge badge--neutral" title="状态: ' + esc(st) + '">' + esc(label) + '</span>';
  }
  if (st === "offline" || st === "unhealthy") {
    return '<span class="badge badge--failed" title="状态: ' + esc(st) + '">' + esc(label) + '</span>';
  }
  return '<span class="badge badge--neutral" title="状态: ' + esc(st) + '">' + esc(label) + '</span>';
}

function _isNoiseService(svc) {
  if (!svc || typeof svc !== "object") return true;
  if (String(svc.source || "") !== "discovered") return false;
  const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  if (models.length > 0) return false;
  const name = String(svc.display_name || svc.name || svc.service_id || "").toLowerCase();
  if (/^unknown[-_]?cluster\b/.test(name) || name === "unknown") return true;
  if (/^nginx[-_]?gateway[-_]?cluster\b/.test(name)) return true;
  return false;
}

function _svcVisibleItems() {
  const list = Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  return list.filter((s) => !_isNoiseService(s));
}

function _svcFilteredItems() {
  const list = _svcVisibleItems();
  if (SVC_STATE.filter === "auto") {
    return list.filter((s) => String(s.source || "") === "discovered");
  }
  if (SVC_STATE.filter === "manual") {
    return list.filter((s) => String(s.source || "") === "composite");
  }
  if (SVC_STATE.filter === "gateway") {
    return list.filter((s) => String(s.target_kind || "") === "gateway");
  }
  return list;
}

function _svcEntryUrls(svc) {
  if (Array.isArray(svc.effective_entry_urls) && svc.effective_entry_urls.length) {
    return svc.effective_entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (Array.isArray(svc.entry_urls) && svc.entry_urls.length) {
    return svc.entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (svc.entry_url) return [String(svc.entry_url)];
  const members = Array.isArray(svc.members) ? svc.members : [];
  return members.map((m) => String(m.endpoint_url || "")).filter(Boolean);
}

function getActiveComposeService() {
  const sid = String((state && state.selectedServiceId) || "").trim();
  if (!sid) return null;
  return (SVC_STATE.items || []).find((s) => String(s.service_id) === sid) || null;
}

function renderComposeServiceBanner() {
  const banner = (typeof ui !== "undefined" && ui.composeServiceBanner) || _svcEl("compose-service-banner");
  if (!banner) return;
  const sid = String((state && state.selectedServiceId) || "").trim();
  if (!sid) {
    banner.hidden = true;
    banner.innerHTML = "";
    return;
  }
  const svc = getActiveComposeService();
  const name = svc ? String(svc.display_name || svc.service_id) : sid;
  const topo = svc ? _svcTopologyLabel(svc) : "逻辑服务";
  const policy = svc ? _svcPolicyLabel(svc.isolation_policy) : _svcPolicyLabel("exclusive_nodes");
  const members = svc && Array.isArray(svc.members) ? svc.members : [];
  const memberDesc = members.length ? (members.length + " 成员节点") : "外部网关（免锁）";
  banner.hidden = false;
  banner.innerHTML =
    '<div class="compose-service-banner-main">' +
      '<span class="badge badge--running">逻辑服务模式</span>' +
      '<strong>' + esc(name) + '</strong>' +
      '<span class="meta-chip meta-chip--accent">' + esc(topo) + '</span>' +
      '<span class="meta-chip">' + esc(policy) + '</span>' +
      '<span class="meta-chip">' + esc(memberDesc) + '</span>' +
    '</div>' +
    '<button class="btn btn--ghost btn--small" type="button" id="btn-clear-compose-service">切回单节点模式</button>';
}

function renderServices() {
  const grid = _svcEl("services-grid");
  const empty = _svcEl("services-empty");
  const summary = _svcEl("services-summary");
  const navBadge = _svcEl("nav-services-badge");
  const all = _svcVisibleItems();
  const counts = {
    all: all.length,
    auto: all.filter((s) => String(s.source || "") === "discovered").length,
    manual: all.filter((s) => String(s.source || "") === "composite").length,
    gateway: all.filter((s) => String(s.target_kind || "") === "gateway").length,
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
    if (typeof renderServicesEmptyActions === "function") renderServicesEmptyActions(all.length);
    return;
  }
  empty.hidden = true;
  grid.innerHTML = filtered.map((svc) => {
    const sid = String(svc.service_id || "");
    const name = String(svc.display_name || svc.name || sid);
    const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m)).filter(Boolean) : [];
    const modelsHtml = typeof renderArrayChips === "function"
      ? renderArrayChips(models, {
          maxVisible: 2,
          chipClass: "meta-chip card-chip--mono",
          wrapClass: "card-chip-list card-chip-list--end",
          emptyHtml: '<span class="card-empty-dash">—</span>',
        })
      : esc(models.length ? models.join(", ") : "—");
    const topoLabel = _svcTopologyLabel(svc);
    const targetKind = String(svc.target_kind || "direct");
    const kindLabel = SVC_KIND_LABELS[targetKind] || targetKind;
    const showKindTag = kindLabel !== topoLabel && targetKind !== "direct";
    const srcLabel = SVC_SOURCE_LABELS[String(svc.source || "")] || String(svc.source || "—");
    const urls = _svcEntryUrls(svc);
    const urlText = urls.length ? urls.join(", ") : "";
    const urlsHtml = typeof renderArrayChips === "function"
      ? renderArrayChips(urls, {
          maxVisible: 2,
          chipClass: "meta-chip card-chip--mono card-chip--url",
          wrapClass: "card-chip-list card-chip-list--end",
          emptyHtml: '<span class="service-spec-empty">—</span>',
        })
      : esc(urlText || "—");
    const policyRaw = String(svc.isolation_policy || "exclusive_nodes");
    const policyLabel = _svcPolicyLabel(policyRaw);
    const leases = Array.isArray(svc.active_leases) ? svc.active_leases : [];
    const leaseHtml = leases.length
      ? (typeof renderArrayChips === "function"
          ? renderArrayChips(leases, {
              maxVisible: 2,
              chipClass: "svc-tag svc-tag--busy",
              wrapClass: "card-chip-list card-chip-list--inline",
              renderItem: (l) => {
                const txt = "租约 · " + String(l.owner_name || l.holder || l.run_id || "active");
                return { text: txt, title: txt };
              },
              itemLabel: (l) => String(l.owner_name || l.holder || l.run_id || "active"),
            })
          : leases.map((l) => '<span class="svc-tag svc-tag--busy" title="活跃压测租约">租约 · ' + esc(l.owner_name || l.holder || l.run_id || "active") + '</span>').join(""))
      : '<span class="svc-tag svc-tag--idle">空闲</span>';
    const adminAllowed = typeof isAdmin !== "function" || isAdmin();
    const editBtn = adminAllowed
      ? '<button class="btn btn--secondary btn--small" type="button" data-svc-edit="' + esc(sid) + '">编辑</button>'
      : "";
    const isDiscovered = String(svc.source || "") === "discovered";
    const statusLower = String(svc.status || "").toLowerCase();
    const isArchived = statusLower === "archived";
    const hv = typeof buildServiceHealthView === "function"
      ? buildServiceHealthView(svc, typeof state !== "undefined" ? state.nodes : [])
      : { cardClass: isArchived ? " is-archived" : ((statusLower === "stale" || statusLower === "offline" || statusLower === "unhealthy") ? " is-stale" : ""), alertTagHtml: "", telemetryRowHtml: "" };
    let actionBtn = "";
    if (adminAllowed) {
      if (isDiscovered && isArchived) actionBtn = '<button class="btn btn--secondary btn--small" type="button" data-svc-restore="' + esc(sid) + '">恢复</button>';
      else actionBtn = '<button class="' + (isDiscovered ? "btn btn--ghost btn--small" : "btn btn--danger-ghost btn--small") + '" type="button" data-svc-delete="' + esc(sid) + '">' + (isDiscovered ? "归档" : "移除") + '</button>';
    }
    const cardMod = hv.cardClass;
    const urlHtml = urls.length > 1
      ? urlsHtml
      : (urlText
          ? '<button class="service-copy-url" type="button" data-svc-copy-url="' + esc(urlText) + '" title="点击复制入口地址：' + esc(urlText) + '">' +
              '<span>' + esc(urlText) + '</span>' + iconSvg("ic-copy", "ui-icon--xs") +
            '</button>'
          : '<span class="service-spec-empty">—</span>');
    const modelHtml = models.length > 1
      ? modelsHtml
      : (models.length === 1
          ? '<span class="service-spec-mono" title="' + esc(models[0]) + '">' + esc(models[0]) + '</span>'
          : '<span class="service-spec-empty">—</span>');
    return '<article class="node-card service-card' + cardMod + '" role="listitem" data-service-id="' + esc(sid) + '">' +
      '<header class="service-card-head">' +
        '<div class="service-card-title">' +
          '<strong class="service-card-name" title="' + esc(name) + '">' + esc(name) + '</strong>' +
          '<div class="service-card-sub">' +
            '<button class="service-card-id" type="button" data-svc-copy-id="' + esc(sid) + '" title="点击复制服务 ID">' + esc(sid) + '</button>' +
            '<span class="service-card-dot" aria-hidden="true">·</span>' +
            '<span class="service-card-src">' + esc(srcLabel) + '</span>' +
          '</div>' +
        '</div>' +
        _svcStatusBadge(svc.status) +
      '</header>' +
      '<div class="service-card-tags">' +
        '<span class="svc-tag svc-tag--accent">' + esc(topoLabel) + '</span>' +
        (showKindTag ? '<span class="svc-tag">' + esc(kindLabel) + '</span>' : '') +
        (typeof buildServiceTopologyBadgesHtml === "function" ? buildServiceTopologyBadgesHtml(svc) : '') +
        '<span class="svc-tag" title="隔离策略: ' + esc(policyRaw) + '">' + esc(policyLabel) + '</span>' +
        (typeof buildServiceLockHtml === "function" ? buildServiceLockHtml(svc) : leaseHtml) + hv.alertTagHtml +
      '</div>' +
      '<dl class="service-card-specs">' +
        '<div class="service-spec-row"><dt>模型</dt><dd>' + modelHtml + '</dd></div>' +
        '<div class="service-spec-row"><dt>入口地址</dt><dd>' + urlHtml + '</dd></div>' +
        '<div class="service-spec-row service-spec-row--chips"><dt>物理卡归属</dt><dd class="service-attr-list">' + (typeof buildServiceMemberLinksHtml === "function" ? buildServiceMemberLinksHtml(svc) : _svcDeviceAttributionHtml(svc)) + '</dd></div>' +
        hv.telemetryRowHtml +
      '</dl>' +
      '<footer class="service-card-actions">' +
        '<button class="btn btn--primary btn--small service-cta-btn" type="button" data-svc-compose="' + esc(sid) + '">' +
          iconSvg("ic-play", "ui-icon--xs") + '<span class="btn-label">以此服务发起压测</span>' +
        '</button>' +
        '<div class="service-card-sub-actions">' +
          '<button class="btn btn--secondary btn--small" type="button" data-svc-detail="' + esc(sid) + '">详情</button>' +
          '<button class="btn btn--secondary btn--small" type="button" data-svc-study="' + esc(sid) + '">发起对照</button>' +
          editBtn +
          actionBtn +
          '<span class="svc-action-sep" aria-hidden="true"></span>' +
          '<button class="btn btn--ghost btn--small" type="button" data-svc-flush-cache="' + esc(sid) + '">清理缓存</button>' +
        '</div>' +
      '</footer>' +
    '</article>';
  }).join("");
  renderComposeServiceBanner();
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
    if (typeof studyUi !== "undefined" && studyUi.currentStudy && typeof renderStudyTracks === "function") renderStudyTracks(studyUi.currentStudy);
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
    const f = Number((res && res.filtered) || 0);
    const p = Number((res && res.purged) || 0);
    let msg = "拓扑同步完成：新增 " + c + " · 更新 " + u + " · 过期 " + s;
    if (f > 0) msg += " · 过滤 " + f;
    if (p > 0) msg += " · 清理 " + p;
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

function launchComposeFromService(serviceId, options) {
  const opts = options || {};
  const svc = (SVC_STATE.items || []).find((s) => String(s.service_id) === String(serviceId));
  if (!svc) return;
  const members = Array.isArray(svc.members) ? svc.members : [];
  const onlineIds = new Set(
    (state.nodes || [])
      .filter((n) => String(n.status || "").toLowerCase() === "online")
      .map((n) => String(n.node_id)),
  );
  const pickedMember = members.find((m) => onlineIds.has(String(m.node_id || "")));
  state.selectedServiceId = String(svc.service_id);
  if (pickedMember && typeof selectNode === "function") {
    selectNode(String(pickedMember.node_id), { stayInView: true, keepService: true });
  } else {
    state.selectedNode = "";
    if (ui.qpNode) ui.qpNode.value = "";
    if (typeof renderComposeNodeCards === "function") renderComposeNodeCards();
  }
  const urls = _svcEntryUrls(svc);
  const targetUrlStr = opts.overrideUrl ? String(opts.overrideUrl) : urls.join(", ");
  const modelStr = opts.overrideModel ? String(opts.overrideModel) : (Array.isArray(svc.models) && svc.models.length ? String(svc.models[0]) : "");
  if (ui.qpTarget && targetUrlStr) ui.qpTarget.value = targetUrlStr;
  if (ui.qpModel && modelStr) ui.qpModel.value = modelStr;
  if (ui.qpName) ui.qpName.value = String(svc.display_name || svc.service_id) + " 压测";
  renderComposeServiceBanner();
  if (typeof resetFlowForChoiceChange === "function") resetFlowForChoiceChange();
  if (typeof setView === "function") setView("compose");
  if (typeof syncJourney === "function") syncJourney();
  if (ui.composeStatus) {
    setFeedback(ui.composeStatus, "已载入逻辑服务 " + String(svc.display_name || svc.service_id) + " 的入口与模型。", "ok");
  }
  showToast("已带入服务配置", "ok");
}

function openAddServiceDialog() {
  SVC_STATE.editingId = "";
  const dlg = _svcEl("add-service-dialog");
  const title = _svcEl("add-service-title");
  const errEl = _svcEl("add-service-error");
  const statusField = _svcEl("svc-status-field");
  const kindEl = _svcEl("svc-kind-input");
  const membersEl = _svcEl("svc-members-input");
  if (title) title.textContent = "登记逻辑推理服务";
  if (statusField) statusField.hidden = true;
  if (kindEl) { kindEl.disabled = false; kindEl.value = "gateway"; }
  if (membersEl) { membersEl.disabled = false; membersEl.value = ""; }
  const modelEl = _svcEl("svc-model-input");
  if (_svcEl("svc-name-input")) _svcEl("svc-name-input").value = "";
  if (modelEl) { modelEl.value = ""; modelEl.dataset.initialModels = ""; }
  if (_svcEl("svc-entry-input")) _svcEl("svc-entry-input").value = "";
  if (_svcEl("svc-policy-input")) _svcEl("svc-policy-input").value = "exclusive_nodes";
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  if (dlg && typeof dlg.showModal === "function") dlg.showModal();
}

function openEditServiceDialog(serviceId) {
  const svc = (SVC_STATE.items || []).find((s) => String(s.service_id) === String(serviceId));
  if (!svc) return;
  SVC_STATE.editingId = String(svc.service_id);
  const dlg = _svcEl("add-service-dialog");
  const title = _svcEl("add-service-title");
  const errEl = _svcEl("add-service-error");
  const statusField = _svcEl("svc-status-field");
  const statusEl = _svcEl("svc-status-input");
  const kindEl = _svcEl("svc-kind-input");
  const membersEl = _svcEl("svc-members-input");
  const modelEl = _svcEl("svc-model-input");
  if (title) title.textContent = "编辑逻辑推理服务";
  if (statusField) statusField.hidden = false;
  if (statusEl) statusEl.value = String(svc.status || "active");
  if (_svcEl("svc-name-input")) _svcEl("svc-name-input").value = String(svc.display_name || svc.name || "");
  const initModelsStr = Array.isArray(svc.models) ? svc.models.join(", ") : "";
  if (modelEl) { modelEl.value = initModelsStr; modelEl.dataset.initialModels = initModelsStr.trim(); }
  if (_svcEl("svc-entry-input")) _svcEl("svc-entry-input").value = _svcEntryUrls(svc).join(", ");
  if (kindEl) { kindEl.disabled = false; kindEl.value = String(svc.target_kind || "gateway"); }
  if (_svcEl("svc-policy-input")) _svcEl("svc-policy-input").value = String(svc.isolation_policy || "exclusive_nodes");
  const memberIds = (Array.isArray(svc.members) ? svc.members : []).map((m) => String(m.node_id || "")).filter(Boolean);
  if (membersEl) {
    membersEl.disabled = false;
    membersEl.value = memberIds.join(",");
    membersEl.dataset.initialMembers = memberIds.join(",");
  }
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  if (dlg && typeof dlg.showModal === "function") dlg.showModal();
}

async function handleCreateServiceSubmit(ev) {
  ev.preventDefault();
  const errEl = _svcEl("add-service-error");
  const btn = _svcEl("btn-add-service-submit");
  const dlg = _svcEl("add-service-dialog");
  const name = String((_svcEl("svc-name-input") || {}).value || "").trim();
  const kind = String((_svcEl("svc-kind-input") || {}).value || "gateway").trim();
  const modelRaw = String((_svcEl("svc-model-input") || {}).value || "").trim();
  const entryRaw = String((_svcEl("svc-entry-input") || {}).value || "").trim();
  const policy = String((_svcEl("svc-policy-input") || {}).value || "exclusive_nodes").trim();
  const membersEl = _svcEl("svc-members-input");
  const membersRaw = String((membersEl || {}).value || "").trim();
  const statusVal = String((_svcEl("svc-status-input") || {}).value || "active").trim();

  if (!name) {
    if (errEl) { errEl.textContent = "请填写服务名称。"; errEl.hidden = false; }
    return;
  }
  const entryUrls = entryRaw.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  if (!entryUrls.length) {
    if (errEl) { errEl.textContent = "请至少填写一个入口 URL。"; errEl.hidden = false; }
    return;
  }
  const models = modelRaw ? modelRaw.split(",").map((s) => s.trim()).filter(Boolean) : [];
  const members = membersRaw
    ? membersRaw.split(",").map((s) => s.trim()).filter(Boolean).map((nid) => ({ node_id: nid, role: "unified" }))
    : [];

  if (SVC_STATE.editingId) {
    const existing = (SVC_STATE.items || []).find((s) => String(s.service_id) === String(SVC_STATE.editingId));
    const modelEl = _svcEl("svc-model-input");
    const initModels = modelEl ? String(modelEl.dataset.initialModels || "") : "";
    const patchPayload = {
      display_name: name,
      entry_urls: entryUrls,
      target_kind: kind,
      isolation_policy: policy,
      status: statusVal,
    };
    if (modelRaw !== initModels) {
      patchPayload.models = models;
    }
    const initMem = membersEl ? String(membersEl.dataset.initialMembers || "") : "";
    if (membersRaw !== initMem) {
      const existingQueueByNode = new Map();
      ((existing && Array.isArray(existing.members)) ? existing.members : []).forEach((m) => {
        const key = String(m.node_id || "");
        if (!existingQueueByNode.has(key)) existingQueueByNode.set(key, []);
        existingQueueByNode.get(key).push(m);
      });
      patchPayload.members = members.map((m) => {
        const q = existingQueueByNode.get(String(m.node_id || ""));
        return (q && q.length) ? q.shift() : m;
      });
    }
    if (btn) btn.disabled = true;
    try {
      await fetchJson("/v1/services/" + encodeURIComponent(SVC_STATE.editingId), {
        method: "PATCH",
        headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify(patchPayload),
      });
      SVC_STATE.editingId = "";
      if (dlg && dlg.open) dlg.close();
      showToast("已更新逻辑服务", "ok");
      await loadServices();
    } catch (err) {
      if (errEl) { errEl.textContent = friendlyError(err); errEl.hidden = false; }
    } finally {
      if (btn) btn.disabled = false;
    }
    return;
  }

  const source = kind === "gateway" ? "external_gateway" : "composite";
  if (source === "composite" && !members.length) {
    if (errEl) { errEl.textContent = "人工登记 composite 服务至少需要一个成员节点 ID。"; errEl.hidden = false; }
    return;
  }
  const payload = {
    display_name: name,
    source,
    target_kind: kind,
    entry_urls: entryUrls,
    models,
    isolation_policy: policy,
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

function openDeleteServiceDialog(serviceId) {
  const svc = (SVC_STATE.items || []).find((s) => String(s.service_id) === String(serviceId));
  if (!svc) return;
  SVC_STATE.deletingId = String(svc.service_id);
  const dlg = _svcEl("service-delete-dialog");
  const kicker = _svcEl("service-delete-kicker");
  const title = _svcEl("service-delete-title");
  const copy = _svcEl("service-delete-copy");
  const factsEl = _svcEl("service-delete-facts");
  const errEl = _svcEl("service-delete-error");
  const submitBtn = _svcEl("btn-service-delete-submit");
  const isDiscovered = String(svc.source || "") === "discovered";
  const members = Array.isArray(svc.members) ? svc.members : [];
  const leases = Array.isArray(svc.active_leases) ? svc.active_leases : [];
  if (kicker) kicker.textContent = isDiscovered ? "确认操作 · 归档自动发现服务" : "危险操作 · 移除逻辑服务";
  if (title) title.textContent = isDiscovered ? "确认归档该推理服务？" : "确认移除该推理服务？";
  if (copy) copy.textContent = isDiscovered ? "自动发现服务将标记为已归档（保留历史与覆写），后续可随时恢复。" : "手工/外部网关服务将被永久移除，此操作不可撤销。";
  if (factsEl) {
    const facts = [
      ["服务名", String(svc.display_name || svc.service_id)],
      ["服务 ID", String(svc.service_id)],
      ["来源", SVC_SOURCE_LABELS[String(svc.source || "")] || String(svc.source || "—")],
      ["成员节点", members.length ? members.map((m) => m.node_id).join(", ") : "无（外部网关）"],
      ["活跃租约", leases.length ? (leases.length + " 个活跃租约") : "空闲"],
    ];
    factsEl.innerHTML = facts.map(([k, v]) => '<dt>' + esc(k) + '</dt><dd>' + esc(v) + '</dd>').join("");
  }
  if (errEl) {
    if (leases.length > 0) {
      errEl.textContent = "当前存在活跃实验租约，无法执行归档/移除操作。";
      errEl.hidden = false;
    } else {
      errEl.hidden = true;
      errEl.textContent = "";
    }
  }
  if (submitBtn) {
    submitBtn.disabled = leases.length > 0;
    setBtnLabel(submitBtn, isDiscovered ? "确认归档" : "确认移除");
  }
  if (dlg && typeof dlg.showModal === "function") dlg.showModal();
}

async function confirmDeleteService() {
  const serviceId = SVC_STATE.deletingId;
  if (!serviceId) return;
  const dlg = _svcEl("service-delete-dialog");
  const errEl = _svcEl("service-delete-error");
  const submitBtn = _svcEl("btn-service-delete-submit");
  const feedback = _svcEl("services-feedback");
  if (submitBtn) submitBtn.disabled = true;
  try {
    const res = await fetchJson("/v1/services/" + encodeURIComponent(serviceId), {
      method: "DELETE",
      headers: { "X-Actor": "human" },
    });
    if (state.selectedServiceId === serviceId) {
      state.selectedServiceId = "";
      renderComposeServiceBanner();
    }
    SVC_STATE.deletingId = "";
    if (dlg && dlg.open) dlg.close();
    showToast((res && res.archived) ? ("已归档服务 " + serviceId) : ("已移除服务 " + serviceId), "ok");
    await loadServices();
  } catch (err) {
    const msg = friendlyError(err);
    if (errEl) { errEl.textContent = msg; errEl.hidden = false; }
    if (feedback) setFeedback(feedback, "操作失败：" + msg, "error");
    showToast("操作失败：" + msg, "error");
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

function wireServicesEvents() {
  if (typeof wireServiceDetailAndFlushDialogs === "function") wireServiceDetailAndFlushDialogs();
  const syncBtn = _svcEl("btn-sync-services");
  if (syncBtn) syncBtn.addEventListener("click", () => { void handleSyncServices(); });
  const addBtn = _svcEl("btn-open-add-service");
  if (addBtn) addBtn.addEventListener("click", openAddServiceDialog);
  const closeX = _svcEl("btn-add-service-x");
  const cancelBtn = _svcEl("btn-add-service-cancel");
  const dlg = _svcEl("add-service-dialog");
  if (closeX && dlg) closeX.addEventListener("click", () => dlg.close());
  if (cancelBtn && dlg) cancelBtn.addEventListener("click", () => dlg.close());
  if (dlg) dlg.addEventListener("close", () => { SVC_STATE.editingId = ""; });
  const delDlg = _svcEl("service-delete-dialog");
  const delCancel = _svcEl("btn-service-delete-cancel");
  const delSubmit = _svcEl("btn-service-delete-submit");
  if (delCancel && delDlg) delCancel.addEventListener("click", () => delDlg.close());
  if (delSubmit) delSubmit.addEventListener("click", () => { void confirmDeleteService(); });
  if (delDlg) delDlg.addEventListener("close", () => { SVC_STATE.deletingId = ""; });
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
      const copyUrlBtn = el.closest("[data-svc-copy-url]");
      if (copyUrlBtn) {
        const val = copyUrlBtn.getAttribute("data-svc-copy-url") || "";
        if (val && typeof copyTextWithToast === "function") copyTextWithToast(val, "入口地址");
        return;
      }
      const copyIdBtn = el.closest("[data-svc-copy-id]");
      if (copyIdBtn) {
        const val = copyIdBtn.getAttribute("data-svc-copy-id") || "";
        if (val && typeof copyTextWithToast === "function") copyTextWithToast(val, "服务 ID");
        return;
      }
      const studyBtn = el.closest("[data-svc-study]");
      if (studyBtn) {
        const sid = String(studyBtn.getAttribute("data-svc-study") || "").trim();
        if (sid && typeof navigateToCreateStudy === "function") navigateToCreateStudy({ service_id: sid });
        return;
      }
      const compBtn = el.closest("[data-svc-compose]");
      if (compBtn) {
        launchComposeFromService(compBtn.getAttribute("data-svc-compose"));
        return;
      }
      const detBtn = el.closest("[data-svc-detail]");
      if (detBtn && typeof openServiceDetailDrawer === "function") {
        openServiceDetailDrawer(detBtn.getAttribute("data-svc-detail"));
        return;
      }
      const jmpNode = el.closest("[data-svc-jump-node]");
      if (jmpNode) {
        const nid = String(jmpNode.getAttribute("data-svc-jump-node") || "");
        if (typeof setActiveHandoff === "function") setActiveHandoff("nodes", { from: "services", node_id: nid });
        if (typeof highlightNode === "function") highlightNode(nid);
        return;
      }
      const lockJmp = el.closest("[data-svc-lock-jump]");
      if (lockJmp) {
        const rid = String(lockJmp.getAttribute("data-svc-lock-jump") || "");
        const nid = String(lockJmp.getAttribute("data-svc-lock-node") || "");
        if (rid && typeof loadExperimentDetail === "function") { void loadExperimentDetail(rid); return; }
        if (nid && typeof highlightNode === "function") {
          if (typeof setActiveHandoff === "function") setActiveHandoff("nodes", { from: "services", node_id: nid });
          highlightNode(nid);
        }
        return;
      }
      const flushBtn = el.closest("[data-svc-flush-cache]");
      if (flushBtn) {
        const sid = String(flushBtn.getAttribute("data-svc-flush-cache") || "").trim();
        if (sid && typeof openServiceFlushDialog === "function") openServiceFlushDialog(sid);
        return;
      }
      const editBtn = el.closest("[data-svc-edit]");
      if (editBtn) {
        openEditServiceDialog(editBtn.getAttribute("data-svc-edit"));
        return;
      }
      const restoreBtn = el.closest("[data-svc-restore]");
      if (restoreBtn) {
        if (typeof isAdmin === "function" && !isAdmin()) return;
        const sid = String(restoreBtn.getAttribute("data-svc-restore") || "").trim();
        if (!sid) return;
        restoreBtn.disabled = true;
        fetchJson("/v1/services/" + encodeURIComponent(sid), {
          method: "PATCH",
          headers: { "Content-Type": "application/json", "X-Actor": "human" },
          body: JSON.stringify({ status: "active" }),
        })
          .then(() => loadServices())
          .then((reloaded) => {
            if (reloaded === false) showToast("已恢复逻辑服务 " + sid + "，但列表刷新失败", "error");
            else showToast("已恢复逻辑服务 " + sid, "ok");
          })
          .catch((err) => showToast("恢复失败：" + friendlyError(err), "error"))
          .finally(() => { if (restoreBtn.isConnected) restoreBtn.disabled = false; });
        return;
      }
      const delBtn = el.closest("[data-svc-delete]");
      if (delBtn) {
        openDeleteServiceDialog(delBtn.getAttribute("data-svc-delete"));
      }
    });
  }
}
