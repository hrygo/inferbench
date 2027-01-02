"use strict";
// Shared pure formatting and HTML rendering helpers for A/B/N Study views (live and offline mirror).

(function (globalScope) {
  const STUDY_STATUS_META = {
    DRAFT: ["草稿", "draft"], PREFLIGHT: ["预检中", "running"], RUNNING: ["运行中", "running"],
    WAITING_GATE: ["待切臂确认", "warn"], ANALYZING: ["自动判定中", "running"],
    COMPLETED: ["已完成", "ready"], PROMOTED: ["已采纳上线", "ok"], ROLLED_BACK: ["已回滚", "warn"],
    FAILED: ["失败", "failed"], ABORTED: ["已中止", "failed"], ARCHIVED: ["已归档", "draft"],
    PENDING: ["待执行", "draft"], SWITCHING: ["待切臂", "warn"], BLOCKED: ["预检未过", "warn"],
    EXECUTING: ["压测中", "running"], SKIPPED: ["已跳过", "draft"],
  };
  const MODE_LABELS = {
    two_arm_ab: "双臂 A/B 对照", multi_arm_matrix: "多臂矩阵 A/B/N",
    ofat_orthogonal: "单因子正交 OFAT", multi_track_tournament: "多轨锦标赛",
  };
  const STUDY_ROLE_LABELS = {
    control: "基线", challenger: "挑战", candidate: "挑战",
    quality_anchor: "质量锚点", finalist: "决赛",
  };
  const STUDY_VERDICT_LABELS = {
    PASS_GREEN: "达标通过", PASS_YELLOW: "告警通过", DISQUALIFIED: "不合格",
    INCOMPARABLE: "不可比", PENDING: "待判定",
    SINGLE_WINNER: "单一胜出", DUAL_POOL_COMPLEMENTARY: "双池互补",
    INCONCLUSIVE: "结论未决",
    CLEAR_WINNER: "明确胜出", TRADEOFF_WINNER: "权衡胜出",
    EXPLORATORY_LEAD: "探索性领先", EQUIVALENT: "性能持平", NO_VIABLE_CANDIDATE: "无合格候选",
  };
  const GATE_KIND_LABELS = {
    arm_switch: "同服务切臂核验", wave_approval: "波次审批门禁",
    waiver_required: "可比性豁免审批", track_winner: "决赛晋级确认",
    s4_fallback: "S4 备选方案确认", manual_gate: "人工确认门禁",
  };
  const STUDY_CI_LABELS = {
    available: "95% 置信区间可用", computed: "已计算", not_available: "暂不可用",
    insufficient_samples: "样本不足", insufficient_replicates: "复测不足（建议 ≥3 次）",
    single_sample: "单次点估计", request_block_bootstrap: "请求分块 Bootstrap",
    paired_replicate_bootstrap: "跨轮 Bootstrap 95% CI",
    replicate_bootstrap_95: "Bootstrap 95% CI", replicate_minmax_2: "双次极差区间",
    single_run_point: "单次点估计",
    HIGH: "高置信", MEDIUM: "中置信", EXPLORATORY: "探索性 (n=1)", UNTRUSTED: "不可采信",
  };
  const WAIVER_OPTIONS = [
    ["COMPARABILITY_SUITE_MISMATCH", "评测集不一致豁免 (COMPARABILITY_SUITE_MISMATCH)"],
    ["COMPARABILITY_ENV_MISMATCH", "硬件/环境差异豁免 (COMPARABILITY_ENV_MISMATCH)"],
    ["GENERIC_SCOPE_OVERRIDE", "通用范围覆盖豁免 (GENERIC_SCOPE_OVERRIDE)"],
    ["FINALS_WINDOW_EXPIRED", "决赛时间窗超时豁免 (FINALS_WINDOW_EXPIRED)"],
  ];
  const STUDY_GUIDANCE = {
    DRAFT: ["info", "下一步：检查各方案臂绑定的推理服务与评测工作负载，点击「确认启动」即可自动编排执行。"],
    PREFLIGHT: ["info", "正在执行在线连通性、空闲度与参数指纹预检…"],
    RUNNING: ["info", "对照实验运行中：独立服务自动并发，同服务按序串行并在切臂处暂停等待核验。"],
    ANALYZING: ["info", "所有实验臂已完成，正在汇总统计置信区间与帕累托前沿…"],
    COMPLETED: ["ok", "对照结论已就绪！默认流程在此结束，推荐点击「导出离线对比镜像」用于跨环境复核或归档。"],
    PROMOTED: ["ok", "获胜配置已采纳上线；如线上指标回退，可在「更多操作」中执行回滚。"],
    ROLLED_BACK: ["warn", "该实验已回滚至基准配置，历史记分卡与审计轨迹完整保留。"],
    FAILED: ["danger", "执行异常：请在下方查看失败原因，可点击「重试」或「追踪」定位问题。"],
    ABORTED: ["danger", "实验已中止，关联租约已释放，可在「动态与审计」查看完整记录。"],
  };

  const PREFLIGHT_CHECK_LABELS = {
    cooldown: "服务空闲检查", assert_arm: "参数指纹核验",
    flush_cache: "引擎缓存清理", warmup: "压测预热", dispatch: "任务派发检查",
  };
  const PREFLIGHT_CODE_LABELS = {
    CACHE_CLEANUP_UNSUPPORTED: "已跳过（引擎不支持）",
    CACHE_COLD_UNVERIFIABLE: "接口已清 · 冷态未验证",
    CACHE_NOT_FLUSHED: "缓存未清空",
    DISPATCH_ERROR: "派发失败",
  };
  const TRACK_NAME_LABELS = { exploration: "探索轨", finals: "决赛轨" };
  function formatTrackName(name) {
    const raw = String(name || "exploration");
    return TRACK_NAME_LABELS[raw.toLowerCase()] || raw;
  }
  function formatStudyElapsed(isoStart) {
    const ms = isoStart ? Date.parse(String(isoStart)) : NaN;
    if (!Number.isFinite(ms)) return "00:00";
    const sec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const p = (n) => (n < 10 ? "0" : "") + n;
    return h > 0 ? (h + ":" + p(m) + ":" + p(s)) : (p(m) + ":" + p(s));
  }
  function _studyStageDisplay(stageOrName, catalog) {
    const api = globalScope.InferBenchStageDisplay;
    if (api && typeof api.resolveStage === "function") {
      return api.resolveStage(stageOrName, { catalog });
    }
    const raw = typeof stageOrName === "string"
      ? stageOrName
      : String((stageOrName && (stageOrName.stage_name || stageOrName.active_stage_name || stageOrName.atom_id)) || "");
    return { fullLabel: raw, rawName: raw, renamed: false, tooltip: raw };
  }
  const STUDY_ICON = (id) => '<svg class="ui-icon ui-icon--xs" viewBox="0 0 24 24" aria-hidden="true"><use href="#ic-' + id + '"></use></svg>';

  function studyEsc(value) {
    if (typeof esc === "function") return esc(value);
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function studyStatusMeta(status) {
    const key = String(status || "DRAFT").toUpperCase();
    const hit = STUDY_STATUS_META[key];
    return hit ? { label: hit[0], tone: hit[1] } : { label: key, tone: "draft" };
  }

  function studyField(label, controlHtml) {
    return '<label class="study-field"><span>' + label + '</span>' + controlHtml + '</label>';
  }

  function studyStepperStates(status) {
    const st = String(status || "DRAFT").toUpperCase();
    const map = {
      DRAFT: ["active", "idle", "idle", "idle"],
      PREFLIGHT: ["done", "active", "idle", "idle"],
      RUNNING: ["done", "active", "idle", "idle"],
      WAITING_GATE: ["done", "gate", "idle", "idle"],
      ANALYZING: ["done", "done", "active", "idle"],
      COMPLETED: ["done", "done", "done", "done"],
      PROMOTED: ["done", "done", "done", "done"],
      ROLLED_BACK: ["done", "done", "done", "gate"],
      ARCHIVED: ["done", "done", "done", "done"],
    };
    return map[st] || ["done", "failed", "idle", "idle"];
  }

  function renderStudyListHtml(studies, filtered, selectedId) {
    if (!filtered.length) {
      return '<div class="study-list-empty">' + (studies.length ? "没有匹配的对照实验" : "暂无对照实验，点击右上角新建") + "</div>";
    }
    return filtered.map((item) => {
      const meta = studyStatusMeta(item.status);
      const sel = item.study_id === selectedId ? " is-selected" : "";
      const stUp = String(item.status || "").toUpperCase();
      const dot = (stUp === "RUNNING" || stUp === "WAITING_GATE")
        ? '<span class="study-live-dot" data-tone="' + (stUp === "WAITING_GATE" ? "warn" : "info") + '" aria-hidden="true"></span>'
        : "";
      return '<button type="button" role="option" class="study-list-item' + sel + '" data-select-study="' + studyEsc(item.study_id) + '">' +
        '<div class="study-list-item-top"><span class="study-list-item-name">' + dot + studyEsc(item.name || item.study_id) + '</span>' +
        '<span class="status-pill" data-tone="' + studyEsc(meta.tone) + '">' + studyEsc(meta.label) + '</span></div>' +
        '<div class="study-list-item-meta"><span translate="no" title="' + studyEsc(item.study_id) + '">' + studyEsc(item.study_id) + '</span><span title="' + studyEsc(MODE_LABELS[item.topology_mode] || item.topology_mode || "A/B/N") + '">' +
        studyEsc(MODE_LABELS[item.topology_mode] || item.topology_mode || "A/B/N") + '</span></div></button>';
    }).join("");
  }

  function renderStudyStepperHtml(status) {
    const states = studyStepperStates(status);
    return ["1. 方案就绪", "2. 预检切臂", "3. 统计判定", "4. 结论归档"].map((label, idx) =>
      '<li class="study-step" data-state="' + states[idx] + '"><span class="study-step-num">' + (states[idx] === "done" ? STUDY_ICON("check") : (idx + 1)) + '</span><span>' + label + '</span></li>'
    ).join("");
  }

  function _hasLockedWinner(study) {
    if (!study || typeof study !== "object") return false;
    if (study.selected_winner_arm_id) return true;
    if (Array.isArray(study.winner_arm_ids) && study.winner_arm_ids.length > 0) return true;
    if (Array.isArray(study.tracks) && study.tracks.some((t) => Boolean(t && (t.winner_arm_id || t.winner_arm_label)))) return true;
    return false;
  }

  function _isWinnerSelectionClosed(study, st) {
    if (["PROMOTED", "ROLLED_BACK", "ABORTED", "ARCHIVED"].includes(st)) return true;
    return st === "COMPLETED" && _hasLockedWinner(study);
  }

  function _renderStudyMoreMenuHtml(study, st, portalReady) {
    const isActive = ["DRAFT", "PREFLIGHT", "RUNNING", "WAITING_GATE", "ANALYZING"].includes(st);
    const isTerminal = ["COMPLETED", "PROMOTED", "ABORTED", "ROLLED_BACK", "ARCHIVED"].includes(st);
    const winnerClosed = _isWinnerSelectionClosed(study, st);
    const isMultiTrack = String(study.topology_mode || "") === "multi_track_tournament" || (Array.isArray(study.tracks) && study.tracks.length > 1);
    const item = (attr, val, icon, title, desc, opts) => {
      const o = opts || {};
      const cls = ["study-menu-item", o.danger ? "is-danger" : ""].filter(Boolean).join(" ");
      const dis = o.disabled ? (' disabled title="' + studyEsc(o.tip || desc) + '"') : "";
      const tag = o.tag ? ('<span class="study-menu-tag">' + studyEsc(o.tag) + '</span>') : "";
      return '<button type="button" role="menuitem" class="' + cls + '" ' + attr + '="' + val + '"' + dis + '>' +
        '<span class="study-menu-ico" aria-hidden="true">' + STUDY_ICON(icon) + '</span>' +
        '<span class="study-menu-copy"><span class="study-menu-title">' + studyEsc(title) + tag + '</span>' +
        '<span class="study-menu-desc">' + studyEsc(desc) + '</span></span></button>';
    };
    const groups = [];
    const checkItems = [item("data-study-direct", "validate", "verify", "检查方案配置", "校验服务绑定与压测负载参数")];
    if (!isTerminal) checkItems.push(item("data-study-modal", "preflight", "radar", "检测服务就绪", "探测连通性、空闲度与配置指纹"));
    checkItems.push(item("data-study-modal", "waiver", "shield-check", "登记环境差异说明", "记录软硬件差异并留存审计轨迹"));
    groups.push(["检查与审计", checkItems]);

    const evalItems = [];
    if (!winnerClosed && (isMultiTrack || (st !== "COMPLETED" && st !== "DRAFT"))) {
      evalItems.push(item("data-study-modal", "select-winner", "spark", isMultiTrack ? "选定各轨胜出方案" : "选定胜出方案",
        isMultiTrack ? "指定单个探索轨的胜出候选方案" : "确认本轮对比的推荐方案", { disabled: st === "DRAFT" }));
    }
    if (isMultiTrack) {
      evalItems.push(item("data-study-modal", "finals", "layers", "发起多轨决赛复测", "汇总各轨胜出方案同场加赛",
        { disabled: st === "DRAFT", tip: "需先选定各探索轨胜出方案后再发起决赛" }));
    }
    if (!["DRAFT", "ABORTED"].includes(st)) {
      evalItems.push(item("data-study-modal", "s4", "bolt", "追加满载压力复核", "对胜出方案做极限负载摸底验证"));
    }
    if (evalItems.length) groups.push(["评审与进阶", evalItems]);

    const canSeal = st === "COMPLETED" || st === "PROMOTED";
    const archiveItems = [
      item("data-study-modal", "promote-seal", "package", "归档本地结论快照",
        canSeal ? "将胜出方案与证据封存至本地仓" : "实验完成后可归档至本地证据仓", { disabled: !canSeal }),
    ];
    if (portalReady) {
      archiveItems.push(
        item("data-study-modal", "promote-publish", "upload", "仅同步外部发布平台", "将已归档结论推送至外部调优平台", { disabled: !canSeal }),
        item("data-study-modal", "promote-all", "check", "归档并同步外部平台", "一次完成本地归档与外部推送", { disabled: !canSeal })
      );
    } else {
      archiveItems.push(
        item("data-study-modal", "promote-all", "upload", "同步至外部发布平台", "未配置外部平台，建议归档或导出",
          { disabled: true, tag: "未配置", tip: "未配置外部调优发布门户（INFERBENCH_STUDY_ADOPTION_PORTAL_URL），仅支持本地归档或导出离线镜像" })
      );
    }
    groups.push(["结论归档", archiveItems]);

    const dangerItems = [];
    if (st === "PROMOTED" || portalReady) {
      dangerItems.push(item("data-study-modal", "rollback", "refresh", "撤销已发布结论",
        st === "PROMOTED" ? "将外部发布状态回退至基准配置" : "仅已同步至外部平台的实验支持撤销",
        { danger: true, disabled: st !== "PROMOTED" }));
    }
    if (isActive) {
      dangerItems.push(item("data-study-modal", "abort", "stop", "中止当前实验", "立即停止执行并释放关联节点租约", { danger: true }));
    }
    if (dangerItems.length) groups.push(["风险操作", dangerItems]);

    const body = groups.map(([label, list]) =>
      '<div class="study-menu-group" aria-hidden="true">' + studyEsc(label) + '</div>' + list.join("")
    ).join('<hr class="study-menu-sep" aria-hidden="true" />');
    return '<details class="study-more-menu"><summary aria-haspopup="menu">' + STUDY_ICON("sliders") + ' <span>更多操作</span></summary>' +
      '<div class="study-more-popover" role="menu" aria-label="更多操作">' + body + '</div></details>';
  }

  function renderStudyCtaBarHtml(study, canMutate, opts) {
    const options = opts || {};
    const readonlyMirror = Boolean(options.readonlyMirror);
    const st = String(study.status || "DRAFT").toUpperCase();
    const portalReady = Boolean(study.adoption_portal_configured);
    const b = (cls, attr, val, txt, extra, icon) => '<button class="btn btn--' + cls + ' btn--small" type="button" ' + attr + '="' + val + '"' + (extra || "") + '>' + (icon ? (STUDY_ICON(icon) + ' ') : '') + '<span>' + txt + '</span></button>';
    if (readonlyMirror) {
      return '<span class="status-pill" data-tone="info">离线镜像只读报告</span>';
    }
    const expBtnHtml = st === "DRAFT"
      ? '<button class="btn btn--secondary btn--small" type="button" disabled title="草稿状态暂无可导出的运行记录">' + STUDY_ICON("download") + ' <span>导出离线对比镜像</span></button>'
      : b(st === "COMPLETED" ? "primary" : "secondary", "data-study-export", "1", "导出离线对比镜像", "", "download");
    if (!canMutate) {
      return [b("secondary", "data-study-direct", "validate", "检查配置", "", "verify"), expBtnHtml, '<span class="detail-readonly-note">只读视角</span>'].join("");
    }
    const btns = [];
    if (st === "DRAFT") btns.push(b("secondary", "data-study-direct", "validate", "检查配置", "", "verify"), b("secondary", "data-study-modal", "preflight", "检测就绪", "", "radar"), b("primary", "data-study-direct", "confirm", "确认启动", "", "play"));
    else if (st === "PREFLIGHT" || st === "RUNNING") btns.push(b("secondary", "data-study-direct", "refresh", "刷新进度", "", "refresh"), b("danger", "data-study-modal", "abort", "中止实验", "", "stop"));
    else if (st === "WAITING_GATE") btns.push(b("secondary", "data-study-modal", "waiver", "登记差异说明", "", "shield-check"), b("primary", "data-study-focus-gate", "1", "核验并放行", "", "verify"));
    else if (st === "ANALYZING") btns.push(b("secondary", "data-study-direct", "refresh", "刷新状态", "", "refresh"));
    else if (st === "COMPLETED") {
      btns.push(expBtnHtml);
      if (_hasLockedWinner(study)) {
        btns.push('<span class="status-pill" data-tone="ok">已锁定胜出方案</span>');
      } else {
        btns.push(b("secondary", "data-study-modal", "select-winner", "锁定胜出方案", "", "spark"));
      }
    }
    else if (st === "PROMOTED") btns.push(expBtnHtml, b("danger", "data-study-modal", "rollback", "撤销发布", "", "refresh"));
    else btns.push(b("secondary", "data-study-direct", "validate", "重新检查配置", "", "verify"), expBtnHtml);
    if (st !== "COMPLETED" && st !== "PROMOTED" && !["FAILED", "ABORTED", "ARCHIVED", "ROLLED_BACK"].includes(st)) btns.push(expBtnHtml);
    btns.push(_renderStudyMoreMenuHtml(study, st, portalReady));
    return btns.join("");
  }

  function renderPreflightChecksHtml(report) {
    const checks = (report && Array.isArray(report.checks)) ? report.checks : [];
    if (!checks.length) return "";
    return '<div class="study-check-list">' + checks.map((c) => {
      const nameRaw = String(c.name || "check");
      const nameLbl = PREFLIGHT_CHECK_LABELS[nameRaw] || nameRaw;
      const codeRaw = String(c.code || "");
      const codeBadge = codeRaw
        ? (' <span class="study-ci-pill" title="' + studyEsc(codeRaw) + '">' + studyEsc(PREFLIGHT_CODE_LABELS[codeRaw] || codeRaw) + '</span>')
        : '';
      return '<div class="study-check-item" data-ok="' + (c.passed ? "true" : "false") + '">' +
        '<span class="study-check-ico">' + STUDY_ICON(c.passed ? "check" : "alert") + '</span>' +
        '<div><strong>' + studyEsc(nameLbl) + '</strong>' + codeBadge +
        '<div class="study-muted">' + studyEsc(c.detail || "") + '</div></div></div>';
    }).join("") + '</div>';
  }

  function renderStudyLiveMissionHtml(study, liveByExp, atomCatalog) {
    const st = String((study && study.status) || "").toUpperCase();
    if (!study || !["PREFLIGHT", "RUNNING", "ANALYZING"].includes(st)) return "";
    const allArms = [];
    (study.tracks || []).forEach((t) => (t.waves || []).forEach((w) => (w.arms || []).forEach((a) => allArms.push(a))));
    if (!allArms.length && Array.isArray(study.arms)) allArms.push(...study.arms);
    const targetReps = Math.max(1, Number((study.suite_spec && study.suite_spec.replicates) || 1));
    const totalUnits = Math.max(1, allArms.length * targetReps);
    const doneUnits = (study.arm_runs || []).filter((r) => r.status === "COMPLETED" && ["primary", "retry", "backfill"].includes(r.run_kind || "primary")).length;
    const activeArm = allArms.find((a) => ["EXECUTING", "PREFLIGHT"].includes(String(a.status || "").toUpperCase())) || null;
    const live = (activeArm && activeArm.experiment_id && typeof liveByExp === "function") ? liveByExp(activeArm.experiment_id) : null;
    const armDoneReps = activeArm ? (study.arm_runs || []).filter((r) => r.arm_id === activeArm.arm_id && r.status === "COMPLETED" && ["primary", "retry"].includes(r.run_kind || "primary")).length : 0;
    const stageRaw = live && (live.stage_name || live.active_stage_name);
    const stageDisp = stageRaw ? _studyStageDisplay({ stage_name: stageRaw, atom_id: live.atom_id, atom_title: live.atom_title, stage_label: live.stage_label }, atomCatalog) : null;
    const stageTxt = stageDisp ? (" · " + stageDisp.fullLabel) : "";
    let headline = "正在协调调度各方案臂…";
    let isDeterminate = false;
    let pctVal = 0;
    if (st === "ANALYZING") headline = "全部方案臂已完成，正在汇总统计置信区间与帕累托前沿…";
    else if (st === "PREFLIGHT" || (activeArm && String(activeArm.status || "").toUpperCase() === "PREFLIGHT")) {
      headline = activeArm ? ("正在执行方案臂 " + (activeArm.label || activeArm.arm_id) + " 在线预检与指纹核验…") : "正在执行在线预检…";
    } else if (activeArm) {
      const repPart = targetReps > 1 ? ("（第 " + Math.min(targetReps, armDoneReps + 1) + "/" + targetReps + " 轮）") : "";
      headline = "正在压测方案臂 " + (activeArm.label || activeArm.arm_id) + repPart + stageTxt;
      let frac = 0;
      if (live && live.duration_sec > 0) frac = Math.min(0.98, Math.max(0, Number(live.elapsed_sec || 0) / Number(live.duration_sec)));
      else if (live && live.total > 0) frac = Math.min(0.98, Math.max(0, Number(live.completed || live.done || 0) / Number(live.total)));
      if (doneUnits > 0 || frac > 0) {
        isDeterminate = true;
        pctVal = Math.min(99, Math.max(4, Math.round(((doneUnits + frac) / totalUnits) * 100)));
      }
    }
    const since = (activeArm && activeArm.started_at) || study.updated_at || study.created_at || "";
    const chips = [];
    if (live) {
      if (live.duration_sec > 0) chips.push("已压 " + Math.round(Number(live.elapsed_sec || 0)) + "s/" + Math.round(Number(live.duration_sec)) + "s");
      else if (live.total > 0) chips.push("请求 " + (live.completed || live.done || 0) + "/" + live.total);
      if (live.output_tps != null && Number.isFinite(Number(live.output_tps))) chips.push("实时吞吐 " + Number(live.output_tps).toFixed(1) + " tok/s");
      if (live.ttft_p95_ms != null && Number.isFinite(Number(live.ttft_p95_ms))) chips.push("TTFT P95 " + Number(live.ttft_p95_ms).toFixed(1) + " ms");
      if (live.tpot_p95_ms != null && Number.isFinite(Number(live.tpot_p95_ms))) chips.push("TPOT P95 " + Number(live.tpot_p95_ms).toFixed(1) + " ms");
    }
    const progHtml = isDeterminate
      ? '<progress class="study-progress" max="100" value="' + pctVal + '" aria-label="对照实验执行进度"></progress>'
      : '<progress class="study-progress" max="100" aria-label="对照实验执行进度"></progress>';
    const openBtn = (activeArm && activeArm.experiment_id)
      ? '<button type="button" class="btn btn--secondary btn--small" data-open-exp="' + studyEsc(activeArm.experiment_id) + '">' + STUDY_ICON("chart") + ' <span>查看实时运行</span></button>'
      : '';
    const titleAttr = (stageDisp && stageDisp.renamed) ? (' title="' + studyEsc(stageDisp.tooltip || stageDisp.rawName) + '"') : '';
    return '<div class="study-live-head"><div class="study-live-title"><span class="study-live-dot" data-tone="info" aria-hidden="true"></span><strong' + titleAttr + '>' + studyEsc(headline) + '</strong></div>' +
      '<div class="study-live-meta"><span class="study-live-elapsed" data-live-since="' + studyEsc(since) + '">已运行 ' + studyEsc(formatStudyElapsed(since)) + '</span>' +
      '<span class="study-ci-pill">已完成 ' + doneUnits + '/' + totalUnits + ' 轮' + (isDeterminate ? (' · ' + pctVal + '%') : '') + '</span>' + openBtn + '</div></div>' +
      progHtml +
      (chips.length ? ('<div class="study-live-metrics">' + chips.map((c) => '<span class="study-live-chip">' + studyEsc(c) + '</span>').join("") + '</div>') : '');
  }

  function renderStudyPausedBannerHtml(study, canMutate) {
    const reason = String(study.paused_reason || "");
    if (!reason) return "";
    const msg = reason === "control_failed"
      ? "基线臂执行失败，调度已自动暂停。请排查追踪日志后重试或跳过该臂以继续。"
      : ("调度已暂停：" + reason);
    const ctrl = (study.arms || []).find((a) => String(a.role) === "control") || (study.arms || [])[0];
    const lbl = ctrl ? (ctrl.label || ctrl.arm_id) : "";
    return '<div class="study-paused-banner"><div><strong>调度暂停</strong> · ' + studyEsc(msg) + '</div>' +
      (canMutate && lbl ? ('<div style="display:flex;gap:8px;"><button class="btn btn--primary btn--small" type="button" data-arm-act="retry" data-arm="' + studyEsc(lbl) + '">重试基线臂</button>' +
        '<button class="btn btn--secondary btn--small" type="button" data-arm-act="skip" data-arm="' + studyEsc(lbl) + '">跳过</button></div>') : '') + '</div>';
  }

  function renderStudyGateHtml(study, canMutate, services) {
    if (String(study.status || "").toUpperCase() !== "WAITING_GATE") return "";
    const kind = String(study.pending_gate_kind || "manual_gate");
    const kindLbl = GATE_KIND_LABELS[kind] || kind;
    const allArms = [];
    (study.tracks || []).forEach((t) => (t.waves || []).forEach((w) => (w.arms || []).forEach((a) => allArms.push(a))));
    const targetArm = allArms.find((a) => a.arm_id === study.pending_target_id || a.label === study.pending_target_id);
    const tLabel = targetArm ? (targetArm.label || targetArm.arm_id) : (study.pending_target_id || "");
    const rawSid = (targetArm && targetArm.service_id) || "";
    const svcDisp = rawSid ? (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(rawSid, services || []) : rawSid) : "—";
    const cliDiff = targetArm && targetArm.cli_params && Object.keys(targetArm.cli_params).length
      ? JSON.stringify(targetArm.cli_params)
      : "无显式参数差异";
    const isSwitch = kind === "arm_switch";
    const isWave = kind.toLowerCase().includes("wave");
    return '<div class="study-gate-head"><div><strong>待确认 · ' + studyEsc(kindLbl) + (tLabel ? (' · 目标方案 ' + studyEsc(tLabel)) : '') + '</strong>' +
      (isSwitch
        ? ('<ol class="study-reprobe-steps"><li>将服务 <strong title="' + studyEsc(rawSid) + '">' + studyEsc(svcDisp) + '</strong>' + (rawSid && svcDisp !== rawSid ? (' (<code translate="no">' + studyEsc(rawSid) + '</code>)') : '') + ' 按目标配置重启：<code>' + studyEsc(cliDiff) + '</code></li><li>确保服务恢复健康且 <code>/v1/models</code> 可达</li><li>点击下方「核验新配置并继续压测」，控制面将执行在线指纹复探（若发生参数漂移将返回 409 并引导记录豁免）</li></ol>')
        : '<p>请确认当前阶段审批条件已满足，确认后放行继续。</p>') +
      '</div><span class="status-pill" data-tone="warn">' + studyEsc(kindLbl) + '</span></div>' +
      (canMutate ? (
        '<div class="study-gate-actions" style="margin-top:10px;">' +
          (isSwitch ? '<button class="btn btn--primary btn--small" type="button" id="btn-gate-live-reprobe">' + STUDY_ICON("verify") + ' <span>核验新配置并继续压测</span></button>' : '') +
          '<button class="btn btn--secondary btn--small" type="button" data-study-modal="waiver">' + STUDY_ICON("shield-check") + ' <span>记录环境差异豁免</span></button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-study-modal="abort">' + STUDY_ICON("stop") + ' <span>中止实验</span></button>' +
        '</div>' +
        '<details style="margin-top:8px;"><summary class="study-muted" style="cursor:pointer;font-size:12px;">高级：使用回调令牌（gate_token）或波次审批 JSON 放行</summary>' +
        '<div class="study-gate-inputs" style="margin-top:8px;">' +
          studyField("门禁令牌 (token)", '<input id="gate-inline-token" type="password" autocomplete="off" placeholder="回调提供的 gate_token" />') +
          studyField("目标臂", '<input id="gate-inline-arm" type="text" autocomplete="off" value="' + studyEsc(tLabel) + '" placeholder="A0 / B0" />') +
          (isWave ? studyField("批准波次臂 (JSON)", '<input id="gate-inline-wave-arms" type="text" autocomplete="off" placeholder=\'[{"label":"B1","role":"challenger"}]\' />') : "") +
        '</div><div class="study-gate-actions"><button class="btn btn--secondary btn--small" type="button" id="btn-gate-approve">凭令牌放行</button></div></details>'
      ) : '<p class="study-muted">仅实验创建者或管理员可核验并放行。</p>');
  }

  function renderStudyTracksHtml(study, services, canMutate, opts) {
    const readonlyMirror = Boolean(opts && opts.readonlyMirror);
    const tracks = Array.isArray(study.tracks) ? study.tracks : [];
    if (!tracks.length) return '<p class="study-muted">当前对照实验尚未定义轨道与实验臂。</p>';
    const allArms = [];
    tracks.forEach((tr) => (tr.waves || []).forEach((w) => (w.arms || []).forEach((a) => allArms.push(a))));
    const armLabelById = {};
    allArms.forEach((a) => { armLabelById[a.arm_id] = a.label || a.arm_id; });
    const targetReps = Math.max(1, Number((study.suite_spec && study.suite_spec.replicates) || 1));
    const funnelHtml = (globalScope.InferBenchStudyCharts && typeof globalScope.InferBenchStudyCharts.renderStudyTournamentFunnelSvgHtml === "function")
      ? globalScope.InferBenchStudyCharts.renderStudyTournamentFunnelSvgHtml(study) : "";
    return funnelHtml + tracks.map((tr) => {
      const tName = tr.name || tr.track_id || "default";
      const winnerRaw = tr.winner_arm_id || tr.winner_arm_label || "";
      const winner = armLabelById[winnerRaw] || winnerRaw;
      const waves = tr.waves || [];
      const wavesHtml = waves.map((w, wIdx) => {
        const arms = w.arms || [];
        const armsHtml = arms.map((arm) => {
          const label = arm.label || arm.arm_id || "—";
          const role = String(arm.role || "challenger").toLowerCase();
          const armSt = String(arm.status || "PENDING").toUpperCase();
          const isWin = winner && (winner === label || winnerRaw === arm.arm_id);
          const stMeta = studyStatusMeta(armSt);
          const svcName = arm.service_id ? (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(arm.service_id, services) : arm.service_id) : "";
          const expRef = arm.experiment_id ? ("关联实验: " + arm.experiment_id) : (arm.service_id ? ("服务: " + svcName) : "待绑定服务");
          const repRuns = (study.arm_runs || []).filter((r) => r.arm_id === arm.arm_id && r.status === "COMPLETED").length;
          const repTxt = targetReps > 1 ? (" · 重复 " + repRuns + "/" + targetReps) : "";
          const pfHtml = (armSt === "BLOCKED" && arm.preflight_report) ? renderPreflightChecksHtml(arm.preflight_report) : "";
          const actBtn = (act, txt, extra) => '<button class="btn btn--ghost btn--small" type="button" data-arm-act="' + act + '" data-arm="' + studyEsc(label) + '"' + (extra || "") + '>' + txt + '</button>';
          const showRetry = canMutate && !readonlyMirror && ["FAILED", "BLOCKED"].includes(armSt);
          const showSkip = canMutate && !readonlyMirror && ["FAILED", "BLOCKED", "PENDING"].includes(armSt);
          const showPreflight = canMutate && !readonlyMirror && ["PENDING", "BLOCKED", "SWITCHING"].includes(armSt);
          const studySt = String(study.status || "").toUpperCase();
          const winnerClosed = _isWinnerSelectionClosed(study, studySt);
          const showWin = canMutate && !readonlyMirror && armSt === "COMPLETED" && !winnerClosed && !winner;
          const live = (arm.experiment_id && opts && typeof opts.liveByExp === "function") ? opts.liveByExp(arm.experiment_id) : null;
          let armLiveHtml = "";
          if (!readonlyMirror && (armSt === "PREFLIGHT" || armSt === "EXECUTING")) {
            const stg = live && (live.stage_name || live.active_stage_name);
            const stgDisp = stg ? _studyStageDisplay({ stage_name: stg, atom_id: live.atom_id, atom_title: live.atom_title, stage_label: live.stage_label }, opts && opts.atomCatalog) : null;
            const liveTxt = armSt === "PREFLIGHT" ? "在线预检与指纹核验中…" : ("压测执行中" + (targetReps > 1 ? (" · 第 " + Math.min(targetReps, repRuns + 1) + "/" + targetReps + " 轮") : "") + (stgDisp ? (" · " + stgDisp.fullLabel) : "…"));
            const liveTip = (stgDisp && stgDisp.renamed) ? (' title="' + studyEsc(stgDisp.tooltip || stgDisp.rawName) + '"') : '';
            const armPct = live && live.total > 0 ? Math.min(99, Math.round(Number(live.completed || live.done || 0) / Number(live.total) * 100)) : null;
            armLiveHtml = '<div class="study-arm-live"><span' + liveTip + '>' + studyEsc(liveTxt) + '</span>' +
              (armPct != null ? '<progress class="study-progress study-progress--sm" max="100" value="' + armPct + '" aria-label="方案臂执行进度"></progress>' : '<progress class="study-progress study-progress--sm" max="100" aria-label="方案臂执行进度"></progress>') + '</div>';
          }
          return '<div class="study-arm-card' + (isWin ? " is-winner" : "") + '" data-arm-id="' + studyEsc(arm.arm_id || label) + '"><div class="study-arm-top"><div class="study-arm-label"><span>' + studyEsc(label) + '</span>' +
            '<span class="study-role-tag' + (role === "control" ? " study-role-tag--control" : "") + '">' + studyEsc(STUDY_ROLE_LABELS[role] || role) + '</span>' +
            (isWin ? '<span class="study-role-tag study-role-tag--winner">胜出</span>' : '') +
            '</div><span class="status-pill" data-tone="' + studyEsc(stMeta.tone) + '">' + studyEsc(stMeta.label) + '</span></div>' +
            '<div class="study-arm-meta" translate="no"' + (arm.service_id && !arm.experiment_id ? (' title="' + studyEsc(arm.service_id) + '"') : '') + '>' + studyEsc(expRef + repTxt) + '</div>' +
            (arm.purpose ? ('<div class="study-muted" style="font-size:12px;">' + studyEsc(arm.purpose) + '</div>') : '') +
            armLiveHtml + pfHtml +
            '<div class="study-arm-actions"><button class="btn btn--ghost btn--small" type="button" data-arm-trace="' + studyEsc(label) + '">' + STUDY_ICON("radar") + ' <span>诊断追踪</span></button>' +
            (arm.experiment_id ? ('<button class="btn btn--ghost btn--small" type="button" data-open-exp="' + studyEsc(arm.experiment_id) + '">' + STUDY_ICON("chart") + ' <span>查看运行</span></button>') : '') +
            (showPreflight ? actBtn("preflight", "预检") : '') +
            (showRetry ? actBtn("retry", "重试") : '') +
            (showSkip ? actBtn("skip", "跳过") : '') +
            (showWin ? actBtn("select-winner", "选为胜者", ' data-track="' + studyEsc(tName) + '"') : '') +
            '</div></div>';
        }).join("");
        const wLbl = '波次 ' + studyEsc(w.wave_no || 1) + (w.status ? (" · " + studyEsc(studyStatusMeta(w.status).label)) : "");
        if (waves.length > 1 && wIdx < waves.length - 1) {
          return '<details class="study-wave-disclosure"><summary class="study-wave-label">' + wLbl + '（历史波次 · ' + arms.length + ' 臂）</summary><div class="study-arm-grid">' + armsHtml + '</div></details>';
        }
        return '<div class="study-wave-block"><div class="study-wave-label">' + wLbl + '</div><div class="study-arm-grid">' + armsHtml + '</div></div>';
      }).join("");
      return '<div class="study-track-card"><div class="study-track-head"><div class="study-track-title"><span>轨道 · ' + studyEsc(formatTrackName(tName)) + '</span>' +
        (tr.track_kind === "finals" ? '<span class="study-role-tag study-role-tag--control">决赛轮</span>' : '') +
        (winner ? '<span class="study-role-tag study-role-tag--winner">胜者: ' + studyEsc(winner) + '</span>' : '') + '</div>' +
        (canMutate && !readonlyMirror && !winner && !_isWinnerSelectionClosed(study, String(study.status || "").toUpperCase()) ? '<button class="btn btn--secondary btn--small" type="button" data-study-modal="select-winner" data-track="' + studyEsc(tName) + '">选定胜出方案</button>' : '') +
        '</div>' + wavesHtml + '</div>';
    }).join("");
  }

  function renderStudyL1BannerHtml(card, study, opts) {
    if (!card || !(card.rows || []).length) return "";
    const scApi = globalScope.InferBenchStudyScoring;
    if (scApi && scApi.isV2Card(card) && ((scApi.getActiveSimCard && scApi.getActiveSimCard() && !((opts || {}).readonlyMirror)) || (card.scoring_policy && card.scoring_policy.mode === "weighted_utility"))) {
      return scApi.renderScorecardV2HeroHtml(card, study, opts);
    }
    const rows = card.rows || [];
    const baseId = card.baseline_arm_id || (rows[0] && rows[0].arm_id);
    const base = rows.find((r) => r.arm_id === baseId) || rows[0];
    const cands = rows.filter((r) => r.arm_id !== base.arm_id);
    const lockedWinners = (study && Array.isArray(study.winner_arm_ids) && study.winner_arm_ids.length)
      ? rows.filter((r) => study.winner_arm_ids.includes(r.arm_id)) : [];
    const greenRec = cands.filter((r) => r.pareto_front && r.verdict === "PASS_GREEN");
    const yellowRec = cands.filter((r) => r.pareto_front && r.verdict === "PASS_YELLOW");
    const metricOf = (r, key, fb) => {
      const m = r.metrics || {};
      const v = m[key] != null ? m[key] : (fb ? m[fb] : null);
      return v == null ? NaN : Number(v);
    };
    let top = base, tone = "info", headline = "基线方案 " + (base.label || base.arm_id) + " 运行摘要";
    if (lockedWinners.length) {
      top = lockedWinners[0]; tone = "ok";
      headline = "已锁定胜出方案 " + (top.label || top.arm_id) + "（对比基线 " + (base.label || base.arm_id) + "）";
    } else if (greenRec.length) {
      top = greenRec[0]; tone = "ok";
      headline = "推荐优先考虑方案 " + (top.label || top.arm_id) + "（对比基线 " + (base.label || base.arm_id) + "）";
    } else if (yellowRec.length) {
      top = yellowRec[0]; tone = "warn";
      headline = "候选方案 " + (top.label || top.arm_id) + " 告警达标（对比基线 " + (base.label || base.arm_id) + "）";
    } else if (cands.length) {
      top = cands.reduce((best, r) => ((metricOf(r, "goodput_tok_s_per_gpu", "agg_output_tps") || 0) > (metricOf(best, "goodput_tok_s_per_gpu", "agg_output_tps") || 0) ? r : best), cands[0]);
      const allPassed = rows.every((r) => ["PASS_GREEN", "PASS_YELLOW"].includes(r.verdict));
      tone = "info";
      headline = allPassed
        ? ("方案对比：" + (top.label || top.arm_id) + " vs 基线 " + (base.label || base.arm_id) + "（均已达标，性能无统计显著差异）")
        : ("方案对比：" + (top.label || top.arm_id) + " vs 基线 " + (base.label || base.arm_id) + "（暂无统计显著胜出）");
    }
    const fmtDeltaInfo = (cur, ref, lowerGood, ciObj) => {
      const a = Number(cur), b = Number(ref);
      if (!Number.isFinite(a) || !Number.isFinite(b) || b === 0) return ["—", "is-flat"];
      const pct = ((a - b) / Math.abs(b)) * 100;
      if (Math.abs(pct) < 0.05) return ["持平 (0.0%)", "is-flat"];
      const ciCrossesZero = ciObj && typeof ciObj.delta_pct_low === "number" && typeof ciObj.delta_pct_high === "number" && ciObj.delta_pct_low <= 0 && ciObj.delta_pct_high >= 0;
      if (Math.abs(pct) < 0.5 || ciCrossesZero) return [(pct > 0 ? "+" : "") + pct.toFixed(1) + "%", "is-flat"];
      const better = lowerGood ? pct < 0 : pct > 0;
      return [(pct > 0 ? "+" : "") + pct.toFixed(1) + "%" + (better ? " (优)" : ""), better ? "is-good" : "is-bad"];
    };
    const ciTier = STUDY_CI_LABELS[card.ci_tier || card.ci_status || "not_available"] || (card.ci_tier || card.ci_status || "—");
    const isSame = top.arm_id === base.arm_id;
    const dGp = fmtDeltaInfo(metricOf(top, "goodput_tok_s_per_gpu", "agg_output_tps"), metricOf(base, "goodput_tok_s_per_gpu", "agg_output_tps"), false, (top.ci || {}).goodput_tok_s_per_gpu);
    const dTtft = fmtDeltaInfo(metricOf(top, "ttft_p95_ms"), metricOf(base, "ttft_p95_ms"), true, (top.ci || {}).ttft_p95_ms);
    const dTpot = fmtDeltaInfo(metricOf(top, "tpot_p95_ms"), metricOf(base, "tpot_p95_ms"), true, (top.ci || {}).tpot_p95_ms);
    const kpiHtml = isSame
      ? '<span class="study-l1-kpi">单卡吞吐<strong>' + studyEsc(Number.isFinite(metricOf(base, "goodput_tok_s_per_gpu", "agg_output_tps")) ? metricOf(base, "goodput_tok_s_per_gpu", "agg_output_tps").toFixed(1) : "—") + '</strong></span>' +
        '<span class="study-l1-kpi">TTFT P95<strong>' + studyEsc(Number.isFinite(metricOf(base, "ttft_p95_ms")) ? metricOf(base, "ttft_p95_ms").toFixed(1) + " ms" : "—") + '</strong></span>' +
        '<span class="study-l1-kpi">TPOT P95<strong>' + studyEsc(Number.isFinite(metricOf(base, "tpot_p95_ms")) ? metricOf(base, "tpot_p95_ms").toFixed(1) + " ms" : "—") + '</strong></span>'
      : '<span class="study-l1-kpi ' + dGp[1] + '">吞吐 Δ<strong>' + studyEsc(dGp[0]) + '</strong></span>' +
        '<span class="study-l1-kpi ' + dTtft[1] + '">TTFT P95 Δ<strong>' + studyEsc(dTtft[0]) + '</strong></span>' +
        '<span class="study-l1-kpi ' + dTpot[1] + '">TPOT P95 Δ<strong>' + studyEsc(dTpot[0]) + '</strong></span>';
    const cta = (opts && opts.readonlyMirror) ? "" : '<button class="btn btn--primary btn--small" type="button" data-study-export="1">' + STUDY_ICON("download") + ' <span>导出离线对比镜像</span></button>';
    return '<div class="study-l1-banner" data-tone="' + tone + '"><div><strong>' + studyEsc(headline) + '</strong>' +
      '<div class="study-l1-kpis" style="margin-top:4px;">' + kpiHtml + '<span class="study-ci-pill">' + studyEsc(ciTier) + '</span></div></div>' + cta + '</div>';
  }

  function renderStudyScorecardHtml(card, opts) {
    if (!card) return '<p class="study-muted">点击“重新计算记分卡”汇总各方案臂的吞吐、延迟与门禁结论。</p>';
    const scApi = globalScope.InferBenchStudyScoring;
    const activeCard = (!((opts || {}).readonlyMirror) && scApi && scApi.getActiveSimCard && scApi.getActiveSimCard()) || card;
    if (scApi && scApi.isV2Card(activeCard) && activeCard.scoring_policy && activeCard.scoring_policy.mode === "weighted_utility") {
      return scApi.renderScorecardV2TableHtml(card, opts);
    }
    const rowsList = activeCard.rows || [];
    const effGp = (r) => {
      const m = r.metrics || {};
      if (m.goodput_tok_s_per_gpu != null && Number.isFinite(Number(m.goodput_tok_s_per_gpu))) return [Number(m.goodput_tok_s_per_gpu), ""];
      if (m.agg_output_tps != null && Number.isFinite(Number(m.agg_output_tps))) return [Number(m.agg_output_tps), "聚合"];
      return [NaN, ""];
    };
    const maxGp = Math.max(0, ...rowsList.map((r) => { const [v] = effGp(r); return Number.isFinite(v) ? v : 0; }));
    const breakdown = Array.isArray(activeCard.per_atom_breakdown) ? activeCard.per_atom_breakdown : [];
    const baseRow = rowsList.find((r) => r.arm_id === activeCard.baseline_arm_id) || rowsList[0];
    const [baseGp] = baseRow ? effGp(baseRow) : [NaN];
    const rowsHtml = rowsList.map((row) => {
      const m = row.metrics || {};
      const [gpNum, gpTag] = effGp(row);
      const hasGp = Number.isFinite(gpNum);
      const gpHtml = hasGp
        ? ('<div class="study-gp-cell"><span>' + studyEsc(gpNum.toFixed(1)) + (gpTag ? (' <small class="study-muted">' + gpTag + '</small>') : '') + '</span><div class="study-gp-track"><div class="study-gp-bar" style="width:' + (maxGp > 0 ? Math.max(6, Math.round(gpNum / maxGp * 100)) : 0) + '%"></div></div></div>')
        : '<span class="study-muted">未测</span>';
      const deltaTxt = (hasGp && Number.isFinite(baseGp) && baseGp > 0 && row.arm_id !== (baseRow && baseRow.arm_id))
        ? (Math.abs((gpNum - baseGp) / baseGp * 100) < 0.05 ? "0.0%" : (((gpNum - baseGp) / baseGp * 100 > 0 ? "+" : "") + ((gpNum - baseGp) / baseGp * 100).toFixed(1) + "%"))
        : (row.arm_id === (baseRow && baseRow.arm_id) ? "基线" : "—");
      const ttft = m.ttft_p95_ms == null ? "—" : Number(m.ttft_p95_ms).toFixed(1);
      const tpotRaw = m.s2b_tpot_p95_ms == null ? m.tpot_p95_ms : m.s2b_tpot_p95_ms;
      const tpotTxt = tpotRaw == null ? "—" : Number(tpotRaw).toFixed(1);
      const ciObj = (row.ci && (row.ci.goodput_tok_s_per_gpu || row.ci.tpot_p95_ms)) || null;
      let ciTxt = "单次点估计 (n=1)", ciTip = "仅 1 轮测量，建议 ≥3 轮复测计算 95% CI";
      if (ciObj && ciObj.tier === "replicate_bootstrap_95" && ciObj.low != null && ciObj.high != null) {
        ciTxt = Number(ciObj.low).toFixed(1) + " ~ " + Number(ciObj.high).toFixed(1);
        ciTip = "Bootstrap 95% 置信区间 (n=" + (ciObj.n || row.replicas || 3) + ")";
      } else if (ciObj && ciObj.tier === "replicate_minmax_2" && ciObj.low != null && ciObj.high != null) {
        ciTxt = "极差 " + Number(ciObj.low).toFixed(1) + " ~ " + Number(ciObj.high).toFixed(1);
        ciTip = "双轮样本极差 (n=2)，建议 ≥3 轮计算 95% CI";
      }
      const v = row.verdict || "PENDING";
      const vLabel = STUDY_VERDICT_LABELS[v] || v;
      const roleLabel = STUDY_ROLE_LABELS[String(row.role || "")] || row.role || "—";
      const checks = Array.isArray(row.guardrail_checks) ? row.guardrail_checks : [];
      const passCnt = checks.filter((c) => c.passed).length;
      const gateTxt = checks.length ? (passCnt + "/" + checks.length + " 通过") : (m.error_count == null ? "—" : ("错误 " + m.error_count));
      const armAtoms = breakdown.filter((b) => b.arm_id === row.arm_id);
      const detailId = "arm-det-" + String(row.arm_id || row.label || "").replace(/[^a-zA-Z0-9_-]/g, "");
      const hasDetail = checks.length > 0 || armAtoms.length > 0;
      const detRow = hasDetail
        ? ('<tr class="study-arm-detail-row" id="' + studyEsc(detailId) + '" hidden><td colspan="9">' +
          (checks.length ? ('<div class="study-check-list">' + checks.map((c) => '<div class="study-check-item" data-ok="' + (c.passed ? "true" : "false") + '"><span class="study-check-ico">' + STUDY_ICON(c.passed ? "check" : "alert") + '</span><div><strong>' + studyEsc(c.label || c.code) + '</strong> · 实测 ' + studyEsc(c.observed) + '（阈值 ' + studyEsc(c.threshold) + '）</div></div>').join("") + '</div>') : '') +
          (armAtoms.length ? ('<div class="study-table-wrap"><table class="study-table"><thead><tr><th>评测阶段</th><th>吞吐 (' + studyEsc((armAtoms[0] && armAtoms[0].throughput_unit) || "tok/s/GPU") + ')</th><th>TTFT P95 (ms)</th><th>TPOT P95 (ms)</th><th>错误率</th></tr></thead><tbody>' +
            armAtoms.map((ba) => {
              const baDisp = _studyStageDisplay(ba, opts && opts.atomCatalog);
              return '<tr><td title="' + studyEsc(baDisp.tooltip || baDisp.rawName) + '">' + studyEsc(baDisp.fullLabel) + '</td><td>' + studyEsc(ba.goodput_tok_s_per_gpu == null ? "—" : Number(ba.goodput_tok_s_per_gpu).toFixed(1)) + '</td><td>' + studyEsc(ba.ttft_p95_ms == null ? "—" : Number(ba.ttft_p95_ms).toFixed(1)) + '</td><td>' + studyEsc(ba.tpot_p95_ms == null ? "—" : Number(ba.tpot_p95_ms).toFixed(1)) + '</td><td>' + studyEsc(ba.error_rate == null ? "—" : (Number(ba.error_rate) * 100).toFixed(2) + "%") + '</td></tr>';
            }).join("") +
            '</tbody></table></div>') : '') +
          '</td></tr>')
        : '';
      return '<tr class="' + (v === "PASS_GREEN" ? "is-winner" : "") + '" data-arm-id="' + studyEsc(row.arm_id || row.label) + '">' +
        '<td><strong>' + studyEsc(row.label || row.arm_id) + '</strong>' + (hasDetail ? (' <button type="button" class="btn btn--ghost study-detail-expand-btn" data-toggle-detail="' + studyEsc(detailId) + '">明细 ▾</button>') : '') + '</td>' +
        '<td>' + studyEsc(roleLabel) + '</td><td><span class="study-verdict study-verdict-' + studyEsc(v) + '">' + studyEsc(vLabel) + '</span></td>' +
        '<td>' + gpHtml + '</td><td class="study-num">' + studyEsc(ttft) + '</td><td class="study-num">' + studyEsc(tpotTxt) + '</td>' +
        '<td class="study-num">' + studyEsc(deltaTxt) + '</td><td><span class="study-ci-pill" title="' + studyEsc(ciTip) + '">' + studyEsc(ciTxt) + '</span></td><td>' + studyEsc(gateTxt) + '</td></tr>' + detRow;
    }).join("");
    const baseLabel = (baseRow && (baseRow.label || baseRow.arm_id)) || activeCard.baseline_arm_id || "—";
    const statTied = activeCard.verdict_detail && Array.isArray(activeCard.verdict_detail.stat_tied) ? activeCard.verdict_detail.stat_tied : [];
    const studyCtx = opts && opts.study ? opts.study : null;
    const rawFinalV = String(activeCard.final_verdict || "PENDING").toUpperCase();
    const finalVLabel = (_hasLockedWinner(studyCtx) && (rawFinalV === "INCONCLUSIVE" || rawFinalV === "PENDING"))
      ? "已锁定胜出方案"
      : ((rawFinalV === "INCONCLUSIVE" && statTied.length)
        ? "性能持平（无统计显著差异）"
        : (STUDY_VERDICT_LABELS[rawFinalV] || activeCard.final_verdict || "—"));
    const ciLabel = STUDY_CI_LABELS[activeCard.ci_status || "not_available"] || activeCard.ci_status;
    const rawWarns = Array.isArray(activeCard.comparability) ? activeCard.comparability : (Array.isArray(activeCard.warnings) ? activeCard.warnings : ((activeCard.verdict_detail && Array.isArray(activeCard.verdict_detail.warnings)) ? activeCard.verdict_detail.warnings : []));
    const coldWarns = rawWarns.filter((w) => w && String(w.code || "") === "COLD_STATE_UNVERIFIED_EXCLUDED");
    const armLabelMap = {};
    rowsList.forEach((r) => { if (r && r.arm_id) armLabelMap[r.arm_id] = r.label || r.arm_id; });
    const coldMoreTxt = coldWarns.length > 4 ? ("（另有 " + (coldWarns.length - 4) + " 项未展开）") : "";
    const coldWarnHtml = coldWarns.length
      ? ('<div class="study-paused-banner" role="status"><div><strong>冷态样本保护</strong> · 已排除 ' + coldWarns.length + ' 项未获权威冷态证明的冷阶段样本（原始运行与 Trace 已保留）：' +
        coldWarns.slice(0, 4).map((w) => studyEsc((armLabelMap[w.arm_id] || w.arm_id || "arm") + ": " + String(w.message || ""))).join("；") + coldMoreTxt + '</div></div>')
      : "";
    return '<div class="study-card-head"><strong>综合裁决：' + studyEsc(finalVLabel) + '</strong>' +
      '<span>置信度：' + studyEsc(ciLabel) + '</span><span>基准方案：' + studyEsc(baseLabel) + '</span></div>' +
      coldWarnHtml +
      '<div class="study-table-wrap" role="region" tabindex="0" aria-label="多臂记分卡对比表"><table class="study-table"><thead><tr><th>方案臂</th><th>角色</th><th>判定</th><th>单卡吞吐<small>tok/s/GPU</small></th><th>TTFT<small>P95 ms</small></th><th>TPOT<small>P95 ms</small></th><th>Δ%</th><th>95% CI / 波动</th><th>门禁</th></tr></thead><tbody>' +
      (rowsHtml || '<tr><td colspan="9">暂无方案臂数据</td></tr>') + '</tbody></table></div>';
  }

  function renderStudyEventsHtml(eventLog) {
    if (!eventLog || !eventLog.length) return '<p class="study-muted">暂无本实验相关事件记录。</p>';
    const row = (ev) => '<div class="study-event-row"><code>' + studyEsc(ev.event_type) + '</code><span>' + studyEsc(ev.detail || ev.to_status || ev.pending_gate_kind || ev.arm_id || "") + '</span><span>' + studyEsc(ev.ts || "") + '</span></div>';
    const items = eventLog.slice(0, 60), head = items.slice(0, 8), rest = items.slice(8);
    return head.map(row).join("") + (rest.length ? ('<details class="ui-disclosure-more"><summary>展开其余 ' + rest.length + ' 条历史事件</summary>' + rest.map(row).join("") + '</details>') : "");
  }

  function renderStudyContractSummaryHtml(study) {
    if (!study || typeof study !== "object") return "";
    const suite = study.suite_spec && typeof study.suite_spec === "object" ? study.suite_spec : {};
    const ov = suite.atom_overrides && typeof suite.atom_overrides === "object" ? suite.atom_overrides : {};
    const ovKeys = Object.keys(ov);
    const sp = study.scoring_policy && typeof study.scoring_policy === "object" ? study.scoring_policy : null;
    const spHas = Boolean(sp && (sp.preset_id || sp.mode || (sp.weights && Object.keys(sp.weights).length) || (sp.slo_targets && Object.keys(sp.slo_targets).length) || sp.ttft_p95_green_ms || sp.tpot_p95_green_ms));
    const nonDefaultRun = (suite.intensity && suite.intensity !== "standard") || (suite.engine && suite.engine !== "auto") || (suite.load_mode && suite.load_mode !== "remote") || (suite.scoring_metric_basis && suite.scoring_metric_basis !== "full_span");
    if (!ovKeys.length && !nonDefaultRun && !spHas) return "";
    const parts = [];
    if (suite.intensity && suite.intensity !== "standard") parts.push('<span class="study-contract-chip">强度 <code>' + studyEsc(suite.intensity) + '</code></span>');
    if (suite.engine && suite.engine !== "auto") parts.push('<span class="study-contract-chip">引擎 <code>' + studyEsc(suite.engine) + '</code></span>');
    if (suite.load_mode && suite.load_mode !== "remote") parts.push('<span class="study-contract-chip">发压 <code>' + studyEsc(suite.load_mode) + '</code></span>');
    if (suite.scoring_metric_basis && suite.scoring_metric_basis !== "full_span") parts.push('<span class="study-contract-chip">口径 <code>' + studyEsc(suite.scoring_metric_basis) + '</code></span>');
    if (ovKeys.length) parts.push('<span class="study-contract-chip is-accent">负载调优 <strong>' + ovKeys.length + ' 项</strong> <small>(' + studyEsc(ovKeys.slice(0, 3).join(", ")) + (ovKeys.length > 3 ? "…" : "") + ')</small></span>');
    if (spHas) {
      const pLbl = sp.preset_id ? String(sp.preset_id) : "custom";
      const modeLbl = sp.mode === "strict_pareto" ? "帕累托" : (sp.guardrail_violation_mode === "soft_penalty" ? "软扣分" : "效用打分");
      const shaRaw = study.scoring_policy_sha256 || sp.policy_sha256 || "";
      const sha = shaRaw ? String(shaRaw).slice(0, 10) + "…" : "";
      parts.push('<span class="study-contract-chip is-ok">打分策略 <code>' + studyEsc(pLbl) + '</code> · ' + studyEsc(modeLbl) + (sha ? (' · <code translate="no">' + studyEsc(sha) + '</code>') : '') + '</span>');
    }
    return '<span class="study-contract-lbl">配置契约摘要</span><div class="study-contract-chips">' + parts.join("") + '</div>';
  }

  function getStudyGuidance(study) {
    const st = String(study.status || "DRAFT").toUpperCase();
    if (st === "WAITING_GATE") {
      const lbl = GATE_KIND_LABELS[study.pending_gate_kind] || study.pending_gate_kind || "人工确认门禁";
      return ["warn", "当前停在「" + lbl + "」，请按下方 3 步完成服务切换后点击「核验新配置并继续压测」。"];
    }
    return STUDY_GUIDANCE[st] || ["info", "查看下方轨道进度、记分卡与审计时间线。"];
  }

  globalScope.InferBenchStudyRender = {
    STUDY_STATUS_META, MODE_LABELS, STUDY_ROLE_LABELS, STUDY_VERDICT_LABELS, GATE_KIND_LABELS,
    STUDY_CI_LABELS, WAIVER_OPTIONS, STUDY_GUIDANCE,
    studyEsc, studyStatusMeta, studyField, studyStepperStates,
    renderStudyListHtml, renderStudyStepperHtml, renderStudyCtaBarHtml, renderStudyPausedBannerHtml,
    renderPreflightChecksHtml, renderStudyGateHtml, renderStudyTracksHtml, renderStudyL1BannerHtml,
    renderStudyScorecardHtml, renderStudyEventsHtml, renderStudyContractSummaryHtml, getStudyGuidance,
    renderStudyLiveMissionHtml, formatStudyElapsed, formatTrackName,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
