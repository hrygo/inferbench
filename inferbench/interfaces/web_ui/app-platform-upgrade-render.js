"use strict";
/* Pure view-rendering helpers for Platform & Cluster Update Center (v2.6+). */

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
  if (typeof compareUpgradeVersions === "function") return compareUpgradeVersions(left, right);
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
    return { kind: "upgrade", badgeClass: "badge badge--ok", badgeText: `架构匹配 (${pkgArch || "-"})`, actionVerb: "一键升级", needsDowngradeFlag: false };
  }
  const cmp = _puCompareVersions(pkgVer, curVer);
  if (cmp > 0) {
    return { kind: "upgrade", badgeClass: "badge badge--ok", badgeText: `可升级 v${curVer} → v${pkgVer}`, actionVerb: `一键升级至 v${pkgVer}`, needsDowngradeFlag: false };
  }
  if (cmp === 0) {
    return { kind: "reinstall", badgeClass: "badge badge--warn", badgeText: `同版本重装 (v${pkgVer})`, actionVerb: `同版本重装 v${pkgVer}`, needsDowngradeFlag: false };
  }
  return { kind: "downgrade", badgeClass: "badge badge--danger", badgeText: `降级 v${curVer} → v${pkgVer}`, actionVerb: `降级至 v${pkgVer}`, needsDowngradeFlag: true };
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
  return upgrades.length ? upgrades[0] : matched[0];
}

function _puFormatElapsed(startedAtMs) {
  const start = Number(startedAtMs || 0);
  if (!Number.isFinite(start) || start <= 0) return "";
  const totalSec = Math.max(0, Math.floor((Date.now() - start) / 1000));
  return `${String(Math.floor(totalSec / 60)).padStart(2, "0")}:${String(totalSec % 60).padStart(2, "0")}`;
}

function _puBuildManualUpgradeCmd(pkg) {
  const target = String((pkg && pkg.path) || "").trim()
    || (pkg && pkg.filename ? `<state-dir>/installers/${String(pkg.filename).trim()}` : "<安装包路径>");
  return `(tmpdir=$(mktemp -d) && trap 'rm -rf "$tmpdir"' EXIT && tar -xzf "${target}" -C "$tmpdir" deploy/install-inferbench.sh && sudo bash "$tmpdir/deploy/install-inferbench.sh" --kit-tar "${target}" --yes)`;
}

function _puIsOtaActive(st) {
  const ota = st && st.agent_rollout;
  if (!ota || !ota.status) return false;
  return ["running", "paused", "cancelling"].includes(String(ota.status).toLowerCase());
}

const _PU_PHASE_LABELS = {
  launching: "启动升级任务",
  extracting: "解压安装包",
  preflight: "安装器预检",
  backing_up: "采集静态快照",
  installing: "切换新版控制面",
  restarting: "重启控制面服务",
  control_restarted_awaiting_finalize: "控制面已重启，等待本机收口校验",
  verifying: "健康验收中",
  local_agent: "更新本机 Agent",
  verifying_node: "验收本机节点",
  seeding: "同步 Agent 种子包",
  rolling_back: "自动回滚中",
};

const _PU_PHASE_STEPS = [
  { key: "extracting", label: "解压校验" },
  { key: "preflight", label: "运行预检" },
  { key: "backing_up", label: "静态快照" },
  { key: "installing", label: "切换版本" },
  { key: "restarting", label: "服务重启" },
  { key: "verifying", label: "健康验收" },
];

const _PU_PHASE_RANK = {
  launching: -1,
  extracting: 0,
  preflight: 1,
  backing_up: 2,
  installing: 3,
  restarting: 4,
  control_restarted_awaiting_finalize: 5,
  verifying: 5,
  local_agent: 5,
  verifying_node: 5,
  seeding: 5,
  completed: 6,
  completed_reconciled: 6,
  completed_fallback: 6,
};

