"use strict";
// Agent version-drift banner, no-SSH OTA confirmation flow and rollout progress board.

const upgradeUi = {
  plan: null,
  planLoadedAt: 0,
  planLoading: false,
  rollout: null,
  pollTimer: 0,
  rolloutEventTimer: 0,
  planEventTimer: 0,
  selectedNodeId: "",
  armedAction: "",
  armedRolloutId: "",
  armedTimer: 0
};

const UPGRADE_NODE_LABELS = {
  pending: "待升级",
  draining: "升级排空中",
  downloading: "下载并校验",
  installing: "安装并重启",
  verifying: "健康验收",
  succeeded: "升级成功",
  rolled_back: "已回滚",
  skipped: "已跳过",
  failed: "升级失败",
  cancelled: "已取消"
};

const UPGRADE_ROLLOUT_STATUS_ZH = {
  running: "进行中",
  paused: "已暂停",
  cancelling: "正在取消",
  cancelled: "已取消",
  completed: "已完成",
  failed: "失败",
  partial_failed: "部分失败",
};

const _UPGRADE_ACTIVE_ROLLOUT_STATES = new Set(["running", "paused", "cancelling"]);
const _UPGRADE_TERMINAL_ROLLOUT_STATES = new Set(["completed", "partial_failed", "failed", "cancelled"]);

function _upgradeActorHeader() {
  if (typeof _puSafeActorHeader === "function") return _puSafeActorHeader();
  const raw = String((typeof state !== "undefined" && state.currentUser) || "human").trim();
  if (!raw || /[^\x20-\x7E]/.test(raw)) return "human";
  return raw;
}

function upgradeTargetVersion() {
  if (upgradeUi.plan && upgradeUi.plan.target_version) return String(upgradeUi.plan.target_version);
  if (state.health && (state.health.version || state.health.inferbench_version)) {
    return String(state.health.version || state.health.inferbench_version);
  }
  return "";
}

function upgradeVersionParts(value) {
  const clean = String(value || "").trim().replace(/^v/i, "").split("+")[0];
  const match = clean.match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$/);
  if (!match) return null;
  return { nums: [Number(match[1]), Number(match[2]), Number(match[3])], pre: match[4] || "" };
}

function compareUpgradeVersions(left, right) {
  const a = upgradeVersionParts(left);
  const b = upgradeVersionParts(right);
  if (!a || !b) return String(left || "").localeCompare(String(right || ""));
  for (let i = 0; i < 3; i += 1) {
    if (a.nums[i] !== b.nums[i]) return a.nums[i] < b.nums[i] ? -1 : 1;
  }
  if (!a.pre && b.pre) return 1;
  if (a.pre && !b.pre) return -1;
  return a.pre === b.pre ? 0 : (a.pre < b.pre ? -1 : 1);
}

function upgradeTaskForNode(nodeId) {
  const tasks = upgradeUi.rollout && Array.isArray(upgradeUi.rollout.tasks) ? upgradeUi.rollout.tasks : [];
  return tasks.find((task) => String(task.node_id || "") === String(nodeId || "")) || null;
}

function upgradePlanRow(nodeId) {
  const rows = upgradeUi.plan && Array.isArray(upgradeUi.plan.nodes) ? upgradeUi.plan.nodes : [];
  return rows.find((row) => String(row.node_id || "") === String(nodeId || "")) || null;
}

