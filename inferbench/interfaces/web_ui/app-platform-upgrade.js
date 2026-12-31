"use strict";
/* Platform All-in-One in-place upgrade UI controller (v2.6+ unified Update Center). */

const INSTALLER_FILENAME_RE = /^inferbench-installer-(x86_64|aarch64)-[A-Za-z0-9._-]+\.tar\.gz$/;
const AGENT_FILENAME_RE = /^inferbench-agent-(x86_64|aarch64)-[A-Za-z0-9._-]+\.tar\.gz$/;
const _PU_ACTIVE_STATUSES = new Set(["launching", "running", "restarting"]);

const platformUpgradeState = {
  packages: [],
  hostArch: "",
  currentVersion: "",
  bootVersion: "",
  selectedFilename: "",
  status: null,
  preflight: null,
  readiness: null,
  readinessError: "",
  activeTab: "control",
  confirmOpen: false,
  expandConfig: false,
  draftNewRun: false,
  uploading: false,
  starting: false,
  deletingFilename: "", armedDeleteFilename: "", armedDeleteTimer: 0,
  uploadStallTimer: 0, uploadStallAborted: false,
  activeXhr: null,
  uploadStartedAt: 0,
  needsPageReload: false,
  pollTimer: null,
  readinessTimer: null,
  elapsedTimer: null,
  pollInFlight: false, pollQueued: false,
  disconnectedCount: 0,
  monitorInitialized: false,
};

function _puSafeActorHeader() {
  const raw = String((typeof state !== "undefined" && state.currentUser) || "human").trim();
  if (!raw || /[^\x20-\x7E]/.test(raw)) return "human";
  return raw;
}

function _puFormatBytes(n) {
  return typeof _puFmtBytes === "function" ? _puFmtBytes(n) : `${Math.max(0, Number(n || 0))} B`;
}

function _puFormatAgentOtaNote(note) {
  const raw = String(note || "").trim();
  if (!raw) return "";
  if (raw === "triggered") return "控制面升级完成，已自动触发节点 Agent 批量 OTA 升级。";
  if (raw === "no_outdated_agents") return "控制面升级完成，所有受管节点 Agent 均已是最新版本。";
  if (raw.startsWith("agent_ota_error:")) {
    const code = raw.slice("agent_ota_error:".length) || "UNKNOWN";
    return `控制面升级完成，但自动触发节点 Agent OTA 失败（${code}），请在「节点 Agent OTA」手动发起。`;
  }
  return raw;
}

function _puIsActiveStatus(st) {
  return Boolean(st && _PU_ACTIVE_STATUSES.has(st.status));
}

function isPlatformUpgradeActive() {
  return _puIsActiveStatus(platformUpgradeState.status);
}

function _puIsOtaInFlight(st) {
  const ota = st && st.agent_rollout;
  if (!ota || !ota.status) return false;
  return ["running", "paused", "cancelling"].includes(String(ota.status).toLowerCase());
}

function _puSelectedPkg() {
  return (platformUpgradeState.packages || []).find((p) => p.filename === platformUpgradeState.selectedFilename) || null;
}

function _puPlanRows() {
  return (typeof upgradeUi !== "undefined" && upgradeUi.plan && Array.isArray(upgradeUi.plan.nodes)) ? upgradeUi.plan.nodes : [];
}

function _puSetUploadNotice(html, tone) {
  const box = $("pu-upload-notice");
  if (!box) return;
  box.hidden = !html;
  box.innerHTML = html || "";
  box.className = `pu-upload-notice${tone ? " is-" + tone : ""}`;
}

function _puSetProgress(pct, text, opts) {
  const wrap = $("pu-upload-progress-wrap");
  const bar = $("pu-upload-progress-bar");
  const label = $("pu-upload-progress-text");
  const cancelBtn = $("btn-pu-upload-cancel");
  if (!wrap || !bar || !label) return;
  if (pct === null || pct === undefined) {
    wrap.hidden = true;
    if (cancelBtn) cancelBtn.hidden = true;
    return;
  }
  wrap.hidden = false;
  const indeterminate = Boolean(opts && opts.indeterminate);
  if (indeterminate) {
    bar.removeAttribute("value");
    bar.classList.remove("is-ok", "is-error");
  } else {
    const clamped = Math.max(0, Math.min(100, Math.round(pct)));
    bar.setAttribute("value", String(clamped));
    bar.value = clamped;
    bar.classList.toggle("is-ok", clamped >= 100 && Boolean(opts && opts.done));
  }
  label.textContent = text || `${Math.round(Number(pct) || 0)}%`;
  // Keep cancel button available while uploading (including 100% validation phase if user wants to abort client wait).
  if (cancelBtn) cancelBtn.hidden = !platformUpgradeState.uploading;
}

function _puSyncDropzoneCompact() {
  if (typeof puSyncDomPanel === "function") {
    puSyncDomPanel({
      dropzone: $("pu-upload-dropzone"),
      archHint: $("pu-upload-arch-hint"),
      hasPackages: (platformUpgradeState.packages || []).length > 0,
      uploading: platformUpgradeState.uploading,
      hostArch: platformUpgradeState.hostArch,
      readiness: platformUpgradeState.readiness,
      readinessError: platformUpgradeState.readinessError,
      preflight: platformUpgradeState.preflight,
      selectedPkg: _puSelectedPkg(),
      status: platformUpgradeState.status,
      draftNewRun: platformUpgradeState.draftNewRun,
      outdatedCount: _puPlanRows().filter((r) => r.classification === "eligible").length,
      rdPanel: $("pu-readiness-panel"),
      rdBadge: $("pu-readiness-badge"),
      stepper: $("pu-stepper"),
    });
  }
}