function puRenderPhaseTimeline(st) {
  if (!st || !st.status || st.status === "idle") return "";
  const status = String(st.status || "").toLowerCase();
  const phase = String(st.phase || "launching").toLowerCase();
  const lastPhase = String(st.last_phase || "").toLowerCase();
  const isActive = ["launching", "running", "restarting"].includes(status);
  const isRb = phase === "rolling_back" || status === "rolled_back";
  const isFail = status === "failed" || status === "rolled_back";
  let curIdx = 0;
  if (status === "succeeded") {
    curIdx = 6;
  } else if (isFail || isRb) {
    if (phase === "launch_failed") curIdx = 0;
    else if (lastPhase && _PU_PHASE_RANK[lastPhase] !== undefined) curIdx = Math.max(0, _PU_PHASE_RANK[lastPhase]);
    else if (phase === "reconciled_timeout" || status === "rolled_back") curIdx = 5;
    else if (_PU_PHASE_RANK[phase] !== undefined) curIdx = Math.max(0, _PU_PHASE_RANK[phase]);
  } else if (_PU_PHASE_RANK[phase] !== undefined) {
    curIdx = _PU_PHASE_RANK[phase];
  }
  const items = _PU_PHASE_STEPS.map((step, idx) => {
    let cls = "";
    if (status === "succeeded") cls = "is-done";
    else if (idx < curIdx) cls = "is-done";
    else if (idx === curIdx && isActive) cls = isRb ? "is-warn" : "is-active";
    else if (idx === Math.max(0, curIdx) && isFail) cls = status === "rolled_back" ? "is-warn" : "is-error";
    return `<li class="pu-phase-node${cls ? " " + cls : ""}"><span class="pu-phase-dot" aria-hidden="true"></span><span class="pu-phase-label">${_puEsc(step.label)}</span></li>`;
  }).join("");
  const stepLbl = _PU_PHASE_STEPS[Math.min(_PU_PHASE_STEPS.length - 1, Math.max(0, curIdx))].label;
  let detail = "";
  if (isRb) {
    detail = isActive
      ? (String(st.phase_detail || "").trim() || `在「${stepLbl}」阶段触发自动回滚`)
      : `在「${stepLbl}」阶段触发自动回滚（已完成回滚）`;
  } else if (isFail) {
    detail = `在「${stepLbl}」阶段失败`;
  } else if (isActive) {
    detail = String(st.phase_detail || "").trim() || _PU_PHASE_LABELS[phase] || "执行中…";
  }
  return `<ol class="pu-phase-timeline" aria-label="控制面升级阶段进度">${items}</ol>` +
    (detail ? `<div class="pu-phase-detail muted">${_puEsc(detail)}</div>` : "");
}

function puRenderStepper(st, ctx) {
  const c = ctx || {};
  const draftNew = Boolean(c.draftNewRun);
  const status = draftNew ? "idle" : String((st && st.status) || "idle").toLowerCase();
  const isActive = ["launching", "running", "restarting"].includes(status);
  const otaActive = !draftNew && _puIsOtaActive(st);
  const hasPkg = Boolean(c.selectedPkg);
  const readyOk = c.readinessOk !== false && c.diskOk !== false && c.privilegeOk !== false;
  const ota = draftNew ? null : (st && st.agent_rollout);
  const otaStatus = ota ? String(ota.status || "").toLowerCase() : "";
  const otaNote = draftNew ? "" : String((st && st.agent_ota_note) || "");
  const otaTriggerError = otaNote.startsWith("agent_ota_error:");
  const otaFailed = otaStatus === "partial_failed" || otaStatus === "failed" || otaTriggerError;
  const otaCancelled = otaStatus === "cancelled";
  const outdatedCount = Math.max(0, Number(c.outdatedCount || 0));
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
    } else if (!st.auto_upgrade_agents && !ota && otaNote !== "no_outdated_agents" && outdatedCount > 0) {
      steps[3].cls = "is-skipped";
      steps[3].label = `待升 ${outdatedCount} 台`;
      steps[4].cls = "is-warn";
    } else if (ota || otaNote === "no_outdated_agents" || st.auto_upgrade_agents) {
      steps[3].cls = "is-done";
      steps[4].cls = allDone ? "is-done" : "is-active";
    } else {
      steps[3].cls = "is-done";
      steps[4].cls = "is-done";
    }
  } else if (hasPkg && readyOk) {
    steps[2].cls = "is-ready";
  }

  return steps
    .map((s) => `<li class="pu-step${s.cls ? " " + s.cls : ""}"><span class="pu-step-num">${s.num}</span><span class="pu-step-label">${_puEsc(s.label)}</span></li>`)
    .join("");
}

