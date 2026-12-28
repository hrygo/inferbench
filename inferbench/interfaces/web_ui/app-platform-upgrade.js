/* Platform All-in-One in-place upgrade UI controller (v1.6+). */

const INSTALLER_FILENAME_RE = /^inferbench-installer-(x86_64|aarch64)-[A-Za-z0-9._-]+\.tar\.gz$/;

const platformUpgradeState = {
  packages: [],
  hostArch: "",
  currentVersion: "",
  selectedFilename: "",
  status: null,
  uploading: false,
  starting: false,
  pollTimer: null,
  pollInFlight: false,
  disconnectedCount: 0,
};

function _puSafeActorHeader() {
  const raw = String((typeof state !== "undefined" && state.currentUser) || "human").trim();
  if (!raw || /[^\x20-\x7E]/.test(raw)) return "human";
  return raw;
}

function _puFormatBytes(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num) || num <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = num;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

const _PU_ACTIVE_STATUSES = new Set(["launching", "running", "restarting"]);

function _puStatusLabel(st) {
  const status = st?.status || "idle";
  const phase = st?.phase || "";
  if (status === "succeeded") return "升级完成";
  if (status === "rolled_back") return "已回滚";
  if (status === "failed") return "升级失败";
  if (_PU_ACTIVE_STATUSES.has(status)) {
    const phaseMap = {
      launching: "启动升级任务",
      installing: "执行控制面升级",
      restarting: "控制面重启中",
      control_restarted_awaiting_finalize: "控制面已重启，等待本机收口校验",
      verifying: "校验升级结果",
    };
    return phaseMap[phase] || phaseMap[status] || "升级执行中";
  }
  return "空闲";
}

function _puStatusBadgeClass(st) {
  const status = st?.status || "idle";
  if (status === "succeeded") return "badge badge--ok";
  if (status === "failed") return "badge badge--danger";
  if (status === "rolled_back" || _PU_ACTIVE_STATUSES.has(status)) return "badge badge--warn";
  return "badge";
}

function _puFormatAgentOtaNote(note) {
  const raw = String(note || "").trim();
  if (!raw) return "";
  if (raw === "triggered") return "控制面升级完成，已自动触发节点 Agent 批量 OTA 升级。";
  if (raw === "no_outdated_agents") return "控制面升级完成，所有受管节点 Agent 均已是最新版本。";
  if (raw.startsWith("agent_ota_error:")) {
    const code = raw.slice("agent_ota_error:".length) || "UNKNOWN";
    return `控制面升级完成，但自动触发节点 Agent OTA 失败（${code}），请手动发起节点升级。`;
  }
  return raw;
}

function _puIsActiveStatus(st) {
  return Boolean(st && _PU_ACTIVE_STATUSES.has(st.status));
}

function _puSetProgress(pct, text) {
  const wrap = $("pu-upload-progress-wrap");
  const bar = $("pu-upload-progress-bar");
  const label = $("pu-upload-progress-text");
  if (!wrap || !bar || !label) return;
  if (pct === null || pct === undefined) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  const clamped = Math.max(0, Math.min(100, Math.round(pct)));
  bar.style.width = `${clamped}%`;
  label.textContent = text || `${clamped}%`;
}