function _puSyncAdvancedSummary() {
  if (typeof puBuildAdvancedSummary !== "function") return;
  const res = puBuildAdvancedSummary({
    canary: $("pu-opt-canary")?.checked,
    concurrency: $("pu-opt-concurrency")?.value,
    busyPolicy: $("pu-opt-busy-policy")?.value,
    allowDowngrade: $("pu-opt-downgrade")?.checked,
    autoAgents: Boolean($("pu-opt-auto-agents")?.checked),
    outdatedCount: _puPlanRows().filter((r) => r.classification === "eligible").length,
  });
  const summaryEl = $("pu-advanced-summary");
  if (summaryEl) summaryEl.textContent = res.advText;
  const impactEl = $("pu-agent-impact-hint");
  if (impactEl) impactEl.textContent = res.impactText;
}

function _puClearUploadStall() {
  if (platformUpgradeState.uploadStallTimer) { window.clearTimeout(platformUpgradeState.uploadStallTimer); platformUpgradeState.uploadStallTimer = 0; }
}
function _puArmUploadStall(xhr, ms) {
  _puClearUploadStall();
  platformUpgradeState.uploadStallTimer = window.setTimeout(() => {
    platformUpgradeState.uploadStallAborted = true;
    try { xhr.abort(); } catch (_e) {}
  }, ms);
}

function renderPlatformInstallerList() {
  const container = $("pu-packages-list");
  if (!container) return;
  const pkgs = platformUpgradeState.packages || [];
  const hostArch = platformUpgradeState.hostArch || "";
  const curVer = platformUpgradeState.currentVersion || "";
  const prevSel = platformUpgradeState.selectedFilename;
  if (pkgs.length && (!prevSel || !pkgs.some((p) => p.filename === prevSel))) {
    const rec = typeof _puPickRecommendedPackage === "function"
      ? _puPickRecommendedPackage(pkgs, curVer, hostArch)
      : (pkgs.find((p) => !hostArch || p.arch === hostArch) || pkgs[0]);
    platformUpgradeState.selectedFilename = rec ? rec.filename : "";
  }
  if (platformUpgradeState.selectedFilename !== prevSel) platformUpgradeState.confirmOpen = false;
  const activePkg = _puIsActiveStatus(platformUpgradeState.status) ? String(platformUpgradeState.status.package_filename || "") : "";
  const pkgOpts = { activePkgFilename: activePkg, armedDeleteFilename: platformUpgradeState.armedDeleteFilename, deletingFilename: platformUpgradeState.deletingFilename };
  container.innerHTML = typeof puRenderPackageList === "function"
    ? puRenderPackageList(pkgs, platformUpgradeState.selectedFilename, curVer, hostArch, pkgOpts)
    : "";
  container.querySelectorAll('input[name="pu-package-radio"]').forEach((el) => {
    el.addEventListener("change", () => {
      platformUpgradeState.selectedFilename = el.value;
      platformUpgradeState.confirmOpen = false;
      _puClearDeleteArm();
      if (platformUpgradeState.status && !_puIsActiveStatus(platformUpgradeState.status) && platformUpgradeState.status.status !== "idle") {
        platformUpgradeState.draftNewRun = true;
      }
      const pkg = _puSelectedPkg();
      if (pkg && typeof _puClassifyPackageRelation === "function" && _puClassifyPackageRelation(pkg, curVer, hostArch).needsDowngradeFlag && !$("pu-opt-downgrade")?.checked) {
        const adv = $("pu-advanced-options");
        if (adv) adv.open = true;
      }
      renderPlatformInstallerList();
      renderPlatformUpgradeStatus();
    });
  });
  _puSyncDropzoneCompact();
  _puSyncStartButton();
  syncPlatformUpgradeEntry();
}

function _puSyncStartButton() {
  const btn = $("btn-pu-start");
  const footerSummary = $("pu-footer-summary");
  const active = _puIsActiveStatus(platformUpgradeState.status);
  const selectedPkg = _puSelectedPkg();
  const hostArch = platformUpgradeState.hostArch || "";
  const archMismatch = Boolean(selectedPkg && hostArch && selectedPkg.arch && selectedPkg.arch !== hostArch);
  let decision = {
    disabled: platformUpgradeState.uploading || platformUpgradeState.starting || active || !selectedPkg || archMismatch,
    buttonLabel: active ? "升级执行中…" : "开始平台原地升级",
    summaryText: archMismatch ? `所选安装包架构 (${selectedPkg.arch}) 与控制面主机架构 (${hostArch}) 不匹配` : (selectedPkg ? `已选择 ${selectedPkg.filename}` : "请选择或上传更新包"),
    summaryTone: archMismatch ? "is-danger" : "",
  };
  if (typeof puComputeActionSummary === "function") {
    decision = puComputeActionSummary({
      active,
      uploading: platformUpgradeState.uploading,
      starting: platformUpgradeState.starting,
      selectedPkg,
      currentVersion: platformUpgradeState.currentVersion,
      hostArch,
      allowDowngrade: Boolean($("pu-opt-downgrade")?.checked),
      autoAgents: Boolean($("pu-opt-auto-agents")?.checked),
      preflight: platformUpgradeState.preflight,
      readiness: platformUpgradeState.readiness,
      readinessError: platformUpgradeState.readinessError,
    });
  }
  if (btn) {
    btn.disabled = decision.disabled;
    btn.title = decision.disabled ? decision.summaryText : "";
    btn.textContent = decision.buttonLabel;
  }
  if (footerSummary) {
    footerSummary.textContent = decision.summaryText;
    footerSummary.className = `pu-footer-summary${decision.summaryTone ? " " + decision.summaryTone : " muted"}`;
  }
  const upBtn = $("btn-pu-upload");
  if (upBtn) {
    upBtn.disabled = platformUpgradeState.uploading || active;
    const lbl = upBtn.querySelector(".btn-label");
    if (lbl) lbl.textContent = platformUpgradeState.uploading ? "上传中..." : "上传 All-in-One 包";
  }
  if (typeof puRenderConfirmBar === "function") puRenderConfirmBar();
  _puSyncAdvancedSummary();
}