function puRenderReadiness(readiness, preflight, selectedPkg, opts) {
  const o = opts || {};
  const rd = readiness && typeof readiness === "object" ? readiness : null;
  const rdErr = String(o.readinessError || "").trim();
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
    if (rollouts.length) blockers.push({ label: `${rollouts.length} 个进行中 Agent OTA 批次`, tab: "agents", rolloutId: rollouts[0], actionLabel: "查看 OTA 进度" });
    if (studies.length) blockers.push({ label: `${studies.length} 项活跃 A/B/N 对照`, action: "studies", actionLabel: "前往对照实验" });
    if (deploys.length) blockers.push({ label: `${deploys.length} 项节点部署任务进行中`, action: "nodes", actionLabel: "前往算力节点" });
    if (exportsList.length) blockers.push({ label: `${exportsList.length} 项离线镜像导出进行中`, action: "offline", actionLabel: "前往离线工作台" });
    if (rd.incomplete_study_rollbacks) blockers.push({ label: "存在未完成的 Study 回滚日志", action: "studies", actionLabel: "前往对照实验排查" });
  }

  let clusterOk = false;
  let clusterCls = "";
  let clusterVal = "检测中…";
  let clusterNote = "核验在途实验、OTA、部署与导出";
  if (rdErr) {
    clusterOk = false;
    clusterCls = "is-fail";
    clusterVal = "预检失败";
    clusterNote = rdErr;
  } else if (rd) {
    clusterOk = Boolean(rd.ready !== false && blockers.length === 0 && !platActive);
    clusterCls = clusterOk ? "is-ok" : "is-warn";
    clusterVal = clusterOk ? "全部空闲" : `阻塞 ${blockers.length || 1} 项`;
    clusterNote = clusterOk ? "无在途任务，可安全重启控制面" : "处理完阻塞项后将自动检测并恢复就绪";
    if (platActive && blockers.length === 0) {
      clusterVal = "升级进行中";
      clusterNote = platUpgradeId ? `当前正在执行平台升级 ${platUpgradeId}` : "当前已有平台升级任务执行中";
    }
  }

  const diskFree = pf && pf.disk_free_bytes !== null && pf.disk_free_bytes !== undefined ? Number(pf.disk_free_bytes) : null;
  const diskReq = pf ? Number(pf.disk_required_bytes || 0) : 0;
  const diskOk = pf ? pf.disk_ok !== false : true;
  const diskCls = !pf ? "" : (diskOk ? "is-ok" : "is-fail");
  const diskVal = diskFree === null ? (pf ? "未知" : "检测中…") : `${_puFmtBytes(diskFree)} 可用`;
  const diskNote = diskReq > 0 ? (diskOk ? `至少需要 ${_puFmtBytes(diskReq)}` : `不足 ${_puFmtBytes(diskReq)}，可删除旧更新包释放空间`) : "磁盘空间满足要求";

  const privKnown = Boolean(pf && typeof pf.privilege_ok === "boolean");
  const privOk = privKnown ? pf.privilege_ok : true;
  const privCls = !privKnown ? "" : (privOk ? "is-ok" : "is-fail");
  const privVal = !privKnown ? "检测中…" : (privOk ? "已具备权限" : "权限不足");
  const privNote = privOk ? "支持 Web UI 原地执行升级" : "需要 root 或免密 sudo，或改用宿主机命令";

  const retryHtml = rdErr
    ? `<div class="pu-blockers is-error"><div class="pu-blocker-row"><span>预检请求失败：${_puEsc(rdErr)}</span><button class="btn btn--secondary btn--small" type="button" data-pu-retry-readiness="1">重试预检</button></div></div>`
    : "";

  const blockerRows = blockers.length
    ? `<div class="pu-blockers">${blockers.map((b) => {
        let btn = "";
        if (b.tab && b.rolloutId) btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-tab="${_puEsc(b.tab)}" data-pu-open-rollout-id="${_puEsc(b.rolloutId)}">${_puEsc(b.actionLabel)}</button>`;
        else if (b.tab) btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-tab="${_puEsc(b.tab)}">${_puEsc(b.actionLabel)}</button>`;
        else if (b.rolloutId) btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-open-rollout-id="${_puEsc(b.rolloutId)}">${_puEsc(b.actionLabel)}</button>`;
        else if (b.action) btn = `<button class="btn btn--secondary btn--small" type="button" data-pu-nav="${_puEsc(b.action)}">${_puEsc(b.actionLabel)}</button>`;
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
    html: `
      <div class="pu-readiness-grid">
        <div class="pu-check-card ${clusterCls}"><div class="pu-check-title"><span>集群空闲门禁</span></div><div class="pu-check-value">${_puEsc(clusterVal)}</div><div class="pu-check-note">${_puEsc(clusterNote)}</div></div>
        <div class="pu-check-card ${diskCls}"><div class="pu-check-title"><span>磁盘空间</span></div><div class="pu-check-value">${_puEsc(diskVal)}</div><div class="pu-check-note">${_puEsc(diskNote)}</div></div>
        <div class="pu-check-card ${privCls}"><div class="pu-check-title"><span>执行权限</span></div><div class="pu-check-value">${_puEsc(privVal)}</div><div class="pu-check-note">${_puEsc(privNote)}</div></div>
      </div>` + retryHtml + blockerRows + manualHtml,
    allOk: Boolean(rd && !rdErr && clusterOk && diskOk && privOk),
    clusterOk,
    diskOk,
    privOk,
    readinessError: rdErr,
    readinessKnown: Boolean(rd),
    blockers,
    platformUpgradeActive: platActive,
  };
}