function renderUpgradeNodeBadges(node) {
  const nid = String(node && node.node_id || "");
  const row = upgradePlanRow(nid);
  const target = upgradeTargetVersion();
  const caps = node && node.capabilities && typeof node.capabilities === "object" ? node.capabilities : {};
  const coLocated = Boolean(row && row.co_located) || Boolean(caps.is_control_host || caps.co_located);
  const activeTask = upgradeTaskForNode(nid);
  const badges = [];
  if (node && node.draining_rollout_id) {
    badges.push('<span class="upgrade-badge is-draining">升级排空中</span>');
  }
  if (activeTask && ["downloading", "installing", "verifying", "draining"].includes(String(activeTask.status || ""))) {
    badges.push('<span class="upgrade-badge is-busy">' + esc(UPGRADE_NODE_LABELS[activeTask.status] || activeTask.status) + '</span>');
  }
  if (coLocated) {
    badges.push('<span class="upgrade-badge is-colocated">随控制面同步</span>');
  } else if (row) {
    const cls = String(row.classification || "");
    if (cls === "eligible") {
      const busy = row.busy || Boolean(activeTask);
      badges.push(
        '<span class="upgrade-badge is-eligible" title="可用免 SSH 原生 OTA 升级">' +
        esc("v" + (node.agent_version || "?") + " → 可升 v" + (row.target_version || target || "?")) +
        '</span>'
      );
      if (busy) badges.push('<span class="upgrade-badge is-blocked" title="升级时将按租约策略跳过或等待">实验中 · ' + esc(row.busy ? "将跳过" : "排空中") + '</span>');
    } else if (cls === "ahead") {
      badges.push('<span class="upgrade-badge is-ahead">版本超前</span>');
    } else if (cls === "blocked") {
      badges.push('<span class="upgrade-badge is-blocked">缺少匹配架构包</span>');
    } else if (cls === "offline") {
      const old = target && node.agent_version && compareUpgradeVersions(node.agent_version, target) < 0;
      badges.push('<span class="upgrade-badge is-blocked">' + esc(old ? "离线 · 待上线升级" : "离线") + '</span>');
    } else if (cls === "up_to_date") {
      badges.push('<span class="upgrade-badge is-current">已是最新</span>');
    }
  } else if (target && node && node.agent_version && String(node.status || "").toLowerCase() !== "online") {
    if (compareUpgradeVersions(node.agent_version, target) < 0) {
      badges.push('<span class="upgrade-badge is-blocked">离线 · 待上线升级</span>');
    }
  } else if (target && node && node.agent_version && compareUpgradeVersions(node.agent_version, target) < 0) {
    badges.push('<span class="upgrade-badge is-eligible">v' + esc(node.agent_version) + ' → 可升 v' + esc(target) + '</span>');
  } else if (target && node && node.agent_version && compareUpgradeVersions(node.agent_version, target) > 0) {
    badges.push('<span class="upgrade-badge is-ahead">版本超前</span>');
  }
  return badges.join("");
}

function renderUpgradeNodeActions(node) {
  if (typeof isAdmin === "function" && !isAdmin()) return "";
  const nid = String(node && node.node_id || "");
  const row = upgradePlanRow(nid);
  const target = upgradeTargetVersion();
  const coLocated = Boolean(row && row.co_located) || Boolean(node && node.capabilities && (node.capabilities.is_control_host || node.capabilities.co_located));
  const online = String(node && node.status || "").toLowerCase() === "online";
  const behind = target && node && node.agent_version && compareUpgradeVersions(node.agent_version, target) < 0;
  const eligible = (row && row.classification === "eligible") || (!row && online && !coLocated && behind);
  if (!online || coLocated || !eligible) return "";
  return '<button class="btn btn--primary btn--small" type="button" data-upgrade-node="' + esc(nid) + '">' + iconSvg("ic-upgrade", "ui-icon--xs") + '<span class="btn-label">更新 Agent</span></button>';
}

function upgradeIsAdmin() {
  return typeof isAdmin === "function" && isAdmin();
}

function renderUpgradeBanner() {
  const banner = $("upgrade-drift-banner");
  if (!banner) {
    if (typeof syncPlatformUpgradeEntry === "function") syncPlatformUpgradeEntry();
    return;
  }
  const plan = upgradeUi.plan;
  const active = upgradeUi.rollout && _UPGRADE_ACTIVE_ROLLOUT_STATES.has(String(upgradeUi.rollout.status || "").toLowerCase());
  if (!upgradeIsAdmin() || !plan) {
    banner.hidden = true;
    if (typeof syncPlatformUpgradeEntry === "function") syncPlatformUpgradeEntry();
    return;
  }
  const rows = Array.isArray(plan.nodes) ? plan.nodes : [];
  const eligible = rows.filter((row) => row.classification === "eligible");
  const selectable = eligible.length + rows.filter((row) => row.classification === "ahead" && row.selectable).length;
  if (!selectable && !active) {
    banner.hidden = true;
    if (typeof syncPlatformUpgradeEntry === "function") syncPlatformUpgradeEntry();
    return;
  }
  const target = String(plan.target_version || upgradeTargetVersion() || "—");
  const summary = "控制面 v" + target + " · " + eligible.length + " / " + rows.length + " 台节点可一键升级";
  const text = $("upgrade-drift-text");
  if (text) {
    const rStatus = active ? String(upgradeUi.rollout.status || "").toLowerCase() : "";
    const statusZh = UPGRADE_ROLLOUT_STATUS_ZH[rStatus] || UPGRADE_NODE_LABELS[rStatus] || rStatus;
    text.textContent = active ? (summary + " · 当前批次 " + (upgradeUi.rollout.rollout_id || "") + " " + statusZh) : summary;
  }
  const btn = $("btn-upgrade-all");
  if (btn) {
    btn.hidden = false;
    setBtnLabel(btn, active ? "查看升级进度" : "一键批量更新 Agent");
  }
  banner.hidden = false;
  if (typeof syncPlatformUpgradeEntry === "function") syncPlatformUpgradeEntry();
}