function _puSyncElapsedTimer() {
  const el = $("pu-status-elapsed");
  const st = platformUpgradeState.status;
  const active = _puIsActiveStatus(st);
  if (!active || !st || !st.started_at) {
    if (platformUpgradeState.elapsedTimer) { window.clearInterval(platformUpgradeState.elapsedTimer); platformUpgradeState.elapsedTimer = null; }
    if (el) el.hidden = true;
    return;
  }
  const startMs = Date.parse(st.started_at);
  const paint = () => {
    if (!el || !Number.isFinite(startMs)) return;
    el.hidden = false;
    el.textContent = typeof _puFormatElapsed === "function" ? `已耗时 ${_puFormatElapsed(startMs)}` : "";
  };
  paint();
  if (!platformUpgradeState.elapsedTimer) platformUpgradeState.elapsedTimer = window.setInterval(paint, 1000);
}

function renderPlatformUpgradeStatus() {
  if (typeof puApplyFocusMode === "function") {
    puApplyFocusMode({ active: _puIsActiveStatus(platformUpgradeState.status), expandConfig: platformUpgradeState.expandConfig, draftNewRun: platformUpgradeState.draftNewRun });
  }
  if (typeof puPaintStatusPanel === "function") {
    puPaintStatusPanel({
      phaseEl: $("pu-status-phase"),
      msgEl: $("pu-status-message"),
      metaEl: $("pu-status-meta"),
      timelineEl: $("pu-phase-timeline"),
      liveLogDetails: $("pu-live-log-details"),
      liveLogPre: $("pu-live-log-pre"),
      rolloutBtn: $("btn-pu-open-rollout"),
      errEl: $("pu-status-error"),
      copyLogBtn: $("btn-pu-copy-log"),
      otaEmbed: $("pu-ota-embed"),
      completeBanner: $("pu-complete-banner"),
    }, platformUpgradeState.status, {
      currentVersion: platformUpgradeState.currentVersion,
      hostArch: platformUpgradeState.hostArch,
      needsPageReload: platformUpgradeState.needsPageReload,
      planRows: _puPlanRows(),
      showChecklist: true,
      formatOtaNote: _puFormatAgentOtaNote,
    });
  }
  _puSyncElapsedTimer();
  _puSyncStartButton();
  _puSyncDropzoneCompact();
  syncPlatformUpgradeEntry();
}

function syncPlatformUpgradeEntry() {
  const btn = $("btn-open-platform-upgrade");
  if ((typeof isAdmin === "function" && !isAdmin()) || (typeof puIsOfflineRuntime === "function" && puIsOfflineRuntime())) {
    if (btn) btn.hidden = true;
    const b = $("pu-global-banner"); if (b) { b.hidden = true; b.innerHTML = ""; }
    return;
  }
  const badge = $("pu-entry-badge");
  const planRows = _puPlanRows();
  const driftedCount = planRows.filter((r) => r.classification === "eligible").length;
  const globalOtaActive = Boolean(typeof upgradeUi !== "undefined" && upgradeUi.rollout && ["running", "paused", "cancelling"].includes(String(upgradeUi.rollout.status || "").toLowerCase()));
  const curVer = platformUpgradeState.currentVersion || (typeof state !== "undefined" && state.health && state.health.version) || "";
  const hostArch = platformUpgradeState.hostArch || "";
  const hasUpgradePkg = (platformUpgradeState.packages || []).some((p) => {
    if (hostArch && p.arch && p.arch !== hostArch) return false;
    const ver = p.inferbench_version || p.version || "";
    return Boolean(curVer && ver && typeof _puCompareVersions === "function" && _puCompareVersions(ver, curVer) > 0);
  });
  if (typeof puSyncTabBadges === "function") {
    puSyncTabBadges({ status: platformUpgradeState.status, needsPageReload: platformUpgradeState.needsPageReload, hasUpgradePkg, otaActive: globalOtaActive || _puIsOtaInFlight(platformUpgradeState.status), driftedCount });
  }
  if (typeof puSyncGlobalBanner === "function") {
    puSyncGlobalBanner({ status: platformUpgradeState.status, currentVersion: curVer, needsPageReload: platformUpgradeState.needsPageReload, disconnectedCount: platformUpgradeState.disconnectedCount });
  }
  if (!btn || typeof puComputeEntryState !== "function") return;
  const entry = puComputeEntryState({
    status: platformUpgradeState.status, currentVersion: curVer, hostArch, packages: platformUpgradeState.packages || [],
    needsPageReload: platformUpgradeState.needsPageReload, globalOtaActive, driftedCount,
  });
  btn.dataset.upgradeState = entry.stateKey;
  btn.title = entry.titleText;
  if (badge) { badge.hidden = !entry.badgeText; badge.textContent = entry.badgeText; }
}