function _puRenderSinglePackageCard(pkg, selectedFilename, currentVersion, hostArch, pkgOpts) {
  const opts = typeof pkgOpts === "string" ? { activePkgFilename: pkgOpts } : (pkgOpts || {});
  const selected = pkg.filename === selectedFilename;
  const rel = _puClassifyPackageRelation(pkg, currentVersion, hostArch);
  const ver = pkg.inferbench_version || pkg.version || "-";
  const shaFull = String(pkg.sha256 || "");
  const shaShort = shaFull.slice(0, 12);
  const inUse = Boolean(opts.activePkgFilename && pkg.filename === opts.activePkgFilename);
  const isDeleting = Boolean(opts.deletingFilename && pkg.filename === opts.deletingFilename);
  const isArmedDel = Boolean(!inUse && !isDeleting && opts.armedDeleteFilename && pkg.filename === opts.armedDeleteFilename);
  const shaBtn = shaShort
    ? `<button class="pu-sha-copy" type="button" data-pu-copy-sha="${_puEsc(shaFull)}" title="点击复制完整 SHA-256">SHA-256 ${_puEsc(shaShort)}</button>`
    : `<span>SHA-256 —</span>`;
  const delClass = isArmedDel ? "btn btn--danger btn--small pu-pkg-delete" : "btn btn--ghost btn--small pu-pkg-delete";
  const delLabel = isDeleting ? "删除中…" : (isArmedDel ? "确认删除？" : "删除");
  const delTitle = inUse ? "当前平台升级正在使用该更新包" : (isDeleting ? "正在删除更新包" : (isArmedDel ? "再次点击确认永久删除该更新包" : "删除该更新包以释放磁盘空间"));
  const delBtn = `<button class="${delClass}" type="button" data-pu-delete-pkg="${_puEsc(pkg.filename)}"${(inUse || isDeleting) ? " disabled" : ""} title="${delTitle}">${delLabel}</button>`;
  return `
    <label class="pu-pkg-card${selected ? " is-selected" : ""}${rel.kind === "arch_mismatch" ? " is-mismatch" : ""}">
      <input type="radio" name="pu-package-radio" value="${_puEsc(pkg.filename)}" ${selected ? "checked" : ""} />
      <div class="pu-pkg-body">
        <div class="pu-pkg-head">
          <div class="pu-pkg-name">${_puEsc(pkg.filename)}</div>
          <div class="pu-pkg-badges">
            <span class="${_puEsc(rel.badgeClass)}">${_puEsc(rel.badgeText)}</span>
            ${delBtn}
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

function puRenderPackageList(packages, selectedFilename, currentVersion, hostArch, pkgOpts) {
  const pkgs = Array.isArray(packages) ? packages : [];
  if (!pkgs.length) {
    return `<div class="muted pu-pkg-empty">暂无已上传的 All-in-One 更新包，请拖入或选择 <code>inferbench-installer-{arch}-{ver}.tar.gz</code>。</div>`;
  }
  const opts = typeof pkgOpts === "string" ? { activePkgFilename: pkgOpts } : (pkgOpts || {});
  const primary = pkgs.slice(0, 3);
  const rest = pkgs.slice(3);
  const openRest = rest.some((p) => (
    p.filename === selectedFilename
    || (opts.armedDeleteFilename && p.filename === opts.armedDeleteFilename)
    || (opts.deletingFilename && p.filename === opts.deletingFilename)
  ));
  let html = `<div class="pu-pkg-list">${primary.map((p) => _puRenderSinglePackageCard(p, selectedFilename, currentVersion, hostArch, pkgOpts)).join("")}</div>`;
  if (rest.length) {
    html += `<details class="pu-pkg-more"${openRest ? " open" : ""}><summary>展开历史更新包（${rest.length} 个）</summary><div class="pu-pkg-list">${rest.map((p) => _puRenderSinglePackageCard(p, selectedFilename, currentVersion, hostArch, pkgOpts)).join("")}</div></details>`;
  }
  return html;
}

function puRenderOtaEmbed(st) {
  const ota = st && st.agent_rollout;
  if (!ota || !ota.rollout_id) return { html: "", visible: false };
  const s = ota.summary && typeof ota.summary === "object" ? ota.summary : {};
  const statusKey = String(ota.status || "running").toLowerCase();
  const statusLabels = (typeof UPGRADE_ROLLOUT_STATUS_ZH !== "undefined" && UPGRADE_ROLLOUT_STATUS_ZH) || {
    running: "进行中", paused: "已暂停", cancelling: "正在取消", cancelled: "已取消",
    completed: "已完成", failed: "失败", partial_failed: "部分失败",
  };
  const total = Math.max(0, Number(s.total || 0));
  const doneCount = Number(s.succeeded || 0) + Number(s.failed || 0) + Number(s.rolled_back || 0) + Number(s.skipped || 0) + Number(s.cancelled || 0);
  const pct = total > 0 ? Math.min(100, Math.round((doneCount / total) * 100)) : 0;
  const barCls = (statusKey === "partial_failed" || statusKey === "failed") ? "is-error" : (statusKey === "completed" ? "is-ok" : "");
  const badgeCls = statusKey === "completed" ? "badge badge--ok" : ((statusKey === "partial_failed" || statusKey === "failed") ? "badge badge--danger" : "badge badge--warn");
  const html = `
    <div class="pu-ota-embed-head">
      <strong>关联节点 Agent OTA · <code>${_puEsc(ota.rollout_id)}</code></strong>
      <div class="pu-ota-embed-actions">
        <span class="${badgeCls}">${_puEsc(statusLabels[statusKey] || statusKey)}</span>
        <button class="btn btn--secondary btn--small" type="button" data-pu-tab="agents" data-pu-open-rollout-id="${_puEsc(ota.rollout_id)}">在更新中心管理</button>
      </div>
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

function puRenderCompleteBanner(st, needsPageReload, opts) {
  if (!st || st.status !== "succeeded" || _puIsOtaActive(st)) {
    return { html: "", visible: false, tone: "" };
  }
  const o = opts || {};
  const toVer = st.new_version || st.target_version || "";
  const ota = st.agent_rollout;
  const otaStatus = ota ? String(ota.status || "").toLowerCase() : "";
  const otaNote = String(st.agent_ota_note || "");
  const otaFailed = otaStatus === "partial_failed" || otaStatus === "failed" || otaNote.startsWith("agent_ota_error:");
  const otaCancelled = otaStatus === "cancelled";
  const planRows = Array.isArray(o.planRows) ? o.planRows : [];
  const outdatedCount = planRows.filter((r) => r.classification === "eligible").length;
  const blockedCount = planRows.filter((r) => r.classification === "blocked").length;
  const offlineCount = planRows.filter((r) => r.classification === "offline").length;
  const upToDateCount = planRows.filter((r) => r.classification === "up_to_date" || r.classification === "co_located").length;
  const seedArches = Array.isArray(st.agent_seed_arches) ? st.agent_seed_arches : [];

  let tone = "";
  let title = "";
  let desc = needsPageReload
    ? "检测到控制面版本已变更，建议立即刷新页面加载新版 Web UI 静态资源。"
    : "控制面已通过健康检查并就绪。";
  if (otaFailed) {
    tone = "warn";
    title = toVer ? `控制面已升级至 v${toVer}，但 Agent OTA 未全部成功` : "控制面已升级，但 Agent OTA 未全部成功";
    desc = "请在「节点 Agent OTA」查看失败节点诊断并一键重试；" + (needsPageReload ? "同时建议刷新页面加载新版界面。" : "控制面已就绪。");
  } else if (otaCancelled) {
    tone = "warn";
    title = toVer ? `控制面已升级至 v${toVer}（Agent OTA 已取消）` : "控制面已升级（Agent OTA 已取消）";
    desc = "可随时切换到「节点 Agent OTA」重新发起升级；" + (needsPageReload ? "建议先刷新页面加载新版界面。" : "控制面已就绪。");
  } else if (st.auto_upgrade_agents || ota) {
    title = toVer ? `全集群更新已完成（v${toVer}）` : "全集群更新已完成";
  } else {
    title = toVer ? `控制面更新已完成（v${toVer}）` : "控制面更新已完成";
  }

  let checklistHtml = "";
  if (o.showChecklist) {
    const bothSeeds = seedArches.includes("x86_64") && seedArches.includes("aarch64");
    const seedVal = seedArches.length ? seedArches.join(" / ") : "待同步";
    const seedCls = bothSeeds ? "is-ok" : (seedArches.length ? "is-warn" : "");
    const nodeCls = (planRows.length === 0 || (upToDateCount === planRows.length && !otaFailed)) ? "is-ok" : "is-warn";
    const unalignedParts = [];
    if (outdatedCount) unalignedParts.push(`待升 ${outdatedCount}`);
    if (blockedCount) unalignedParts.push(`缺包阻塞 ${blockedCount}`);
    if (offlineCount) unalignedParts.push(`离线 ${offlineCount}`);
    const nodeVal = planRows.length === 0
      ? "无纳管节点"
      : `${upToDateCount}/${planRows.length} 已对齐${unalignedParts.length ? `（${unalignedParts.join(" / ")}）` : ""}`;
    checklistHtml = `
      <ul class="pu-verify-list" aria-label="第 5 步升级完成验收项">
        <li class="is-ok">控制面健康版本：<b>v${_puEsc(toVer || o.currentVersion || "-")}</b></li>
        <li class="${seedCls}">Agent 种子包：<b>${_puEsc(seedVal)}</b></li>
        <li class="${nodeCls}">节点版本收敛：<b>${_puEsc(nodeVal)}</b></li>
        <li class="${needsPageReload ? "is-warn" : "is-ok"}">Web UI 资源：<b>${needsPageReload ? "待刷新加载新版" : "已是最新"}</b></li>
      </ul>`;
  }

  const actionBtns = [];
  if (ota && ota.rollout_id && (otaFailed || otaCancelled)) {
    actionBtns.push(`<button class="btn btn--secondary btn--small" type="button" data-pu-tab="agents" data-pu-open-rollout-id="${_puEsc(ota.rollout_id)}">${otaFailed ? "前往重试失败节点" : "查看已取消批次"}</button>`);
  } else if (otaFailed || otaCancelled || (!st.auto_upgrade_agents && (outdatedCount > 0 || blockedCount > 0))) {
    actionBtns.push(`<button class="btn btn--secondary btn--small" type="button" data-pu-tab="agents">${otaFailed ? "前往节点 OTA 处理" : (outdatedCount > 0 ? "前往升级过期 Agent" : "前往排查节点包")}</button>`);
  }
  if (needsPageReload) {
    actionBtns.push(`<button class="btn btn--primary btn--small" data-pu-reload="1" type="button">刷新页面加载新版界面</button>`);
  }
  return {
    visible: true,
    tone,
    html: `<div class="pu-complete-copy"><strong>${_puEsc(title)}</strong><span>${_puEsc(desc)}</span>${checklistHtml}</div>${actionBtns.length ? `<div class="pu-complete-actions">${actionBtns.join("")}</div>` : ""}`,
  };
}

function puComputeActionSummary(ctx) {
  const c = ctx || {};
  if (c.uploading) return { disabled: true, buttonLabel: "上传中…", summaryText: "正在上传并校验更新包，请稍候…", summaryTone: "", blockReason: "uploading" };
  if (c.starting) return { disabled: true, buttonLabel: "启动中…", summaryText: "正在启动平台原地升级任务…", summaryTone: "", blockReason: "starting" };
  if (c.active) return { disabled: true, buttonLabel: "升级执行中…", summaryText: "控制面升级正在进行，完成后将自动重连并汇总结果。", summaryTone: "is-warn", blockReason: "active" };
  if (!c.selectedPkg) return { disabled: true, buttonLabel: "开始平台原地升级", summaryText: "请先上传或选择一个 All-in-One 更新包", summaryTone: "", blockReason: "no_package" };
  const rel = _puClassifyPackageRelation(c.selectedPkg, c.currentVersion, c.hostArch);
  if (rel.kind === "arch_mismatch") {
    return { disabled: true, buttonLabel: "架构不匹配", summaryText: `所选更新包架构 (${c.selectedPkg.arch}) 与控制面 (${c.hostArch}) 不匹配`, summaryTone: "is-danger", blockReason: "arch_mismatch" };
  }
  if (rel.needsDowngradeFlag && !c.allowDowngrade) {
    return { disabled: true, buttonLabel: "需勾选允许降级", summaryText: `所选包版本低于当前 v${c.currentVersion}，请在高级策略中勾选“允许降级”`, summaryTone: "is-danger", blockReason: "downgrade_blocked" };
  }
  if (c.preflight && c.preflight.disk_ok === false) {
    return { disabled: true, buttonLabel: "磁盘空间不足", summaryText: `可用磁盘不足（至少需要 ${_puFmtBytes(c.preflight.disk_required_bytes)}），可删除旧包释放空间`, summaryTone: "is-danger", blockReason: "disk_low" };
  }
  if (c.preflight && c.preflight.privilege_ok === false) {
    return { disabled: true, buttonLabel: "执行权限不足", summaryText: "当前控制面缺少 root / 免密 sudo 权限，请复制上方宿主机命令执行", summaryTone: "is-danger", blockReason: "no_privilege" };
  }
  if (c.readinessError) {
    return { disabled: true, buttonLabel: "预检失败", summaryText: "环境就绪预检请求失败，请点击“重试预检”后继续", summaryTone: "is-danger", blockReason: "readiness_error" };
  }
  if (c.readiness === null) {
    return { disabled: true, buttonLabel: "检测就绪中…", summaryText: "正在检查集群在途任务门禁，请稍候…", summaryTone: "", blockReason: "readiness_loading" };
  }
  if (c.readiness && c.readiness.ready === false) {
    return { disabled: true, buttonLabel: "等待集群空闲", summaryText: "当前有在途实验、OTA、部署或导出任务，处理后将自动解除阻塞", summaryTone: "is-warn", blockReason: "cluster_busy" };
  }
  const agentTip = c.autoAgents ? "并自动滚动升级过期 Agent" : "（不自动升级 Agent）";
  return { disabled: false, buttonLabel: rel.actionVerb, summaryText: `将执行${rel.actionVerb}${agentTip}，控制面短暂重启约 15–45 秒`, summaryTone: "is-ok", blockReason: "" };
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
    return { stateKey: "active", badgeText: platActive ? "升级中" : "OTA中", titleText: platActive ? "控制面正在执行原地升级，点击查看进度" : "节点 Agent 正在批量升级，点击查看进度" };
  }
  if (c.needsPageReload) {
    return { stateKey: "reload", badgeText: "待刷新", titleText: "控制面已升级完成，点击查看结果并刷新加载新版界面" };
  }
  if (hasFailed) {
    return { stateKey: "attention", badgeText: st.status === "rolled_back" ? "已回滚" : "失败", titleText: "最近一次平台升级未成功，点击查看诊断日志" };
  }
  if (hasUpgradePkg) {
    return { stateKey: "ready", badgeText: "可升级", titleText: "检测到高于当前版本的 All-in-One 更新包，点击一键升级" };
  }
  if (driftedCount > 0) {
    return { stateKey: "ready", badgeText: String(driftedCount), titleText: `${driftedCount} 台节点 Agent 可升级，点击直达 Agent OTA` };
  }
  return { stateKey: "idle", badgeText: "", titleText: "打开平台与集群更新中心（控制面升级与节点 Agent OTA）" };
}

