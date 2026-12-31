"use strict";
/* Pure view-rendering helpers for Platform All-in-One one-click upgrade workbench. */

function _puEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _puFmtBytes(n) {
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

function _puParseVer(value) {
  const clean = String(value || "").trim().replace(/^v/i, "").split("+")[0];
  const m = clean.match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$/);
  if (!m) return null;
  return { nums: [Number(m[1]), Number(m[2]), Number(m[3])], pre: m[4] || "" };
}

function _puCompareVersions(left, right) {
  if (typeof compareUpgradeVersions === "function") {
    return compareUpgradeVersions(left, right);
  }
  const a = _puParseVer(left);
  const b = _puParseVer(right);
  if (!a || !b) return String(left || "").localeCompare(String(right || ""));
  for (let i = 0; i < 3; i += 1) {
    if (a.nums[i] !== b.nums[i]) return a.nums[i] < b.nums[i] ? -1 : 1;
  }
  if (!a.pre && b.pre) return 1;
  if (a.pre && !b.pre) return -1;
  return a.pre === b.pre ? 0 : (a.pre < b.pre ? -1 : 1);
}

function _puClassifyPackageRelation(pkg, currentVersion, hostArch) {
  const pkgArch = String((pkg && pkg.arch) || "");
  const curHost = String(hostArch || "");
  if (curHost && pkgArch && pkgArch !== curHost) {
    return {
      kind: "arch_mismatch",
      badgeClass: "badge badge--danger",
      badgeText: `架构不匹配 (${pkgArch} != ${curHost})`,
      actionVerb: "架构不匹配",
      needsDowngradeFlag: false,
    };
  }
  const pkgVer = String((pkg && (pkg.inferbench_version || pkg.version)) || "").trim();
  const curVer = String(currentVersion || "").trim();
  if (!pkgVer || !curVer) {
    return {
      kind: "upgrade",
      badgeClass: "badge badge--ok",
      badgeText: `架构匹配 (${pkgArch || "-"})`,
      actionVerb: "一键升级",
      needsDowngradeFlag: false,
    };
  }
  const cmp = _puCompareVersions(pkgVer, curVer);
  if (cmp > 0) {
    return {
      kind: "upgrade",
      badgeClass: "badge badge--ok",
      badgeText: `可升级 v${curVer} → v${pkgVer}`,
      actionVerb: `一键升级至 v${pkgVer}`,
      needsDowngradeFlag: false,
    };
  }
  if (cmp === 0) {
    return {
      kind: "reinstall",
      badgeClass: "badge badge--warn",
      badgeText: `同版本重装 (v${pkgVer})`,
      actionVerb: `同版本重装 v${pkgVer}`,
      needsDowngradeFlag: false,
    };
  }
  return {
    kind: "downgrade",
    badgeClass: "badge badge--danger",
    badgeText: `降级 v${curVer} → v${pkgVer}`,
    actionVerb: `降级至 v${pkgVer}`,
    needsDowngradeFlag: true,
  };
}

function _puPickRecommendedPackage(packages, currentVersion, hostArch) {
  const list = Array.isArray(packages) ? packages : [];
  if (!list.length) return null;
  const matched = list.filter((p) => !hostArch || !p.arch || p.arch === hostArch);
  if (!matched.length) return list[0];
  const upgrades = matched
    .filter((p) => {
      const ver = p.inferbench_version || p.version || "";
      return currentVersion && ver && _puCompareVersions(ver, currentVersion) > 0;
    })
    .sort((a, b) => _puCompareVersions(b.inferbench_version || b.version || "", a.inferbench_version || a.version || ""));
  if (upgrades.length) return upgrades[0];
  return matched[0];
}

