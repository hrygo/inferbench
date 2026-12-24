"use strict";
// Fleet rendering, S0 preflight, 3-mode node onboarding (SSH / Manual / Bootstrap) and removal.

const DEPLOY_PHASES = [
  ["locating_package", "定位安装包"],
  ["pushing_package", "SSH 推送"],
  ["installing_agent", "安装 Agent"],
  ["verifying_agent", "校验连通"]
];

let cachedAgentPackages = [];
let addNodeMode = "ssh";
let pkgUploadBusy = false;
let sshTestBusy = false;
let deleteNodeBusy = false;
let pendingDeleteNodeId = "";
let bsTimer = 0;
let bsKitTouched = false;
let activeEnrollCode = "";
let activeEnrollMeta = null;
let bsOnlinePollTimer = 0;
let bsBaselineNodeIds = new Set();
let activeDeployId = "";

function initAddNodeUi() {
  ui.nodeFilters = $("node-filters");
  ui.nodesTbody = $("nodes-tbody");
  ui.nodeEmpty = $("node-empty");
  ui.fleetSummary = $("fleet-summary");
  ui.nodeActionStatus = $("node-action-status");
  ui.btnOpenAddNode = $("btn-open-add-node");
  ui.addNodeDialog = $("add-node-dialog");
  ui.addNodeForm = $("add-node-form");
  ui.addNodeModeTabs = $("add-node-mode-tabs");
  ui.nodeIdInput = $("node-id-input");
  ui.nodeIpInput = $("node-ip-input");
  ui.nodePortInput = $("node-port-input");
  ui.nodeCardsInput = $("node-cards-input");
  ui.nodeVendorSeg = $("node-vendor-seg");
  ui.nodeVendorInput = $("node-vendor-input");
  ui.nodeArchSeg = $("node-arch-seg");
  ui.nodeArchInput = $("node-arch-input");
  ui.nodeHostnameInput = $("node-hostname-input");
  ui.nodeListenPortsInput = $("node-listen-ports-input");
  ui.nodeDeploySection = $("node-deploy-section");
  ui.nodeDeployToggle = $("node-deploy-toggle");
  ui.nodeDeployFields = $("node-deploy-fields");
  ui.nodeBootstrapSection = $("node-bootstrap-section");
  ui.bsControlUrl = $("bs-control-url");
  ui.bsKitTar = $("bs-kit-tar");
  ui.bsCmdPreview = $("bootstrap-cmd-preview");
  ui.bsTokenHint = $("bootstrap-token-hint");
  ui.bsDownloadFromControl = $("bs-download-from-control");
  ui.bsEnrollMulti = $("bs-enroll-multi");
  ui.btnGenEnrollCode = $("btn-gen-enroll-code");
  ui.btnRevokeEnrollCode = $("btn-revoke-enroll-code");
  ui.bsEnrollStatus = $("bs-enroll-status");
  ui.bsOutputTitle = $("bs-output-title");
  ui.bsOnlineReceipt = $("bs-online-receipt");
  ui.btnCopyBootstrap = $("btn-copy-bootstrap");
  ui.btnCancelDeploy = $("btn-cancel-deploy");
  ui.nodeControlUrlWarn = $("node-control-url-warn");
  ui.bsControlUrlWarn = $("bs-control-url-warn");
  ui.nodeAutoSelectWrap = $("node-auto-select-wrap");
  ui.nodeAutoSelect = $("node-auto-select");
  ui.nodeSshUser = $("node-ssh-user");
  ui.nodeSshPassword = $("node-ssh-password");
  ui.nodeSshPort = $("node-ssh-port");
  ui.nodeControlUrl = $("node-control-url");
  ui.nodePackageSelect = $("node-package-select");
  ui.btnUploadAgentPkg = $("btn-upload-agent-pkg");
  ui.nodePackageFile = $("node-package-file");
  ui.nodeRemoteDir = $("node-remote-dir");
  ui.btnTestSsh = $("btn-test-ssh");
  ui.sshTestStatus = $("ssh-test-status");
  ui.nodeAutoInstall = $("node-auto-install");
  ui.nodeAutoInstallHint = $("node-auto-install-hint");
  ui.nodePackageHint = $("node-package-hint");
  ui.addNodeSteps = $("add-node-steps");
  ui.addNodeProgress = $("add-node-progress");
  ui.addNodeError = $("add-node-error");
  ui.addNodeLogWrap = $("add-node-log-wrap");
  ui.addNodeLog = $("add-node-log");
  ui.btnAddNodeX = $("btn-add-node-x");
  ui.btnAddNodeCancel = $("btn-add-node-cancel");
  ui.btnAddNodeSubmit = $("btn-add-node-submit");
  ui.nodeDeleteDialog = $("node-delete-dialog");
  ui.nodeDeleteTitle = $("node-delete-title");
  ui.nodeDeleteFacts = $("node-delete-facts");
  ui.nodeDeleteError = $("node-delete-error");
  ui.btnNodeDeleteCancel = $("btn-node-delete-cancel");
  ui.btnNodeDeleteSubmit = $("btn-node-delete-submit");
}

let expandedNodeCards = new Set();