function _puStopReadinessPoll() {
  if (platformUpgradeState.readinessTimer) { window.clearInterval(platformUpgradeState.readinessTimer); platformUpgradeState.readinessTimer = null; }
}

function _puSyncReadinessPoll() {
  const dlg = $("platform-upgrade-dialog");
  const blocked = Boolean(platformUpgradeState.readinessError || (platformUpgradeState.readiness && platformUpgradeState.readiness.ready === false));
  const shouldPoll = Boolean(dlg && dlg.open && platformUpgradeState.activeTab === "control" && blocked && !_puIsActiveStatus(platformUpgradeState.status));
  if (shouldPoll && !platformUpgradeState.readinessTimer) {
    platformUpgradeState.readinessTimer = window.setInterval(() => { void refreshPlatformUpgradeReadiness(); }, 5000);
  } else if (!shouldPoll) {
    _puStopReadinessPoll();
  }
}

async function refreshPlatformUpgradeReadiness() {
  try {
    platformUpgradeState.readiness = await fetchJson("/v1/system/upgrade-readiness");
    platformUpgradeState.readinessError = "";
  } catch (err) {
    platformUpgradeState.readiness = null;
    platformUpgradeState.readinessError = friendlyError(err);
  }
  _puSyncDropzoneCompact();
  _puSyncStartButton();
  _puSyncReadinessPoll();
}

async function refreshPlatformUpgradePackages({ silent = false } = {}) {
  try {
    const data = await fetchJson("/v1/system/installer-packages");
    platformUpgradeState.packages = data.packages || [];
    platformUpgradeState.hostArch = data.host_arch || "";
    platformUpgradeState.currentVersion = data.current_version || "";
    if (!platformUpgradeState.bootVersion && data.current_version) platformUpgradeState.bootVersion = data.current_version;
    if (data.preflight) platformUpgradeState.preflight = data.preflight;
    const infoEl = $("pu-host-summary");
    if (infoEl) infoEl.textContent = `控制面当前版本 v${platformUpgradeState.currentVersion || "-"} · 主机架构 ${platformUpgradeState.hostArch || "-"}`;
    renderPlatformInstallerList();
    renderPlatformUpgradeStatus();
  } catch (err) {
    if (!silent) showToast(`获取安装包列表失败：${friendlyError(err)}`, "error");
  }
}

async function refreshPlatformUpgradeStatus({ silent = false } = {}) {
  if (platformUpgradeState.pollInFlight) { platformUpgradeState.pollQueued = true; return; }
  platformUpgradeState.pollInFlight = true;
  const wasActive = _puIsActiveStatus(platformUpgradeState.status);
  const wasOtaActive = _puIsOtaInFlight(platformUpgradeState.status);
  try {
    const data = await fetchJson("/v1/system/platform-upgrade/status");
    platformUpgradeState.disconnectedCount = 0;
    platformUpgradeState.status = data;
    if (data.current_version) {
      if (!platformUpgradeState.bootVersion) platformUpgradeState.bootVersion = data.current_version;
      platformUpgradeState.currentVersion = data.current_version;
    }
    if (data.host_arch) platformUpgradeState.hostArch = data.host_arch;
    if (data.status === "succeeded" && platformUpgradeState.bootVersion && data.current_version && data.current_version !== platformUpgradeState.bootVersion) {
      platformUpgradeState.needsPageReload = true;
    }
    if (_puIsActiveStatus(data)) platformUpgradeState.draftNewRun = false;
    renderPlatformUpgradeStatus();
    const controlJustFinished = wasActive && !_puIsActiveStatus(data);
    const otaInFlight = _puIsOtaInFlight(data);
    if (controlJustFinished) void refreshPlatformUpgradeReadiness();
    if (controlJustFinished && data.status === "succeeded") {
      await refreshPlatformUpgradePackages({ silent: true });
      if (wasActive && typeof refreshAll === "function") void refreshAll();
      if (typeof loadUpgradePlan === "function") void loadUpgradePlan(true);
      if (otaInFlight && data.rollout_id && $("platform-upgrade-dialog")?.open) {
        if (typeof puOpenAgentRolloutInCenter === "function") await puOpenAgentRolloutInCenter(String(data.rollout_id));
      } else if (!otaInFlight) {
        showToast(platformUpgradeState.needsPageReload ? "平台升级已完成，建议刷新页面加载新版界面。" : "平台更新已完成。", "ok");
      }
    } else if (otaInFlight && data.rollout_id && $("platform-upgrade-dialog")?.open) {
      if (typeof upgradeUi === "undefined" || !upgradeUi.rollout || String(upgradeUi.rollout.rollout_id || "") !== String(data.rollout_id)) {
        try {
          const ro = await fetchJson(`/v1/nodes/upgrade-rollouts/${encodeURIComponent(String(data.rollout_id))}`);
          if (typeof upgradeUi !== "undefined") upgradeUi.rollout = ro;
        } catch (_e) { /* keep polling */ }
      }
      if (typeof startUpgradePoll === "function") startUpgradePoll();
    } else if (wasOtaActive && !otaInFlight && data.status === "succeeded") {
      await refreshPlatformUpgradePackages({ silent: true });
      if (typeof loadUpgradePlan === "function") void loadUpgradePlan(true);
      const otaSt = String((data.agent_rollout && data.agent_rollout.status) || "").toLowerCase();
      showToast(otaSt === "completed" ? "全集群更新已收敛。" : "关联 Agent OTA 已结束，请查看批次结果。", otaSt === "completed" ? "ok" : "info");
    }
    if (_puIsActiveStatus(data) || otaInFlight) _puEnsurePolling();
    else _puStopPolling();
    if (typeof puRefreshCenterAgentsIfOpen === "function") puRefreshCenterAgentsIfOpen();
  } catch (err) {
    const isAuthErr = err && (err.status === 401 || err.status === 403);
    if (isAuthErr) {
      _puStopPolling();
      if (typeof isAdmin !== "function" || isAdmin()) showToast(`获取平台升级状态失败：${friendlyError(err)}`, "error");
    } else if (_puIsActiveStatus(platformUpgradeState.status)) {
      platformUpgradeState.disconnectedCount += 1;
      const msgEl = $("pu-status-message");
      if (msgEl) {
        const hint = platformUpgradeState.disconnectedCount >= 36
          ? "（已超过 90 秒，请检查宿主机 inferbench-control 状态与 platform_upgrade_*.log）"
          : "";
        msgEl.textContent = `控制面正在重启并恢复服务，自动重连中（第 ${platformUpgradeState.disconnectedCount} 次）...${hint}`;
      }
      syncPlatformUpgradeEntry();
      _puEnsurePolling();
    } else if (!silent) {
      showToast(`获取平台升级状态失败：${friendlyError(err)}`, "error");
    }
  } finally {
    platformUpgradeState.pollInFlight = false;
    if (platformUpgradeState.pollQueued) {
      platformUpgradeState.pollQueued = false;
      void refreshPlatformUpgradeStatus({ silent: true });
    }
  }
}

