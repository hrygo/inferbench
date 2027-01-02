"use strict";
// Fleet node-card rendering, in-place patching and highlight behavior.

let expandedNodeCards = new Set();
let nodeVendorFilter = "all";

function _isNodeInAlert(node) {
  if (String((node && node.status) || "").toLowerCase() !== "online") return true;
  if (typeof ibEvaluateNodeHealth === "function") {
    const nh = ibEvaluateNodeHealth(node);
    return Boolean(nh && (nh.level === "danger" || nh.level === "warn"));
  }
  const ts = node && node.telemetry_summary;
  return Boolean(ts && (Number(ts.alert_count || 0) > 0 || ["warn", "critical", "danger"].includes(String(ts.health_level || "").toLowerCase())));
}

function setNodeVendorFilter(vendor) {
  nodeVendorFilter = String(vendor || "all").toLowerCase() || "all";
}

function applyNodesRouteParams(params) {
  const p = params && typeof params === "object" ? params : {};
  if (p.filter && ["all", "online", "alert", "offline"].includes(String(p.filter))) {
    state.nodeFilter = String(p.filter);
  }
  if (p.vendor && ["all", "hygon", "ascend", "other"].includes(String(p.vendor))) {
    nodeVendorFilter = String(p.vendor);
  }
}

function wireNodeCardFilters() {
  const bar = typeof $ === "function" ? $("node-vendor-filters") : null;
  if (!bar || (bar.dataset && bar.dataset.wired === "1")) return;
  if (bar.dataset) bar.dataset.wired = "1";
  bar.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-node-vendor]") : null;
    if (!btn) return;
    nodeVendorFilter = btn.getAttribute("data-node-vendor") || "all";
    renderFleet();
  });
}

function syncNodeCardSelectionInPlace(selectedNodeId) {
  const sel = selectedNodeId === undefined || selectedNodeId === null ? "" : String(selectedNodeId);
  if (!ui.nodesTbody) return;
  ui.nodesTbody.querySelectorAll("[data-node-card]").forEach((card) => {
    const nid = card.getAttribute("data-node-card") || "";
    const isOnline = !card.classList.contains("is-offline");
    const isSel = Boolean(sel) && nid === sel && isOnline;
    card.classList.toggle("is-selected", isSel);
    const useBtn = card.querySelector("[data-use-node]");
    if (useBtn) {
      useBtn.textContent = isSel ? "已选编排" : "用于编排";
      useBtn.classList.toggle("is-selected-btn", isSel);
    }
    // Keep cached HTML key aligned with the new state so next renderFleet() does not replaceWith()
    if (card.dataset.renderedHtml) {
      const node = state.nodes.find((n) => String(n.node_id) === nid);
      if (node) card.dataset.renderedHtml = renderNodeCard(node);
    }
  });
}

function collapseOtherNodeCards(keepNodeId) {
  const keep = keepNodeId === undefined || keepNodeId === null ? "" : String(keepNodeId);
  for (const id of Array.from(expandedNodeCards)) {
    if (String(id) !== keep) expandedNodeCards.delete(id);
  }
  if (!ui.nodesTbody) return;
  ui.nodesTbody.querySelectorAll("details[data-node-more][open]").forEach((el) => {
    const id = el.getAttribute("data-node-more") || "";
    if (id !== keep) {
      el.open = false;
      el.classList.remove("is-just-opened");
      const card = el.closest("[data-node-card]");
      if (card && card.dataset.renderedHtml) {
        const node = state.nodes.find((n) => String(n.node_id) === id);
        if (node) card.dataset.renderedHtml = renderNodeCard(node);
      }
    }
  });
}

