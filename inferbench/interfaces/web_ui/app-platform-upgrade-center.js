"use strict";
/* Unified Platform & Cluster Update Center: dual tabs, interactive Agent OTA pane, confirm card, focus mode & global banner. */

function puPickInitialTab(ctx) {
  const c = ctx || {};
  const st = c.status;
  const platActive = Boolean(st && ["launching", "running", "restarting"].includes(String(st.status || "")));
  const platFailed = Boolean(st && ["failed", "rolled_back"].includes(String(st.status || "")));
  const otaActive = Boolean(c.globalOtaActive) || Boolean(st && st.agent_rollout && ["running", "paused", "cancelling"].includes(String(st.agent_rollout.status || "").toLowerCase()));
  if (platActive || platFailed || c.needsPageReload || c.hasUpgradePkg) return "control";
  if (otaActive || Number(c.driftedCount || 0) > 0) return "agents";
  return "control";
}

function puSetCenterTab(tab) {
  const target = tab === "agents" ? "agents" : "control";
  if (typeof platformUpgradeState !== "undefined") {
    platformUpgradeState.activeTab = target;
    platformUpgradeState.confirmOpen = false;
  }
  const dlg = $("platform-upgrade-dialog");
  if (dlg) {
    dlg.querySelectorAll("[data-pu-tab-btn]").forEach((btn) => {
      const on = btn.getAttribute("data-pu-tab-btn") === target;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
  }
  const ctrlPane = $("pu-pane-control");
  const agentsPane = $("pu-pane-agents");
  if (ctrlPane) ctrlPane.hidden = target !== "control";
  if (agentsPane) agentsPane.hidden = target !== "agents";
  const footer = $("pu-footer-control");
  if (footer) footer.hidden = target !== "control";
  if (target === "agents") {
    if (typeof puRenderAgentsTab === "function") puRenderAgentsTab();
  }
  if (typeof puRenderConfirmBar === "function") puRenderConfirmBar();
}

function puSyncTabBadges(ctx) {
  const c = ctx || {};
  const ctrlBadge = $("pu-tab-badge-control");
  const agentsBadge = $("pu-tab-badge-agents");
  if (ctrlBadge) {
    const platActive = Boolean(c.status && ["launching", "running", "restarting"].includes(String(c.status.status || "")));
    const platFail = Boolean(c.status && ["failed", "rolled_back"].includes(String(c.status.status || "")));
    const txt = platActive ? "升级中" : (c.needsPageReload ? "待刷新" : (platFail ? "需处理" : (c.hasUpgradePkg ? "可升级" : "")));
    ctrlBadge.hidden = !txt;
    ctrlBadge.textContent = txt;
    ctrlBadge.className = `pu-tab-badge${platFail ? " is-danger" : (platActive || c.needsPageReload ? " is-warn" : (c.hasUpgradePkg ? " is-ok" : ""))}`;
  }
  if (agentsBadge) {
    const otaActive = Boolean(c.otaActive);
    const drifted = Math.max(0, Number(c.driftedCount || 0));
    const txt = otaActive ? "OTA中" : (drifted > 0 ? String(drifted) : "");
    agentsBadge.hidden = !txt;
    agentsBadge.textContent = txt;
    agentsBadge.className = `pu-tab-badge${otaActive ? " is-warn" : (drifted > 0 ? " is-info" : "")}`;
  }
}

function puRenderConfirmBar(ctx) {
  const bar = $("pu-confirm-bar");
  if (!bar) return;
  const st = typeof platformUpgradeState !== "undefined" ? platformUpgradeState : null;
  const c = ctx || (st ? {
    open: Boolean(st.confirmOpen && st.activeTab !== "agents"),
    selectedPkg: typeof _puSelectedPkg === "function" ? _puSelectedPkg() : null,
    currentVersion: st.currentVersion,
    hostArch: st.hostArch,
    autoAgents: Boolean($("pu-opt-auto-agents")?.checked),
    allowDowngrade: Boolean($("pu-opt-downgrade")?.checked),
    canary: Boolean($("pu-opt-canary")?.checked),
    concurrency: $("pu-opt-concurrency")?.value || 2,
    busyPolicy: $("pu-opt-busy-policy")?.value || "drain_wait",
    planRows: (typeof upgradeUi !== "undefined" && upgradeUi.plan && Array.isArray(upgradeUi.plan.nodes)) ? upgradeUi.plan.nodes : [],
  } : { open: false });
  if (!c.open || !c.selectedPkg) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const pkg = c.selectedPkg;
  const toVer = String(pkg.inferbench_version || pkg.version || "?");
  const sha = String(pkg.sha256 || "").slice(0, 12);
  const rows = Array.isArray(c.planRows) ? c.planRows : [];
  const coCount = rows.filter((r) => r.co_located).length;
  const outdatedCount = rows.filter((r) => r.classification === "eligible").length;
  const policyText = c.autoAgents
    ? `控制面通过后自动滚动升级 ${outdatedCount || "过期"} 台节点 Agent（${c.canary ? "金丝雀先行" : "并行"} · 并发 ${c.concurrency} · ${c.busyPolicy === "skip" ? "跳过忙节点" : "排空等待"}）`
    : "仅升级控制面（过期节点 Agent 稍后可在「节点 Agent OTA」手动触发）";
  bar.hidden = false;
  bar.innerHTML = `
    <div class="pu-confirm-copy">
      <strong>确认执行平台原地升级：v${_puEsc(c.currentVersion || "?")} → v${_puEsc(toVer)}${c.allowDowngrade ? "（降级）" : ""}</strong>
      <ul class="pu-confirm-facts">
        <li>安装包：<code>${_puEsc(pkg.filename)}</code>${sha ? ` · SHA-256 <code>${_puEsc(sha)}</code>` : ""}</li>
        <li>影响与保障：控制面将短暂重启约 <b>15–45 秒</b>${coCount ? `（含 ${coCount} 台同宿 Agent）` : ""}；升级前采集 SQLite/配置静态快照，健康检查失败将触发 <b>60s 自动回滚</b>。</li>
        <li>Agent 策略：${_puEsc(policyText)}</li>
      </ul>
    </div>
    <div class="pu-confirm-actions">
      <button class="btn btn--ghost btn--small" type="button" data-pu-confirm-cancel="1">取消</button>
      <button class="btn btn--danger btn--small" type="button" id="btn-pu-confirm-exec" data-pu-confirm-exec="1">确认立即执行升级</button>
    </div>`;
}

function puApplyFocusMode(opts) {
  const o = opts || {};
  const dlg = $("platform-upgrade-dialog");
  if (!dlg) return;
  const isActive = Boolean(o.active);
  const expandConfig = Boolean(o.expandConfig);
  const draftNew = Boolean(o.draftNewRun);
  const configEls = [
    $("pu-panel-pkg"),
    $("pu-panel-readiness"),
    $("pu-panel-strategy"),
  ].filter(Boolean);
  const statusTitle = $("pu-status-panel-title");
  const toggleBtn = $("btn-pu-toggle-config");
  const statusPanel = $("pu-panel-status");
  const collapse = isActive && !expandConfig;
  configEls.forEach((el) => { el.hidden = collapse; });
  if (toggleBtn) {
    toggleBtn.hidden = !isActive;
    toggleBtn.textContent = expandConfig ? "收起配置" : "展开配置";
  }
  if (statusTitle) {
    statusTitle.textContent = isActive
      ? "正在执行控制面升级（实时进度）"
      : (draftNew ? "最近一次升级记录" : "4. 执行状态与结果");
  }
  if (statusPanel) {
    statusPanel.classList.toggle("is-focused", isActive);
    statusPanel.classList.toggle("is-history", draftNew && !isActive);
  }
}

function puDetectMissingAgentArches(plan) {
  if (!plan || !Array.isArray(plan.nodes)) return [];
  const missing = new Set();
  plan.nodes.forEach((row) => {
    if (String(row.classification || "") === "blocked") {
      const arch = String(row.arch || "").trim();
      missing.add(arch || "unknown");
    }
  });
  return Array.from(missing).sort();
}

function puRenderAgentsTab(ctx) {
  const pane = $("pu-pane-agents");
  if (!pane) return;
  const c = ctx || {};
  const plan = c.plan !== undefined ? c.plan : (typeof upgradeUi !== "undefined" ? upgradeUi.plan : null);
  const rollout = c.rollout !== undefined
    ? c.rollout
    : (typeof upgradeUi !== "undefined" && upgradeUi.rollout ? upgradeUi.rollout : null);
  const status = rollout ? String(rollout.status || "").toLowerCase() : "";
  const isActiveRollout = ["running", "paused", "cancelling"].includes(status);
  const assocRolloutId = typeof platformUpgradeState !== "undefined" && platformUpgradeState.status
    ? String(platformUpgradeState.status.rollout_id || "")
    : "";
  const showBoard = Boolean(rollout && rollout.rollout_id && (isActiveRollout || rollout.rollout_id === assocRolloutId || c.showRollout));

  if (showBoard) {
    const tasks = Array.isArray(rollout.tasks) ? rollout.tasks : [];
    const summary = rollout.summary && typeof rollout.summary === "object" ? rollout.summary : {};
    const statusMap = (typeof UPGRADE_ROLLOUT_STATUS_ZH !== "undefined" && UPGRADE_ROLLOUT_STATUS_ZH) || {
      running: "进行中", paused: "已暂停", cancelling: "正在取消", cancelled: "已取消",
      completed: "已完成", failed: "失败", partial_failed: "部分失败",
    };
    const retryable = tasks.some((t) => ["failed", "rolled_back", "skipped"].includes(String(t.status || "")));
    const terminal = ["completed", "partial_failed", "failed", "cancelled"].includes(status);
    const total = Math.max(tasks.length, Number(summary.total || 0));
    const done = Number(summary.succeeded || 0) + Number(summary.failed || 0) + Number(summary.rolled_back || 0) + Number(summary.skipped || 0) + Number(summary.cancelled || 0);
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    const barCls = status === "completed" ? "is-ok" : ((status === "partial_failed" || status === "failed") ? "is-error" : "");
    const taskFn = typeof upgradeProgressTaskHtml === "function"
      ? upgradeProgressTaskHtml
      : ((t) => `<div class="upgrade-progress-task"><strong>${_puEsc(t.node_id || "")}</strong> · ${_puEsc(t.status || "")}</div>`);
    const actions = [];
    if (status === "running") actions.push(`<button class="btn btn--secondary btn--small" type="button" data-pu-ota-action="pause">暂停</button>`);
    if (status === "paused") actions.push(`<button class="btn btn--primary btn--small" type="button" data-pu-ota-action="resume">继续</button>`);
    if (status === "running" || status === "paused") actions.push(`<button class="btn btn--danger-ghost btn--small" type="button" data-pu-ota-action="cancel">取消批次</button>`);
    if (retryable && ["paused", "partial_failed", "failed", "completed"].includes(status)) {
      actions.push(`<button class="btn btn--primary btn--small" type="button" data-pu-ota-action="retry-failed">重试失败节点</button>`);
    }
    actions.push(`<button class="btn btn--secondary btn--small" type="button" data-pu-ota-refresh="1">刷新进度</button>`);
    if (terminal) actions.push(`<button class="btn btn--ghost btn--small" type="button" data-pu-ota-back-plan="1">返回节点清单</button>`);
    const reloadHint = (typeof platformUpgradeState !== "undefined" && platformUpgradeState.needsPageReload)
      ? `<div class="pu-complete-banner"><span>控制面已升级完成，建议刷新页面加载新版界面。</span><button class="btn btn--primary btn--small" id="btn-pu-reload" type="button">刷新页面</button></div>`
      : "";
    pane.innerHTML = reloadHint + `
      <section class="deploy-panel pu-panel">
        <div class="upgrade-progress-head">
          <div><strong>批次 ${_puEsc(rollout.rollout_id)}</strong><p class="field-hint">目标 v${_puEsc(rollout.target_version || "—")} · ${_puEsc(rollout.actor_name || "admin")}</p></div>
          <span class="upgrade-badge ${terminal ? (status === "completed" ? "is-ok" : "is-error") : "is-busy"}">${_puEsc(statusMap[status] || status)}</span>
        </div>
        <div class="upgrade-progress-bar-wrap">
          <progress class="pu-progress ${barCls}" max="100" value="${total > 0 ? pct : 0}" aria-label="Agent 批量升级进度"></progress>
          <span class="pu-progress-text">已完成 ${done} / ${total || 0} 台（${pct}%）</span>
        </div>
        <div class="upgrade-progress-stats">
          <span>成功 <b>${_puEsc(summary.succeeded || 0)}</b></span>
          <span>失败 <b>${_puEsc(summary.failed || 0)}</b></span>
          <span>回滚 <b>${_puEsc(summary.rolled_back || 0)}</b></span>
          <span>跳过 <b>${_puEsc(summary.skipped || 0)}</b></span>
          <span>进行中 <b>${_puEsc(summary.in_flight || 0)}</b></span>
        </div>
        <div class="upgrade-progress-list">${tasks.length ? tasks.map(taskFn).join("") : '<p class="field-hint">暂无节点任务。</p>'}</div>
        <div class="upgrade-progress-actions">${actions.join("")}</div>
      </section>`;
    return;
  }

  if (!plan) {
    pane.innerHTML = `<section class="deploy-panel pu-panel"><div class="muted pu-pkg-empty">正在加载节点 Agent 升级计划…</div></section>`;
    return;
  }

  const rows = Array.isArray(plan.nodes) ? plan.nodes : [];
  const eligible = rows.filter((r) => r.classification === "eligible");
  const blockedNodes = rows.filter((r) => ["offline", "blocked", "co_located", "ahead", "up_to_date"].includes(r.classification));
  const missingArches = puDetectMissingAgentArches(plan);
  const packages = Array.isArray(plan.packages) ? plan.packages : [];

  const pkgHtml = packages.length
    ? `<div class="upgrade-package-list">${packages.map((p) => `<div class="upgrade-package"><strong>${_puEsc(p.arch || "unknown")} · v${_puEsc(p.inferbench_version || plan.target_version || "—")}</strong><span class="upgrade-mono">${_puEsc(p.filename || "—")}</span><span class="field-hint">${_puEsc(_puFmtBytes(p.size_bytes || 0))}</span></div>`).join("")}</div>`
    : "";
  const missingHtml = (!packages.length || missingArches.length > 0)
    ? `<div class="upgrade-warning">${missingArches.length ? `缺少以下架构的目标版本 Agent 种子包：<b>${_puEsc(missingArches.join(" / "))}</b>。` : "未找到目标版本的完整 canonical Agent 种子包。"}可上传 All-in-One 平台包自动同步双架构种子库，或前往节点部署弹窗单独上传 Agent 包。<div class="upgrade-empty-pkg-actions"><button class="btn btn--secondary btn--small" type="button" data-pu-tab="control">前往控制面升级上传包</button><button class="btn btn--ghost btn--small" type="button" data-pu-nav-upload-agent="1">上传独立 Agent 包</button></div></div>`
    : "";

  const groupHtml = (title, list, selectable) => {
    if (!list.length) return "";
    return `<section class="upgrade-confirm-group"><h3>${_puEsc(title)} <span class="upgrade-count">${list.length}</span></h3><div class="upgrade-node-list">${list.map((r) => {
      const nid = String(r.node_id || "");
      const detail = [
        r.arch || "", `v${r.agent_version || "?"}`,
        r.busy ? "当前实验中" : "", r.co_located ? "随控制面同步" : "",
        r.classification === "blocked" ? "缺少匹配架构包" : "",
        r.classification === "offline" ? "离线/待上线" : "",
        r.classification === "up_to_date" ? "已是最新" : "",
      ].filter(Boolean).join(" · ");
      return `<label class="upgrade-node-row${selectable ? "" : " is-disabled"}"><input type="checkbox" data-pu-agent-select="${_puEsc(nid)}"${selectable ? " checked" : " disabled"}><span><strong>${_puEsc(nid)}</strong><small>${_puEsc(detail || "—")}</small></span></label>`;
    }).join("")}</div></section>`;
  };

  pane.innerHTML = `
    <section class="deploy-panel pu-panel">
      <div class="deploy-panel-head">
        <span class="deploy-panel-title">目标版本 v${_puEsc(plan.target_version || "—")} · ${eligible.length} / ${rows.length} 台可升级</span>
        <button class="btn btn--ghost btn--small" type="button" data-pu-ota-refresh-plan="1">刷新计划</button>
      </div>
      ${pkgHtml}${missingHtml}
      ${eligible.length ? groupHtml("可一键免 SSH OTA 升级", eligible, true) : `<div class="muted pu-pkg-empty">当前没有需要在线滚动升级的过期节点。</div>`}
      ${groupHtml("离线 / 阻塞 / 同宿同步 / 已是最新", blockedNodes, false)}
      ${eligible.length ? `
        <div class="upgrade-options">
          <label><input id="pu-agent-canary" type="checkbox" checked> 金丝雀优先</label>
          <label>并发 <select id="pu-agent-concurrency"><option>1</option><option selected>2</option><option>3</option><option>4</option><option>6</option><option>8</option></select></label>
          <label>忙碌策略 <select id="pu-agent-busy"><option value="skip">跳过忙节点</option><option value="drain_wait" selected>排空等待</option></select></label>
        </div>
        <div class="pu-agents-footer">
          <button class="btn btn--primary btn--small" type="button" id="btn-pu-launch-agent-ota" data-pu-launch-agent-ota="1">确认更新 ${eligible.length} 台节点 Agent</button>
        </div>` : ""}
    </section>`;
}

function puRefreshCenterAgentsIfOpen() {
  const dlg = $("platform-upgrade-dialog");
  if (!dlg || !dlg.open) return;
  if (typeof platformUpgradeState !== "undefined" && platformUpgradeState.activeTab === "agents") {
    puRenderAgentsTab();
  }
}

function puSyncGlobalBanner(ctx) {
  const banner = $("pu-global-banner");
  if (!banner) return;
  const c = ctx || {};
  const isAdminUser = typeof isAdmin === "function" ? isAdmin() : true;
  if (!isAdminUser) { banner.hidden = true; banner.innerHTML = ""; return; }
  const st = c.status;
  const active = Boolean(st && ["launching", "running", "restarting"].includes(String(st.status || "")));
  if (active) {
    const tb = typeof puStatusTextAndBadge === "function" ? puStatusTextAndBadge(st) : { label: "升级执行中" };
    const disc = Number(c.disconnectedCount || 0);
    const msg = disc > 0
      ? `控制面正在重启并恢复服务（自动重连第 ${disc} 次），期间暂无需刷新页面。`
      : `控制面原地升级进行中：${st.phase_detail || tb.label}。`;
    banner.hidden = false;
    banner.className = "pu-global-banner is-active";
    banner.innerHTML = `<span>${_puEsc(msg)}</span><button class="btn btn--secondary btn--small" type="button" data-pu-global-open="control">查看实时进度</button>`;
    return;
  }
  if (c.needsPageReload) {
    const ver = (st && (st.new_version || st.target_version)) || c.currentVersion || "";
    banner.hidden = false;
    banner.className = "pu-global-banner is-reload";
    banner.innerHTML = `<span>控制面已升级至 <b>v${_puEsc(ver || "新版")}</b>，请刷新页面加载新版 Web UI 静态资源以避免接口撕裂。</span><div class="pu-global-banner-actions"><button class="btn btn--ghost btn--small" type="button" data-pu-global-open="control">查看验收结果</button><button class="btn btn--primary btn--small" type="button" data-pu-global-reload="1">立即刷新页面</button></div>`;
    return;
  }
  banner.hidden = true;
  banner.innerHTML = "";
}

async function puLaunchAgentsOtaFromCenter() {
  const pane = $("pu-pane-agents");
  if (!pane) return;
  const nodeIds = Array.from(pane.querySelectorAll("[data-pu-agent-select]:checked"))
    .map((el) => String(el.getAttribute("data-pu-agent-select") || ""))
    .filter(Boolean);
  if (!nodeIds.length) { showToast("请至少选择一台可升级节点。", "error"); return; }
  const plan = typeof upgradeUi !== "undefined" ? upgradeUi.plan : null;
  const key = (window.crypto && typeof window.crypto.randomUUID === "function")
    ? `upg-ui-${window.crypto.randomUUID()}`
    : `upg-ui-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  const actor = typeof _puSafeActorHeader === "function" ? _puSafeActorHeader() : "human";
  try {
    const rollout = await fetchJson("/v1/nodes/upgrade-rollouts", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": actor, "Idempotency-Key": key },
      body: JSON.stringify({
        node_ids: nodeIds, all_outdated: false,
        target_version: String((plan && plan.target_version) || (typeof platformUpgradeState !== "undefined" && platformUpgradeState.currentVersion) || ""),
        canary_first: Boolean($("pu-agent-canary")?.checked),
        max_concurrency: Number($("pu-agent-concurrency")?.value || 2),
        busy_policy: String($("pu-agent-busy")?.value || "drain_wait"),
        drain_timeout_sec: 1800, failure_threshold: 1, allow_downgrade: false,
      }),
    });
    if (typeof upgradeUi !== "undefined") upgradeUi.rollout = rollout;
    if (typeof renderUpgradeBanner === "function") renderUpgradeBanner();
    puRenderAgentsTab({ rollout, showRollout: true });
    if (typeof _puEnsurePolling === "function") _puEnsurePolling();
    showToast(`已创建批量 Agent 更新批次 ${rollout.rollout_id || ""}`, "ok");
  } catch (err) {
    showToast(`创建 Agent OTA 批次失败：${friendlyError(err)}`, "error");
  }
}

function puOpenAgentUploadEntry(dlg) {
  if (dlg && dlg.open) dlg.close();
  if (typeof setView === "function") setView("nodes");
  if (typeof openAddNodeDialog === "function") openAddNodeDialog(null, "ssh");
  window.setTimeout(() => { $("btn-upload-agent-pkg")?.focus?.(); }, 120);
}

function puHandleCenterDialogClick(ev, dlg) {
  const el = ev.target instanceof Element ? ev.target : null;
  if (!el) return;
  const tabBtn = el.closest("[data-pu-tab-btn]") || el.closest("[data-pu-tab]");
  if (tabBtn) { puSetCenterTab(tabBtn.getAttribute("data-pu-tab-btn") || tabBtn.getAttribute("data-pu-tab") || "control"); return; }
  const delBtn = el.closest("[data-pu-delete-pkg]");
  if (delBtn) { ev.preventDefault(); ev.stopPropagation(); if (typeof handleDeletePlatformInstaller === "function") void handleDeletePlatformInstaller(delBtn.getAttribute("data-pu-delete-pkg")); return; }
  if (el.closest("[data-pu-retry-readiness]")) { if (typeof refreshPlatformUpgradeReadiness === "function") void refreshPlatformUpgradeReadiness(); return; }
  if (el.closest("[data-pu-confirm-cancel]")) { if (typeof platformUpgradeState !== "undefined") platformUpgradeState.confirmOpen = false; puRenderConfirmBar(); return; }
  if (el.closest("[data-pu-confirm-exec]")) { if (typeof handleStartPlatformUpgrade === "function") void handleStartPlatformUpgrade(true); return; }
  if (el.closest("[data-pu-nav-upload-agent]")) { puOpenAgentUploadEntry(dlg); return; }
  if (el.closest("[data-pu-ota-refresh-plan]")) { if (typeof loadUpgradePlan === "function") void loadUpgradePlan(true).then(() => puRefreshCenterAgentsIfOpen()); return; }
  if (el.closest("[data-pu-ota-refresh]")) { if (typeof refreshUpgradeRollout === "function") void refreshUpgradeRollout(); return; }
  if (el.closest("[data-pu-ota-back-plan]")) { if (typeof upgradeUi !== "undefined") upgradeUi.rollout = null; puRenderAgentsTab({ showRollout: false }); return; }
  if (el.closest("[data-pu-launch-agent-ota]")) { void puLaunchAgentsOtaFromCenter(); return; }
  const otaAct = el.closest("[data-pu-ota-action]");
  if (otaAct && typeof runUpgradeAction === "function") { void runUpgradeAction(String(otaAct.getAttribute("data-pu-ota-action") || ""), otaAct).then(() => puRefreshCenterAgentsIfOpen()); return; }
  const navBtn = el.closest("[data-pu-nav]");
  if (navBtn) { const t = navBtn.getAttribute("data-pu-nav") || ""; if (dlg && dlg.open) dlg.close(); if (t && typeof setView === "function") setView(t); return; }
  if (el.closest("[data-pu-open-rollout-id]")) { puSetCenterTab("agents"); return; }
  const shaBtn = el.closest("[data-pu-copy-sha]");
  if (shaBtn) { ev.preventDefault(); ev.stopPropagation(); if (typeof copyTextWithToast === "function") copyTextWithToast(shaBtn.getAttribute("data-pu-copy-sha") || "", "SHA-256 校验值"); return; }
  const cmdBtn = el.closest("[data-pu-copy-cmd]");
  if (cmdBtn && typeof copyTextWithToast === "function") { copyTextWithToast(cmdBtn.getAttribute("data-pu-copy-cmd") || "", "手工升级命令"); return; }
  if (el.closest("#btn-pu-reload") && typeof window !== "undefined" && window.location) window.location.reload();
}