function _puEnsurePolling() {
  if (platformUpgradeState.pollTimer) return;
  const interval = _puIsActiveStatus(platformUpgradeState.status) ? 2500 : 3000;
  platformUpgradeState.pollTimer = window.setInterval(() => { void refreshPlatformUpgradeStatus({ silent: true }); }, interval);
}

function _puStopPolling() {
  if (!platformUpgradeState.pollTimer) return;
  window.clearInterval(platformUpgradeState.pollTimer);
  platformUpgradeState.pollTimer = null;
}

function handlePlatformInstallerUpload(file) {
  if (!file) return;
  _puSetUploadNotice("", "");
  if (AGENT_FILENAME_RE.test(file.name)) {
    _puSetUploadNotice(
      `<span>检测到节点 Agent 包 <code>${esc(file.name)}</code>，此处仅接收平台 All-in-One 安装包。</span>` +
      `<button class="btn btn--secondary btn--small" type="button" data-pu-nav-upload-agent="1">前往上传独立 Agent 包</button>`,
      "warn"
    );
    showToast("该文件为节点 Agent 包，请在「添加节点 → 上传 Agent 包」入口上传。", "info");
    return;
  }
  if (!INSTALLER_FILENAME_RE.test(file.name)) {
    _puSetUploadNotice(`<span>文件名不合法：请上传 <code>inferbench-installer-{x86_64|aarch64}-{version}.tar.gz</code>。</span>`, "error");
    showToast("文件名不合法：请上传 inferbench-installer-{x86_64|aarch64}-{version}.tar.gz 格式包。", "error");
    return;
  }
  if (platformUpgradeState.uploading) { showToast("已有安装包正在上传，请等待完成。", "info"); return; }
  platformUpgradeState.uploading = true;
  platformUpgradeState.confirmOpen = false;
  platformUpgradeState.uploadStartedAt = Date.now();
  let lastLoaded = 0;
  _puSyncDropzoneCompact();
  _puSyncStartButton();
  _puSetProgress(0, `准备上传 ${file.name}（${_puFormatBytes(file.size)}）…`);

  const xhr = new XMLHttpRequest();
  platformUpgradeState.activeXhr = xhr;
  platformUpgradeState.uploadStallAborted = false;
  xhr.timeout = 900000;
  xhr.open("POST", `/v1/system/installer-packages/upload?filename=${encodeURIComponent(file.name)}`, true);
  xhr.withCredentials = true;
  xhr.setRequestHeader("Content-Type", "application/octet-stream");
  const token = getToken();
  if (token) xhr.setRequestHeader("X-Cluster-Token", token);
  xhr.setRequestHeader("X-Actor", _puSafeActorHeader());
  _puArmUploadStall(xhr, 60000);

  xhr.upload.onprogress = (ev) => {
    if (ev.loaded > lastLoaded) { lastLoaded = ev.loaded; _puArmUploadStall(xhr, 60000); }
    if (!ev.lengthComputable || ev.total <= 0) return;
    const pct = (ev.loaded / ev.total) * 100;
    const elapsedSec = Math.max(0.2, (Date.now() - platformUpgradeState.uploadStartedAt) / 1000);
    if (ev.loaded >= ev.total) {
      _puArmUploadStall(xhr, 180000);
      _puSetProgress(100, `上传完成，正在校验 ${file.name} 完整性与 SHA-256（大包约 5–20 秒，可取消）…`, { indeterminate: true });
    } else {
      _puSetProgress(pct, `正在上传 ${file.name}：${Math.round(pct)}%（${_puFormatBytes(ev.loaded)} / ${_puFormatBytes(ev.total)} · ${_puFormatBytes(ev.loaded / elapsedSec)}/s）`);
    }
  };
  xhr.onload = async () => {
    _puClearUploadStall();
    platformUpgradeState.uploading = false;
    platformUpgradeState.activeXhr = null;
    try {
      const payload = JSON.parse(xhr.responseText || "{}");
      if (xhr.status >= 200 && xhr.status < 300) {
        const uploadedName = payload.filename || file.name;
        const ver = payload.inferbench_version || payload.version || "?";
        _puSetProgress(100, `上传并校验完成：${uploadedName}`, { done: true });
        _puSetUploadNotice(`<span>已上传并通过 SHA-256 校验：<code>${esc(uploadedName)}</code>（v${esc(ver)} / ${esc(payload.arch || "?")}）</span>`, "ok");
        platformUpgradeState.selectedFilename = uploadedName;
        if (platformUpgradeState.status && !_puIsActiveStatus(platformUpgradeState.status) && platformUpgradeState.status.status !== "idle") {
          platformUpgradeState.draftNewRun = true;
        }
        showToast(`All-in-One 安装包上传成功（v${ver} / ${payload.arch || "?"}）`, "ok");
        await refreshPlatformUpgradePackages();
      } else {
        const msg = payload?.message || payload?.detail?.message || payload?.detail || `HTTP ${xhr.status}`;
        _puSetProgress(null);
        _puSetUploadNotice(`<span>上传失败：${esc(msg)}</span>`, "error");
        showToast(`安装包上传失败：${msg}`, "error");
      }
    } catch {
      _puSetProgress(null);
      showToast(`安装包上传失败（HTTP ${xhr.status}）`, "error");
    } finally {
      _puSyncDropzoneCompact();
      _puSyncStartButton();
    }
  };
  const _puFailUpload = (msg) => {
    _puClearUploadStall();
    platformUpgradeState.uploading = false;
    platformUpgradeState.activeXhr = null;
    platformUpgradeState.uploadStallAborted = false;
    _puSetProgress(null);
    _puSyncDropzoneCompact();
    _puSyncStartButton();
    showToast(msg, "error");
  };
  xhr.onerror = () => _puFailUpload("安装包上传中断：网络连接异常");
  xhr.onabort = () => _puFailUpload(platformUpgradeState.uploadStallAborted ? "安装包上传停滞或校验超时，请检查链路后重试" : "安装包上传已取消");
  xhr.ontimeout = () => _puFailUpload("安装包上传超时，请检查网络连接后重试");
  xhr.send(file);
}