async function _restoreActiveUpgradeRollout(forceRefresh) {
  const cur = upgradeUi.rollout;
  const dialog = $("upgrade-progress-dialog");
  const curActive = Boolean(cur && cur.rollout_id && _UPGRADE_ACTIVE_ROLLOUT_STATES.has(String(cur.status || "").toLowerCase()));
  if (curActive) {
    if (!forceRefresh && dialog && dialog.open) return;
    try {
      const fresh = await fetchJson("/v1/nodes/upgrade-rollouts/" + encodeURIComponent(String(cur.rollout_id)));
      upgradeUi.rollout = fresh;
      if (dialog && dialog.open) renderUpgradeProgress(fresh);
    } catch (_err) {
      /* best effort */
    }
    return;
  }
  try {
    const listRes = await fetchJson("/v1/nodes/upgrade-rollouts?limit=5");
    const items = Array.isArray(listRes && listRes.rollouts) ? listRes.rollouts : [];
    const activeItem = items.find((r) => _UPGRADE_ACTIVE_ROLLOUT_STATES.has(String(r.status || "").toLowerCase()));
    if (activeItem && activeItem.rollout_id) {
      upgradeUi.rollout = await fetchJson("/v1/nodes/upgrade-rollouts/" + encodeURIComponent(String(activeItem.rollout_id)));
    }
  } catch (_err) {
    /* best effort */
  }
}

async function loadUpgradePlan(force) {
  const isOffline = String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
  if (!state.connected || !upgradeIsAdmin() || isOffline || upgradeUi.planLoading) return upgradeUi.plan;
  if (!force && upgradeUi.planLoadedAt && Date.now() - upgradeUi.planLoadedAt < 10000) return upgradeUi.plan;
  upgradeUi.planLoading = true;
  try {
    upgradeUi.plan = await fetchJson("/v1/nodes/upgrade-plan");
    upgradeUi.planLoadedAt = Date.now();
    await _restoreActiveUpgradeRollout(Boolean(force));
    renderUpgradeBanner();
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
    const puDlg = $("platform-upgrade-dialog");
    if (puDlg && puDlg.open && typeof platformUpgradeState !== "undefined" && platformUpgradeState.activeTab === "control" && typeof renderPlatformUpgradeStatus === "function") {
      renderPlatformUpgradeStatus();
    }
    if (state.view === "nodes" && typeof renderFleet === "function") renderFleet();
  } catch (_err) {
    renderUpgradeBanner();
  } finally {
    upgradeUi.planLoading = false;
  }
  return upgradeUi.plan;
}

function packageSummaryHtml(plan) {
  const packages = plan && Array.isArray(plan.packages) ? plan.packages : [];
  const rows = plan && Array.isArray(plan.nodes) ? plan.nodes : [];
  const missingArches = Array.from(new Set(rows.filter((r) => String(r.classification || "") === "blocked").map((r) => String(r.arch || "").trim() || "unknown"))).sort();
  const listHtml = packages.length
    ? '<div class="upgrade-package-list">' + packages.map((pkg) => {
        const sha = String(pkg.sha256 || "").slice(0, 12);
        return '<div class="upgrade-package">' +
          '<strong>' + esc(pkg.arch || "unknown") + ' · v' + esc(pkg.inferbench_version || plan.target_version || "—") + '</strong>' +
          '<span class="upgrade-mono">' + esc(pkg.filename || "—") + '</span>' +
          '<span class="field-hint">SHA-256 ' + esc(sha ? sha + "…" : "未提供") + ' · ' + esc(formatBytes(pkg.size_bytes || 0)) + '</span>' +
          '</div>';
      }).join("") + '</div>'
    : "";
  const warnHtml = (!packages.length || missingArches.length > 0)
    ? '<div class="upgrade-warning">' +
        (missingArches.length
          ? ('缺少以下架构的目标版本 Agent 包：<b>' + esc(missingArches.join(" / ")) + '</b>；请上传对应架构安装包或通过 All-in-One 平台升级包自动同步。')
          : '未找到目标版本的完整 canonical Agent 包；请先上传对应架构的 inferbench-agent-&lt;arch&gt;-&lt;version&gt;-&lt;date&gt;.tar.gz，或通过 All-in-One 平台升级包自动同步。') +
        '<div class="upgrade-empty-pkg-actions"><button class="btn btn--secondary btn--small" type="button" data-open-platform-upgrade-from-ota="1">打开平台升级上传包</button></div></div>'
    : "";
  return listHtml + warnHtml;
}