function _puFormatElapsed(startedAtMs) {
  const start = Number(startedAtMs || 0);
  if (!Number.isFinite(start) || start <= 0) return "";
  const totalSec = Math.max(0, Math.floor((Date.now() - start) / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function _puBuildManualUpgradeCmd(pkg) {
  const path = String((pkg && pkg.path) || "").trim();
  const filename = String((pkg && pkg.filename) || "").trim();
  const target = path || (filename ? `<state-dir>/installers/${filename}` : "<安装包路径>");
  return `(tmpdir=$(mktemp -d) && trap 'rm -rf "$tmpdir"' EXIT && tar -xzf "${target}" -C "$tmpdir" deploy/install-inferbench.sh && sudo bash "$tmpdir/deploy/install-inferbench.sh" --kit-tar "${target}" --yes)`;
}

function _puIsOtaActive(st) {
  const ota = st && st.agent_rollout;
  if (!ota || !ota.status) return false;
  return ["running", "paused", "cancelling"].includes(String(ota.status).toLowerCase());
}

function puRenderStepper(st, ctx) {
  const c = ctx || {};
  const status = String((st && st.status) || "idle").toLowerCase();
  const isActive = ["launching", "running", "restarting"].includes(status);
  const otaActive = _puIsOtaActive(st);
  const hasPkg = Boolean(c.selectedPkg);
  const readyOk = c.readinessOk !== false && c.diskOk !== false && c.privilegeOk !== false;
  const ota = st && st.agent_rollout;
  const otaStatus = ota ? String(ota.status || "").toLowerCase() : "";
  const otaNote = String((st && st.agent_ota_note) || "");
  const otaTriggerError = otaNote.startsWith("agent_ota_error:");
  const otaFailed = otaStatus === "partial_failed" || otaStatus === "failed" || otaTriggerError;
  const otaCancelled = otaStatus === "cancelled";
  const allDone = status === "succeeded" && !otaActive && !otaFailed && !otaCancelled;

  const steps = [
    { num: 1, label: "选更新包", cls: hasPkg ? "is-done" : "is-active" },
    { num: 2, label: "环境预检", cls: !hasPkg ? "" : (readyOk || isActive || status === "succeeded" ? "is-done" : "is-warn") },
    { num: 3, label: "控制面升级", cls: "" },
    { num: 4, label: "Agent OTA", cls: "" },
    { num: 5, label: "完成验收", cls: "" },
  ];

  if (isActive) {
    steps[0].cls = "is-done";
    steps[1].cls = "is-done";
    steps[2].cls = "is-active";
  } else if (status === "failed" || status === "rolled_back") {
    steps[0].cls = "is-done";
    steps[1].cls = "is-done";
    steps[2].cls = status === "rolled_back" ? "is-warn" : "is-error";
  } else if (status === "succeeded") {
    steps[0].cls = "is-done";
    steps[1].cls = "is-done";
    steps[2].cls = "is-done";
    if (otaActive) {
      steps[3].cls = "is-active";
    } else if (otaFailed) {
      steps[3].cls = "is-error";
    } else if (otaCancelled) {
      steps[3].cls = "is-warn";
    } else if (ota || otaNote === "no_outdated_agents" || st.auto_upgrade_agents) {
      steps[3].cls = "is-done";
      steps[4].cls = allDone ? "is-done" : "is-active";
    } else {
      steps[3].cls = "is-done";
      steps[4].cls = "is-done";
    }
  } else if (hasPkg && readyOk) {
    steps[2].cls = "is-active";
  }

  return steps
    .map((s) => `<li class="pu-step${s.cls ? " " + s.cls : ""}"><span class="pu-step-num">${s.num}</span><span class="pu-step-label">${_puEsc(s.label)}</span></li>`)
    .join("");
}

function puRenderReadiness(readiness, preflight, selectedPkg) {
  const rd = readiness && typeof readiness === "object" ? readiness : null;
  const pf = preflight && typeof preflight === "object" ? preflight : null;
  const blockers = [];
  const platActive = Boolean(rd && rd.platform_upgrade_active);
  const platUpgradeId = String((rd && rd.active_platform_upgrade_id) || "").trim();

  if (rd) {
    const running = Array.isArray(rd.running_experiments) ? rd.running_experiments : [];
    const rollouts = Array.isArray(rd.active_rollouts) ? rd.active_rollouts : [];
    const deploys = Array.isArray(rd.active_deployments) ? rd.active_deployments : [];
    const exportsList = Array.isArray(rd.active_exports) ? rd.active_exports : [];
    const studies = Array.isArray(rd.active_studies) ? rd.active_studies : [];
    if (running.length) blockers.push({ label: `${running.length} 项运行中实验`, action: "runs", actionLabel: "前往实验记录" });
    if (rollouts.length) blockers.push({ label: `${rollouts.length} 个进行中 Agent OTA 批次`, rolloutId: rollouts[0], actionLabel: "查看 OTA 进度" });
    if (studies.length) blockers.push({ label: `${studies.length} 项活跃 A/B/N 对照`, action: "studies", actionLabel: "前往对照实验" });
    if (deploys.length) blockers.push({ label: `${deploys.length} 项节点部署任务进行中` });
    if (exportsList.length) blockers.push({ label: `${exportsList.length} 项离线镜像导出进行中` });
    if (rd.incomplete_study_rollbacks) blockers.push({ label: "存在未完成的 Study 回滚日志" });
  }

  const clusterOk = rd ? Boolean(rd.ready !== false && blockers.length === 0 && !platActive) : true;
  const clusterCls = !rd ? "" : (clusterOk ? "is-ok" : "is-warn");
  let clusterVal = !rd ? "检测中…" : (clusterOk ? "全部空闲" : `阻塞 ${blockers.length || 1} 项`);
  let clusterNote = !rd
    ? "核验在途实验、OTA、部署与导出"
    : (clusterOk ? "无在途任务，可安全重启控制面" : "需等待或中止阻塞任务后升级");
  if (platActive && blockers.length === 0) {
    clusterVal = "升级进行中";
    clusterNote = platUpgradeId ? `当前正在执行平台升级 ${platUpgradeId}` : "当前已有平台升级任务执行中";
  }

  const diskFree = pf && pf.disk_free_bytes !== null && pf.disk_free_bytes !== undefined ? Number(pf.disk_free_bytes) : null;
  const diskReq = pf ? Number(pf.disk_required_bytes || 0) : 0;
  const diskOk = pf ? pf.disk_ok !== false : true;
  const diskCls = !pf ? "" : (diskOk ? "is-ok" : "is-fail");
  const diskVal = diskFree === null ? (pf ? "未知" : "检测中…") : `${_puFmtBytes(diskFree)} 可用`;
  const diskNote = diskReq > 0 ? `至少需要 ${_puFmtBytes(diskReq)}` : "磁盘空间满足要求";

  const privKnown = Boolean(pf && typeof pf.privilege_ok === "boolean");
  const privOk = privKnown ? pf.privilege_ok : true;
  const privCls = !privKnown ? "" : (privOk ? "is-ok" : "is-fail");
  const privVal = !privKnown ? "检测中…" : (privOk ? "已具备权限" : "权限不足");
  const privNote = privOk ? "支持 Web UI 原地执行升级" : "需要 root 或免密 sudo，或改用宿主机命令";

  const cardsHtml = `
    <div class="pu-readiness-grid">
      <div class="pu-check-card ${clusterCls}">
        <div class="pu-check-title"><span>集群空闲门禁</span></div>
        <div class="pu-check-value">${_puEsc(clusterVal)}</div>
        <div class="pu-check-note">${_puEsc(clusterNote)}</div>
      </div>
      <div class="pu-check-card ${diskCls}">
        <div class="pu-check-title"><span>磁盘空间</span></div>
        <div class="pu-check-value">${_puEsc(diskVal)}</div>
        <div class="pu-check-note">${_puEsc(diskNote)}</div>
      </div>
      <div class="pu-check-card ${privCls}">
        <div class="pu-check-title"><span>执行权限</span></div>
        <div class="pu-check-value">${_puEsc(privVal)}</div>
        <div class="pu-check-note">${_puEsc(privNote)}</div>
      </div>
    </div>`;

  const blockerRows = blockers.length
    ? `<div class="pu-blockers">${blockers.map((b) => {
        let btn = "";
        if (b.rolloutId) {
          btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-open-rollout-id="${_puEsc(b.rolloutId)}">${_puEsc(b.actionLabel)}</button>`;
        } else if (b.action) {
          btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-nav="${_puEsc(b.action)}">${_puEsc(b.actionLabel)}</button>`;
        }
        return `<div class="pu-blocker-row"><span>${_puEsc(b.label)}</span>${btn}</div>`;
      }).join("")}</div>`
    : "";

  let manualHtml = "";
  if (privKnown && !privOk) {
    const cmd = _puBuildManualUpgradeCmd(selectedPkg);
    manualHtml = `
      <div class="pu-manual-cmd">
        <div class="pu-manual-cmd-head">
          <span>控制面宿主机手工升级命令</span>
          <button class="btn btn--ghost btn--small" type="button" data-pu-copy-cmd="${_puEsc(cmd)}">复制命令</button>
        </div>
        <pre translate="no">${_puEsc(cmd)}</pre>
      </div>`;
  }

  return {
    html: cardsHtml + blockerRows + manualHtml,
    allOk: clusterOk && diskOk && privOk,
    clusterOk,
    diskOk,
    privOk,
    blockers,
    platformUpgradeActive: platActive,
  };
}

function _puRenderSinglePackageCard(pkg, selectedFilename, currentVersion, hostArch) {
  const selected = pkg.filename === selectedFilename;
  const rel = _puClassifyPackageRelation(pkg, currentVersion, hostArch);
  const ver = pkg.inferbench_version || pkg.version || "-";
  const shaFull = String(pkg.sha256 || "");
  const shaShort = shaFull.slice(0, 12);
  const shaBtn = shaShort
    ? `<button class="pu-sha-copy" type="button" data-pu-copy-sha="${_puEsc(shaFull)}" title="点击复制完整 SHA-256">SHA-256 ${_puEsc(shaShort)}</button>`
    : `<span>SHA-256 —</span>`;
  return `
    <label class="pu-pkg-card${selected ? " is-selected" : ""}${rel.kind === "arch_mismatch" ? " is-mismatch" : ""}">
      <input type="radio" name="pu-package-radio" value="${_puEsc(pkg.filename)}" ${selected ? "checked" : ""} />
      <div class="pu-pkg-body">
        <div class="pu-pkg-head">
          <div class="pu-pkg-name">${_puEsc(pkg.filename)}</div>
          <div class="pu-pkg-badges">
            <span class="${_puEsc(rel.badgeClass)}">${_puEsc(rel.badgeText)}</span>
          </div>
        </div>
        <div class="muted pu-pkg-meta">
          <span>版本 <code>${_puEsc(ver)}</code></span>
          <span>架构 <code>${_puEsc(pkg.arch || "-")}</code></span>
          <span>大小 ${_puEsc(_puFmtBytes(pkg.size_bytes))}</span>
          ${shaBtn}
        </div>
      </div>
    </label>`;
}

function puRenderPackageList(packages, selectedFilename, currentVersion, hostArch) {
  const pkgs = Array.isArray(packages) ? packages : [];
  if (!pkgs.length) {
    return `<div class="muted pu-pkg-empty">暂无已上传的 All-in-One 更新包，请拖入或选择 <code>inferbench-installer-{arch}-{ver}.tar.gz</code>。</div>`;
  }
  const primary = pkgs.slice(0, 3);
  const rest = pkgs.slice(3);
  const selectedInRest = rest.some((p) => p.filename === selectedFilename);
  let html = `<div class="pu-pkg-list">${primary.map((p) => _puRenderSinglePackageCard(p, selectedFilename, currentVersion, hostArch)).join("")}</div>`;
  if (rest.length) {
    html += `<details class="pu-pkg-more"${selectedInRest ? " open" : ""}><summary>展开历史更新包（${rest.length} 个）</summary><div class="pu-pkg-list">${rest.map((p) => _puRenderSinglePackageCard(p, selectedFilename, currentVersion, hostArch)).join("")}</div></details>`;
  }
  return html;
}

function puRenderOtaEmbed(st) {
  const ota = st && st.agent_rollout;
  if (!ota || !ota.rollout_id) return { html: "", visible: false };
  const s = ota.summary && typeof ota.summary === "object" ? ota.summary : {};
  const statusKey = String(ota.status || "running").toLowerCase();
  const statusLabels = (typeof UPGRADE_ROLLOUT_STATUS_ZH !== "undefined" && UPGRADE_ROLLOUT_STATUS_ZH) || {
    running: "进行中",
    paused: "已暂停",
    cancelling: "正在取消",
    cancelled: "已取消",
    completed: "已完成",
    failed: "失败",
    partial_failed: "部分失败",
  };
  const total = Math.max(0, Number(s.total || 0));
  const doneCount = Number(s.succeeded || 0) + Number(s.failed || 0) + Number(s.rolled_back || 0) + Number(s.skipped || 0) + Number(s.cancelled || 0);
  const pct = total > 0 ? Math.min(100, Math.round((doneCount / total) * 100)) : 0;
  const barCls = (statusKey === "partial_failed" || statusKey === "failed") ? "is-error" : (statusKey === "completed" ? "is-ok" : "");
  const badgeCls = statusKey === "completed"
    ? "badge badge--ok"
    : ((statusKey === "partial_failed" || statusKey === "failed") ? "badge badge--danger" : "badge badge--warn");
  const html = `
    <div class="pu-ota-embed-head">
      <strong>关联节点 Agent OTA · <code>${_puEsc(ota.rollout_id)}</code></strong>
      <span class="${badgeCls}">${_puEsc(statusLabels[statusKey] || statusKey)}</span>
    </div>
    <progress class="pu-progress ${barCls}" max="100" value="${total > 0 ? pct : 0}" aria-label="Agent 批量升级进度"></progress>
    <div class="pu-ota-stats">
      <span>进度 <b>${doneCount}/${total || "?"}</b></span>
      <span>成功 <b>${_puEsc(s.succeeded || 0)}</b></span>
      <span>进行中 <b>${_puEsc(s.in_flight || 0)}</b></span>
      <span>失败 <b>${_puEsc(s.failed || 0)}</b></span>
      <span>回滚 <b>${_puEsc(s.rolled_back || 0)}</b></span>
      <span>跳过 <b>${_puEsc(s.skipped || 0)}</b></span>
    </div>`;
  return { html, visible: true };
}

function puRenderCompleteBanner(st, needsPageReload) {
  if (!st || st.status !== "succeeded" || _puIsOtaActive(st)) {
    return { html: "", visible: false, tone: "" };
  }
  const toVer = st.new_version || st.target_version || "";
  const ota = st.agent_rollout;
  const otaStatus = ota ? String(ota.status || "").toLowerCase() : "";
  const otaNote = String(st.agent_ota_note || "");
  const otaFailed = otaStatus === "partial_failed" || otaStatus === "failed" || otaNote.startsWith("agent_ota_error:");
  const otaCancelled = otaStatus === "cancelled";
  let tone = "";
  let title = "";
  let desc = needsPageReload
    ? "检测到控制面版本已变更，建议立即刷新页面加载新版 Web UI 静态资源。"
    : "控制面已通过健康检查并就绪。";
  if (otaFailed) {
    tone = "warn";
    title = toVer ? `控制面已升级至 v${toVer}，但 Agent OTA 未全部成功` : "控制面已升级，但 Agent OTA 未全部成功";
    desc = "请检查失败节点诊断日志或在「算力节点」重试；" + (needsPageReload ? "同时建议刷新页面加载新版界面。" : "控制面已就绪。");
  } else if (otaCancelled) {
    tone = "warn";
    title = toVer ? `控制面已升级至 v${toVer}（Agent OTA 已取消）` : "控制面已升级（Agent OTA 已取消）";
    desc = "可随时在「算力节点」重新发起 Agent 升级；" + (needsPageReload ? "建议先刷新页面加载新版界面。" : "控制面已就绪。");
  } else if (st.auto_upgrade_agents || ota) {
    title = toVer ? `全集群更新已完成（v${toVer}）` : "全集群更新已完成";
  } else {
    title = toVer ? `控制面更新已完成（v${toVer}）` : "控制面更新已完成";
  }
  const reloadBtn = needsPageReload
    ? `<button class="btn btn--primary btn--small" id="btn-pu-reload" type="button">刷新页面加载新版界面</button>`
    : "";
  return {
    visible: true,
    tone,
    html: `<div class="pu-complete-copy"><strong>${_puEsc(title)}</strong><span>${_puEsc(desc)}</span></div>${reloadBtn}`,
  };
}

function puComputeActionSummary(ctx) {
  const c = ctx || {};
  const active = Boolean(c.active);
  if (c.uploading) {
    return { disabled: true, buttonLabel: "上传中…", summaryText: "正在上传并校验更新包，请稍候…", summaryTone: "", blockReason: "uploading" };
  }
  if (c.starting) {
    return { disabled: true, buttonLabel: "启动中…", summaryText: "正在启动平台原地升级任务…", summaryTone: "", blockReason: "starting" };
  }
  if (active) {
    return { disabled: true, buttonLabel: "升级执行中…", summaryText: "控制面升级正在进行，完成后将自动重连并汇总结果。", summaryTone: "is-warn", blockReason: "active" };
  }
  if (!c.selectedPkg) {
    return { disabled: true, buttonLabel: "开始平台原地升级", summaryText: "请先上传或选择一个 All-in-One 更新包", summaryTone: "", blockReason: "no_package" };
  }
  const rel = _puClassifyPackageRelation(c.selectedPkg, c.currentVersion, c.hostArch);
  if (rel.kind === "arch_mismatch") {
    return {
      disabled: true,
      buttonLabel: "架构不匹配",
      summaryText: `所选更新包架构 (${c.selectedPkg.arch}) 与控制面 (${c.hostArch}) 不匹配`,
      summaryTone: "is-danger",
      blockReason: "arch_mismatch",
    };
  }
  if (rel.needsDowngradeFlag && !c.allowDowngrade) {
    return {
      disabled: true,
      buttonLabel: "需勾选允许降级",
      summaryText: `所选包版本低于当前 v${c.currentVersion}，请在高级策略中勾选“允许降级”`,
      summaryTone: "is-danger",
      blockReason: "downgrade_blocked",
    };
  }
  if (c.preflight && c.preflight.disk_ok === false) {
    return {
      disabled: true,
      buttonLabel: "磁盘空间不足",
      summaryText: `可用磁盘不足（至少需要 ${_puFmtBytes(c.preflight.disk_required_bytes)}）`,
      summaryTone: "is-danger",
      blockReason: "disk_low",
    };
  }
  if (c.preflight && c.preflight.privilege_ok === false) {
    return {
      disabled: true,
      buttonLabel: "执行权限不足",
      summaryText: "当前控制面缺少 root / 免密 sudo 权限，请复制上方宿主机命令执行",
      summaryTone: "is-danger",
      blockReason: "no_privilege",
    };
  }
  if (c.readiness && c.readiness.ready === false) {
    return {
      disabled: true,
      buttonLabel: "等待集群空闲",
      summaryText: "当前有在途实验、OTA、部署或导出任务，请在上方查看阻塞项",
      summaryTone: "is-warn",
      blockReason: "cluster_busy",
    };
  }
  const agentTip = c.autoAgents ? "并自动滚动升级过期 Agent" : "（不自动升级 Agent）";
  return {
    disabled: false,
    buttonLabel: rel.actionVerb,
    summaryText: `将执行${rel.actionVerb}${agentTip}，控制面短暂重启约 15–45 秒`,
    summaryTone: "is-ok",
    blockReason: "",
  };
}

function puComputeEntryState(ctx) {
  const c = ctx || {};
  const st = c.status;
  const curVer = String(c.currentVersion || "");
  const hostArch = String(c.hostArch || "");
  const platActive = Boolean(st && ["launching", "running", "restarting"].includes(String(st.status || "")));
  const otaActive = _puIsOtaActive(st) || Boolean(c.globalOtaActive);
  const hasFailed = Boolean(st && (st.status === "failed" || st.status === "rolled_back"));
  const driftedCount = Math.max(0, Number(c.driftedCount || 0));
  const hasUpgradePkg = (Array.isArray(c.packages) ? c.packages : []).some((p) => {
    if (hostArch && p.arch && p.arch !== hostArch) return false;
    const ver = p.inferbench_version || p.version || "";
    return Boolean(curVer && ver && _puCompareVersions(ver, curVer) > 0);
  });
  if (platActive || otaActive) {
    return {
      stateKey: "active",
      badgeText: platActive ? "升级中" : "OTA中",
      titleText: platActive ? "控制面正在执行原地升级，点击查看进度" : "节点 Agent 正在批量升级，点击查看进度",
    };
  }
  if (c.needsPageReload) {
    return {
      stateKey: "reload",
      badgeText: "待刷新",
      titleText: "控制面已升级完成，点击查看结果并刷新加载新版界面",
    };
  }
  if (hasFailed) {
    return {
      stateKey: "attention",
      badgeText: st.status === "rolled_back" ? "已回滚" : "失败",
      titleText: "最近一次平台升级未成功，点击查看诊断日志",
    };
  }
  if (hasUpgradePkg) {
    return {
      stateKey: "ready",
      badgeText: "可升级",
      titleText: "检测到高于当前版本的 All-in-One 更新包，点击一键升级",
    };
  }
  if (driftedCount > 0) {
    return {
      stateKey: "ready",
      badgeText: String(driftedCount),
      titleText: `${driftedCount} 台节点 Agent 可升级，点击查看或一键更新`,
    };
  }
  return {
    stateKey: "idle",
    badgeText: "",
    titleText: "上传 All-in-One 更新包并一键升级控制面与节点 Agent",
  };
}

function puStatusTextAndBadge(st) {
  const status = (st && st.status) || "idle";
  const phase = (st && st.phase) || "";
  if (status === "succeeded") return { label: "升级完成", badgeClass: "badge badge--ok" };
  if (status === "rolled_back") return { label: "已回滚", badgeClass: "badge badge--warn" };
  if (status === "failed") return { label: "升级失败", badgeClass: "badge badge--danger" };
  if (["launching", "running", "restarting"].includes(status)) {
    const phaseMap = {
      launching: "启动升级任务",
      installing: "执行控制面升级",
      restarting: "控制面重启中",
      control_restarted_awaiting_finalize: "控制面已重启，等待本机收口校验",
      verifying: "校验升级结果",
    };
    return { label: phaseMap[phase] || phaseMap[status] || "升级执行中", badgeClass: "badge badge--warn" };
  }
  return { label: "空闲", badgeClass: "badge" };
}

function puBuildAdvancedSummary(opts) {
  const o = opts || {};
  const canary = o.canary ? "金丝雀先行" : "全量并行";
  const conc = Math.max(1, Math.min(8, Math.round(Number(o.concurrency || 2)) || 2));
  const policy = (o.busyPolicy || "drain_wait") === "skip" ? "跳过忙节点" : "排空等待";
  const downgrade = o.allowDowngrade ? " · 允许降级" : "";
  const advText = `${canary} · 并发 ${conc} · ${policy}${downgrade}`;
  let impactText = "控制面重启完成并通过健康验收后，自动按策略滚动升级过期节点 Agent。";
  if (!o.autoAgents) {
    impactText = "仅升级控制面；完成后可随时在「算力节点」视图单独触发 Agent OTA。";
  } else if (Number(o.outdatedCount || 0) > 0) {
    impactText = `控制面验收通过后将自动滚动升级过期 Agent（当前已有 ${o.outdatedCount} 台节点处于版本漂移）。`;
  }
  return { advText, impactText };
}

function puSyncDomPanel(opts) {
  const o = opts || {};
  const dz = o.dropzone;
  if (dz) {
    dz.classList.toggle("is-compact", Boolean(o.hasPackages));
    dz.classList.toggle("is-busy", Boolean(o.uploading));
  }
  if (o.archHint && o.hostArch) {
    o.archHint.textContent = `当前控制面架构 ${o.hostArch}，请上传 inferbench-installer-${o.hostArch}-<version>.tar.gz`;
  }
  const rdRes = puRenderReadiness(o.readiness, o.preflight, o.selectedPkg);
  if (o.rdPanel) o.rdPanel.innerHTML = rdRes.html;
  if (o.rdBadge) {
    if (!o.readiness && !o.preflight) {
      o.rdBadge.className = "badge";
      o.rdBadge.textContent = "检测中";
    } else if (rdRes.allOk) {
      o.rdBadge.className = "badge badge--ok";
      o.rdBadge.textContent = "就绪";
    } else if (rdRes.platformUpgradeActive && rdRes.blockers.length === 0) {
      o.rdBadge.className = "badge badge--warn";
      o.rdBadge.textContent = "升级中";
    } else if (!rdRes.diskOk || !rdRes.privOk) {
      o.rdBadge.className = "badge badge--danger";
      o.rdBadge.textContent = "存在阻塞";
    } else {
      o.rdBadge.className = "badge badge--warn";
      o.rdBadge.textContent = "集群忙碌";
    }
  }
  if (o.stepper) {
    o.stepper.innerHTML = puRenderStepper(o.status, {
      selectedPkg: o.selectedPkg,
      readinessOk: rdRes.clusterOk,
      diskOk: rdRes.diskOk,
      privilegeOk: rdRes.privOk,
    });
  }
  return rdRes;
}

function puPaintStatusPanel(els, st, opts) {
  const o = opts || {};
  const phaseEl = els.phaseEl;
  const msgEl = els.msgEl;
  if (!phaseEl || !msgEl) return;
  if (!st || !st.status || st.status === "idle") {
    phaseEl.className = "badge";
    phaseEl.textContent = "空闲";
    msgEl.textContent = o.currentVersion
      ? `当前控制面版本 v${o.currentVersion}（${o.hostArch || "-"}）`
      : "尚未执行平台升级";
    if (els.metaEl) els.metaEl.textContent = "";
    if (els.errEl) { els.errEl.hidden = true; els.errEl.textContent = ""; }
    if (els.copyLogBtn) els.copyLogBtn.hidden = true;
    if (els.otaEmbed) { els.otaEmbed.hidden = true; els.otaEmbed.innerHTML = ""; }
    if (els.completeBanner) { els.completeBanner.hidden = true; els.completeBanner.innerHTML = ""; }
    if (els.rolloutBtn) els.rolloutBtn.hidden = true;
    return;
  }
  const tb = puStatusTextAndBadge(st);
  phaseEl.className = tb.badgeClass;
  phaseEl.textContent = tb.label;
  const note = typeof o.formatOtaNote === "function" ? o.formatOtaNote(st.agent_ota_note) : String(st.agent_ota_note || "");
  msgEl.textContent = note || st.error_message || tb.label;
  if (els.metaEl) {
    const parts = [];
    if (st.from_version || st.target_version) parts.push(`版本 v${st.from_version || "?"} → v${st.target_version || "?"}`);
    if (st.upgrade_id) parts.push(`任务 ${st.upgrade_id}`);
    if (st.updated_at) parts.push(`更新 ${st.updated_at}`);
    els.metaEl.textContent = parts.join(" · ");
  }
  if (els.errEl) {
    const baseErr = st.error_message || st.error_code || "";
    const tail = String(st.output_tail || "").trim();
    const errText = tail ? `${baseErr}\n\n${tail.slice(-1600)}` : baseErr;
    const showErr = Boolean(errText && (st.status === "failed" || st.status === "rolled_back"));
    els.errEl.hidden = !showErr;
    els.errEl.textContent = showErr ? errText : "";
    if (els.copyLogBtn) els.copyLogBtn.hidden = !showErr;
  }
  if (els.otaEmbed) {
    const rendered = puRenderOtaEmbed(st);
    els.otaEmbed.hidden = !rendered.visible;
    els.otaEmbed.innerHTML = rendered.html;
  }
  if (els.completeBanner) {
    const done = puRenderCompleteBanner(st, o.needsPageReload);
    els.completeBanner.hidden = !done.visible;
    els.completeBanner.classList.toggle("is-warn", done.tone === "warn");
    els.completeBanner.innerHTML = done.html;
  }
  if (els.rolloutBtn) {
    if (st.rollout_id) {
      els.rolloutBtn.hidden = false;
      els.rolloutBtn.dataset.rolloutId = st.rollout_id;
    } else {
      els.rolloutBtn.hidden = true;
      delete els.rolloutBtn.dataset.rolloutId;
    }
  }
}