async function handleStartPlatformUpgrade(confirmed) {
  if (platformUpgradeState.starting) return;
  if (confirmed && (platformUpgradeState.uploading || isPlatformUpgradeActive())) return;
  const selectedPkg = _puSelectedPkg();
  if (!selectedPkg) { showToast("请先选择一个已上传的 All-in-One 安装包。", "error"); return; }
  const hostArch = platformUpgradeState.hostArch || "";
  if (hostArch && selectedPkg.arch && selectedPkg.arch !== hostArch) {
    showToast(`所选安装包架构 (${selectedPkg.arch}) 与控制面主机架构 (${hostArch}) 不匹配。`, "error");
    return;
  }
  if (!confirmed) {
    platformUpgradeState.confirmOpen = true;
    if (typeof puRenderConfirmBar === "function") puRenderConfirmBar();
    return;
  }
  platformUpgradeState.confirmOpen = false;
  platformUpgradeState.starting = true;
  platformUpgradeState.expandConfig = false;
  platformUpgradeState.draftNewRun = false;
  _puSyncStartButton();
  try {
    const res = await fetchJson("/v1/system/platform-upgrade", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": _puSafeActorHeader() },
      body: JSON.stringify({
        package_filename: platformUpgradeState.selectedFilename,
        auto_upgrade_agents: Boolean($("pu-opt-auto-agents")?.checked),
        canary_first: Boolean($("pu-opt-canary")?.checked),
        max_concurrency: Math.max(1, Math.min(8, Math.round(Number($("pu-opt-concurrency")?.value || 2)) || 2)),
        busy_policy: $("pu-opt-busy-policy")?.value || "drain_wait",
        allow_downgrade: Boolean($("pu-opt-downgrade")?.checked),
      }),
    });
    platformUpgradeState.status = res;
    platformUpgradeState.needsPageReload = false;
    renderPlatformUpgradeStatus();
    void refreshPlatformUpgradeReadiness();
    _puEnsurePolling();
    showToast("平台原地升级已启动，正在实时跟踪阶段与日志。", "ok");
  } catch (err) {
    showToast(`启动平台升级失败：${friendlyError(err)}`, "error");
    await refreshPlatformUpgradeReadiness();
  } finally {
    platformUpgradeState.starting = false;
    _puSyncStartButton();
  }
}

function _puRequestCloseDialog(dlg) {
  if (!dlg || !dlg.open) return;
  if (platformUpgradeState.uploading || platformUpgradeState.starting) {
    showToast("更新包上传或升级启动中，请等待完成或点击“取消上传”。", "info");
    return;
  }
  if (typeof closeDialogSmooth === "function") void closeDialogSmooth(dlg);
  else dlg.close();
}