function upgradeGroupHtml(title, rows, selectable) {
  if (!rows.length) return "";
  return '<section class="upgrade-confirm-group"><h3>' + esc(title) + ' <span class="upgrade-count">' + rows.length + '</span></h3>' +
    '<div class="upgrade-node-list">' + rows.map((row) => {
      const nid = String(row.node_id || "");
      const disabled = selectable ? "" : " disabled";
      const checked = selectable && !upgradeUi.selectedNodeId ? " checked" : (selectable && upgradeUi.selectedNodeId === nid ? " checked" : "");
      const detail = [
        row.arch || "",
        "v" + (row.agent_version || "?"),
        row.busy ? "当前实验中" : "",
        row.co_located ? "随控制面同步" : "",
        row.classification === "blocked" ? "缺少匹配包" : "",
        row.classification === "offline" ? "离线/待上线" : ""
      ].filter(Boolean).join(" · ");
      return '<label class="upgrade-node-row' + (selectable ? "" : " is-disabled") + '">' +
        '<input type="checkbox" data-upgrade-select="' + esc(nid) + '"' + checked + disabled + '>' +
        '<span><strong>' + esc(nid) + '</strong><small>' + esc(detail || "—") + '</small></span>' +
        '</label>';
    }).join("") + '</div></section>';
}

function _syncUpgradeConfirmSelection() {
  const body = $("upgrade-confirm-body");
  const btn = $("btn-upgrade-confirm");
  const summary = $("upgrade-confirm-summary");
  const toggleBtn = $("btn-upgrade-toggle-all");
  if (!body) return;
  const boxes = Array.from(body.querySelectorAll("[data-upgrade-select]:not(:disabled)"));
  const checked = boxes.filter((el) => el.checked).length;
  if (btn) {
    btn.disabled = checked === 0;
    setBtnLabel(btn, checked > 0 ? ("确认更新 " + checked + " 台节点") : "请选择可升级节点");
  }
  if (summary) {
    summary.textContent = boxes.length ? ("已选 " + checked + " / " + boxes.length + " 台可升级节点") : "暂无可升级节点";
  }
  if (toggleBtn) {
    toggleBtn.textContent = checked === boxes.length && boxes.length > 0 ? "取消全选" : "全选可升节点";
  }
}

function openUpgradeConfirmDialog(nodeId) {
  if (!upgradeIsAdmin()) { showToast("批量更新 Agent 需要管理员 Token。", "error"); return; }
  upgradeUi.selectedNodeId = String(nodeId || "");
  const plan = upgradeUi.plan;
  if (!plan) {
    void loadUpgradePlan(true).then(() => { if (upgradeUi.plan) openUpgradeConfirmDialog(nodeId); });
    return;
  }
  const dialog = $("upgrade-confirm-dialog");
  const body = $("upgrade-confirm-body");
  if (!dialog || !body) return;
  const rows = Array.isArray(plan.nodes) ? plan.nodes : [];
  const eligible = rows.filter((row) => row.classification === "eligible");
  const normal = eligible.filter((row) => !row.busy);
  const activeBusy = eligible.filter((row) => row.busy);
  const blocked = rows.filter((row) => ["offline", "blocked", "co_located", "ahead", "up_to_date"].includes(row.classification));
  const selectBar = eligible.length > 1
    ? '<div class="upgrade-select-bar"><span>勾选需要本批升级的节点</span><button class="btn btn--link" type="button" id="btn-upgrade-toggle-all">取消全选</button></div>'
    : "";
  body.innerHTML =
    '<div class="upgrade-confirm-head"><div><strong>目标版本 v' + esc(plan.target_version || upgradeTargetVersion() || "—") + '</strong>' +
    '<p class="field-hint">免 SSH 原生 OTA：控制面通过已鉴权的集群通道分发并校验安装包；本弹窗不接收任何 SSH 密码。</p></div>' +
    '<span class="upgrade-count">' + eligible.length + ' 台可升级</span></div>' +
    packageSummaryHtml(plan) +
    selectBar +
    upgradeGroupHtml("可一键 OTA", normal, true) +
    upgradeGroupHtml("当前实验 / 活跃租约", activeBusy, true) +
    upgradeGroupHtml("离线 / 阻塞 / 同宿同步 / 版本策略", blocked, false) +
    '<div class="upgrade-options">' +
      '<label><input id="upgrade-canary-first" type="checkbox" checked> 金丝雀优先（先升 1 台）</label>' +
      '<label>并发 <select id="upgrade-max-concurrency"><option>1</option><option selected>2</option><option>3</option><option>4</option><option>6</option><option>8</option></select></label>' +
      '<label>忙碌策略 <select id="upgrade-busy-policy"><option value="skip">跳过忙节点</option><option value="drain_wait" selected>等待租约释放（排空）</option></select></label>' +
      '<label><input id="upgrade-pause-on-failure" type="checkbox" checked> 遇错暂停</label>' +
    '</div>' +
    '<p class="upgrade-warning" id="upgrade-confirm-warning" hidden></p>';
  _syncUpgradeConfirmSelection();
  dialog.showModal();
  const first = body.querySelector("[data-upgrade-select]:not(:disabled)");
  if (first && upgradeUi.selectedNodeId) first.focus();
}