function renderPlatformInstallerList() {
  const container = $("pu-packages-list");
  if (!container) return;
  const pkgs = platformUpgradeState.packages || [];
  const hostArch = platformUpgradeState.hostArch || "";
  if (!pkgs.length) {
    container.innerHTML = `<div class="muted pu-pkg-empty">暂无已上传的 All-in-One 安装包，请先上传 <code>inferbench-installer-{arch}-{ver}.tar.gz</code>。</div>`;
    _puSyncStartButton();
    return;
  }
  if (!platformUpgradeState.selectedFilename || !pkgs.some((p) => p.filename === platformUpgradeState.selectedFilename)) {
    const matched = pkgs.find((p) => !hostArch || p.arch === hostArch);
    platformUpgradeState.selectedFilename = (matched || pkgs[0]).filename;
  }
  container.innerHTML = pkgs
    .map((pkg) => {
      const selected = pkg.filename === platformUpgradeState.selectedFilename;
      const archMatch = !hostArch || pkg.arch === hostArch;
      const archBadge = archMatch
        ? `<span class="badge badge--ok">架构匹配 (${esc(pkg.arch)})</span>`
        : `<span class="badge badge--danger">架构不匹配 (${esc(pkg.arch)} != ${esc(hostArch)})</span>`;
      const ver = pkg.inferbench_version || pkg.version || "-";
      return `
        <label class="pu-pkg-card${selected ? " is-selected" : ""}">
          <input type="radio" name="pu-package-radio" value="${esc(pkg.filename)}" ${selected ? "checked" : ""} />
          <div class="pu-pkg-body">
            <div class="pu-pkg-name">${esc(pkg.filename)}</div>
            <div class="muted pu-pkg-meta">
              <span>版本: <code>${esc(ver)}</code></span>
              <span>大小: ${esc(_puFormatBytes(pkg.size_bytes))}</span>
              <span>SHA-256: <code>${esc((pkg.sha256 || "").slice(0, 12))}</code></span>
              ${archBadge}
            </div>
          </div>
        </label>`;
    })
    .join("");

  container.querySelectorAll('input[name="pu-package-radio"]').forEach((el) => {
    el.addEventListener("change", () => {
      platformUpgradeState.selectedFilename = el.value;
      renderPlatformInstallerList();
    });
  });
  _puSyncStartButton();
}

function _puSyncStartButton() {
  const btn = $("btn-pu-start");
  if (!btn) return;
  const active = _puIsActiveStatus(platformUpgradeState.status);
  const selectedPkg = (platformUpgradeState.packages || []).find(
    (p) => p.filename === platformUpgradeState.selectedFilename
  );
  const hasPkg = Boolean(selectedPkg);
  const hostArch = platformUpgradeState.hostArch || "";
  const archMismatch = Boolean(hasPkg && hostArch && selectedPkg.arch && selectedPkg.arch !== hostArch);
  btn.disabled = platformUpgradeState.uploading || platformUpgradeState.starting || active || !hasPkg || archMismatch;
  btn.title = archMismatch
    ? `所选安装包架构 (${selectedPkg.arch}) 与控制面主机架构 (${hostArch}) 不匹配`
    : "";
  const upBtn = $("btn-pu-upload");
  if (upBtn) {
    upBtn.disabled = platformUpgradeState.uploading || active;
    const lbl = upBtn.querySelector(".btn-label");
    if (lbl) lbl.textContent = platformUpgradeState.uploading ? "上传中..." : "上传 All-in-One 包";
  }
}

function renderPlatformUpgradeStatus() {
  const st = platformUpgradeState.status;
  const phaseEl = $("pu-status-phase");
  const msgEl = $("pu-status-message");
  const metaEl = $("pu-status-meta");
  const rolloutBtn = $("btn-pu-open-rollout");
  const errEl = $("pu-status-error");

  if (!phaseEl || !msgEl) return;
  if (!st || !st.status || st.status === "idle") {
    phaseEl.className = "badge";
    phaseEl.textContent = "空闲";
    msgEl.textContent = platformUpgradeState.currentVersion
      ? `当前控制面版本 v${platformUpgradeState.currentVersion}（${platformUpgradeState.hostArch || "-"}）`
      : "尚未执行平台升级";
    if (metaEl) metaEl.textContent = "";
    if (errEl) {
      errEl.hidden = true;
      errEl.textContent = "";
    }
    if (rolloutBtn) rolloutBtn.hidden = true;
    _puSyncStartButton();
    return;
  }

  phaseEl.className = _puStatusBadgeClass(st);
  phaseEl.textContent = _puStatusLabel(st);
  msgEl.textContent = _puFormatAgentOtaNote(st.agent_ota_note) || st.error_message || _puStatusLabel(st);

  if (metaEl) {
    const parts = [];
    if (st.from_version || st.target_version) {
      parts.push(`版本: v${st.from_version || "?"} → v${st.target_version || "?"}`);
    }
    if (st.upgrade_id) parts.push(`任务: ${st.upgrade_id}`);
    if (st.updated_at) parts.push(`更新: ${st.updated_at}`);
    metaEl.textContent = parts.join(" · ");
  }

  if (errEl) {
    const baseErr = st.error_message || st.error_code || "";
    const tail = String(st.output_tail || "").trim();
    const errText = tail ? `${baseErr}\n\n${tail.slice(-1200)}` : baseErr;
    if (errText && (st.status === "failed" || st.status === "rolled_back")) {
      errEl.hidden = false;
      errEl.textContent = errText;
    } else {
      errEl.hidden = true;
      errEl.textContent = "";
    }
  }

  if (rolloutBtn) {
    if (st.rollout_id) {
      rolloutBtn.hidden = false;
      rolloutBtn.dataset.rolloutId = st.rollout_id;
    } else {
      rolloutBtn.hidden = true;
      delete rolloutBtn.dataset.rolloutId;
    }
  }
  _puSyncStartButton();
}