function syncNodeCardSelectionInPlace(selectedNodeId) {
  const sel = selectedNodeId === undefined || selectedNodeId === null ? "" : String(selectedNodeId);
  if (!ui.nodesTbody) return;
  ui.nodesTbody.querySelectorAll("[data-node-card]").forEach((card) => {
    const nid = card.getAttribute("data-node-card") || "";
    const isOnline = !card.classList.contains("is-offline");
    const isSel = Boolean(sel) && nid === sel && isOnline;
    card.classList.toggle("is-selected", isSel);
    const useBtn = card.querySelector("[data-use-node]");
    if (useBtn) useBtn.textContent = isSel ? "已选编排" : "用于编排";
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
  const skewCls = Number.isFinite(skewNum) ? (Math.abs(skewNum) > 200 ? "skew-bad" : (Math.abs(skewNum) > 50 ? "skew-warn" : "")) : "";

  const telSummary = node && node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
  const alertCount = telSummary ? Number(telSummary.alert_count || 0) : 0;
  const healthLvl = telSummary ? String(telSummary.health_level || "ok").toLowerCase() : "ok";
  const alertPill = (alertCount > 0 || healthLvl === "critical" || healthLvl === "warn")
    ? '<span class="node-tel-pill ' + (healthLvl === "critical" ? "is-danger" : "is-warn") + '">' + esc(alertCount || 1) + ' 告警</span>'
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

  const metaPills = [
    node.agent_version ? '<span class="node-more-pill" title="节点 Agent 版本">Agent v' + esc(node.agent_version) + '</span>' : "",
    (lease && lease.expires_at) ? '<span class="node-more-pill node-more-pill--lease" title="实验占用到期时间">至 ' + esc(formatDateTime(lease.expires_at)) + '</span>' : ""
  ].filter(Boolean).join("");

  return '<article class="node-card' + (selected ? " is-selected" : "") + (isOnline ? "" : " is-offline") + '" role="listitem" data-node-card="' + esc(nid) + '">' +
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
        '<span class="node-meta-val ' + skewCls + '" title="时钟漂移">' + esc(formatSkew(node.clock_skew_ms)) + '</span>' +
        '<span class="node-meta-sep" aria-hidden="true">·</span>' +
        '<span class="node-meta-val" title="最后心跳：' + esc(formatFullTime(node.last_seen_at)) + '">' + esc(formatRelative(node.last_seen_at)) + '</span>' +
      '</span>' +
    '</div>' +
    renderNodeCompactMetrics(node) +
    (lockBadges ? '<div class="node-inline-tags">' + lockBadges + '</div>' : "") +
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
      '<button class="btn btn--primary btn--small" type="button" data-use-node="' + esc(nid) + '"' + (isOnline ? "" : " disabled") + '>' + (selected ? "已选编排" : "用于编排") + '</button>' +
      '<button class="btn btn--secondary btn--small" type="button" data-observe-node="' + esc(nid) + '">' + iconSvg("ic-chart", "ui-icon--xs") + '<span class="btn-label">实时观测</span></button>' +
    '</div>' +
  '</article>';
}

function renderFleet() {
  if (!ui.nodesTbody || !ui.fleetSummary) return;
  const nodes = state.nodes;
  const onlineCount = nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  const offlineCount = Math.max(0, nodes.length - onlineCount);
  const totalCards = nodes.reduce((s, n) => s + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
  ui.fleetSummary.textContent = nodes.length ? (onlineCount + " / " + nodes.length + " 在线 · " + totalCards + " 卡") : "尚无节点注册";

  if (ui.nodeFilters) {
    const counts = { all: nodes.length, online: onlineCount, offline: offlineCount };
    ui.nodeFilters.querySelectorAll("button[data-node-filter]").forEach((btn) => {
      const k = btn.getAttribute("data-node-filter");
      const sp = btn.querySelector("[data-node-count]");
      if (sp) sp.textContent = String(counts[k] || 0);
      btn.setAttribute("aria-pressed", k === state.nodeFilter ? "true" : "false");
    });
  }

  const filtered = nodes.filter((n) => {
    const st = String(n.status || "").toLowerCase();
    if (state.nodeFilter === "online") return st === "online";
    if (state.nodeFilter === "offline") return st !== "online";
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
      const rf = $("btn-reset-node-filter"); if (rf) rf.addEventListener("click", () => { state.nodeFilter = "all"; renderFleet(); });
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

function syncVendorArchSegs() {
  if (ui.nodeVendorSeg) {
    ui.nodeVendorSeg.querySelectorAll('input[name="vendor_seg"]').forEach((r) => { r.checked = r.value === ui.nodeVendorInput.value; });
  }
  if (ui.nodeArchSeg) {
    ui.nodeArchSeg.querySelectorAll('input[name="arch_seg"]').forEach((r) => { r.checked = r.value === ui.nodeArchInput.value; });
  }
}

function isLoopbackControlUrl(value) {
  try {
    const host = String(new URL(String(value || "")).hostname || "").toLowerCase();
    return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]" || host === "0.0.0.0";
  } catch (err) {
    return false;
  }
}

function syncControlUrlWarnings() {
  if (ui.nodeControlUrlWarn) ui.nodeControlUrlWarn.hidden = !isLoopbackControlUrl(ui.nodeControlUrl.value);
  if (ui.bsControlUrlWarn) ui.bsControlUrlWarn.hidden = !isLoopbackControlUrl(ui.bsControlUrl.value);
}

function defaultBootstrapKitName(arch) {
  const want = String(arch || "x86_64").toLowerCase();
  const list = Array.isArray(cachedAgentPackages) ? cachedAgentPackages : [];
  const match = list.find((p) => String(p.arch || "").toLowerCase() === want && /\.tar\.gz$/i.test(String(p.filename || "")))
    || list.find((p) => String(p.arch || "").toLowerCase() === want);
  return match ? String(match.filename) : ("inferbench-installer-" + want + ".tar.gz");
}

function setAddNodeMode(mode) {
  addNodeMode = (mode === "manual" || mode === "bootstrap") ? mode : "ssh";
  ui.addNodeModeTabs.querySelectorAll("[data-node-mode]").forEach((btn) => {
    btn.setAttribute("aria-selected", btn.getAttribute("data-node-mode") === addNodeMode ? "true" : "false");
  });
  ui.nodeDeployToggle.checked = addNodeMode === "ssh";
  ui.nodeDeploySection.hidden = addNodeMode !== "ssh";
  ui.nodeBootstrapSection.hidden = addNodeMode !== "bootstrap";
  ui.nodeAutoSelectWrap.hidden = addNodeMode === "bootstrap";
  ui.addNodeForm.querySelectorAll('[data-mode-exclude="bootstrap"]').forEach((el) => { el.hidden = addNodeMode === "bootstrap"; });
  ui.btnAddNodeSubmit.hidden = addNodeMode === "bootstrap";
  if (addNodeMode === "bootstrap") {
    ui.btnAddNodeCancel.textContent = "关闭";
    scheduleBootstrapPreview();
  } else {
    ui.btnAddNodeCancel.textContent = "取消";
    syncSshInstallState();
  }
}

function syncSshInstallState() {
  if (addNodeMode === "manual") {
    if (!addNodeBusy) setBtnLabel(ui.btnAddNodeSubmit, "确认注册节点");
    return;
  }
  const user = ui.nodeSshUser.value.trim();
  const isRoot = user === "root";
  if (isRoot) {
    if (ui.nodeAutoInstall.disabled) ui.nodeAutoInstall.checked = true;
    ui.nodeAutoInstall.disabled = false;
  } else {
    ui.nodeAutoInstall.checked = false;
    ui.nodeAutoInstall.disabled = true;
  }
  ui.nodeAutoInstallHint.textContent = !user
    ? "填写 root 用户可推送后直接自动安装并验证上线；普通用户仅推送安装包并生成 sudo 安装命令。"
    : (isRoot ? "检测到 root 用户：推送完成后将直接执行 Agent 安装并自动探测节点健康状态。" : "当前用户为 " + user + "（非 root）：仅推送安装包，完成后返回 sudo 安装命令。");
  if (!addNodeBusy) {
    setBtnLabel(ui.btnAddNodeSubmit, (isRoot && ui.nodeAutoInstall.checked) ? "推送并安装 Agent" : "添加并推送安装包");
  }
}

function renderDeploySteps(activePhase) {
  if (!ui.addNodeSteps) return;
  if (!activePhase) { ui.addNodeSteps.hidden = true; return; }
  const activeIdx = DEPLOY_PHASES.findIndex(([k]) => k === activePhase);
  ui.addNodeSteps.hidden = false;
  ui.addNodeSteps.innerHTML = DEPLOY_PHASES.map(([, label], idx) => {
    const cls = activePhase === "done" || idx < activeIdx ? "is-done" : (idx === activeIdx ? "is-active" : "");
    return '<div class="deploy-step ' + cls + '">' + esc(label) + '</div>';
  }).join("");
}

function renderAgentPackageOptions(arch, selectPath) {
  const selectedArch = String(arch || "x86_64").toLowerCase();
  const sorted = cachedAgentPackages.slice().sort((a, b) => {
    const aMatch = String(a.arch || "").toLowerCase() === selectedArch ? 1 : 0;
    const bMatch = String(b.arch || "").toLowerCase() === selectedArch ? 1 : 0;
    const diff = bMatch - aMatch;
    return diff !== 0 ? diff : ((b.kind === "run" ? 1 : 0) - (a.kind === "run" ? 1 : 0));
  });
  const archMatched = sorted.filter((pkg) => String(pkg.arch || "").toLowerCase() === selectedArch);
  const otherArches = Array.from(new Set(sorted
    .map((pkg) => String(pkg.arch || "unknown").toLowerCase())
    .filter((value) => value && value !== "unknown" && value !== selectedArch)));
  let html = '<option value="">自动匹配当前架构安装包（优先 .run）</option>';
  for (const pkg of sorted) {
    const mismatch = String(pkg.arch || "").toLowerCase() !== selectedArch;
    const meta = [pkg.arch || "unknown", pkg.kind === "run" ? ".run" : ".tar.gz", formatBytes(pkg.size_bytes), mismatch ? "架构不匹配" : ""].filter(Boolean).join(" · ");
    html += '<option value="' + esc(pkg.path) + '">' + esc(pkg.filename) + '（' + esc(meta) + '）</option>';
  }
  ui.nodePackageSelect.innerHTML = html;
  if (selectPath) ui.nodePackageSelect.value = selectPath;
  if (!sorted.length) {
    ui.nodePackageHint.textContent = "控制面暂未检测到预置安装包；请点击右上角「上传安装包」上传 inferbench-installer-" + selectedArch + "-*.run。";
  } else if (!archMatched.length) {
    ui.nodePackageHint.textContent = "未检测到 " + selectedArch + " 安装包（" + (otherArches.length ? "当前仅有 " + otherArches.join(" / ") + " 安装包" : "当前仅有未标注架构的安装包") + "）；请点击右上角「上传安装包」上传 inferbench-installer-" + selectedArch + "-*.run。";
  } else {
    ui.nodePackageHint.textContent = "已在控制面检测到 " + archMatched.length + " 个 " + selectedArch + " 安装包（共 " + sorted.length + " 个），优先匹配 .run。";
  }
}

async function loadAgentPackages(selectPath) {
  try {
    const res = await fetchJson("/v1/nodes/agent-packages");
    cachedAgentPackages = Array.isArray(res && res.packages) ? res.packages : [];
  } catch (err) { cachedAgentPackages = []; }
  renderAgentPackageOptions(ui.nodeArchInput.value || "x86_64", selectPath);
  if (!bsKitTouched) {
    ui.bsKitTar.value = defaultBootstrapKitName(ui.nodeArchInput.value || "x86_64");
    if (addNodeMode === "bootstrap") scheduleBootstrapPreview();
  }
}

async function handleAgentPackageUpload(file) {
  if (!file || pkgUploadBusy || addNodeBusy) return;
  const lower = String(file.name || "").toLowerCase();
  if (!lower.endsWith(".run") && !lower.endsWith(".tar.gz")) {
    ui.addNodeError.textContent = "仅支持上传 .run 或 .tar.gz 格式安装包。";
    ui.addNodeError.hidden = false;
    return;
  }
  ui.addNodeError.hidden = true;
  pkgUploadBusy = true;
  ui.btnUploadAgentPkg.disabled = true;
  setBtnLabel(ui.btnUploadAgentPkg, "上传中…");
  ui.addNodeProgress.textContent = "正在上传 " + file.name + "（" + formatBytes(file.size) + "）…";
  ui.addNodeProgress.hidden = false;
  try {
    // Use authHeaders() so X-Cluster-Token is sent from sessionStorage
    const resp = await fetch("/v1/nodes/agent-packages/upload?filename=" + encodeURIComponent(file.name), {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/octet-stream", "X-Filename": file.name, "X-Actor": "human" }),
      body: file
    });
    if (!resp.ok) throw new Error(extractErrorMessage(await resp.text()) || ("HTTP " + resp.status));
    const uploaded = await resp.json();
    await loadAgentPackages(uploaded && uploaded.path ? uploaded.path : "");
    showToast("安装包已上传：" + (uploaded.filename || file.name), "ok");
  } catch (err) {
    ui.addNodeError.textContent = "上传安装包失败：" + friendlyError(err);
    ui.addNodeError.hidden = false;
    showToast("上传失败：" + friendlyError(err), "error");
  } finally {
    pkgUploadBusy = false;
    ui.addNodeProgress.hidden = true;
    ui.btnUploadAgentPkg.disabled = false;
    setBtnLabel(ui.btnUploadAgentPkg, "上传安装包");
    ui.nodePackageFile.value = "";
  }
}

async function handleTestSshClick() {
  if (sshTestBusy || addNodeBusy) return;
  ui.addNodeError.hidden = true;
  const hostIp = ui.nodeIpInput.value.trim();
  const sshUser = ui.nodeSshUser.value.trim();
  const sshPassword = ui.nodeSshPassword.value;
  if (!hostIp || !sshUser) {
    ui.addNodeError.textContent = "请先填写节点 IP 与 SSH 用户名后再测试连接（密码可留空使用 SSH 密钥）。";
    ui.addNodeError.hidden = false;
    return;
  }
  sshTestBusy = true;
  ui.btnTestSsh.disabled = true;
  setBtnLabel(ui.btnTestSsh, "探测中…");
  setFeedback(ui.sshTestStatus, "正在验证 SSH 凭据并探测远端架构…", null);
  try {
    const res = await fetchJson("/v1/nodes/ssh-test", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify({ ssh_host: hostIp, ssh_port: Number(ui.nodeSshPort.value || 22), ssh_user: sshUser, ssh_password: sshPassword })
    });
    if (!res || !res.ok) {
      const primary = (res && res.message) || "连接失败";
      const detail = (res && res.error) || "";
      const combined = detail && detail !== primary ? (primary + " · " + detail) : primary;
      setFeedback(ui.sshTestStatus, "SSH 探测失败：" + shortError(combined), "error");
      return;
    }
    setFeedback(ui.sshTestStatus, res.message || "SSH 连通成功。", "ok");
    if (res.arch === "x86_64" || res.arch === "aarch64") {
      ui.nodeArchInput.value = res.arch;
      addNodeArchTouched = true;
      void loadAgentPackages();
    }
    if (res.vendor && (res.vendor === "hygon" || res.vendor === "ascend" || res.vendor === "nvidia" || res.vendor === "cpu")) {
      ui.nodeVendorInput.value = res.vendor;
    }
    if (typeof res.card_count === "number" && res.card_count > 0 && ui.nodeCardsInput) {
      ui.nodeCardsInput.value = String(res.card_count);
    }
    if (res.hostname) {
      if (!ui.nodeHostnameInput.value.trim()) ui.nodeHostnameInput.value = res.hostname;
      if (!ui.nodeIdInput.value.trim()) ui.nodeIdInput.value = res.hostname;
    }
    syncVendorArchSegs();
    syncSshInstallState();
  } catch (err) {
    setFeedback(ui.sshTestStatus, "SSH 探测失败：" + friendlyError(err), "error");
  } finally {
    sshTestBusy = false;
    ui.btnTestSsh.disabled = false;
    setBtnLabel(ui.btnTestSsh, "测试 SSH 连通性");
  }
}

function stopBootstrapOnlineWatcher() {
  if (bsOnlinePollTimer) {
    window.clearInterval(bsOnlinePollTimer);
    bsOnlinePollTimer = 0;
  }
}

function startBootstrapOnlineWatcher() {
  stopBootstrapOnlineWatcher();
  bsBaselineNodeIds = new Set((state.nodes || []).map((n) => String(n.node_id || "")));
  const targetId = ui.nodeIdInput ? ui.nodeIdInput.value.trim() : "";
  if (ui.bsOnlineReceipt) {
    ui.bsOnlineReceipt.textContent = "已复制命令：正在监听目标节点上线状态…";
    ui.bsOnlineReceipt.hidden = false;
  }
  const deadline = Date.now() + 10 * 60 * 1000;
  bsOnlinePollTimer = window.setInterval(async () => {
    if (!ui.addNodeDialog || !ui.addNodeDialog.open || Date.now() > deadline) {
      stopBootstrapOnlineWatcher();
      return;
    }
    try {
      const nodes = await fetchJson("/v1/nodes");
      const list = Array.isArray(nodes) ? nodes : [];
      const matched = list.find((n) => {
        const nid = String(n.node_id || "");
        const online = String(n.status || "").toLowerCase() === "online";
        if (!online) return false;
        if (targetId) return nid === targetId;
        return !bsBaselineNodeIds.has(nid);
      });
      if (matched) {
        stopBootstrapOnlineWatcher();
        if (ui.bsOnlineReceipt) {
          ui.bsOnlineReceipt.textContent = "节点 " + matched.node_id + " 已成功接入并在线！";
          ui.bsOnlineReceipt.hidden = false;
        }
        showToast("节点已上线：" + matched.node_id, "ok");
        void refreshAll();
      }
    } catch (_err) {
      // Keep polling quietly while user executes bootstrap command.
    }
  }, 3000);
}

function renderEnrollCodeStatus() {
  if (!ui.bsEnrollStatus) return;
  if (!activeEnrollCode || !activeEnrollMeta) {
    ui.bsEnrollStatus.textContent = "";
    ui.bsEnrollStatus.hidden = true;
    if (ui.btnRevokeEnrollCode) ui.btnRevokeEnrollCode.hidden = true;
    if (ui.bsOutputTitle) ui.bsOutputTitle.textContent = "复制到目标节点执行，按提示粘贴管理员 Token（不回显）";
    return;
  }
  const rem = typeof activeEnrollMeta.remaining_uses === "number" ? activeEnrollMeta.remaining_uses : activeEnrollMeta.max_uses;
  const exp = activeEnrollMeta.expires_at ? String(activeEnrollMeta.expires_at).replace("T", " ").replace("+00:00", " UTC") : "24 小时内";
  ui.bsEnrollStatus.textContent = "已启用 24h 注册码（" + (activeEnrollMeta.code_prefix || "ibjoin_...") + " · 剩余可用 " + rem + "/" + activeEnrollMeta.max_uses + " 次 · 有效期至 " + exp + "）";
  ui.bsEnrollStatus.hidden = false;
  if (ui.btnRevokeEnrollCode) ui.btnRevokeEnrollCode.hidden = false;
  if (ui.bsOutputTitle) ui.bsOutputTitle.textContent = "已内嵌 24 小时节点注册码：直接复制到目标节点执行，无需粘贴主密钥";
}

async function handleGenerateEnrollCode() {
  if (!state.connected) return;
  const multi = Boolean(ui.bsEnrollMulti && ui.bsEnrollMulti.checked);
  if (ui.btnGenEnrollCode) ui.btnGenEnrollCode.disabled = true;
  try {
    const res = await fetchJson("/v1/nodes/enrollment-codes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ttl_hours: 24, max_uses: multi ? 20 : 1, note: multi ? "batch-bootstrap" : "single-bootstrap" })
    });
    activeEnrollCode = String((res && res.code) || "");
    activeEnrollMeta = res || null;
    renderEnrollCodeStatus();
    await generateBootstrapCommand();
    showToast("已生成 24 小时节点注册码并写入命令。", "ok");
  } catch (err) {
    showToast("生成注册码失败：" + friendlyError(err), "error");
  } finally {
    if (ui.btnGenEnrollCode) ui.btnGenEnrollCode.disabled = false;
  }
}

async function handleRevokeEnrollCode() {
  if (!activeEnrollMeta || !activeEnrollMeta.code_id) return;
  try {
    await fetchJson("/v1/nodes/enrollment-codes/" + encodeURIComponent(activeEnrollMeta.code_id), { method: "DELETE" });
    activeEnrollCode = "";
    activeEnrollMeta = null;
    renderEnrollCodeStatus();
    await generateBootstrapCommand();
    showToast("已作废当前注册码。", "ok");
  } catch (err) {
    showToast("作废注册码失败：" + friendlyError(err), "error");
  }
}

function scheduleBootstrapPreview() {
  window.clearTimeout(bsTimer);
  bsTimer = window.setTimeout(() => { void generateBootstrapCommand(); }, 220);
}

async function generateBootstrapCommand() {
  if (!ui.bsCmdPreview || !state.connected) return;
  const advertisedUrl = (state.health && state.health.control_url) ? String(state.health.control_url).trim() : "";
  const payload = {
    control_url: (ui.bsControlUrl.value.trim() || advertisedUrl || window.location.origin || ""),
    kit_tar: ui.bsKitTar.value.trim() || ("inferbench-installer-" + (ui.nodeArchInput.value || "x86_64") + ".tar.gz"),
    enroll_code: activeEnrollCode || null,
    download_from_control: Boolean(ui.bsDownloadFromControl && ui.bsDownloadFromControl.checked),
    node_id: ui.nodeIdInput.value.trim() || null,
    host_ip: ui.nodeIpInput.value.trim() || null,
    vendor: ui.nodeVendorInput.value || null,
    port: Number(ui.nodePortInput.value || 8810)
  };
  try {
    const res = await fetchJson("/v1/nodes/bootstrap-command", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const command = (res && res.command) || "";
    ui.bsCmdPreview.textContent = command || "未能生成命令";
    if (ui.bsTokenHint) {
      ui.bsTokenHint.textContent = res && res.token_setup_hint ? String(res.token_setup_hint) : "";
      ui.bsTokenHint.hidden = !ui.bsTokenHint.textContent;
    }
  } catch (err) {
    ui.bsCmdPreview.textContent = "生成失败：" + friendlyError(err);
    if (ui.bsTokenHint) { ui.bsTokenHint.textContent = ""; ui.bsTokenHint.hidden = true; }
  }
}

function openAddNodeDialog(prefillNode, mode) {
  if (!state.connected) { showToast("请先连接控制面后再添加节点。", "error"); return; }
  if (ui.addNodeDialog.open || addNodeBusy) return;
  const node = prefillNode && prefillNode.node_id ? prefillNode : null;
  ui.addNodeForm.reset();
  ui.nodeIdInput.value = node ? String(node.node_id || "") : "";
  ui.nodeIpInput.value = node ? String(node.host_ip || "") : "";
  ui.nodePortInput.value = node && node.agent_port ? String(node.agent_port) : "8810";
  ui.nodeCardsInput.value = node && node.card_count !== undefined ? String(node.card_count) : "8";
  ui.nodeVendorInput.value = node && node.vendor ? String(node.vendor) : "hygon";
  ui.nodeArchInput.value = node && node.arch ? String(node.arch) : "x86_64";
  ui.nodeHostnameInput.value = node && node.hostname ? String(node.hostname) : "";
  const ports = node && node.capabilities && Array.isArray(node.capabilities.listening_ports) ? node.capabilities.listening_ports : [];
  ui.nodeListenPortsInput.value = ports.join(",");
  const advertisedOrigin = (state.health && state.health.control_url && /^https?:\/\//i.test(String(state.health.control_url)))
    ? String(state.health.control_url).trim()
    : "";
  const origin = advertisedOrigin || (/^https?:\/\//i.test(window.location.origin || "") ? window.location.origin : "");
  ui.nodeControlUrl.value = origin;
  ui.bsControlUrl.value = origin;
  bsKitTouched = false;
  stopBootstrapOnlineWatcher();
  activeEnrollCode = "";
  activeEnrollMeta = null;
  activeDeployId = "";
  if (ui.bsOnlineReceipt) { ui.bsOnlineReceipt.textContent = ""; ui.bsOnlineReceipt.hidden = true; }
  if (ui.btnCancelDeploy) ui.btnCancelDeploy.hidden = true;
  renderEnrollCodeStatus();
  ui.bsKitTar.value = defaultBootstrapKitName(ui.nodeArchInput.value || "x86_64");
  ui.addNodeError.hidden = true;
  ui.addNodeProgress.hidden = true;
  ui.addNodeSteps.hidden = true;
  ui.addNodeLogWrap.hidden = true;
  setFeedback(ui.sshTestStatus, "", null);
  addNodeArchTouched = Boolean(node);
  syncVendorArchSegs();
  syncControlUrlWarnings();
  setAddNodeMode(mode || (node ? "ssh" : "ssh"));
  ui.addNodeDialog.showModal();
  void loadAgentPackages();
  ui.nodeIdInput.focus();
}

async function pollDeployJob(deployId) {
  const deadline = Date.now() + 360000;
  while (Date.now() < deadline) {
    const job = await fetchJson("/v1/nodes/deploy-agent/" + encodeURIComponent(deployId));
    renderDeploySteps(job.phase || "pushing_package");
    ui.addNodeProgress.textContent = job.message || ("部署中：" + (job.phase || ""));
    ui.addNodeProgress.hidden = false;
    if (job.status === "installed" || job.status === "pushed" || job.status === "failed" || job.status === "cancelled") return job;
    await new Promise((r) => window.setTimeout(r, 800));
  }
  throw new Error("推送或安装超时，请稍后检查节点状态。");
}

async function handleAddNodeSubmit(ev) {
  ev.preventDefault();
  if (addNodeMode === "bootstrap" || addNodeBusy || pkgUploadBusy) return;
  ui.addNodeError.hidden = true;
  const nodeId = ui.nodeIdInput.value.trim();
  const hostIp = ui.nodeIpInput.value.trim();
  const agentPort = Number(ui.nodePortInput.value);
  const cardCount = Number(ui.nodeCardsInput.value);
  if (!nodeId || /\s/.test(nodeId)) { ui.addNodeError.textContent = "请填写有效的节点 ID（不含空格）。"; ui.addNodeError.hidden = false; ui.nodeIdInput.focus(); return; }
  if (!hostIp || /\s/.test(hostIp) || /^https?:\/\//i.test(hostIp)) { ui.addNodeError.textContent = "请填写有效的 IP 或主机名（不含协议前缀）。"; ui.addNodeError.hidden = false; ui.nodeIpInput.focus(); return; }
  const parsedPorts = parseListeningPorts(ui.nodeListenPortsInput.value);
  if (parsedPorts.error) { ui.addNodeError.textContent = parsedPorts.error; ui.addNodeError.hidden = false; ui.nodeListenPortsInput.focus(); return; }

  const basePayload = {
    node_id: nodeId, host_ip: hostIp, hostname: ui.nodeHostnameInput.value.trim() || nodeId,
    agent_port: agentPort, vendor: ui.nodeVendorInput.value || "hygon", arch: ui.nodeArchInput.value || "x86_64", card_count: cardCount
  };
  if (parsedPorts.ports.length) basePayload.capabilities = { arch: basePayload.arch, vendor: basePayload.vendor, card_count: cardCount, listening_ports: parsedPorts.ports };

  const deployEnabled = addNodeMode === "ssh";
  let deployPayload = null;
  if (deployEnabled) {
    const sshUser = ui.nodeSshUser.value.trim();
    const sshPassword = ui.nodeSshPassword.value;
    const controlUrl = ui.nodeControlUrl.value.trim();
    if (!sshUser) { ui.addNodeError.textContent = "请填写 SSH 用户名（密码可留空使用 SSH 密钥）。"; ui.addNodeError.hidden = false; return; }
    if (!/^https?:\/\//i.test(controlUrl)) { ui.addNodeError.textContent = "控制面回调地址需以 http:// 或 https:// 开头。"; ui.addNodeError.hidden = false; return; }
    deployPayload = Object.assign({}, basePayload, {
      ssh_host: hostIp, ssh_port: Number(ui.nodeSshPort.value || 22), ssh_user: sshUser, ssh_password: sshPassword,
      auto_install: sshUser === "root" && ui.nodeAutoInstall.checked, control_url: controlUrl,
      package_path: ui.nodePackageSelect.value || null, remote_dir: ui.nodeRemoteDir.value.trim() || "/tmp/inferbench-deploy"
    });
  }

  addNodeBusy = true;
  ui.btnAddNodeSubmit.disabled = true;
  ui.btnAddNodeCancel.disabled = true;
  setBtnLabel(ui.btnAddNodeSubmit, deployEnabled ? "部署中…" : "注册中…");
  try {
    if (!deployEnabled) {
      await fetchJson("/v1/nodes/register", { method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" }, body: JSON.stringify(Object.assign({}, basePayload, { allow_recreate: true })) });
      addNodeBusy = false;
      await closeDialogSmooth(ui.addNodeDialog);
      setFeedback(ui.nodeActionStatus, "已注册节点 " + nodeId + "（" + hostIp + ":" + agentPort + "）。", "ok");
      showToast("已注册节点：" + nodeId, "ok");
      await refreshAll();
      if (ui.nodeAutoSelect.checked) selectNode(nodeId, { stayInView: true });
      return;
    }
    const started = await fetchJson("/v1/nodes/deploy-agent", { method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" }, body: JSON.stringify(deployPayload) });
    activeDeployId = started.deploy_id || "";
    if (ui.btnCancelDeploy) { ui.btnCancelDeploy.hidden = !activeDeployId; ui.btnCancelDeploy.disabled = false; }
    const job = await pollDeployJob(started.deploy_id);
    if (job.status === "failed" || job.status === "cancelled") {
      const failureParts = [job.message, job.error].filter((part) => part && String(part).trim());
      ui.addNodeError.textContent = shortError(failureParts.join(" · ") || (job.status === "cancelled" ? "部署已取消" : "部署失败"));
      ui.addNodeError.hidden = false;
      if (job.output_tail) { ui.addNodeLog.textContent = job.output_tail; ui.addNodeLogWrap.hidden = false; ui.addNodeLogWrap.open = true; }
      return;
    }
    addNodeBusy = false;
    await closeDialogSmooth(ui.addNodeDialog);
    if (job.status === "pushed" && job.manual_install_command) {
      ui.nodeActionStatus.classList.add("is-ok");
      ui.nodeActionStatus.innerHTML = esc("安装包已推送至 " + nodeId + "，请执行：") +
        '<div class="deploy-cmd-box"><code>' + esc(job.manual_install_command) + '</code><button class="btn btn--secondary btn--small" type="button" id="btn-copy-install-cmd">复制命令</button></div>' +
        (job.message ? '<span class="field-hint" style="display:block">' + esc(job.message) + '</span>' : '');
      const cb = $("btn-copy-install-cmd");
      if (cb) cb.addEventListener("click", () => copyTextWithToast(job.manual_install_command, "安装命令"));
    } else {
      setFeedback(ui.nodeActionStatus, job.message || ("已完成节点 " + nodeId + " Agent 部署。"), "ok");
    }
    showToast("节点 " + nodeId + " 处理完成", "ok");
    await refreshAll();
    if (ui.nodeAutoSelect.checked) selectNode(nodeId, { stayInView: true });
  } catch (err) {
    ui.addNodeError.textContent = friendlyError(err);
    ui.addNodeError.hidden = false;
  } finally {
    addNodeBusy = false;
    activeDeployId = "";
    if (ui.btnCancelDeploy) ui.btnCancelDeploy.hidden = true;
    ui.nodeSshPassword.value = "";
    ui.btnAddNodeSubmit.disabled = false;
    ui.btnAddNodeCancel.disabled = false;
    syncSshInstallState();
  }
}

async function runPreflight(btn) {
  const nodeId = btn.getAttribute("data-preflight") || "";
  if (!nodeId || btn.disabled) return;
  const lbl = btn.querySelector(".btn-label");
  const orig = lbl ? lbl.textContent : btn.textContent;
  btn.disabled = true; setBtnLabel(btn, "预检中…");
  setFeedback(ui.nodeActionStatus, "正在执行 S0 预检：" + nodeId + "…", null);
  try {
    const res = await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/preflight", { method: "POST", headers: { "X-Actor": "human" } });
    const shaShort = res && res.sha256 ? String(res.sha256).slice(0, 12) + "…" : "";
    const detail = res && res.filename ? (" · 归档 " + res.filename + (res.size_bytes ? " (" + formatBytes(res.size_bytes) + ")" : "") + (shaShort ? " · SHA256 " + shaShort : "")) : "";
    setFeedback(ui.nodeActionStatus, "S0 预检完成：" + nodeId + detail, "ok");
    showToast("S0 预检完成：" + nodeId, "ok");
    scheduleRefresh(150);
  } catch (err) {
    setFeedback(ui.nodeActionStatus, "S0 预检失败：" + nodeId + " · " + friendlyError(err), "error");
    showToast("S0 预检失败：" + friendlyError(err), "error");
  } finally {
    if (btn.isConnected) { btn.disabled = false; setBtnLabel(btn, orig); }
  }
}

function openDeleteNodeDialog(nodeId) {
  const node = state.nodes.find((n) => String(n.node_id) === String(nodeId)) || { node_id: nodeId };
  pendingDeleteNodeId = String(nodeId);
  ui.nodeDeleteTitle.textContent = "确认移除节点 " + nodeId + "？";
  ui.nodeDeleteFacts.innerHTML =
    '<dt>节点 ID</dt><dd>' + esc(nodeId) + '</dd>' +
    '<dt>当前状态</dt><dd>' + esc(NODE_LABELS[String(node.status || "").toLowerCase()] || node.status) + '</dd>' +
    '<dt>地址</dt><dd>' + esc((node.host_ip || "—") + ":" + (node.agent_port || 8810)) + '</dd>';
  ui.nodeDeleteError.hidden = true;
  ui.btnNodeDeleteSubmit.disabled = false;
  ui.btnNodeDeleteCancel.disabled = false;
  ui.nodeDeleteDialog.showModal();
  ui.btnNodeDeleteCancel.focus();
}

async function confirmDeleteNode() {
  if (!pendingDeleteNodeId || deleteNodeBusy) return;
  const nodeId = pendingDeleteNodeId;
  deleteNodeBusy = true;
  ui.btnNodeDeleteSubmit.disabled = true;
  setBtnLabel(ui.btnNodeDeleteSubmit, "移除中…");
  try {
    await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId), { method: "DELETE", headers: { "X-Actor": "human" } });
    if (state.selectedNode === nodeId) state.selectedNode = "";
    deleteNodeBusy = false;
    await closeDialogSmooth(ui.nodeDeleteDialog);
    setFeedback(ui.nodeActionStatus, "已移除节点 " + nodeId + "。", "ok");
    showToast("已移除节点：" + nodeId, "ok");
    await refreshAll();
  } catch (err) {
    deleteNodeBusy = false;
    ui.nodeDeleteError.textContent = friendlyError(err);
    ui.nodeDeleteError.hidden = false;
    ui.btnNodeDeleteSubmit.disabled = false;
    setBtnLabel(ui.btnNodeDeleteSubmit, "确认移除");
  }
}

function wireAddNodeEvents() {
  initAddNodeUi();
  bindDialogLightDismiss(ui.addNodeDialog, () => !addNodeBusy && !pkgUploadBusy);
  bindDialogLightDismiss(ui.nodeDeleteDialog, () => !deleteNodeBusy);
  ui.btnOpenAddNode.addEventListener("click", () => openAddNodeDialog(null, "ssh"));
  $("btn-compose-add-node").addEventListener("click", () => openAddNodeDialog(null, "ssh"));
  ui.addNodeModeTabs.addEventListener("click", (ev) => {
    const tab = ev.target instanceof Element ? ev.target.closest("[data-node-mode]") : null;
    if (tab && !addNodeBusy) setAddNodeMode(tab.getAttribute("data-node-mode"));
  });
  ui.nodeFilters.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-node-filter]") : null;
    if (!btn) return;
    state.nodeFilter = btn.getAttribute("data-node-filter") || "all";
    renderFleet();
  });
  ui.nodesTbody.addEventListener("toggle", (ev) => {
    const details = ev.target;
    if (!(details instanceof HTMLDetailsElement) || !details.hasAttribute("data-node-more")) return;
    const nid = details.getAttribute("data-node-more");
    if (!nid) return;
    if (details.open) {
      collapseOtherNodeCards(nid);
      expandedNodeCards.add(nid);
      details.classList.add("is-just-opened");
      window.setTimeout(() => { details.classList.remove("is-just-opened"); }, 220);
    } else {
      expandedNodeCards.delete(nid);
      details.classList.remove("is-just-opened");
    }
    const card = details.closest("[data-node-card]");
    if (card && card.dataset.renderedHtml) {
      const node = state.nodes.find((n) => String(n.node_id) === nid);
      if (node) card.dataset.renderedHtml = renderNodeCard(node);
    }
  }, true);
  ui.nodesTbody.addEventListener("pointerdown", () => { window.__fleetPointerDown = true; });
  window.addEventListener("pointerup", () => {
    if (!window.__fleetPointerDown) return;
    window.__fleetPointerDown = false;
    if (window.__fleetRefreshPending) {
      window.__fleetRefreshPending = false;
      window.setTimeout(() => { if (state.view === "nodes" && !window.__fleetPointerDown) renderFleet(); }, 80);
    }
  });
  window.addEventListener("pointercancel", () => { window.__fleetPointerDown = false; });
  ui.nodesTbody.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const ca = el.closest("[data-copy-addr]");
    if (ca) { copyTextWithToast(ca.getAttribute("data-copy-addr"), "节点地址"); return; }
    const u = el.closest("[data-use-node]");
    if (u) { selectNode(u.getAttribute("data-use-node")); return; }
    const obs = el.closest("[data-observe-node]");
    if (obs && typeof openNodeObserveDialog === "function") { void openNodeObserveDialog(obs.getAttribute("data-observe-node")); return; }
    const p = el.closest("[data-preflight]");
    if (p) { void runPreflight(p); return; }
    const pt = el.closest("[data-probe-topo]");
    if (pt) {
      const nid = pt.getAttribute("data-probe-topo");
      pt.disabled = true; setBtnLabel(pt, "探测中…");
      fetchJson("/v1/nodes/" + encodeURIComponent(nid) + "/topology/refresh", { method: "POST" })
        .then(() => typeof loadGlobalTopology === "function" ? loadGlobalTopology() : null)
        .then(() => { showToast("已更新节点 " + nid + " 拓扑", "ok"); setView("topology"); })
        .catch((e) => showToast("拓扑探测失败：" + friendlyError(e), "error"))
        .finally(() => { if (pt.isConnected) { pt.disabled = false; setBtnLabel(pt, "拓扑探测"); } });
      return;
    }
    const d = el.closest("[data-deploy-node]");
    if (d) { openAddNodeDialog(state.nodes.find((n) => n.node_id === d.getAttribute("data-deploy-node")) || null, "ssh"); return; }
    const del = el.closest("[data-delete-node]");
    if (del) { openDeleteNodeDialog(del.getAttribute("data-delete-node")); return; }
    if (!el.closest("button, a, input, select, textarea, summary, details")) {
      const card = el.closest("[data-node-card]");
      if (card && !card.classList.contains("is-offline")) {
        selectNode(card.getAttribute("data-node-card"), { stayInView: true });
      }
    }
  });
  ui.nodeVendorSeg.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "vendor_seg") {
      ui.nodeVendorInput.value = ev.target.value;
      if (!addNodeArchTouched) {
        ui.nodeArchInput.value = ev.target.value === "ascend" ? "aarch64" : "x86_64";
        syncVendorArchSegs();
        renderAgentPackageOptions(ui.nodeArchInput.value);
      }
      if (addNodeMode === "bootstrap") scheduleBootstrapPreview();
    }
  });
  ui.nodeArchSeg.addEventListener("change", (ev) => {
    if (ev.target && ev.target.name === "arch_seg") {
      ui.nodeArchInput.value = ev.target.value;
      addNodeArchTouched = true;
      bsKitTouched = false;
      ui.bsKitTar.value = defaultBootstrapKitName(ev.target.value);
      renderAgentPackageOptions(ev.target.value);
      if (addNodeMode === "bootstrap") scheduleBootstrapPreview();
    }
  });
  [ui.nodeIdInput, ui.nodeIpInput, ui.nodePortInput, ui.bsControlUrl, ui.bsKitTar].forEach((inp) => {
    if (inp) inp.addEventListener("input", () => { if (addNodeMode === "bootstrap") scheduleBootstrapPreview(); });
  });
  if (ui.bsKitTar) ui.bsKitTar.addEventListener("input", () => { bsKitTouched = true; });
  [ui.nodeControlUrl, ui.bsControlUrl].forEach((inp) => {
    if (inp) inp.addEventListener("input", syncControlUrlWarnings);
  });
  if (ui.bsDownloadFromControl) ui.bsDownloadFromControl.addEventListener("change", () => {
    if (ui.bsDownloadFromControl.checked && !activeEnrollCode) {
      void handleGenerateEnrollCode();
      return;
    }
    if (addNodeMode === "bootstrap") scheduleBootstrapPreview();
  });
  if (ui.btnGenEnrollCode) ui.btnGenEnrollCode.addEventListener("click", () => { void handleGenerateEnrollCode(); });
  if (ui.btnRevokeEnrollCode) ui.btnRevokeEnrollCode.addEventListener("click", () => { void handleRevokeEnrollCode(); });
  if (ui.btnCancelDeploy) ui.btnCancelDeploy.addEventListener("click", async () => {
    if (!activeDeployId) return;
    ui.btnCancelDeploy.disabled = true;
    try {
      await fetchJson("/v1/nodes/deploy-agent/" + encodeURIComponent(activeDeployId) + "/cancel", { method: "POST" });
      showToast("已发送取消部署请求。", "ok");
    } catch (err) {
      showToast("取消部署失败：" + friendlyError(err), "error");
      ui.btnCancelDeploy.disabled = false;
    }
  });
  if (ui.addNodeDialog) ui.addNodeDialog.addEventListener("close", stopBootstrapOnlineWatcher);
  ui.btnCopyBootstrap.addEventListener("click", () => {
    copyTextWithToast(ui.bsCmdPreview.textContent, "离线自举命令");
    startBootstrapOnlineWatcher();
  });
  ui.btnUploadAgentPkg.addEventListener("click", () => { if (!pkgUploadBusy && !addNodeBusy) ui.nodePackageFile.click(); });
  ui.nodePackageFile.addEventListener("change", () => { const f = ui.nodePackageFile.files && ui.nodePackageFile.files[0]; if (f) void handleAgentPackageUpload(f); });
  ui.btnTestSsh.addEventListener("click", () => { void handleTestSshClick(); });
  ui.nodeSshUser.addEventListener("input", syncSshInstallState);
  ui.nodeAutoInstall.addEventListener("change", syncSshInstallState);
  ui.addNodeForm.addEventListener("submit", (ev) => { void handleAddNodeSubmit(ev); });
  ui.btnAddNodeCancel.addEventListener("click", () => { if (!addNodeBusy && !pkgUploadBusy) void closeDialogSmooth(ui.addNodeDialog); });
  ui.btnAddNodeX.addEventListener("click", () => { if (!addNodeBusy && !pkgUploadBusy) void closeDialogSmooth(ui.addNodeDialog); });
  ui.btnNodeDeleteCancel.addEventListener("click", () => { if (!deleteNodeBusy) void closeDialogSmooth(ui.nodeDeleteDialog); });
  ui.btnNodeDeleteSubmit.addEventListener("click", () => { void confirmDeleteNode(); });
}