function selectedUpgradeNodeIds() {
  const body = $("upgrade-confirm-body");
  if (!body) return [];
  return Array.from(body.querySelectorAll("[data-upgrade-select]:checked")).map((el) => String(el.getAttribute("data-upgrade-select") || "")).filter(Boolean);
}

async function submitUpgradeRollout() {
  const plan = upgradeUi.plan;
  if (!plan) return;
  const nodeIds = selectedUpgradeNodeIds();
  if (!nodeIds.length) {
    const warning = $("upgrade-confirm-warning");
    if (warning) { warning.textContent = "请至少选择一台可升级节点。"; warning.hidden = false; }
    return;
  }
  const btn = $("btn-upgrade-confirm");
  if (btn) { btn.disabled = true; setBtnLabel(btn, "正在创建批次…"); }
  const payload = {
    node_ids: nodeIds,
    all_outdated: false,
    target_version: String(plan.target_version || upgradeTargetVersion()),
    canary_first: Boolean($("upgrade-canary-first") && $("upgrade-canary-first").checked),
    max_concurrency: Number($("upgrade-max-concurrency") ? $("upgrade-max-concurrency").value : 2),
    busy_policy: String($("upgrade-busy-policy") ? $("upgrade-busy-policy").value : "drain_wait"),
    drain_timeout_sec: 1800,
    failure_threshold: ($("upgrade-pause-on-failure") && !$("upgrade-pause-on-failure").checked) ? 99 : 1,
    allow_downgrade: false
  };
  const key = (window.crypto && typeof window.crypto.randomUUID === "function")
    ? ("upg-ui-" + window.crypto.randomUUID())
    : ("upg-ui-" + Date.now() + "-" + Math.random().toString(16).slice(2));
  try {
    const rollout = await fetchJson("/v1/nodes/upgrade-rollouts", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": _upgradeActorHeader(), "Idempotency-Key": key },
      body: JSON.stringify(payload)
    });
    upgradeUi.rollout = rollout;
    const confirm = $("upgrade-confirm-dialog");
    if (confirm && confirm.open) void closeDialogSmooth(confirm);
    openUpgradeProgress(rollout);
    showToast("已创建批量 Agent 更新批次 " + (rollout.rollout_id || ""), "ok");
    void loadUpgradePlan(true);
  } catch (err) {
    const warning = $("upgrade-confirm-warning");
    if (warning) { warning.textContent = friendlyError(err); warning.hidden = false; }
    showToast("创建升级批次失败：" + friendlyError(err), "error");
  } finally {
    _syncUpgradeConfirmSelection();
  }
}

function upgradeProgressTaskHtml(task) {
  const status = String(task.status || "pending");
  const cls = ["failed", "rolled_back"].includes(status) ? "is-error" : (["succeeded"].includes(status) ? "is-ok" : (["downloading", "installing", "verifying", "draining"].includes(status) ? "is-busy" : ""));
  const from = task.from_version ? ("v" + task.from_version) : "—";
  const to = task.to_version ? ("v" + task.to_version) : "—";
  const phase = task.phase_message ? (" · " + task.phase_message) : "";
  const tail = task.output_tail ? '<pre class="upgrade-tail">' + esc(String(task.output_tail).slice(-1000)) + '</pre>' : "";
  return '<div class="upgrade-progress-task ' + cls + '" data-upgrade-task="' + esc(task.node_id || "") + '">' +
    '<div class="upgrade-progress-task-head"><strong>' + esc(task.node_id || "—") + '</strong>' +
    '<span class="upgrade-badge ' + (cls || "is-current") + '">' + esc(UPGRADE_NODE_LABELS[status] || status) + '</span></div>' +
    '<div class="upgrade-progress-task-meta">' + esc(from + " → " + to) + ' · 尝试 ' + esc(task.attempt_count || 0) + esc(phase) + '</div>' + tail + '</div>';
}

function _clearUpgradeArm() {
  if (upgradeUi.armedTimer) {
    window.clearTimeout(upgradeUi.armedTimer);
    upgradeUi.armedTimer = 0;
  }
  upgradeUi.armedAction = "";
  upgradeUi.armedRolloutId = "";
}