function renderNodeCard(node) {
  const nid = String(node.node_id || "");
  const st = String(node.status || "unknown").toLowerCase();
  const isOnline = st === "online";
  const selected = String(state.selectedNode) === nid && isOnline;
  const isOpen = expandedNodeCards.has(nid);
  const caps = node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
  const endPoint = (node.host_ip || "—") + (node.agent_port !== null && node.agent_port !== undefined ? ":" + node.agent_port : "");
  const modelText = caps.card_model ? " · " + caps.card_model : "";
  const cardsText = (node.card_count !== undefined && node.card_count !== null)
    ? (Number(node.card_count) === 0 ? "0 卡（无加速卡）" : node.card_count + " 卡")
    : "—";
  const spec = vendorLabel(node.vendor) + " · " + (node.arch || "—") + modelText + " · " + cardsText;
  const skewNum = Number(node.clock_skew_ms);
  const skewCls = Number.isFinite(skewNum) ? (Math.abs(skewNum) > 100 ? "skew-bad" : (Math.abs(skewNum) > 50 ? "skew-warn" : "")) : "";
  const nh = typeof ibEvaluateNodeHealth === "function" ? ibEvaluateNodeHealth(node) : null;
  const hbTone = nh && nh.metrics ? nh.metrics.hbTone : "neutral";
  const hbCls = hbTone === "danger" ? "hb-danger" : (hbTone === "warn" ? "hb-warn" : "");
  const cardHealthCls = nh
    ? (nh.level === "danger" ? " is-health-danger" : (nh.level === "warn" ? " is-health-warn" : (nh.level === "ok" ? " is-health-ok" : "")))
    : "";

  const telSummary = node && node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
  const alertCount = telSummary ? Number(telSummary.alert_count || 0) : 0;
  const healthLvl = nh ? nh.level : (telSummary ? String(telSummary.health_level || "ok").toLowerCase() : "ok");
  const alertTip = nh && nh.reasons.length ? nh.reasons.join(" · ") : "";
  const showAlertPill = isOnline && (alertCount > 0 || healthLvl === "critical" || healthLvl === "danger" || healthLvl === "warn");
  const alertIsDanger = healthLvl === "critical" || healthLvl === "danger";
  const alertPillText = alertCount > 0 ? (alertCount + " 告警") : (alertIsDanger ? "告警" : "预警");
  const alertPill = showAlertPill
    ? '<span class="node-tel-pill ' + (alertIsDanger ? "is-danger" : "is-warn") + '" title="' + esc(alertTip || alertPillText) + '">' + esc(alertPillText) + '</span>'
    : "";
  const roles = Array.isArray(caps.roles) ? caps.roles : (Array.isArray(node.roles) ? node.roles : []);
  const isControlHost = Boolean(caps.is_control_host || node.is_control_host || roles.includes("control"));
  const rolePill = isControlHost ? '<span class="node-tel-pill">控制面节点</span>' : "";

  const chipSpecs = [];
  if (caps.hbm_per_card_gib) {
    const t = formatNumber(caps.hbm_per_card_gib, 0) + " GiB HBM";
    chipSpecs.push({ text: t, title: t, cls: "cap-chip" });
  }
  if (Array.isArray(caps.listening_ports) && caps.listening_ports.length) {
    const bp = typeof formatBoundedList === "function"
      ? formatBoundedList(caps.listening_ports, { maxVisible: 4, sep: "," })
      : { text: caps.listening_ports.join(","), fullText: caps.listening_ports.join(",") };
    chipSpecs.push({ text: "端口 " + bp.text, title: "端口 " + bp.fullText, cls: "cap-chip" });
  }
  if (Array.isArray(caps.external_runners)) {
    caps.external_runners.forEach((r) => chipSpecs.push({ text: String(r), title: String(r), cls: "cap-chip cap-chip--engine" }));
  }
  const chipsHtml = chipSpecs.length
    ? (typeof renderArrayChips === "function"
        ? renderArrayChips(chipSpecs, {
            maxVisible: 5,
            chipClass: "cap-chip",
            wrapClass: "node-caps card-chip-list",
            renderItem: (c) => '<span class="' + esc(c.cls) + '" title="' + esc(c.title) + '">' + esc(c.text) + '</span>',
            itemLabel: (c) => c.title,
          })
        : '<div class="node-caps">' + chipSpecs.map((c) => '<span class="' + esc(c.cls) + '" title="' + esc(c.title) + '">' + esc(c.text) + '</span>').join("") + '</div>')
    : "";
  const topoInfo = typeof getNodeTopologySummary === "function" ? getNodeTopologySummary(nid) : null;
  const topoText = (topoInfo && (topoInfo.container_count || topoInfo.service_count))
    ? ((topoInfo.container_count || 0) + ' 容器 · ' + (topoInfo.service_count || 0) + ' 服务')
    : "";

  const lease = node.active_lease || null;
  const leaseOwner = node.lease_holder || (lease && (lease.owner_name || lease.holder)) || "";
  const plannedBy = Array.isArray(node.planned_by) ? node.planned_by.filter(Boolean) : [];
  const plannedInfo = plannedBy.length && typeof formatBoundedList === "function"
    ? formatBoundedList(plannedBy, { maxVisible: 2, sep: "、" })
    : { text: plannedBy.join("、"), fullText: plannedBy.join("、") };
  const lockBadges = (lease ? '<span class="node-tel-pill is-running" title="实验中 · ' + esc(leaseOwner || lease.run_id || "占用") + '">实验中 · ' + esc(leaseOwner || lease.run_id || "占用") + '</span>' : "") +
    (plannedBy.length ? '<span class="node-tel-pill" title="规划中 · ' + esc(plannedInfo.fullText) + '">规划中 · ' + esc(plannedInfo.text) + '</span>' : "") +
    (topoText ? '<span class="node-tel-pill node-tel-pill--topo" title="' + esc(topoText) + '">' + esc(topoText) + '</span>' : "");
  const upgradeBadges = typeof renderUpgradeNodeBadges === "function" ? renderUpgradeNodeBadges(node) : "";

  const metaPills = [
    node.agent_version ? '<span class="node-more-pill" title="节点 Agent 版本">Agent v' + esc(node.agent_version) + '</span>' : "",
    (lease && lease.expires_at) ? '<span class="node-more-pill node-more-pill--lease" title="实验占用到期时间">至 ' + esc(formatDateTime(lease.expires_at)) + '</span>' : ""
  ].filter(Boolean).join("");

  return '<article class="node-card' + cardHealthCls + (selected ? " is-selected" : "") + (isOnline ? "" : " is-offline") + '" role="listitem" data-node-card="' + esc(nid) + '"' + (alertTip ? (' title="' + esc(alertTip) + '"') : "") + '>' +
    '<div class="node-head-block">' +
      '<div class="node-head">' +
        '<span class="node-id" title="' + esc(nid) + '">' + esc(nid) + '</span>' +
        '<span class="node-head-right">' + rolePill + alertPill + nodeBadge(st) + '</span>' +
      '</div>' +
      '<p class="node-spec" title="' + esc(spec) + '">' + esc(spec) + '</p>' +
    '</div>' +
    '<div class="node-meta-row">' +
      '<button class="node-copy-addr" type="button" data-copy-addr="' + esc(endPoint) + '" title="点击复制地址"><span>' + esc(endPoint) + '</span>' + iconSvg("ic-copy", "ui-icon--xs") + '</button>' +
      '<span class="node-meta-right">' +
        '<span class="node-meta-val ' + skewCls + '" title="相对控制面时钟偏差">时钟偏差 ' + esc(formatSkew(node.clock_skew_ms)) + '</span>' +
        '<span class="node-meta-sep" aria-hidden="true">·</span>' +
        '<span class="node-meta-val ' + hbCls + '" title="最后心跳：' + esc(formatFullTime(node.last_seen_at)) + '">' + esc(formatRelative(node.last_seen_at)) + '</span>' +
      '</span>' +
    '</div>' +
    renderNodeCompactMetrics(node) +
    (typeof renderNodeHbmHeatmapSvg === "function" ? renderNodeHbmHeatmapSvg(node, { compact: false }) : "") +
    ((lockBadges || upgradeBadges) ? '<div class="node-inline-tags">' + lockBadges + upgradeBadges + '</div>' : "") +
    '<details class="node-more" data-node-more="' + esc(nid) + '"' + (isOpen ? " open" : "") + '>' +
      '<summary class="node-more-summary">' +
        '<span class="node-more-label">' +
          '<span class="node-more-label-closed">更多详情</span>' +
          '<span class="node-more-label-open">收起详情</span>' +
        '</span>' +
        '<span class="node-more-meta">' +
          metaPills +
          '<span class="node-more-chevron-wrap" aria-hidden="true">' + iconSvg("ic-chevron-right", "ui-icon--xs node-more-chevron") + '</span>' +
        '</span>' +
      '</summary>' +
      '<div class="node-more-body">' +
        (typeof renderNodeTelemetryStrip === "function" ? renderNodeTelemetryStrip(node, { hideAlerts: true }) : "") +
        chipsHtml +
        '<div class="node-actions-secondary">' +
          '<button class="btn btn--ghost btn--small" type="button" data-preflight="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>' + iconSvg("ic-radar", "ui-icon--xs") + '<span class="btn-label">S0 预检</span></button>' +
          (typeof isAdmin === "function" && !isAdmin() ? "" :
            '<button class="btn btn--ghost btn--small" type="button" data-probe-topo="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>拓扑探测</button>' +
            '<button class="btn btn--ghost btn--small" type="button" data-deploy-node="' + esc(nid) + '">' + (isOnline ? "重装 Agent" : "推送 Agent") + '</button>' +
            '<button class="btn btn--danger-ghost btn--small" type="button" data-delete-node="' + esc(nid) + '">' + iconSvg("ic-trash", "ui-icon--xs") + '<span class="btn-label">移除</span></button>') +
        '</div>' +
      '</div>' +
    '</details>' +
    '<div class="node-actions">' +
      (typeof renderUpgradeNodeActions === "function" ? renderUpgradeNodeActions(node) : "") +
      '<button class="btn btn--secondary btn--small' + (selected ? " is-selected-btn" : "") + '" type="button" data-use-node="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>' + (selected ? "已选编排" : "用于编排") + '</button>' +
      '<button class="btn btn--ghost btn--small" type="button" data-observe-node="' + esc(nid) + '">' + iconSvg("ic-chart", "ui-icon--xs") + '<span class="btn-label">实时观测</span></button>' +
    '</div>' +
  '</article>';
}