async function refreshPlatformUpgradePackages() {
  try {
    const data = await fetchJson("/v1/system/installer-packages");
    platformUpgradeState.packages = data.packages || [];
    platformUpgradeState.hostArch = data.host_arch || "";
    platformUpgradeState.currentVersion = data.current_version || "";
    const infoEl = $("pu-host-summary");
    if (infoEl) {
      infoEl.textContent = `控制面当前版本: v${platformUpgradeState.currentVersion || "-"} · 主机架构: ${platformUpgradeState.hostArch || "-"}`;
    }
    renderPlatformInstallerList();
    renderPlatformUpgradeStatus();
  } catch (err) {
    showToast(`获取安装包列表失败：${friendlyError(err)}`, "error");
  }
}

async function refreshPlatformUpgradeStatus({ silent = false } = {}) {
  if (platformUpgradeState.pollInFlight) return;
  platformUpgradeState.pollInFlight = true;
  const wasActive = _puIsActiveStatus(platformUpgradeState.status);
  try {
    const data = await fetchJson("/v1/system/platform-upgrade/status");
    platformUpgradeState.disconnectedCount = 0;
    platformUpgradeState.status = data;
    if (data.current_version) platformUpgradeState.currentVersion = data.current_version;
    if (data.host_arch) platformUpgradeState.hostArch = data.host_arch;
    renderPlatformUpgradeStatus();
    if (_puIsActiveStatus(data)) {
      _puEnsurePolling();
    } else {
      _puStopPolling();
      if (data.status === "succeeded") {
        await refreshPlatformUpgradePackages();
        if (wasActive && typeof refreshAll === "function") void refreshAll();
      }
    }
  } catch (err) {
    const isAuthErr = err && (err.status === 401 || err.status === 403);
    if (isAuthErr) {
      _puStopPolling();
      showToast(`获取平台升级状态失败：${friendlyError(err)}`, "error");
    } else if (_puIsActiveStatus(platformUpgradeState.status)) {
      platformUpgradeState.disconnectedCount += 1;
      const msgEl = $("pu-status-message");
      if (msgEl) {
        const hint = platformUpgradeState.disconnectedCount >= 36
          ? "（已超过 90 秒，可检查控制面宿主机 inferbench-control 服务状态或升级日志）"
          : "";
        msgEl.textContent = `控制面正在重启并恢复服务，自动重连中（第 ${platformUpgradeState.disconnectedCount} 次）...${hint}`;
      }
      _puEnsurePolling();
    } else if (!silent) {
      showToast(`获取平台升级状态失败：${friendlyError(err)}`, "error");
    }
  } finally {
    platformUpgradeState.pollInFlight = false;
  }
}

function _puEnsurePolling() {
  if (platformUpgradeState.pollTimer) return;
  platformUpgradeState.pollTimer = window.setInterval(() => {
    refreshPlatformUpgradeStatus({ silent: true });
  }, 2500);
}

function _puStopPolling() {
  if (!platformUpgradeState.pollTimer) return;
  window.clearInterval(platformUpgradeState.pollTimer);
  platformUpgradeState.pollTimer = null;
}

