"use strict";
// Shared pure formatting and HTML rendering helpers for A/B/N Study views (live and offline mirror).

(function (globalScope) {
  const STUDY_STATUS_META = {
    DRAFT: ["草稿", "draft"], PREFLIGHT: ["预检中", "running"], RUNNING: ["运行中", "running"],
    WAITING_GATE: ["待审批门禁", "warn"], ANALYZING: ["记分分析中", "running"],
    COMPLETED: ["已完成", "ready"], PROMOTED: ["已采纳上线", "ok"], ROLLED_BACK: ["已回滚", "warn"],
    FAILED: ["失败", "failed"], ABORTED: ["已中止", "failed"], ARCHIVED: ["已归档", "draft"],
    PENDING: ["待执行", "draft"], SWITCHING: ["切换中", "running"], BLOCKED: ["已阻塞", "warn"],
    EXECUTING: ["执行中", "running"], SKIPPED: ["已跳过", "draft"],
  };
  const MODE_LABELS = {
    two_arm_ab: "双臂 A/B", multi_arm_matrix: "多臂矩阵 A/B/N",
    ofat_orthogonal: "OFAT 单因子正交", multi_track_tournament: "多轨锦标赛",
  };
  const STUDY_ROLE_LABELS = {
    control: "基线", challenger: "候选", candidate: "候选",
    quality_anchor: "质量基准", finalist: "决赛",
  };
  const STUDY_VERDICT_LABELS = {
    PASS_GREEN: "通过", PASS_YELLOW: "有条件通过", DISQUALIFIED: "不合格",
    INCOMPARABLE: "不可比", PENDING: "待裁决",
    SINGLE_WINNER: "单一胜出", DUAL_POOL_COMPLEMENTARY: "双池互补",
    INCONCLUSIVE: "结论未决",
  };
  const STUDY_CI_LABELS = {
    available: "可用", computed: "已计算", not_available: "暂不可用",
    insufficient_samples: "样本不足", insufficient_replicates: "复测不足（吞吐需 ≥ 3 轮）",
    single_sample: "单次采样", request_block_bootstrap: "请求分块 Bootstrap",
    paired_replicate_bootstrap: "跨轮成对 Bootstrap",
  };
  const WAIVER_OPTIONS = [
    ["COMPARABILITY_SUITE_MISMATCH", "评测集不一致豁免 (COMPARABILITY_SUITE_MISMATCH)"],
    ["COMPARABILITY_ENV_MISMATCH", "硬件/环境不一致豁免 (COMPARABILITY_ENV_MISMATCH)"],
    ["GENERIC_SCOPE_OVERRIDE", "通用范围覆盖豁免 (GENERIC_SCOPE_OVERRIDE)"],
    ["FINALS_WINDOW_EXPIRED", "决赛时间窗超时豁免 (FINALS_WINDOW_EXPIRED)"],
  ];
  const STUDY_GUIDANCE = {
    DRAFT: ["info", "下一步：先执行「静态校验」或「执行预检」核对基线与节点一致性，确认无误后点击「确认启动」。"],
    PREFLIGHT: ["info", "正在执行环境预检，完成后将自动推进或进入人工门禁确认。"],
    RUNNING: ["info", "对照实验运行中，系统正按波次调度各实验臂并实时推送 study.* 事件。"],
    ANALYZING: ["info", "实验臂数据已汇总，请切换至「记分卡与帕累托」核对 Goodput/TPOT 并锁定胜者。"],
    COMPLETED: ["ok", "全部实验臂已完成，请核对记分卡与帕累托前沿后锁定胜者并按需导出对照镜像。"],
    PROMOTED: ["ok", "获胜配置已采纳上线；如线上指标出现回退，可随时点击右上角「一键回滚」。"],
    ROLLED_BACK: ["warn", "该实验已执行回滚，历史记分卡与审计轨迹已完整保留。"],
    FAILED: ["danger", "执行异常，可在下方对失败臂执行「追踪」排查或「重试」。"],
    ABORTED: ["danger", "实验已中止，可在「动态与审计」查看完整操作记录。"],
  };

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
      DRAFT: ["active", "idle", "idle", "idle", "idle"],
      PREFLIGHT: ["done", "active", "idle", "idle", "idle"],
      RUNNING: ["done", "done", "active", "idle", "idle"],
      WAITING_GATE: ["done", "done", "gate", "idle", "idle"],
      ANALYZING: ["done", "done", "done", "active", "idle"],
      COMPLETED: ["done", "done", "done", "done", "active"],
      PROMOTED: ["done", "done", "done", "done", "done"],
      ROLLED_BACK: ["done", "done", "done", "done", "gate"],
      ARCHIVED: ["done", "done", "done", "done", "done"],
    };
    return map[st] || ["done", "done", "failed", "idle", "idle"];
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
        '<div class="study-list-item-meta"><span translate="no">' + studyEsc(item.study_id) + '</span><span>' +
        studyEsc(MODE_LABELS[item.topology_mode] || item.topology_mode || "A/B/N") + '</span></div></button>';
    }).join("");
  }

  function renderStudyStepperHtml(status) {
    const states = studyStepperStates(status);
    return ["设计校验", "预检启动", "对照执行", "记分裁决", "采纳上线"].map((label, idx) =>
      '<li class="study-step" data-state="' + states[idx] + '"><span class="study-step-num">' + (states[idx] === "done" ? "✓" : (idx + 1)) + '</span><span>' + label + '</span></li>'
    ).join("");
  }

  function renderStudyCtaBarHtml(study, canMutate) {
    const st = String(study.status || "DRAFT").toUpperCase();
    const b = (cls, attr, val, txt) => '<button class="btn btn--' + cls + ' btn--small" type="button" ' + attr + '="' + val + '">' + txt + '</button>';
    const expBtnHtml = st === "DRAFT"
      ? '<button class="btn btn--secondary btn--small" type="button" disabled title="草稿状态暂无可导出的运行记录">导出对照镜像</button>'
      : b("secondary", "data-study-export", "1", "导出对照镜像");
    if (!canMutate) {
      return [b("secondary", "data-study-direct", "validate", "静态校验"), expBtnHtml, '<span class="detail-readonly-note">只读视角</span>'].join("");
    }
    const btns = [];
    if (st === "DRAFT") btns.push(b("secondary", "data-study-direct", "validate", "静态校验"), b("secondary", "data-study-modal", "preflight", "执行预检"), b("primary", "data-study-direct", "confirm", "确认启动"));
    else if (st === "PREFLIGHT" || st === "RUNNING") btns.push(b("secondary", "data-study-direct", "refresh", "刷新进度"), b("danger", "data-study-modal", "abort", "中止实验"));
    else if (st === "WAITING_GATE") btns.push(b("secondary", "data-study-modal", "waiver", "记录豁免"), b("primary", "data-study-focus-gate", "1", "审批放行"));
    else if (st === "ANALYZING") btns.push(b("secondary", "data-study-modal", "select-winner", "锁定胜者"), b("primary", "data-study-modal", "promote-all", "采纳上线"));
    else if (st === "COMPLETED") btns.push(b("secondary", "data-study-modal", "select-winner", "锁定胜者"), b("primary", "data-study-modal", "promote-all", "封存并发布"));
    else if (st === "PROMOTED") btns.push(b("danger", "data-study-modal", "rollback", "一键回滚"));
    else btns.push(b("secondary", "data-study-direct", "validate", "重新校验"));
    btns.push(expBtnHtml);
    btns.push(
      '<details class="study-more-menu"><summary>更多操作 ▾</summary><div class="study-more-popover">' +
        '<button type="button" data-study-direct="validate">静态校验</button>' +
        '<button type="button" data-study-modal="preflight">臂 Preflight</button>' +
        '<button type="button" data-study-modal="waiver">记录可比性豁免</button>' +
        '<button type="button" data-study-modal="select-winner">锁定轨道胜者</button>' +
        '<button type="button" data-study-modal="finals">装配 Finals 决赛</button>' +
        '<button type="button" data-study-modal="s4">触发 S4 摸顶</button>' +
        '<button type="button" data-study-modal="promote-seal">Phase 1 · 仅封存</button>' +
        '<button type="button" data-study-modal="promote-publish">Phase 2 · 仅发布</button>' +
        '<button type="button" class="is-danger" data-study-modal="rollback">一键回滚</button>' +
        '<button type="button" class="is-danger" data-study-modal="abort">中止 Study</button>' +
      '</div></details>'
    );
    return btns.join("");
  }

  function renderStudyGateHtml(study, canMutate) {
    if (String(study.status || "").toUpperCase() !== "WAITING_GATE") return "";
    const kind = study.pending_gate_kind || "manual_gate";
    const target = study.pending_target_id ? (" · target=" + study.pending_target_id) : "";
    const isWave = String(kind).toLowerCase().includes("wave");
    return '<div class="study-gate-head"><div><strong>待审批门禁 · ' + studyEsc(kind + target) + '</strong>' +
      '<p>请确认目标服务或环境已完成切换，填写门禁令牌（如有）后放行继续。</p></div>' +
      '<span class="status-pill" data-tone="warn">WAITING_GATE</span></div>' +
      (canMutate ? (
        '<div class="study-gate-inputs">' +
          studyField("门禁令牌 (token，可选)", '<input id="gate-inline-token" type="password" autocomplete="off" placeholder="回调或 SSE 提供的 gate_token" />') +
          studyField("目标臂 (可选)", '<input id="gate-inline-arm" type="text" autocomplete="off" value="' + studyEsc(study.pending_target_id || "") + '" placeholder="A0 / B0" />') +
          (isWave ? studyField("批准波次臂 (JSON，可选)", '<input id="gate-inline-wave-arms" type="text" autocomplete="off" placeholder=\'[{"label":"B1","role":"challenger"}]\' />') : "") +
        '</div><div class="study-gate-actions">' +
          '<button class="btn btn--primary btn--small" type="button" id="btn-gate-approve">确认放行并继续</button>' +
          '<button class="btn btn--secondary btn--small" type="button" data-study-modal="waiver">记录豁免</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-study-modal="abort">中止实验</button></div>'
      ) : '<p class="study-muted">仅实验创建者或管理员可审批放行。</p>');
  }

  function renderStudyTracksHtml(study, services, canMutate) {
    const tracks = Array.isArray(study.tracks) ? study.tracks : [];
    if (!tracks.length) return '<p class="study-muted">当前 Study 尚未定义轨道与实验臂。</p>';
    return tracks.map((tr) => {
      const tName = tr.name || tr.track_id || "default";
      const winner = tr.winner_arm_id || tr.winner_arm_label || "";
      const waves = tr.waves || [];
      const wavesHtml = waves.map((w, wIdx) => {
        const arms = w.arms || [];
        const armsHtml = arms.map((arm) => {
          const label = arm.label || arm.arm_id || "—";
          const role = String(arm.role || "challenger").toLowerCase();
          const isWin = winner && (winner === label || winner === arm.arm_id);
          const stMeta = studyStatusMeta(arm.status || "PENDING");
          const svcName = arm.service_id ? (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(arm.service_id, services) : arm.service_id) : "";
          const expRef = arm.experiment_id ? ("exp: " + arm.experiment_id) : (arm.service_id ? ("服务: " + svcName) : "待绑定执行");
          const actBtn = (act, txt, extra) => '<button class="btn btn--ghost btn--small" type="button" data-arm-act="' + act + '" data-arm="' + studyEsc(label) + '"' + (extra || "") + '>' + txt + '</button>';
          return '<div class="study-arm-card' + (isWin ? " is-winner" : "") + '"><div class="study-arm-top"><div class="study-arm-label"><span>' + studyEsc(label) + '</span>' +
            '<span class="study-role-tag' + (role === "control" ? " study-role-tag--control" : "") + '">' + studyEsc(STUDY_ROLE_LABELS[role] || role) + '</span>' +
            (isWin ? '<span class="study-role-tag study-role-tag--winner">胜出</span>' : '') +
            '</div><span class="status-pill" data-tone="' + studyEsc(stMeta.tone) + '">' + studyEsc(stMeta.label) + '</span></div>' +
            '<div class="study-arm-meta" translate="no"' + (arm.service_id && !arm.experiment_id ? (' title="' + studyEsc(arm.service_id) + '"') : '') + '>' + studyEsc(expRef) + '</div>' +
            '<div class="study-arm-actions"><button class="btn btn--ghost btn--small" type="button" data-arm-trace="' + studyEsc(label) + '">追踪</button>' +
            (canMutate ? (actBtn("preflight", "预检") + actBtn("retry", "重试") + actBtn("skip", "跳过") + actBtn("select-winner", "选为胜者", ' data-track="' + studyEsc(tName) + '"')) : '') +
            '</div></div>';
        }).join("");
        const wLbl = 'Wave ' + studyEsc(w.wave_no || 1) + (w.status ? (" · " + studyEsc(w.status)) : "");
        if (waves.length > 1 && wIdx < waves.length - 1) {
          return '<details class="study-wave-disclosure"><summary class="study-wave-label">' + wLbl + '（历史波次 · ' + arms.length + ' 臂）</summary><div class="study-arm-grid">' + armsHtml + '</div></details>';
        }
        return '<div class="study-wave-block"><div class="study-wave-label">' + wLbl + '</div><div class="study-arm-grid">' + armsHtml + '</div></div>';
      }).join("");
      return '<div class="study-track-card"><div class="study-track-head"><div class="study-track-title"><span>轨道 · ' + studyEsc(tName) + '</span>' +
        (tr.track_kind === "finals" ? '<span class="study-role-tag study-role-tag--control" title="Finals">决赛轮</span>' : '') +
        (winner ? '<span class="study-role-tag study-role-tag--winner">胜者: ' + studyEsc(winner) + '</span>' : '') + '</div>' +
        (canMutate ? '<button class="btn btn--secondary btn--small" type="button" data-study-modal="select-winner" data-track="' + studyEsc(tName) + '">锁定轨道胜者</button>' : '') +
        '</div>' + wavesHtml + '</div>';
    }).join("");
  }

  function renderStudyScorecardHtml(card) {
    if (!card) return '<p class="study-muted">点击“计算记分卡”汇总各实验臂的吞吐、延迟与可比性结论。</p>';
    const maxGp = Math.max(0, ...(card.rows || []).map((r) => Number((r.metrics || {}).goodput_tok_s_per_gpu) || 0));
    const rows = (card.rows || []).map((row) => {
      const m = row.metrics || {};
      const gpNum = Number(m.goodput_tok_s_per_gpu), hasGp = Number.isFinite(gpNum) && m.goodput_tok_s_per_gpu != null;
      const gpHtml = hasGp
        ? ('<div class="study-gp-cell"><span>' + studyEsc(gpNum.toFixed(1)) + '</span><div class="study-gp-track"><div class="study-gp-bar" style="width:' + (maxGp > 0 ? Math.max(6, Math.round(gpNum / maxGp * 100)) : 0) + '%"></div></div></div>')
        : '<span class="study-muted">未测</span>';
      const tpotRaw = m.s2b_tpot_p95_ms == null ? m.tpot_p95_ms : m.s2b_tpot_p95_ms;
      const tpotHtml = tpotRaw == null ? '<span class="study-muted">未测</span>' : studyEsc(tpotRaw);
      const err = m.error_count == null ? "—" : m.error_count;
      const v = row.verdict || "PENDING";
      const vLabel = STUDY_VERDICT_LABELS[v] || v;
      const roleRaw = String(row.role || "");
      const roleLabel = STUDY_ROLE_LABELS[roleRaw] || roleRaw || "—";
      return '<tr class="' + (v === "PASS_GREEN" ? "is-winner" : "") + '"><td><strong>' + studyEsc(row.label || row.arm_id) + '</strong></td>' +
        '<td title="' + studyEsc(roleRaw) + '">' + studyEsc(roleLabel) + '</td><td><span class="study-verdict study-verdict-' + studyEsc(v) + '" title="' + studyEsc(v) + '">' + studyEsc(vLabel) + '</span></td>' +
        '<td>' + gpHtml + '</td><td>' + tpotHtml + '</td><td>' + studyEsc(err) + '</td></tr>';
    }).join("");
    const finalV = card.final_verdict || "PENDING";
    const finalVLabel = STUDY_VERDICT_LABELS[finalV] || finalV;
    const ciRaw = card.ci_status || "not_available";
    const ciLabel = STUDY_CI_LABELS[ciRaw] || ciRaw;
    return '<div class="study-card-head"><strong title="' + studyEsc(finalV) + '">终局裁决：' + studyEsc(finalVLabel) + '</strong>' +
      '<span title="' + studyEsc(ciRaw) + '">置信区间：' + studyEsc(ciLabel) + '</span><span>基准臂：' + studyEsc(card.baseline_arm_id || "—") + '</span></div>' +
      '<div class="study-table-wrap"><table class="study-table"><thead><tr><th>实验臂</th><th>角色</th><th>裁决</th><th>Goodput (tok/s/GPU)</th><th>TPOT P95 (ms)</th><th>错误数</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="6">暂无臂数据</td></tr>') + '</tbody></table></div>';
  }

  function renderStudyEventsHtml(eventLog) {
    if (!eventLog || !eventLog.length) return '<p class="study-muted">暂无实时 study.* 事件。</p>';
    const row = (ev) => '<div class="study-event-row"><code>' + studyEsc(ev.event_type) + '</code><span>' + studyEsc(ev.study_id || "") + ' ' + studyEsc(ev.to_status || ev.pending_gate_kind || ev.arm_id || "") + '</span><span>' + studyEsc(ev.ts || "") + '</span></div>';
    const items = eventLog.slice(0, 60), head = items.slice(0, 6), rest = items.slice(6);
    return head.map(row).join("") + (rest.length ? ('<details class="ui-disclosure-more"><summary>展开其余 ' + rest.length + ' 条历史事件</summary>' + rest.map(row).join("") + '</details>') : "");
  }

  function getStudyGuidance(study) {
    const st = String(study.status || "DRAFT").toUpperCase();
    if (st === "WAITING_GATE") {
      return ["warn", "当前停在人工门禁（" + (study.pending_gate_kind || "manual_gate") + "），请在下方核对服务切换并点击放行。"];
    }
    return STUDY_GUIDANCE[st] || ["info", "查看下方轨道进度、记分卡与实时事件流。"];
  }

  globalScope.InferBenchStudyRender = {
    STUDY_STATUS_META,
    MODE_LABELS,
    STUDY_ROLE_LABELS,
    STUDY_VERDICT_LABELS,
    STUDY_CI_LABELS,
    WAIVER_OPTIONS,
    STUDY_GUIDANCE,
    studyEsc,
    studyStatusMeta,
    studyField,
    studyStepperStates,
    renderStudyListHtml,
    renderStudyStepperHtml,
    renderStudyCtaBarHtml,
    renderStudyGateHtml,
    renderStudyTracksHtml,
    renderStudyScorecardHtml,
    renderStudyEventsHtml,
    getStudyGuidance,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