function resetPlatformUpgradeState() {
  _puStopPolling();
  _puStopReadinessPoll();
  _puClearDeleteArm();
  _puClearUploadStall();
  if (typeof puResetCenterState === "function") puResetCenterState();
  if (platformUpgradeState.elapsedTimer) { window.clearInterval(platformUpgradeState.elapsedTimer); platformUpgradeState.elapsedTimer = null; }
  const xhr = platformUpgradeState.activeXhr;
  platformUpgradeState.activeXhr = null;
  if (xhr) { xhr.onabort = null; try { xhr.abort(); } catch (_e) {} }
  Object.assign(platformUpgradeState, {
    packages: [], hostArch: "", currentVersion: "", bootVersion: "", selectedFilename: "",
    status: null, preflight: null, readiness: null, readinessError: "",
    activeTab: "control", confirmOpen: false, expandConfig: false, draftNewRun: false,
    uploading: false, starting: false, deletingFilename: "", uploadStallAborted: false,
    uploadStartedAt: 0, needsPageReload: false, disconnectedCount: 0, monitorInitialized: false, pollQueued: false,
  });
  _puSetProgress(null); _puSetUploadNotice("", "");
  const dlg = $("platform-upgrade-dialog");
  if (dlg && dlg.open) dlg.close();
  syncPlatformUpgradeEntry();
}

async function initPlatformUpgradeMonitor() {
  const runtimeMode = String((typeof state !== "undefined" && state.health && state.health.runtime_mode) || "online").toLowerCase();
  if (typeof isAdmin !== "function" || !isAdmin() || runtimeMode === "offline") {
    resetPlatformUpgradeState();
    if (typeof resetUpgradeUiState === "function") resetUpgradeUiState();
    return;
  }
  if (typeof state !== "undefined" && state.health && state.health.version && !platformUpgradeState.bootVersion) {
    platformUpgradeState.bootVersion = String(state.health.version);
  }
  platformUpgradeState.monitorInitialized = true;
  await Promise.all([refreshPlatformUpgradePackages({ silent: true }), refreshPlatformUpgradeStatus({ silent: true })]);
  if (typeof loadUpgradePlan === "function") void loadUpgradePlan(false);
}

async function openPlatformUpgradeModal(preferredTab) {
  if ((typeof isAdmin === "function" && !isAdmin()) || (typeof puIsOfflineRuntime === "function" && puIsOfflineRuntime())) return;
  const dlg = $("platform-upgrade-dialog");
  if (!dlg) return;
  _puSetUploadNotice("", "");
  if (!platformUpgradeState.uploading) _puSetProgress(null);
  platformUpgradeState.confirmOpen = false;
  if (!dlg.open) dlg.showModal();
  await Promise.all([
    refreshPlatformUpgradePackages(),
    refreshPlatformUpgradeStatus({ silent: true }),
    refreshPlatformUpgradeReadiness(),
    typeof loadUpgradePlan === "function" ? loadUpgradePlan(true) : Promise.resolve(),
  ]);
  const planRows = _puPlanRows();
  const curVer = platformUpgradeState.currentVersion || "";
  const hostArch = platformUpgradeState.hostArch || "";
  const hasUpgradePkg = (platformUpgradeState.packages || []).some((p) => (!hostArch || !p.arch || p.arch === hostArch) && curVer && typeof _puCompareVersions === "function" && _puCompareVersions(p.inferbench_version || p.version || "", curVer) > 0);
  const tab = preferredTab || (typeof puPickInitialTab === "function" ? puPickInitialTab({
    status: platformUpgradeState.status,
    needsPageReload: platformUpgradeState.needsPageReload,
    hasUpgradePkg,
    driftedCount: planRows.filter((r) => r.classification === "eligible").length,
    globalOtaActive: Boolean(typeof upgradeUi !== "undefined" && upgradeUi.rollout && ["running", "paused", "cancelling"].includes(String(upgradeUi.rollout.status || "").toLowerCase())),
  }) : "control");
  if (typeof puSetCenterTab === "function") puSetCenterTab(tab);
  if (typeof startUpgradePoll === "function") startUpgradePoll();
  _puSyncReadinessPoll();
}

function handlePlatformUpgradeEvent(ev) {
  if (!ev || !ev.type) return;
  if ((typeof isAdmin === "function" && !isAdmin()) || (typeof puIsOfflineRuntime === "function" && puIsOfflineRuntime())) return;
  if (ev.type === "installer_package_uploaded" || ev.type === "installer_package_deleted") {
    void refreshPlatformUpgradePackages({ silent: true });
    return;
  }
  if (ev.type.startsWith("platform_upgrade_")) { void refreshPlatformUpgradeStatus({ silent: true }); return; }
  if (ev.type.startsWith("upgrade_") && platformUpgradeState.status && platformUpgradeState.status.rollout_id && String(ev.rollout_id || "") === String(platformUpgradeState.status.rollout_id)) {
    void refreshPlatformUpgradeStatus({ silent: true });
  }
}

function _puWireDropzone() {
  const dz = $("pu-upload-dropzone");
  if (!dz) return;
  const clearOver = () => dz.classList.remove("is-dragover");
  ["dragenter", "dragover"].forEach((evt) => dz.addEventListener(evt, (ev) => {
    ev.preventDefault();
    if (!platformUpgradeState.uploading && !_puIsActiveStatus(platformUpgradeState.status)) dz.classList.add("is-dragover");
  }));
  ["dragleave", "dragend"].forEach((evt) => dz.addEventListener(evt, clearOver));
  dz.addEventListener("drop", (ev) => {
    ev.preventDefault();
    clearOver();
    if (_puIsActiveStatus(platformUpgradeState.status)) return;
    const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (file) handlePlatformInstallerUpload(file);
  });
  dz.addEventListener("click", (ev) => {
    if (ev.target instanceof Element && ev.target.closest("button, input")) return;
    if (platformUpgradeState.uploading || _puIsActiveStatus(platformUpgradeState.status)) return;
    $("pu-installer-file")?.click();
  });
}