function handlePlatformInstallerUpload(file) {
  if (!file) return;
  if (!INSTALLER_FILENAME_RE.test(file.name)) {
    showToast(
      "文件名不合法：请上传 inferbench-installer-{x86_64|aarch64}-{version}.tar.gz 格式的 All-in-One 安装包。",
      "error"
    );
    return;
  }
  if (platformUpgradeState.uploading) {
    showToast("已有安装包正在上传，请等待完成。", "info");
    return;
  }
  platformUpgradeState.uploading = true;
  _puSyncStartButton();
  _puSetProgress(1, `准备上传 ${file.name} (${_puFormatBytes(file.size)})...`);

  const xhr = new XMLHttpRequest();
  const url = `/v1/system/installer-packages/upload?filename=${encodeURIComponent(file.name)}`;
  xhr.open("POST", url, true);
  xhr.withCredentials = true;
  xhr.setRequestHeader("Content-Type", "application/octet-stream");
  const token = getToken();
  if (token) xhr.setRequestHeader("X-Cluster-Token", token);
  xhr.setRequestHeader("X-Actor", _puSafeActorHeader());

  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable && ev.total > 0) {
      const pct = (ev.loaded / ev.total) * 100;
      if (ev.loaded >= ev.total) {
        _puSetProgress(100, `上传完成，正在校验 ${file.name} 完整性与 SHA-256...`);
      } else {
        _puSetProgress(pct, `正在上传 ${file.name}：${Math.round(pct)}% (${_puFormatBytes(ev.loaded)} / ${_puFormatBytes(ev.total)})`);
      }
    }
  };

  xhr.onload = async () => {
    platformUpgradeState.uploading = false;
    try {
      const payload = JSON.parse(xhr.responseText || "{}");
      if (xhr.status >= 200 && xhr.status < 300) {
        const uploadedName = payload.filename || file.name;
        const ver = payload.inferbench_version || payload.version || "?";
        _puSetProgress(100, `上传并校验完成：${uploadedName}`);
        platformUpgradeState.selectedFilename = uploadedName;
        showToast(`All-in-One 安装包上传成功（v${ver} / ${payload.arch || "?"}）`, "ok");
        await refreshPlatformUpgradePackages();
      } else {
        const msg = payload?.message || payload?.detail?.message || payload?.detail || `HTTP ${xhr.status}`;
        _puSetProgress(null);
        showToast(`安装包上传失败：${msg}`, "error");
      }
    } catch {
      _puSetProgress(null);
      showToast(`安装包上传失败（HTTP ${xhr.status}）`, "error");
    } finally {
      _puSyncStartButton();
    }
  };

  xhr.onerror = () => {
    platformUpgradeState.uploading = false;
    _puSetProgress(null);
    _puSyncStartButton();
    showToast("安装包上传中断：网络连接异常", "error");
  };

  xhr.onabort = () => {
    platformUpgradeState.uploading = false;
    _puSetProgress(null);
    _puSyncStartButton();
    showToast("安装包上传已取消", "error");
  };

  xhr.ontimeout = () => {
    platformUpgradeState.uploading = false;
    _puSetProgress(null);
    _puSyncStartButton();
    showToast("安装包上传超时，请检查网络连接后重试", "error");
  };

  xhr.send(file);
}