function _isUpgradeActionArmed(action, rolloutId) {
  return Boolean(
    action
    && rolloutId
    && upgradeUi.armedAction === String(action)
    && upgradeUi.armedRolloutId === String(rolloutId)
  );
}

function startUpgradePoll() {
  const rollout = upgradeUi.rollout;
  const active = Boolean(rollout && _UPGRADE_ACTIVE_ROLLOUT_STATES.has(String(rollout.status || "").toLowerCase()));
  const open = Boolean($("upgrade-progress-dialog")?.open || $("platform-upgrade-dialog")?.open);
  if (!active || !open) { stopUpgradePoll(); return; }
  if (!upgradeUi.pollTimer) {
    upgradeUi.pollTimer = window.setInterval(() => { void refreshUpgradeRollout(); }, 3000);
  }
}

function renderUpgradeProgress(rollout) {
  const dialog = $("upgrade-progress-dialog");
  const body = $("upgrade-progress-body");
  if (!dialog || !body || !rollout) return;
  const status = String(rollout.status || "running").toLowerCase();
  const statusZh = UPGRADE_ROLLOUT_STATUS_ZH[status] || status;
  const rolloutId = String(rollout.rollout_id || "");
  const tasks = Array.isArray(rollout.tasks) ? rollout.tasks : [];
  const summary = rollout.summary && typeof rollout.summary === "object" ? rollout.summary : {};
  const retryable = tasks.some((task) => ["failed", "rolled_back", "skipped"].includes(String(task.status || "")));
  const terminal = _UPGRADE_TERMINAL_ROLLOUT_STATES.has(status);
  const total = Math.max(tasks.length, Number(summary.total || 0));
  const doneCount = Number(summary.succeeded || 0) + Number(summary.failed || 0) + Number(summary.rolled_back || 0) + Number(summary.skipped || 0) + Number(summary.cancelled || 0);
  const pct = total > 0 ? Math.min(100, Math.round((doneCount / total) * 100)) : 0;
  const barCls = status === "completed" ? "is-ok" : (status === "partial_failed" || status === "failed" ? "is-error" : "");
  const cancelArmed = _isUpgradeActionArmed("cancel", rolloutId);
  const retryArmed = _isUpgradeActionArmed("retry-failed", rolloutId);
  body.innerHTML =
    '<div class="upgrade-progress-head"><div><strong>' + esc(rolloutId) + '</strong>' +
    '<p class="field-hint">目标 v' + esc(rollout.target_version || "—") + ' · ' + esc(rollout.actor_name || "admin") + '</p></div>' +
    '<span class="upgrade-badge ' + (terminal ? (status === "completed" ? "is-ok" : "is-error") : "is-busy") + '">' + esc(statusZh) + '</span></div>' +
    '<div class="upgrade-progress-bar-wrap">' +
      '<progress class="pu-progress ' + barCls + '" max="100" value="' + (total > 0 ? pct : 0) + '" aria-label="批量升级整体进度"></progress>' +
      '<span class="pu-progress-text">已完成 ' + doneCount + ' / ' + (total || 0) + ' 台（' + pct + '%）</span>' +
    '</div>' +
    '<div class="upgrade-progress-stats">' +
      '<span>成功 <b>' + esc(summary.succeeded || 0) + '</b></span>' +
      '<span>失败 <b>' + esc(summary.failed || 0) + '</b></span>' +
      '<span>回滚 <b>' + esc(summary.rolled_back || 0) + '</b></span>' +
      '<span>跳过 <b>' + esc(summary.skipped || 0) + '</b></span>' +
      '<span>进行中 <b>' + esc(summary.in_flight || 0) + '</b></span>' +
    '</div>' +
    '<div class="upgrade-progress-list">' + (tasks.length ? tasks.map(upgradeProgressTaskHtml).join("") : '<p class="field-hint">暂无节点任务。</p>') + '</div>' +
    '<div class="upgrade-progress-actions">' +
      (status === "running" ? '<button class="btn btn--secondary btn--small" type="button" data-upgrade-action="pause">暂停</button>' : "") +
      (status === "paused" ? '<button class="btn btn--primary btn--small" type="button" data-upgrade-action="resume">继续</button>' : "") +
      ((status === "running" || status === "paused") ? '<button class="btn ' + (cancelArmed ? "btn--danger" : "btn--danger-ghost") + ' btn--small" type="button" data-upgrade-action="cancel">' + (cancelArmed ? "确认取消批次" : "取消批次") + '</button>' : "") +
      ((retryable && ["paused", "partial_failed", "failed", "completed"].includes(status)) ? '<button class="btn ' + (retryArmed ? "btn--danger" : "btn--primary") + ' btn--small" type="button" data-upgrade-action="retry-failed">' + (retryArmed ? "确认重试失败节点" : "重试失败节点") + '</button>' : "") +
      '<button class="btn btn--secondary btn--small" type="button" data-upgrade-refresh="1">刷新状态</button>' +
      '<button class="btn btn--ghost btn--small" type="button" data-close-upgrade-progress>关闭</button>' +
    '</div>';
}