function puStatusTextAndBadge(st) {
  const status = (st && st.status) || "idle";
  const phase = (st && st.phase) || "";
  if (status === "succeeded") return { label: "升级完成", badgeClass: "badge badge--ok" };
  if (status === "rolled_back") return { label: "已回滚", badgeClass: "badge badge--warn" };
  if (status === "failed") return { label: "升级失败", badgeClass: "badge badge--danger" };
  if (["launching", "running", "restarting"].includes(status)) {
    return { label: _PU_PHASE_LABELS[phase] || _PU_PHASE_LABELS[status] || "升级执行中", badgeClass: "badge badge--warn" };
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
  if (!o.autoAgents) impactText = "仅升级控制面；完成后可随时在本中心「节点 Agent OTA」单独触发升级。";
  else if (Number(o.outdatedCount || 0) > 0) impactText = `控制面验收通过后将自动滚动升级过期 Agent（当前已有 ${o.outdatedCount} 台节点处于版本漂移）。`;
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
  const rdRes = puRenderReadiness(o.readiness, o.preflight, o.selectedPkg, { readinessError: o.readinessError });
  if (o.rdPanel) o.rdPanel.innerHTML = rdRes.html;
  if (o.rdBadge) {
    if (rdRes.readinessError) { o.rdBadge.className = "badge badge--danger"; o.rdBadge.textContent = "预检失败"; }
    else if (!o.readiness && !o.preflight) { o.rdBadge.className = "badge"; o.rdBadge.textContent = "检测中"; }
    else if (rdRes.allOk) { o.rdBadge.className = "badge badge--ok"; o.rdBadge.textContent = "就绪"; }
    else if (rdRes.platformUpgradeActive && rdRes.blockers.length === 0) { o.rdBadge.className = "badge badge--warn"; o.rdBadge.textContent = "升级中"; }
    else if (!rdRes.diskOk || !rdRes.privOk) { o.rdBadge.className = "badge badge--danger"; o.rdBadge.textContent = "存在阻塞"; }
    else if (!o.readiness) { o.rdBadge.className = "badge"; o.rdBadge.textContent = "检测中"; }
    else { o.rdBadge.className = "badge badge--warn"; o.rdBadge.textContent = "集群忙碌"; }
  }
  if (o.stepper) {
    o.stepper.innerHTML = puRenderStepper(o.status, {
      selectedPkg: o.selectedPkg,
      readinessOk: rdRes.clusterOk,
      diskOk: rdRes.diskOk,
      privilegeOk: rdRes.privOk,
      draftNewRun: o.draftNewRun,
      outdatedCount: o.outdatedCount,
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
    msgEl.textContent = o.currentVersion ? `当前控制面版本 v${o.currentVersion}（${o.hostArch || "-"}）` : "尚未执行平台升级";
    if (els.metaEl) els.metaEl.textContent = "";
    if (els.timelineEl) els.timelineEl.innerHTML = "";
    if (els.liveLogDetails) els.liveLogDetails.hidden = true;
    if (els.liveLogPre) els.liveLogPre.textContent = "";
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
  msgEl.textContent = note || st.phase_detail || st.error_message || tb.label;
  if (els.metaEl) {
    const parts = [];
    if (st.from_version || st.target_version) parts.push(`版本 v${st.from_version || "?"} → v${st.target_version || "?"}`);
    if (st.upgrade_id) parts.push(`任务 ${st.upgrade_id}`);
    if (st.updated_at) parts.push(`更新 ${st.updated_at}`);
    els.metaEl.textContent = parts.join(" · ");
  }
  if (els.timelineEl) els.timelineEl.innerHTML = puRenderPhaseTimeline(st);
  const logText = String(st.live_output_tail || st.output_tail || "").trim();
  const isErr = st.status === "failed" || st.status === "rolled_back";
  if (els.liveLogDetails && els.liveLogPre) {
    els.liveLogDetails.hidden = !logText;
    const nextLog = logText ? logText.slice(-4000) : "";
    if (els.liveLogPre.textContent !== nextLog) {
      const sh = Number(els.liveLogPre.scrollHeight || 0);
      const ch = Number(els.liveLogPre.clientHeight || 0);
      const stTop = Number(els.liveLogPre.scrollTop || 0);
      const wasAtBottom = sh <= ch || (stTop + ch >= sh - 24);
      els.liveLogPre.textContent = nextLog;
      if (wasAtBottom && els.liveLogPre.scrollHeight !== undefined) {
        els.liveLogPre.scrollTop = els.liveLogPre.scrollHeight;
      }
    }
    const uid = String(st.upgrade_id || "");
    if (isErr && logText && els.liveLogDetails.dataset && els.liveLogDetails.dataset.autoOpenedId !== uid) {
      els.liveLogDetails.open = true;
      els.liveLogDetails.dataset.autoOpenedId = uid;
    }
  }
  if (els.errEl) {
    const baseErr = st.error_message || st.error_code || "";
    const tail = String(st.output_tail || "").trim();
    const errText = tail ? `${baseErr}\n\n${tail.slice(-1600)}` : baseErr;
    const showErr = Boolean(errText && isErr);
    els.errEl.hidden = !showErr;
    els.errEl.textContent = showErr ? errText : "";
    if (els.copyLogBtn) els.copyLogBtn.hidden = !showErr && !logText;
  }
  let otaEmbedVisible = false;
  if (els.otaEmbed) {
    const rendered = puRenderOtaEmbed(st);
    otaEmbedVisible = rendered.visible;
    els.otaEmbed.hidden = !rendered.visible;
    els.otaEmbed.innerHTML = rendered.html;
  }
  if (els.completeBanner) {
    const done = puRenderCompleteBanner(st, o.needsPageReload, { planRows: o.planRows, currentVersion: o.currentVersion, showChecklist: o.showChecklist !== false });
    els.completeBanner.hidden = !done.visible;
    els.completeBanner.classList.toggle("is-warn", done.tone === "warn");
    els.completeBanner.innerHTML = done.html;
  }
  if (els.rolloutBtn) {
    if (st.rollout_id && !otaEmbedVisible) {
      els.rolloutBtn.hidden = false;
      els.rolloutBtn.dataset.rolloutId = st.rollout_id;
    } else {
      els.rolloutBtn.hidden = true;
      delete els.rolloutBtn.dataset.rolloutId;
    }
  }
}