async function handleStartPlatformUpgrade() {
  if (platformUpgradeState.starting) return;
  if (!platformUpgradeState.selectedFilename) {
    showToast("请先选择一个已上传的 All-in-One 安装包。", "error");
    return;
  }
  const selectedPkg = (platformUpgradeState.packages || []).find(
    (p) => p.filename === platformUpgradeState.selectedFilename
  );
  const hostArch = platformUpgradeState.hostArch || "";
  if (selectedPkg && hostArch && selectedPkg.arch && selectedPkg.arch !== hostArch) {
    showToast(`所选安装包架构 (${selectedPkg.arch}) 与控制面主机架构 (${hostArch}) 不匹配。`, "error");
    return;
  }
  const autoAgents = Boolean($("pu-opt-auto-agents")?.checked);
  const canaryFirst = Boolean($("pu-opt-canary")?.checked);
  const allowDowngrade = Boolean($("pu-opt-downgrade")?.checked);
  const rawMaxConc = Number($("pu-opt-concurrency")?.value || 2);
  const maxConc = Math.max(1, Math.min(8, Math.round(rawMaxConc) || 2));
  const busyPolicy = $("pu-opt-busy-policy")?.value || "drain_wait";

  const startBtn = $("btn-pu-start");
  if (startBtn && startBtn.dataset.armed !== "1") {
    startBtn.dataset.armed = "1";
    startBtn.dataset.origLabel = startBtn.textContent || "开始平台原地升级";
    startBtn.textContent = "再次点击确认原地升级";
    startBtn.classList.add("btn--danger");
    clearTimeout(platformUpgradeState._armTimer);
    platformUpgradeState._armTimer = setTimeout(() => {
      if (startBtn.dataset.armed === "1") {
        delete startBtn.dataset.armed;
        startBtn.textContent = startBtn.dataset.origLabel || "开始平台原地升级";
        startBtn.classList.remove("btn--danger");
      }
    }, 6000);
    showToast("控制面服务将短暂重启（约 15–45 秒）并自动重连，请在 6 秒内再次点击按钮确认升级。", "info");
    return;
  }
  if (startBtn) {
    clearTimeout(platformUpgradeState._armTimer);
    delete startBtn.dataset.armed;
    startBtn.textContent = startBtn.dataset.origLabel || "开始平台原地升级";
    startBtn.classList.remove("btn--danger");
  }

  platformUpgradeState.starting = true;
  _puSyncStartButton();
  try {
    const res = await fetchJson("/v1/system/platform-upgrade", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Actor": _puSafeActorHeader(),
      },
      body: JSON.stringify({
        package_filename: platformUpgradeState.selectedFilename,
        auto_upgrade_agents: autoAgents,
        canary_first: canaryFirst,
        max_concurrency: maxConc,
        busy_policy: busyPolicy,
        allow_downgrade: allowDowngrade,
      }),
    });
    platformUpgradeState.status = res;
    renderPlatformUpgradeStatus();
    _puEnsurePolling();
    showToast("平台原地升级已启动，请勿关闭页面或手动重启服务。", "ok");
  } catch (err) {
    showToast(`启动平台升级失败：${friendlyError(err)}`, "error");
  } finally {
    platformUpgradeState.starting = false;
    _puSyncStartButton();
  }
}

async function openPlatformUpgradeModal() {
  const dlg = $("platform-upgrade-dialog");
  if (!dlg) return;
  if (!dlg.open) dlg.showModal();
  await Promise.all([refreshPlatformUpgradePackages(), refreshPlatformUpgradeStatus({ silent: true })]);
}

function handlePlatformUpgradeEvent(ev) {
  if (!ev || !ev.type || !ev.type.startsWith("platform_upgrade_")) return;
  void refreshPlatformUpgradeStatus({ silent: true });
}

function wirePlatformUpgradeEvents() {
  $("btn-open-platform-upgrade")?.addEventListener("click", () => {
    openPlatformUpgradeModal();
  });
  $("btn-pu-close")?.addEventListener("click", () => {
    const dlg = $("platform-upgrade-dialog");
    if (dlg?.open) dlg.close();
  });
  $("platform-upgrade-dialog")?.addEventListener("close", () => {
    _puStopPolling();
  });
  $("btn-pu-upload")?.addEventListener("click", () => {
    $("pu-installer-file")?.click();
  });
  $("pu-installer-file")?.addEventListener("change", (ev) => {
    const file = ev.target.files?.[0];
    ev.target.value = "";
    if (file) handlePlatformInstallerUpload(file);
  });
  $("btn-pu-refresh")?.addEventListener("click", () => {
    refreshPlatformUpgradePackages();
    refreshPlatformUpgradeStatus();
  });
  $("btn-pu-start")?.addEventListener("click", () => {
    handleStartPlatformUpgrade();
  });
  $("btn-pu-open-rollout")?.addEventListener("click", (ev) => {
    const rolloutId = ev.currentTarget?.dataset?.rolloutId;
    if (!rolloutId) return;
    const dlg = $("platform-upgrade-dialog");
    if (dlg?.open) dlg.close();
    if (typeof openUpgradeProgressById === "function") {
      void openUpgradeProgressById(rolloutId);
    }
  });
}