function wirePlatformUpgradeEvents() {
  const dlg = $("platform-upgrade-dialog");
  if (dlg && typeof bindDialogLightDismiss === "function") bindDialogLightDismiss(dlg, () => !platformUpgradeState.uploading && !platformUpgradeState.starting);
  $("btn-open-platform-upgrade")?.addEventListener("click", () => { void openPlatformUpgradeModal(); });
  $("btn-pu-close")?.addEventListener("click", () => _puRequestCloseDialog(dlg));
  $("btn-pu-cancel-footer")?.addEventListener("click", () => _puRequestCloseDialog(dlg));
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("inferbench:auth-expired", () => resetPlatformUpgradeState());
  }
  document.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const openBtn = el.closest("[data-pu-global-open]");
    if (openBtn) { void openPlatformUpgradeModal(openBtn.getAttribute("data-pu-global-open") || "control"); return; }
    if (el.closest("[data-pu-global-reload]") && typeof window !== "undefined" && window.location) window.location.reload();
  });
  dlg?.addEventListener("close", () => {
    platformUpgradeState.confirmOpen = false;
    platformUpgradeState.draftNewRun = false;
    _puClearDeleteArm();
    _puStopReadinessPoll();
    if (!$("upgrade-progress-dialog")?.open && typeof stopUpgradePoll === "function") stopUpgradePoll();
    const roActive = typeof upgradeUi !== "undefined" && upgradeUi.rollout && ["running", "paused", "cancelling"].includes(String(upgradeUi.rollout.status || "").toLowerCase());
    if (!roActive && typeof puCenterState !== "undefined") { puCenterState.showRolloutId = ""; puCenterState.selectedIds = null; }
    if (!_puIsActiveStatus(platformUpgradeState.status) && !_puIsOtaInFlight(platformUpgradeState.status)) _puStopPolling();
    if (platformUpgradeState.elapsedTimer) { window.clearInterval(platformUpgradeState.elapsedTimer); platformUpgradeState.elapsedTimer = null; }
  });
  dlg?.addEventListener("click", (ev) => {
    if (typeof puHandleCenterDialogClick === "function") puHandleCenterDialogClick(ev, dlg);
  });
  dlg?.addEventListener("change", (ev) => {
    if (typeof puHandleCenterDialogChange === "function") puHandleCenterDialogChange(ev);
  });
  $("btn-pu-upload")?.addEventListener("click", () => { $("pu-installer-file")?.click(); });
  $("btn-pu-upload-cancel")?.addEventListener("click", () => { if (platformUpgradeState.activeXhr) platformUpgradeState.activeXhr.abort(); });
  $("pu-installer-file")?.addEventListener("change", (ev) => { const f = ev.target.files?.[0]; ev.target.value = ""; if (f) handlePlatformInstallerUpload(f); });
  $("btn-pu-refresh")?.addEventListener("click", () => { void refreshPlatformUpgradePackages(); void refreshPlatformUpgradeStatus(); void refreshPlatformUpgradeReadiness(); });
  $("btn-pu-toggle-config")?.addEventListener("click", () => { platformUpgradeState.expandConfig = !platformUpgradeState.expandConfig; renderPlatformUpgradeStatus(); });
  $("btn-pu-copy-log")?.addEventListener("click", () => {
    const text = $("pu-live-log-pre")?.textContent || $("pu-status-error")?.textContent || "";
    if (text && typeof copyTextWithToast === "function") copyTextWithToast(text, "诊断日志");
  });
  ["pu-opt-auto-agents", "pu-opt-canary", "pu-opt-concurrency", "pu-opt-busy-policy", "pu-opt-downgrade"].forEach((id) => {
    $(id)?.addEventListener("change", () => { platformUpgradeState.confirmOpen = false; _puSyncStartButton(); });
    $(id)?.addEventListener("input", () => { platformUpgradeState.confirmOpen = false; _puSyncStartButton(); });
  });
  $("btn-pu-start")?.addEventListener("click", () => { void handleStartPlatformUpgrade(false); });
  $("btn-pu-open-rollout")?.addEventListener("click", () => {
    const rid = $("btn-pu-open-rollout")?.dataset.rolloutId || (platformUpgradeState.status && platformUpgradeState.status.rollout_id) || "";
    if (typeof puOpenAgentRolloutInCenter === "function") void puOpenAgentRolloutInCenter(rid);
    else if (typeof puSetCenterTab === "function") puSetCenterTab("agents");
  });
  _puWireDropzone();
}

if (typeof globalThis !== "undefined") {
  globalThis.__platformUpgradeTest = {
    platformUpgradeState, handlePlatformInstallerUpload, handleDeletePlatformInstaller,
    handleStartPlatformUpgrade, syncPlatformUpgradeEntry, resetPlatformUpgradeState,
    refreshPlatformUpgradeStatus, refreshPlatformUpgradeReadiness, isPlatformUpgradeActive,
    _puFormatAgentOtaNote, _puSafeActorHeader,
  };
}