function stopUpgradePoll() {
  if (upgradeUi.pollTimer) {
    window.clearInterval(upgradeUi.pollTimer);
    upgradeUi.pollTimer = 0;
  }
}

function resetUpgradeUiState() {
  stopUpgradePoll();
  _clearUpgradeArm();
  window.clearTimeout(upgradeUi.rolloutEventTimer);
  window.clearTimeout(upgradeUi.planEventTimer);
  upgradeUi.rolloutEventTimer = 0;
  upgradeUi.planEventTimer = 0;
  upgradeUi.plan = null;
  upgradeUi.planLoadedAt = 0;
  upgradeUi.rollout = null;
  upgradeUi.selectedNodeId = "";
  ["upgrade-confirm-dialog", "upgrade-progress-dialog"].forEach((id) => {
    const dlg = $(id);
    if (dlg && dlg.open) dlg.close();
  });
  renderUpgradeBanner();
}

async function refreshUpgradeRollout() {
  const rollout = upgradeUi.rollout;
  if (!rollout || !rollout.rollout_id) return;
  try {
    const fresh = await fetchJson("/v1/nodes/upgrade-rollouts/" + encodeURIComponent(String(rollout.rollout_id)));
    upgradeUi.rollout = fresh;
    if (_UPGRADE_TERMINAL_ROLLOUT_STATES.has(String(fresh.status || "").toLowerCase())) {
      if (upgradeUi.armedAction === "cancel") _clearUpgradeArm();
      stopUpgradePoll();
      void loadUpgradePlan(true);
    }
    renderUpgradeProgress(fresh);
    renderUpgradeBanner();
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
  } catch (_err) {
    // Keep the last rendered board; the next poll/SSE refresh will retry.
  }
}

function openUpgradeProgress(rollout) {
  upgradeUi.rollout = rollout;
  _clearUpgradeArm();
  const dialog = $("upgrade-progress-dialog");
  if (!dialog) return;
  renderUpgradeProgress(rollout);
  if (!dialog.open) dialog.showModal();
  startUpgradePoll();
}

async function openUpgradeProgressById(rolloutId) {
  const id = String(rolloutId || "").trim();
  if (!id) return;
  try {
    const rollout = await fetchJson("/v1/nodes/upgrade-rollouts/" + encodeURIComponent(id));
    openUpgradeProgress(rollout);
  } catch (err) {
    showToast("获取 Agent 升级批次失败：" + friendlyError(err), "error");
  }
}

async function runUpgradeAction(action, triggerBtn) {
  const rollout = upgradeUi.rollout;
  if (!rollout || !rollout.rollout_id) return false;
  const rolloutId = String(rollout.rollout_id);
  const confirmSpec = action === "retry-failed"
    ? { hint: "将重置失败、回滚或跳过节点并生成新的升级尝试，请再次点击确认。" }
    : action === "cancel"
      ? { hint: "取消批次会停止派发新节点并等待在途安装收敛，请再次点击确认。" }
      : null;
  if (confirmSpec && !_isUpgradeActionArmed(action, rolloutId)) {
    _clearUpgradeArm();
    upgradeUi.armedAction = String(action);
    upgradeUi.armedRolloutId = rolloutId;
    upgradeUi.armedTimer = window.setTimeout(() => {
      _clearUpgradeArm();
      if ($("upgrade-progress-dialog")?.open && upgradeUi.rollout) renderUpgradeProgress(upgradeUi.rollout);
      if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
    }, 6000);
    if ($("upgrade-progress-dialog")?.open) renderUpgradeProgress(rollout);
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
    showToast(confirmSpec.hint, "info");
    return false;
  }
  _clearUpgradeArm();
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const fresh = await fetchJson("/v1/nodes/upgrade-rollouts/" + encodeURIComponent(rolloutId) + "/" + encodeURIComponent(action), {
      method: "POST",
      headers: { "X-Actor": _upgradeActorHeader() }
    });
    upgradeUi.rollout = fresh;
    renderUpgradeProgress(fresh);
    renderUpgradeBanner();
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
    startUpgradePoll();
    const statusKey = String(fresh.status || action).toLowerCase();
    showToast("批次状态已更新：" + (UPGRADE_ROLLOUT_STATUS_ZH[statusKey] || fresh.status || action), "ok");
    return true;
  } catch (err) {
    showToast("批次操作失败：" + friendlyError(err), "error");
    if ($("upgrade-progress-dialog")?.open && upgradeUi.rollout) renderUpgradeProgress(upgradeUi.rollout);
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
    return false;
  } finally {
    if (triggerBtn) triggerBtn.disabled = false;
  }
}