function renderFleet() {
  if (!ui.nodesTbody || !ui.fleetSummary) return;
  wireNodeCardFilters();
  const nodes = state.nodes;
  const onlineCount = nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  const alertCount = nodes.filter(_isNodeInAlert).length;
  const offlineCount = Math.max(0, nodes.length - onlineCount);
  const totalCards = nodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
  ui.fleetSummary.textContent = nodes.length ? (onlineCount + " / " + nodes.length + " 在线 · " + totalCards + " 卡") : "尚无节点注册";

  if (ui.nodeFilters) {
    const counts = { all: nodes.length, online: onlineCount, alert: alertCount, offline: offlineCount };
    ui.nodeFilters.querySelectorAll("button[data-node-filter]").forEach((btn) => {
      const k = btn.getAttribute("data-node-filter");
      const sp = btn.querySelector("[data-node-count]");
      if (sp) sp.textContent = String(counts[k] || 0);
      btn.setAttribute("aria-pressed", k === state.nodeFilter ? "true" : "false");
    });
  }
  const vendorBar = typeof $ === "function" ? $("node-vendor-filters") : null;
  if (vendorBar) {
    const vCounts = { all: nodes.length, hygon: 0, ascend: 0, other: 0 };
    nodes.forEach((n) => {
      const v = String((n && n.vendor) || "").toLowerCase();
      if (v === "hygon") vCounts.hygon += 1;
      else if (v === "ascend") vCounts.ascend += 1;
      else vCounts.other += 1;
    });
    vendorBar.querySelectorAll("button[data-node-vendor]").forEach((btn) => {
      const k = btn.getAttribute("data-node-vendor");
      const sp = btn.querySelector("[data-node-vendor-count]");
      if (sp) sp.textContent = String(vCounts[k] || 0);
      if (k === "other") btn.hidden = vCounts.other === 0;
      btn.setAttribute("aria-pressed", k === nodeVendorFilter ? "true" : "false");
    });
  }

  const filtered = nodes.filter((n) => {
    const st = String(n.status || "").toLowerCase();
    if (state.nodeFilter === "online" && st !== "online") return false;
    if (state.nodeFilter === "offline" && st === "online") return false;
    if (state.nodeFilter === "alert" && !_isNodeInAlert(n)) return false;
    const v = String(n.vendor || "").toLowerCase();
    if (nodeVendorFilter === "hygon" && v !== "hygon") return false;
    if (nodeVendorFilter === "ascend" && v !== "ascend") return false;
    if (nodeVendorFilter === "other" && (v === "hygon" || v === "ascend")) return false;
    return true;
  });
  ui.nodeEmpty.hidden = filtered.length > 0;
  ui.nodesTbody.hidden = filtered.length === 0;
  if (!filtered.length) {
    const acts = $("node-empty-actions");
    if (acts) {
      const admin = typeof isAdmin === "function" ? isAdmin() : true;
      acts.innerHTML = nodes.length
        ? '<button class="btn btn--secondary btn--small" type="button" id="btn-reset-node-filter">查看全部节点</button>'
        : (admin
          ? '<button class="btn btn--primary btn--small" type="button" id="btn-empty-add-ssh">SSH 一键部署</button><button class="btn btn--secondary btn--small" type="button" id="btn-empty-add-bs">离线自举命令</button>'
          : '<span class="field-hint">请联系管理员部署算力节点。</span>');
      const rf = $("btn-reset-node-filter"); if (rf) rf.addEventListener("click", () => { state.nodeFilter = "all"; nodeVendorFilter = "all"; renderFleet(); });
      const es = $("btn-empty-add-ssh"); if (es) es.addEventListener("click", () => openAddNodeDialog(null, "ssh"));
      const eb = $("btn-empty-add-bs"); if (eb) eb.addEventListener("click", () => openAddNodeDialog(null, "bootstrap"));
    }
  }
  const nextIds = filtered.map((n) => String(n.node_id || ""));
  const existingCards = Array.from(ui.nodesTbody.children);
  const canPatchInPlace = existingCards.length === nextIds.length &&
    existingCards.every((el, i) => el.getAttribute("data-node-card") === nextIds[i]);

  if (!canPatchInPlace) {
    const htmlList = filtered.map(renderNodeCard);
    ui.nodesTbody.innerHTML = htmlList.join("");
    Array.from(ui.nodesTbody.children).forEach((el, i) => {
      el.dataset.renderedHtml = htmlList[i];
    });
    return;
  }

  for (let i = 0; i < filtered.length; i += 1) {
    const html = renderNodeCard(filtered[i]);
    const oldEl = existingCards[i];
    if (oldEl.dataset.renderedHtml === html) continue;
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const newEl = tpl.content.firstElementChild;
    if (newEl) {
      newEl.dataset.renderedHtml = html;
      oldEl.replaceWith(newEl);
    }
  }
}

function highlightNode(nodeId) {
  if (!nodeId) return;
  state.nodeFilter = "all";
  renderFleet();
  setView("nodes");
  window.requestAnimationFrame(() => {
    const card = ui.nodesTbody.querySelector('[data-node-card="' + CSS.escape(String(nodeId)) + '"]');
    if (!card) return;
    card.classList.add("is-highlighted");
    scrollToElement(card);
    window.setTimeout(() => card.classList.remove("is-highlighted"), 2400);
  });
}