function wireUpgradeEvents() {
  const all = $("btn-upgrade-all");
  if (all) all.addEventListener("click", () => {
    if (upgradeUi.rollout && _UPGRADE_ACTIVE_ROLLOUT_STATES.has(String(upgradeUi.rollout.status || "").toLowerCase())) {
      openUpgradeProgress(upgradeUi.rollout);
    } else {
      openUpgradeConfirmDialog("");
    }
  });
  const confirmDlg = $("upgrade-confirm-dialog");
  if (confirmDlg && typeof bindDialogLightDismiss === "function") bindDialogLightDismiss(confirmDlg);
  if (confirmDlg) {
    confirmDlg.addEventListener("change", (ev) => {
      if (ev.target instanceof Element && ev.target.matches("[data-upgrade-select]")) {
        _syncUpgradeConfirmSelection();
      }
    });
    confirmDlg.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      if (el.closest("#btn-upgrade-toggle-all")) {
        const boxes = Array.from(confirmDlg.querySelectorAll("[data-upgrade-select]:not(:disabled)"));
        const allChecked = boxes.length > 0 && boxes.every((b) => b.checked);
        boxes.forEach((b) => { b.checked = !allChecked; });
        _syncUpgradeConfirmSelection();
        return;
      }
      if (el.closest("[data-open-platform-upgrade-from-ota]")) {
        void closeDialogSmooth(confirmDlg);
        if (typeof openPlatformUpgradeModal === "function") void openPlatformUpgradeModal();
      }
    });
  }
  const confirm = $("btn-upgrade-confirm");
  if (confirm) confirm.addEventListener("click", () => { void submitUpgradeRollout(); });
  ["btn-upgrade-confirm-cancel", "btn-upgrade-confirm-cancel-footer"].forEach((id) => {
    const cancel = $(id);
    if (cancel) cancel.addEventListener("click", () => { const dialog = $("upgrade-confirm-dialog"); if (dialog) void closeDialogSmooth(dialog); });
  });
  const progress = $("upgrade-progress-dialog");
  if (progress) {
    if (typeof bindDialogLightDismiss === "function") bindDialogLightDismiss(progress);
    progress.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const action = el.closest("[data-upgrade-action]");
      if (action) { void runUpgradeAction(String(action.getAttribute("data-upgrade-action") || ""), action); return; }
      if (el.closest("[data-upgrade-refresh]")) { void refreshUpgradeRollout(); void loadUpgradePlan(true); return; }
      if (el.closest("[data-close-upgrade-progress]")) void closeDialogSmooth(progress);
    });
    progress.addEventListener("close", () => {
      if (!$("platform-upgrade-dialog")?.open) {
        _clearUpgradeArm();
        stopUpgradePoll();
      }
      const status = String((upgradeUi.rollout && upgradeUi.rollout.status) || "").toLowerCase();
      if (!_UPGRADE_ACTIVE_ROLLOUT_STATES.has(status) && !$("platform-upgrade-dialog")?.open) {
        upgradeUi.rollout = null;
      }
      renderUpgradeBanner();
    });
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("inferbench:auth-expired", () => resetUpgradeUiState());
  }
}

function renderUpgradeUi() {
  const isOffline = String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
  if (isOffline) {
    const banner = $("upgrade-drift-banner");
    if (banner) banner.hidden = true;
    return;
  }
  renderUpgradeBanner();
  if (state.connected && upgradeIsAdmin() && state.view === "nodes") void loadUpgradePlan(false);
  const progress = $("upgrade-progress-dialog");
  if (progress && progress.open && upgradeUi.rollout) renderUpgradeProgress(upgradeUi.rollout);
}

function handleUpgradeEvent(event) {
  if (!event || !String(event.type || "").startsWith("upgrade_")) return;
  const rolloutId = String(event.rollout_id || "");
  if (rolloutId && upgradeUi.rollout && String(upgradeUi.rollout.rollout_id || "") === rolloutId) {
    window.clearTimeout(upgradeUi.rolloutEventTimer);
    upgradeUi.rolloutEventTimer = window.setTimeout(() => { void refreshUpgradeRollout(); }, 120);
  }
  window.clearTimeout(upgradeUi.planEventTimer);
  upgradeUi.planEventTimer = window.setTimeout(() => { void loadUpgradePlan(true); }, 300);
}
