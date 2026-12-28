"use strict";
// Human-first A/B/N Controlled Study Workbench: Master-Detail flow, guided wizard,
// inline gate approval, per-arm actions, scorecard + Ghost Pareto SVG, and SSE sync.

const studyUi = {
  studies: [], current: "", currentStudy: null, scorecard: null, services: [],
  filter: "all", search: "", activeTab: "tracks", createMode: "visual",
  wizardArms: [
    { label: "A0", role: "control", notes: "" },
    { label: "B0", role: "challenger", notes: "" },
  ],
  pendingAction: null, pendingIdempotency: {}, eventLog: [], busy: false, bound: false,
};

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
const STUDY_ROLE_LABELS = { control: "基线", challenger: "候选", candidate: "候选" };
const STUDY_VERDICT_LABELS = { PASS_GREEN: "通过", PASS_YELLOW: "有条件通过", DISQUALIFIED: "不合格", INCOMPARABLE: "不可比", PENDING: "待裁决" };
const STUDY_CI_LABELS = { available: "可用", computed: "已计算", not_available: "暂不可用", insufficient_samples: "样本不足" };
const WAIVER_OPTIONS = [
  ["COMPARABILITY_SUITE_MISMATCH", "评测集不一致豁免 (COMPARABILITY_SUITE_MISMATCH)"],
  ["COMPARABILITY_ENV_MISMATCH", "硬件/环境不一致豁免 (COMPARABILITY_ENV_MISMATCH)"],
  ["GENERIC_SCOPE_OVERRIDE", "通用范围覆盖豁免 (GENERIC_SCOPE_OVERRIDE)"],
  ["FINALS_WINDOW_EXPIRED", "决赛时间窗超时豁免 (FINALS_WINDOW_EXPIRED)"],
];
const IDEMPOTENT_ACTIONS = new Set([
  "confirm", "resume", "retry", "finals", "s4",
  "promote-seal", "promote-publish", "promote-all", "rollback",
]);

function studyCanMutate(study) {
  if (typeof canControlExperiment === "function") return canControlExperiment(study);
  return (typeof isAdmin === "function" && isAdmin()) || Boolean(study && study.owner_name && typeof state !== "undefined" && String(study.owner_name).trim() === String(state.currentUser || "").trim());
}

function studyEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function studyErrMsg(err) { return typeof friendlyError === "function" ? friendlyError(err) : String((err && err.message) || err || "未知错误"); }
function studySetMessage(text, tone) {
  const el = $("study-message"); if (!el) return;
  el.hidden = !text; el.textContent = text || "";
  if (text) el.dataset.tone = tone === true ? "error" : (tone === false ? "ok" : (tone || "info"));
}
function studyStatusMeta(status) { const hit = STUDY_STATUS_META[String(status || "DRAFT").toUpperCase()]; return hit ? { label: hit[0], tone: hit[1] } : { label: String(status || "DRAFT").toUpperCase(), tone: "draft" }; }

function studyIdempotencyKey(action, studyId, version, body) {
  const text = [action, studyId, version, String(body || "")].join("|");
  let h1 = 2166136261, h2 = 2246822519;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ code, 16777619) >>> 0;
    h2 = Math.imul(h2 ^ (code + i), 3266489917) >>> 0;
  }
  return `ui-${action}-${h1.toString(16)}-${h2.toString(16)}`;
}

function studyField(label, controlHtml) {
  return '<label class="study-field"><span>' + label + '</span>' + controlHtml + '</label>';
}

function studyParseScalar(raw) {
  const v = String(raw).trim();
  if (!v || v === "null" || v === "~") return null;
  if (v === "true") return true;
  if (v === "false") return false;
  if (/^[-+]?\d+(\.\d+)?$/.test(v)) return Number(v);
  if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) return v.slice(1, -1);
  if (v.startsWith("{") || v.startsWith("[")) {
    try { return JSON.parse(v); } catch (_) {
      if (v.startsWith("[") && v.endsWith("]")) return v.slice(1, -1).split(",").map((x) => x.trim()).filter(Boolean).map(studyParseScalar);
      if (v.startsWith("{") && v.endsWith("}")) {
        const obj = {};
        v.slice(1, -1).split(",").map((x) => x.trim()).filter(Boolean).forEach((pair) => {
          const i = pair.indexOf(":");
          if (i > 0) obj[pair.slice(0, i).trim()] = studyParseScalar(pair.slice(i + 1));
        });
        return obj;
      }
    }
  }
  return v;
}

function studyParseYamlSubset(text) {
  const trimmed = String(text || "").trim();
  if (!trimmed) throw new Error("Study 方案内容为空");
  if (trimmed.startsWith("{")) return JSON.parse(trimmed);
  const lines = trimmed.split(/\r?\n/).map((l) => l.replace(/#.*$/, "")).filter((l) => l.trim());
  const parseBlock = (idx, indent) => {
    if (lines[idx].search(/\S/) === indent && lines[idx].trim().startsWith("- ")) {
      const arr = [];
      while (idx < lines.length && lines[idx].search(/\S/) === indent && lines[idx].trim().startsWith("- ")) {
        const rest = lines[idx].trim().slice(2).trim();
        idx += 1;
        if (!rest) { const c = parseBlock(idx, lines[idx] ? lines[idx].search(/\S/) : indent + 2); arr.push(c.value); idx = c.next; continue; }
        const colon = rest.indexOf(":");
        if (colon > 0 && !rest.startsWith("{") && !rest.startsWith("[")) {
          const item = {}, k = rest.slice(0, colon).trim(), v = rest.slice(colon + 1).trim();
          if (v) item[k] = studyParseScalar(v);
          else if (idx < lines.length && lines[idx].search(/\S/) > indent) { const c = parseBlock(idx, lines[idx].search(/\S/)); item[k] = c.value; idx = c.next; }
          else item[k] = {};
          while (idx < lines.length && lines[idx].search(/\S/) > indent) {
            const ci = lines[idx].search(/\S/), t = lines[idx].trim(), c = t.indexOf(":");
            if (c < 0) break;
            const ck = t.slice(0, c).trim(), cv = t.slice(c + 1).trim();
            idx += 1;
            if (cv) item[ck] = studyParseScalar(cv);
            else if (idx < lines.length && lines[idx].search(/\S/) > ci) { const ch = parseBlock(idx, lines[idx].search(/\S/)); item[ck] = ch.value; idx = ch.next; }
            else item[ck] = {};
          }
          arr.push(item);
        } else arr.push(studyParseScalar(rest));
      }
      return { value: arr, next: idx };
    }
    const obj = {};
    while (idx < lines.length && lines[idx].search(/\S/) >= indent) {
      const ind = lines[idx].search(/\S/), t = lines[idx].trim(), c = t.indexOf(":");
      if (c < 0) throw new Error("YAML 语法错误: " + t);
      const k = t.slice(0, c).trim(), v = t.slice(c + 1).trim();
      idx += 1;
      if (v) obj[k] = studyParseScalar(v);
      else if (idx < lines.length && lines[idx].search(/\S/) > ind) { const ch = parseBlock(idx, lines[idx].search(/\S/)); obj[k] = ch.value; idx = ch.next; }
      else obj[k] = {};
    }
    return { value: obj, next: idx };
  };
  return parseBlock(0, lines[0].search(/\S/)).value;
}

function studyCollectArms(study) {
  const arms = [];
  ((study && Array.isArray(study.tracks)) ? study.tracks : []).forEach((tr) => {
    const tName = tr.name || tr.track_id || "default";
    (tr.waves || []).forEach((w) => (w.arms || []).forEach((a) => arms.push(Object.assign({}, a, { _track: tName, _waveNo: w.wave_no || 1 }))));
  });
  return arms;
}

function studyUpdateNavBadge() {
  const badge = $("nav-studies-badge");
  if (!badge) return;
  const pending = studyUi.studies.filter((s) => ["WAITING_GATE", "RUNNING", "PREFLIGHT", "ANALYZING"].includes(String(s.status || "").toUpperCase())).length;
  badge.hidden = pending === 0;
  badge.textContent = String(pending);
}

function studyFilterMatches(item) {
  const st = String(item.status || "DRAFT").toUpperCase();
  if (studyUi.filter === "active" && !["DRAFT", "PREFLIGHT", "RUNNING", "ANALYZING", "COMPLETED"].includes(st)) return false;
  if (studyUi.filter === "gate" && st !== "WAITING_GATE") return false;
  if (studyUi.filter === "done" && !["PROMOTED", "ROLLED_BACK", "ABORTED", "FAILED", "ARCHIVED"].includes(st)) return false;
  if (studyUi.search && !`${item.name || ""} ${item.study_id || ""} ${item.topology_mode || ""}`.toLowerCase().includes(studyUi.search.toLowerCase())) return false;
  return true;
}

function renderStudyList() {
  const list = $("study-list"), cnt = $("study-list-count");
  if (!list) return;
  const filtered = studyUi.studies.filter(studyFilterMatches);
  if (cnt) cnt.textContent = String(filtered.length);
  studyUpdateNavBadge();
  if (!filtered.length) {
    list.innerHTML = '<div class="study-list-empty">' + (studyUi.studies.length ? "没有匹配的对照实验" : "暂无对照实验，点击右上角新建") + "</div>";
    return;
  }
  list.innerHTML = filtered.map((item) => {
    const meta = studyStatusMeta(item.status);
    const sel = item.study_id === studyUi.current ? " is-selected" : "";
    const stUp = String(item.status || "").toUpperCase();
    const dot = (stUp === "RUNNING" || stUp === "WAITING_GATE") ? '<span class="study-live-dot" data-tone="' + (stUp === "WAITING_GATE" ? "warn" : "info") + '" aria-hidden="true"></span>' : "";
    return '<button type="button" role="option" class="study-list-item' + sel + '" data-select-study="' + studyEsc(item.study_id) + '">' +
      '<div class="study-list-item-top"><span class="study-list-item-name">' + dot + studyEsc(item.name || item.study_id) + '</span>' +
      '<span class="status-pill" data-tone="' + studyEsc(meta.tone) + '">' + studyEsc(meta.label) + '</span></div>' +
      '<div class="study-list-item-meta"><span translate="no">' + studyEsc(item.study_id) + '</span><span>' + studyEsc(MODE_LABELS[item.topology_mode] || item.topology_mode || "A/B/N") + '</span></div></button>';
  }).join("");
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

function renderStudyStepper(status) {
  const el = $("study-stepper");
  if (!el) return;
  const states = studyStepperStates(status);
  el.innerHTML = ["设计校验", "预检启动", "对照执行", "记分裁决", "采纳上线"].map((label, idx) =>
    '<li class="study-step" data-state="' + states[idx] + '"><span class="study-step-num">' + (states[idx] === "done" ? "✓" : (idx + 1)) + '</span><span>' + label + '</span></li>'
  ).join("");
}

function renderStudyCtaBar(study) {
  const bar = $("study-cta-bar");
  if (!bar) return;
  const canMutate = studyCanMutate(study);
  const st = String(study.status || "DRAFT").toUpperCase();
  const b = (cls, attr, val, txt) => '<button class="btn btn--' + cls + ' btn--small" type="button" ' + attr + '="' + val + '">' + txt + '</button>';
  const expBtnHtml = st === "DRAFT" ? '<button class="btn btn--secondary btn--small" type="button" disabled title="草稿状态暂无可导出的运行记录">导出对照镜像</button>' : b("secondary", "data-study-export", "1", "导出对照镜像");
  const btns = [];
  if (!canMutate) {
    bar.innerHTML = [b("secondary", "data-study-direct", "validate", "静态校验"), expBtnHtml, '<span class="detail-readonly-note">只读视角</span>'].join("");
    return;
  }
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
  bar.innerHTML = btns.join("");
}

function renderStudyGate(study) {
  const gate = $("study-gate");
  if (!gate) return;
  if (String(study.status || "").toUpperCase() !== "WAITING_GATE") { gate.hidden = true; gate.innerHTML = ""; return; }
  const kind = study.pending_gate_kind || "manual_gate";
  const target = study.pending_target_id ? (" · target=" + study.pending_target_id) : "";
  const isWave = String(kind).toLowerCase().includes("wave");
  const canMutate = studyCanMutate(study);
  gate.hidden = false;
  gate.innerHTML =
    '<div class="study-gate-head"><div><strong>待审批门禁 · ' + studyEsc(kind + target) + '</strong>' +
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

function renderStudyTracks(study) {
  const host = $("study-tracks-container"); if (!host) return;
  const canMutate = studyCanMutate(study), tracks = Array.isArray(study.tracks) ? study.tracks : [];
  if (!tracks.length) { host.innerHTML = '<p class="study-muted">当前 Study 尚未定义轨道与实验臂。</p>'; return; }
  host.innerHTML = tracks.map((tr) => {
    const tName = tr.name || tr.track_id || "default", winner = tr.winner_arm_id || tr.winner_arm_label || "", waves = tr.waves || [];
    const wavesHtml = waves.map((w, wIdx) => {
      const arms = w.arms || [], armsHtml = arms.map((arm) => {
        const label = arm.label || arm.arm_id || "—", role = String(arm.role || "challenger").toLowerCase();
        const isWin = winner && (winner === label || winner === arm.arm_id), stMeta = studyStatusMeta(arm.status || "PENDING");
        const expRef = arm.experiment_id ? ("exp: " + arm.experiment_id) : (arm.service_id ? ("svc: " + arm.service_id) : "待绑定执行");
        const actBtn = (act, txt, extra) => '<button class="btn btn--ghost btn--small" type="button" data-arm-act="' + act + '" data-arm="' + studyEsc(label) + '"' + (extra || "") + '>' + txt + '</button>';
        return '<div class="study-arm-card' + (isWin ? " is-winner" : "") + '"><div class="study-arm-top"><div class="study-arm-label"><span>' + studyEsc(label) + '</span>' +
          '<span class="study-role-tag' + (role === "control" ? " study-role-tag--control" : "") + '">' + (role === "control" ? "基准组" : role) + '</span>' + (isWin ? '<span class="study-role-tag study-role-tag--winner">胜出</span>' : '') +
          '</div><span class="status-pill" data-tone="' + studyEsc(stMeta.tone) + '">' + studyEsc(stMeta.label) + '</span></div><div class="study-arm-meta" translate="no">' + studyEsc(expRef) + '</div>' +
          '<div class="study-arm-actions"><button class="btn btn--ghost btn--small" type="button" data-arm-trace="' + studyEsc(label) + '">追踪</button>' +
          (canMutate ? (actBtn("preflight", "预检") + actBtn("retry", "重试") + actBtn("skip", "跳过") + actBtn("select-winner", "选为胜者", ' data-track="' + studyEsc(tName) + '"')) : '') + '</div></div>';
      }).join("");
      const wLbl = 'Wave ' + studyEsc(w.wave_no || 1) + (w.status ? (" · " + studyEsc(w.status)) : "");
      if (waves.length > 1 && wIdx < waves.length - 1) {
        return '<details class="study-wave-disclosure"><summary class="study-wave-label">' + wLbl + '（历史波次 · ' + arms.length + ' 臂）</summary><div class="study-arm-grid">' + armsHtml + '</div></details>';
      }
      return '<div class="study-wave-block"><div class="study-wave-label">' + wLbl + '</div><div class="study-arm-grid">' + armsHtml + '</div></div>';
    }).join("");
    return '<div class="study-track-card"><div class="study-track-head"><div class="study-track-title"><span>轨道 · ' + studyEsc(tName) + '</span>' +
      (tr.track_kind === "finals" ? '<span class="study-role-tag study-role-tag--control" title="Finals">决赛轮</span>' : '') + (winner ? '<span class="study-role-tag study-role-tag--winner">胜者: ' + studyEsc(winner) + '</span>' : '') + '</div>' +
      (canMutate ? '<button class="btn btn--secondary btn--small" type="button" data-study-modal="select-winner" data-track="' + studyEsc(tName) + '">锁定轨道胜者</button>' : '') + '</div>' + wavesHtml + '</div>';
  }).join("");
}

function renderStudyParetoSvg(card) {
  const host = $("study-svg"); if (!host) return;
  const views = (card && Array.isArray(card.pareto_views)) ? card.pareto_views : [];
  if (!views.length || !(views[0].points || []).length) {
    host.innerHTML = '<p class="study-muted">尚无可用于绘制帕累托前沿的遥测指标（需至少完成一个实验臂）。</p>';
    return;
  }
  const view = views[0], axes = view.axes || [], points = view.points || [];
  const mx = axes[0] ? axes[0].metric : "", my = axes[1] ? axes[1].metric : mx;
  const valsX = points.map((p) => Number((p.metrics || {})[mx])).filter(Number.isFinite);
  const valsY = points.map((p) => Number((p.metrics || {})[my])).filter(Number.isFinite);
  if (!valsX.length || !valsY.length) { host.innerHTML = '<p class="study-muted">暂无有效帕累托坐标点。</p>'; return; }
  const W = 580, H = 240, pad = { l: 52, r: 28, t: 24, b: 36 };
  const minX = Math.min(...valsX), maxX = Math.max(...valsX), minY = Math.min(...valsY), maxY = Math.max(...valsY);
  const sx = (v) => pad.l + ((v - minX) / ((maxX - minX) || 1)) * (W - pad.l - pad.r);
  const sy = (v) => H - pad.b - ((v - minY) / ((maxY - minY) || 1)) * (H - pad.t - pad.b);
  const grid = [0.25, 0.5, 0.75, 1].map((f) => {
    const y = pad.t + (1 - f) * (H - pad.t - pad.b);
    return '<line class="pareto-grid" x1="' + pad.l + '" y1="' + y.toFixed(1) + '" x2="' + (W - pad.r) + '" y2="' + y.toFixed(1) + '" />';
  }).join("");
  const dots = points.map((p) => {
    const m = p.metrics || {}, x = Number(m[mx]), y = Number(m[my]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return "";
    const cx = sx(x).toFixed(1), cy = sy(y).toFixed(1);
    const cls = "pareto-point" + (p.ghost ? " pareto-point--ghost" : (p.hollow ? " pareto-point--hollow" : ""));
    return '<circle class="' + cls + '" cx="' + cx + '" cy="' + cy + '" r="6" />' +
      '<text class="pareto-point-text" x="' + (Number(cx) + 9).toFixed(1) + '" y="' + (Number(cy) + 4).toFixed(1) + '">' + studyEsc(p.label || p.arm_id) + (p.ghost ? " · 违例" : "") + '</text>';
  }).join("");
  host.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Ghost Pareto Overlay">' + grid +
    '<line class="pareto-axis" x1="' + pad.l + '" y1="' + pad.t + '" x2="' + pad.l + '" y2="' + (H - pad.b) + '" />' +
    '<line class="pareto-axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '" />' +
    '<text class="pareto-tick" x="' + pad.l + '" y="' + (H - 22) + '">' + minX.toFixed(1) + '</text>' +
    '<text class="pareto-tick" x="' + (W - pad.r) + '" y="' + (H - 22) + '" text-anchor="end">' + maxX.toFixed(1) + '</text>' +
    '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (H - pad.b) + '" text-anchor="end">' + minY.toFixed(1) + '</text>' +
    '<text class="pareto-tick" x="' + (pad.l - 6) + '" y="' + (pad.t + 6) + '" text-anchor="end">' + maxY.toFixed(1) + '</text>' +
    '<text class="pareto-label" x="' + (W / 2) + '" y="' + (H - 8) + '" text-anchor="middle">' + studyEsc(mx) + '</text>' +
    '<text class="pareto-label" x="14" y="' + (H / 2) + '" text-anchor="middle" transform="rotate(-90 14 ' + (H / 2) + ')">' + studyEsc(my) + '</text>' + dots + '</svg>' +
    '<div class="pareto-legend"><span><i class="pareto-swatch"></i>有效臂</span><span><i class="pareto-swatch pareto-swatch--hollow"></i>待定臂</span><span><i class="pareto-swatch pareto-swatch--ghost"></i>违例 Ghost（虚线）</span></div>';
}

function renderStudyScorecard(card) {
  const host = $("study-scorecard"); if (!host) return;
  if (!card) { host.innerHTML = '<p class="study-muted">点击“计算记分卡”汇总各实验臂的吞吐、延迟与可比性结论。</p>'; renderStudyParetoSvg(null); return; }
  const maxGp = Math.max(0, ...(card.rows || []).map((r) => Number((r.metrics || {}).goodput_tok_s_per_gpu) || 0));
  const rows = (card.rows || []).map((row) => {
    const m = row.metrics || {};
    const gpNum = Number(m.goodput_tok_s_per_gpu), hasGp = Number.isFinite(gpNum) && m.goodput_tok_s_per_gpu != null;
    const gpHtml = hasGp ? ('<div class="study-gp-cell"><span>' + studyEsc(gpNum.toFixed(1)) + '</span><div class="study-gp-track"><div class="study-gp-bar" style="width:' + (maxGp > 0 ? Math.max(6, Math.round(gpNum / maxGp * 100)) : 0) + '%"></div></div></div>') : '<span class="study-muted">未测</span>';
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
  host.innerHTML = '<div class="study-card-head"><strong title="' + studyEsc(finalV) + '">终局裁决：' + studyEsc(finalVLabel) + '</strong>' +
    '<span title="' + studyEsc(ciRaw) + '">置信区间：' + studyEsc(ciLabel) + '</span><span>基准臂：' + studyEsc(card.baseline_arm_id || "—") + '</span></div>' +
    '<div class="study-table-wrap"><table class="study-table"><thead><tr><th>实验臂</th><th>角色</th><th>裁决</th><th>Goodput (tok/s/GPU)</th><th>TPOT P95 (ms)</th><th>错误数</th></tr></thead><tbody>' +
    (rows || '<tr><td colspan="6">暂无臂数据</td></tr>') + '</tbody></table></div>';
  renderStudyParetoSvg(card);
}

function renderStudyEvents() {
  const el = $("study-events"); if (!el) return;
  if (!studyUi.eventLog.length) { el.innerHTML = '<p class="study-muted">暂无实时 study.* 事件。</p>'; return; }
  const row = (ev) => '<div class="study-event-row"><code>' + studyEsc(ev.event_type) + '</code><span>' + studyEsc(ev.study_id || "") + ' ' + studyEsc(ev.to_status || ev.pending_gate_kind || ev.arm_id || "") + '</span><span>' + studyEsc(ev.ts || "") + '</span></div>';
  const items = studyUi.eventLog.slice(0, 60), head = items.slice(0, 6), rest = items.slice(6);
  el.innerHTML = head.map(row).join("") + (rest.length ? ('<details class="ui-disclosure-more"><summary>展开其余 ' + rest.length + ' 条历史事件</summary>' + rest.map(row).join("") + '</details>') : "");
}

const STUDY_GUIDANCE = {
  DRAFT: ["info", "下一步：先执行「静态校验」或「执行预检」核对基线与节点一致性，确认无误后点击「确认启动」。"],
  PREFLIGHT: ["info", "正在执行环境预检，完成后将自动推进或进入人工门禁确认。"],
  RUNNING: ["info", "对照实验运行中，系统正按波次调度各实验臂并实时推送 study.* 事件。"],
  ANALYZING: ["info", "实验臂数据已汇总，请切换至「记分卡与帕累托」核对 Goodput/TPOT 并锁定胜者。"],
  COMPLETED: ["ok", "全部实验臂已完成，请核对记分卡与帕累托前沿后锁定胜者并执行两阶段封存发布。"],
  PROMOTED: ["ok", "获胜配置已采纳上线；如线上指标出现回退，可随时点击右上角「一键回滚」。"],
  ROLLED_BACK: ["warn", "该实验已执行回滚，历史记分卡与审计轨迹已完整保留。"],
  FAILED: ["danger", "执行异常，可在下方对失败臂执行「追踪」排查或「重试」。"],
  ABORTED: ["danger", "实验已中止，可在「动态与审计」查看完整操作记录。"],
};
function renderStudyGuidance(study) {
  const el = $("study-guidance"); if (!el) return;
  const st = String(study.status || "DRAFT").toUpperCase();
  const [tone, msg] = st === "WAITING_GATE"
    ? ["warn", "当前停在人工门禁（" + (study.pending_gate_kind || "manual_gate") + "），请在下方核对服务切换并点击放行。"]
    : (STUDY_GUIDANCE[st] || ["info", "查看下方轨道进度、记分卡与实时事件流。"]);
  el.hidden = false; el.dataset.tone = tone; el.innerHTML = "<span>" + studyEsc(msg) + "</span>";
}
async function inspectArmTrace(arm) {
  if (!studyUi.current) return;
  try {
    const data = await fetchJson("/v1/studies/" + encodeURIComponent(studyUi.current) + "/arms/" + encodeURIComponent(arm) + "/trace");
    studyUi.pendingAction = null;
    if ($("study-action-title")) $("study-action-title").textContent = "实验臂追踪 · " + arm;
    if ($("study-action-desc")) $("study-action-desc").textContent = "关联压测实验（experiment_id）与运行轨迹清单（只读）。";
    if ($("study-action-fields")) $("study-action-fields").innerHTML = '<pre class="study-trace-pre" translate="no">' + studyEsc(JSON.stringify(data, null, 2)) + '</pre>';
    if ($("study-action-submit")) $("study-action-submit").hidden = true;
    if ($("study-action-dialog") && $("study-action-dialog").showModal) $("study-action-dialog").showModal();
  } catch (err) { studySetMessage("读取臂追踪失败：" + studyErrMsg(err), "error"); }
}
const STUDY_PRESETS = {
  ab: ["标准 A/B 推理参数对比", "two_arm_ab", ["prefill", "decode"], [["A0", "control", "当前线上基线"], ["B0", "challenger", "候选调优参数"]]],
  matrix: ["多臂矩阵吞吐调优", "multi_arm_matrix", ["prefill", "decode", "concurrency"], [["A0", "control", "基线配置"], ["B0", "challenger", "候选方案 1"], ["B1", "challenger", "候选方案 2"]]],
  ofat: ["OFAT 单因子正交消融", "ofat_orthogonal", ["prefill", "decode", "latency"], [["A0", "control", "基线母体"], ["B0", "challenger", "单因子变更 1"], ["B1", "challenger", "单因子变更 2"]]],
  tournament: ["多轨锦标赛与 Finals 复核", "multi_track_tournament", ["prefill", "decode", "throughput"], [["A0", "control", "基准组"], ["B0", "challenger", "探索轨候选"]]],
};
function applyStudyPreset(key) {
  const pr = STUDY_PRESETS[key]; if (!pr) return;
  const [name, mode, atoms, arms] = pr;
  if ($("sc-name") && (!$("sc-name").value.trim() || Object.values(STUDY_PRESETS).some((x) => x[0] === $("sc-name").value.trim()))) $("sc-name").value = name;
  if ($("sc-mode")) $("sc-mode").value = mode;
  studyUi.wizardArms = arms.map(([label, role, notes]) => ({ label, role, notes }));
  document.querySelectorAll("#sc-atoms .study-chip").forEach((c) => c.classList.toggle("is-selected", atoms.includes(c.dataset.atom)));
  document.querySelectorAll("#sc-presets .study-preset-chip").forEach((c) => c.classList.toggle("is-active", c.dataset.studyPreset === key));
  renderWizardArms();
}

function renderStudyDetail() {
  const empty = $("study-empty-state"), active = $("study-active-view"), study = studyUi.currentStudy;
  if ($("study-empty-create")) $("study-empty-create").hidden = false;
  if (!study) { if (empty) empty.hidden = false; if (active) active.hidden = true; return; }
  if (empty) empty.hidden = true;
  if (active) active.hidden = false;
  const stMeta = studyStatusMeta(study.status);
  if ($("study-status-badge")) { $("study-status-badge").textContent = stMeta.label; $("study-status-badge").dataset.tone = stMeta.tone; }
  if ($("study-id-chip")) $("study-id-chip").textContent = study.study_id || "";
  if ($("study-mode-chip")) $("study-mode-chip").textContent = MODE_LABELS[study.topology_mode] || study.topology_mode || "A/B/N";
  if ($("study-title")) $("study-title").textContent = study.name || study.study_id;
  if ($("study-meta-line")) {
    const parts = [study.owner_name ? ("创建者 " + study.owner_name) : "", study.resource_version != null ? ("v" + study.resource_version) : "",
      study.created_at ? ("创建于 " + String(study.created_at).replace("T", " ").slice(0, 19)) : "",
      study.updated_at ? ("更新于 " + String(study.updated_at).replace("T", " ").slice(0, 19)) : ""].filter(Boolean);
    $("study-meta-line").textContent = parts.join(" · ") || "受控对照实验工作台";
  }
  renderStudyStepper(study.status);
  renderStudyCtaBar(study);
  renderStudyGuidance(study);
  renderStudyGate(study);

  const arms = studyCollectArms(study), tracks = Array.isArray(study.tracks) ? study.tracks : [];
  const waivers = Array.isArray(study.waivers) ? study.waivers : [], winners = tracks.map((t) => t.winner_arm_id || t.winner_arm_label).filter(Boolean);
  if ($("study-kpis")) {
    $("study-kpis").innerHTML =
      '<div class="study-kpi"><span>当前阶段</span><strong>' + studyEsc(stMeta.label) + '</strong></div>' +
      '<div class="study-kpi"><span>轨道 / 实验臂</span><strong>' + tracks.length + ' 轨 · ' + arms.length + ' 臂</strong></div>' +
      '<div class="study-kpi"><span>已锁定胜者</span><strong>' + studyEsc(winners.length ? winners.join(", ") : "待裁决") + '</strong></div>' +
      '<div class="study-kpi"><span>可比性豁免</span><strong>' + waivers.length + ' 条</strong></div>';
  }
  const baseSel = $("study-baseline-select");
  if (baseSel) {
    const prev = baseSel.value;
    baseSel.innerHTML = '<option value="">自动识别基准组</option>' + arms.map((a) => '<option value="' + studyEsc(a.label || a.arm_id) + '">' + studyEsc(a.label || a.arm_id) + ' (' + studyEsc(a.role || "arm") + ')</option>').join("");
    if (prev) baseSel.value = prev;
  }
  renderStudyTracks(study);
  renderStudyScorecard(studyUi.scorecard);
  if ($("study-waivers-list")) {
    $("study-waivers-list").innerHTML = waivers.length ? '<h3 class="study-subhead">已记录豁免 (' + waivers.length + ')</h3>' + waivers.map((w) => '<div class="study-event-row"><code>' + studyEsc(w.waiver_code || w.code || "WAIVER") + '</code><span>' + studyEsc(w.reason || "") + '</span></div>').join("") : "";
  }
  if ($("study-raw-json")) $("study-raw-json").textContent = JSON.stringify(study, null, 2);
  renderStudyEvents();
}

function studyRequirePublishOk(result) {
  if (result && result.ok === true) return result;
  const detail = result && (result.error || (result.publish_result && result.publish_result.error) || result.message);
  throw new Error(detail || "Study 发布失败");
}

async function loadStudies() {
  try {
    const data = await fetchJson("/v1/studies");
    studyUi.studies = Array.isArray(data && data.studies) ? data.studies : (Array.isArray(data && data.items) ? data.items : []);
    if (!studyUi.current && studyUi.studies.length) studyUi.current = studyUi.studies[0].study_id;
    renderStudyList();
    if (studyUi.current) await loadStudy(studyUi.current);
    else { studyUi.currentStudy = null; renderStudyDetail(); }
  } catch (err) { studySetMessage("加载对照实验列表失败: " + studyErrMsg(err), "error"); }
}

function normalizeStudyBundle(data) {
  if (!data || typeof data !== "object") return data;
  const nested = (data.study && typeof data.study === "object") ? data.study : data;
  const pick = (k) => Array.isArray(data[k]) ? data[k] : (Array.isArray(nested[k]) ? nested[k] : []);
  const rawTracks = pick("tracks"), rawWaves = pick("waves"), rawArms = pick("arms");
  const byOrder = (a, b) => Number(a.seq_no ?? a.wave_no ?? 0) - Number(b.seq_no ?? b.wave_no ?? 0);
  const group = (rows, key) => rows.reduce((m, r) => (r && r[key] != null && m.set(r[key], (m.get(r[key]) || []).concat(r)), m), new Map());
  const wMap = group(rawWaves, "track_id"), aMap = group(rawArms, "wave_id");
  const tracks = rawTracks.map((tr) => Object.assign({}, tr, {
    waves: (Array.isArray(tr.waves) && tr.waves.length ? tr.waves : (wMap.get(tr.track_id) || []).slice().sort(byOrder))
      .map((w) => Object.assign({}, w, { arms: Array.isArray(w.arms) && w.arms.length ? w.arms : (aMap.get(w.wave_id) || []).slice().sort(byOrder) })),
  }));
  return Object.assign({}, nested, { tracks, waves: rawWaves, arms: rawArms, arm_runs: pick("arm_runs"), waivers: pick("waivers") });
}
async function loadStudy(studyId) {
  if (!studyId) return;
  studyUi.current = studyId;
  renderStudyList();
  try {
    const data = await fetchJson("/v1/studies/" + encodeURIComponent(studyId));
    const study = normalizeStudyBundle(data);
    studyUi.currentStudy = study;
    if (["ANALYZING", "COMPLETED", "PROMOTED", "ROLLED_BACK"].includes(String(study.status || "").toUpperCase())) await loadStudyScorecard(studyId, true);
    else studyUi.scorecard = null;
    renderStudyDetail();
  } catch (err) { studySetMessage("加载 Study 详情失败: " + studyErrMsg(err), "error"); }
}
async function loadStudyScorecard(studyId, silent) {
  const sid = studyId || studyUi.current;
  if (!sid) return;
  const base = $("study-baseline-select") ? $("study-baseline-select").value : "";
  try {
    if (!silent) studySetMessage("正在计算多臂记分卡…", "info");
    studyUi.scorecard = await fetchJson("/v1/studies/" + encodeURIComponent(sid) + "/scorecard" + (base ? ("?baseline_arm_ref=" + encodeURIComponent(base)) : ""));
    renderStudyScorecard(studyUi.scorecard);
    if (!silent) studySetMessage("记分卡已更新。", "ok");
  } catch (err) { if (!silent) studySetMessage("记分卡计算失败: " + studyErrMsg(err), "error"); }
}

async function studyRunAction(action, payload) {
  if (!studyUi.current || studyUi.busy) return;
  studyUi.busy = true;
  const sid = encodeURIComponent(studyUi.current), p = payload || {};
  try {
    let version = Number((studyUi.currentStudy && studyUi.currentStudy.resource_version) || 1);
    if (action !== "validate") {
      const latest = await fetchJson("/v1/studies/" + sid);
      if (latest && latest.study) { studyUi.currentStudy = normalizeStudyBundle(latest); version = Number(studyUi.currentStudy.resource_version || version); }
    }
    const headers = { "Content-Type": "application/json", "X-Actor": "human", "If-Match": String(version) };
    let url = "", bodyObj = {};
    if (action === "validate") url = "/v1/studies/" + sid + "/validate";
    else if (action === "preflight") { if (!p.arm) throw new Error("执行预检前请选择实验臂"); url = "/v1/studies/" + sid + "/arms/" + encodeURIComponent(p.arm) + "/preflight" + (p.dry_run ? "?dry_run=true" : ""); bodyObj = { node_ids: p.node_ids || [], atoms: p.atoms || [] }; }
    else if (action === "confirm") { url = "/v1/studies/" + sid + "/confirm"; bodyObj = { switch_mode_override: p.switch_mode || null, auto_resume_if_idle: Boolean(p.auto_resume_if_idle) }; }
    else if (action === "resume") { url = "/v1/studies/" + sid + "/resume"; bodyObj = { target_arm_ref: p.arm || null, token: p.token || null, switch_mode_override: p.switch_mode || null, approved_wave_arms: p.approved_wave_arms || null }; }
    else if (action === "retry") url = "/v1/studies/" + sid + "/arms/" + encodeURIComponent(p.arm || "") + "/retry";
    else if (action === "skip") { url = "/v1/studies/" + sid + "/arms/" + encodeURIComponent(p.arm || "") + "/skip"; bodyObj = { reason: p.reason || "" }; }
    else if (action === "abort") { url = "/v1/studies/" + sid + "/abort"; bodyObj = { reason: p.reason || "" }; }
    else if (action === "waiver") { url = "/v1/studies/" + sid + "/waivers"; bodyObj = { waiver_code: p.code || "COMPARABILITY_SUITE_MISMATCH", reason: p.reason || "", arm_ref: p.arm || null, auto_resume: Boolean(p.auto_resume) }; }
    else if (action === "select-winner") { url = "/v1/studies/" + sid + "/tracks/" + encodeURIComponent(p.track || "exploration") + "/select-winner"; bodyObj = { winner_arm_refs: [...new Set((p.winner ? String(p.winner).split(",") : []).map((x) => x.trim()).filter(Boolean))], reason: p.reason || "", final_verdict_type: p.final_verdict_type || null, routing_split_policy: p.routing_split_policy || null }; }
    else if (action === "finals") { url = "/v1/studies/" + sid + "/finals"; bodyObj = { inherit_track_winners: true }; }
    else if (action === "s4") { url = "/v1/studies/" + sid + "/s4"; bodyObj = { arm_ref: p.arm || "" }; }
    else if (action === "promote-seal" || action === "promote-publish" || action === "promote-all") { url = "/v1/studies/" + sid + "/promote"; bodyObj = { phase: action === "promote-seal" ? "seal" : (action === "promote-publish" ? "publish" : "all"), winner_arm_refs: p.winner ? String(p.winner).split(",").map((x) => x.trim()).filter(Boolean) : [], rollback_baseline_arm_ref: p.baseline || null }; }
    else if (action === "rollback") { url = "/v1/studies/" + sid + "/rollback"; bodyObj = { reason: p.reason || "" }; }
    else return;

    const bodyStr = JSON.stringify(bodyObj), opKey = action + ":" + studyUi.current + ":" + version;
    if (IDEMPOTENT_ACTIONS.has(action)) {
      if (!studyUi.pendingIdempotency[opKey]) studyUi.pendingIdempotency[opKey] = studyIdempotencyKey(action, studyUi.current, version, bodyStr);
      headers["Idempotency-Key"] = studyUi.pendingIdempotency[opKey];
    }
    studySetMessage("正在执行 " + action + "…", "info");
    const result = await fetchJson(url, { method: "POST", headers, body: bodyStr });
    if (action.startsWith("promote-")) studyRequirePublishOk(result);
    delete studyUi.pendingIdempotency[opKey];
    if (action === "validate") {
      const errs = (result && result.errors) || [], warns = (result && result.warnings) || [];
      studySetMessage(errs.length ? ("校验未通过：" + errs.map((e) => e.message).join("；")) : ("静态校验通过（" + warns.length + " 条提示）"), errs.length ? "error" : "ok");
    } else {
      studySetMessage("操作完成：" + action, "ok");
    }
    await loadStudies();
  } catch (err) {
    studySetMessage("操作失败 (" + action + "): " + studyErrMsg(err), "error");
  } finally {
    studyUi.busy = false;
  }
}

function openStudyActionModal(action, preset) {
  const dlg = $("study-action-dialog"), fieldsEl = $("study-action-fields"), submitEl = $("study-action-submit");
  if (!dlg || !fieldsEl) return;
  const arms = studyCollectArms(studyUi.currentStudy), tracks = (studyUi.currentStudy && Array.isArray(studyUi.currentStudy.tracks)) ? studyUi.currentStudy.tracks : [], p = preset || {};
  studyUi.pendingAction = { action, preset: p };
  const armOpts = arms.map((a) => { const v = a.label || a.arm_id || ""; return '<option value="' + studyEsc(v) + '"' + (v === p.arm ? " selected" : "") + '>' + studyEsc(v) + ' (' + studyEsc(a.role || "arm") + ')</option>'; }).join("");
  const trackOpts = tracks.map((t) => { const v = t.name || t.track_id || "exploration"; return '<option value="' + studyEsc(v) + '"' + (v === p.track ? " selected" : "") + '>' + studyEsc(v) + '</option>'; }).join("") || '<option value="exploration">exploration</option>';
  const specs = {
    preflight: ["执行臂 Preflight 预检", "校验目标实验臂的推理服务连通性、引擎指纹与硬件就绪度。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("目标节点 IDs（可选）", '<input name="node_ids" placeholder="node-1,node-2" />') + '<label class="study-inline-field"><input type="checkbox" name="dry_run" checked /> 仅 Dry-Run 预演（零副作用）</label>', false],
    retry: ["重试实验臂", "重新排队并执行所选失败实验臂。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写重试原因" />'), false],
    skip: ["跳过实验臂", "跳过所选实验臂并继续推进后续波次。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写跳过原因" />'), false],
    waiver: ["记录可比性豁免", "当实验臂存在已知差异时，记录可审计的豁免条目。", studyField("豁免代码", '<select name="code">' + WAIVER_OPTIONS.map(([k, l]) => '<option value="' + k + '">' + l + '</option>').join("") + '</select>') + studyField("关联臂（可选）", '<select name="arm"><option value="">全局豁免</option>' + armOpts + '</select>') + studyField("审批原因 <em>*</em>", '<input name="reason" required placeholder="说明豁免依据与风险评估" />'), false],
    "select-winner": ["锁定轨道胜出臂", "确认该轨道的胜出实验臂，作为后续 Finals 或采纳候选。", studyField("所属轨道", '<select name="track">' + trackOpts + '</select>') + studyField("胜出臂", '<select name="winner">' + armOpts + '</select>') + studyField("终审类型", '<select name="final_verdict_type"><option value="">自动判定</option><option value="SINGLE_WINNER">SINGLE_WINNER</option><option value="DUAL_POOL_COMPLEMENTARY">DUAL_POOL_COMPLEMENTARY</option><option value="INCONCLUSIVE">INCONCLUSIVE</option></select>') + studyField("裁决说明", '<input name="reason" placeholder="例如：吞吐 +24%，TTFT 满足 SLA" />'), false],
    finals: ["装配 Finals 决赛阶段", "继承各轨道胜出臂，汇聚进入最终同口径决赛对比。", '<p class="study-muted">确认后将基于当前已锁定的轨道胜者自动装配 Finals 波次。</p>', false],
    s4: ["触发 S4 摸顶验证", "对指定胜出实验臂触发 S4 满载/摸顶终审验证。", studyField("目标实验臂", '<select name="arm">' + armOpts + '</select>'), false],
    "promote-seal": ["Phase 1 · 封存证据包", "将胜出配置与记分卡封存归档。", studyField("胜出臂（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准臂（可选）", '<select name="baseline"><option value="">自动识别基准组</option>' + armOpts + '</select>'), false],
    "promote-publish": ["Phase 2 · 发布上线", "将已封存的胜出配置发布同步（失败时自动拦截）。", studyField("胜出臂（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准臂（可选）", '<select name="baseline"><option value="">自动识别基准组</option>' + armOpts + '</select>'), false],
    "promote-all": ["采纳上线（封存 + 发布）", "两阶段原子封存并发布胜出配置。", studyField("胜出臂（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准臂（可选）", '<select name="baseline"><option value="">自动识别基准组</option>' + armOpts + '</select>'), false],
    rollback: ["一键回滚至基准配置", "将已发布配置回滚到采纳前的基准状态。", studyField("原因说明 <em>*</em>", '<input name="reason" required placeholder="请填写回滚原因" />'), true],
    abort: ["中止当前对照实验", "立即停止当前实验流程，状态将标记为 ABORTED。", studyField("原因说明 <em>*</em>", '<input name="reason" required placeholder="请填写中止原因" />'), true],
  };
  const cfg = specs[action] || ["执行操作", "", "", false];
  $("study-action-title").textContent = cfg[0];
  $("study-action-desc").textContent = cfg[1];
  fieldsEl.innerHTML = '<div class="study-create-body">' + cfg[2] + '</div>';
  if (submitEl) { submitEl.hidden = false; submitEl.className = cfg[3] ? "btn btn--danger" : "btn btn--primary"; submitEl.textContent = cfg[3] ? "确认继续" : "确认执行"; }
  dlg.showModal();
}

function buildSpecFromWizard() {
  const mode = ($("sc-mode") && $("sc-mode").value) || "two_arm_ab";
  const trackName = ($("sc-track") && $("sc-track").value.trim()) || "exploration";
  const svc = ($("sc-service") && $("sc-service").value) || "";
  const atoms = Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((b) => b.dataset.atom);
  const controlLabel = (studyUi.wizardArms.find((a) => a.role === "control") || studyUi.wizardArms[0] || { label: "A0" }).label.trim() || "A0";
  const arms = studyUi.wizardArms.filter((a) => a.label.trim()).map((a) => {
    const out = { label: a.label.trim(), role: a.role || "challenger" };
    if (svc) out.service_id = svc;
    if (a.notes && a.notes.trim()) out.notes = a.notes.trim();
    if (mode === "ofat_orthogonal") {
      if (out.role === "control") out.arm_id = "ARM-" + controlLabel;
      else out.parent_arm_id = "ARM-" + controlLabel;
    }
    return out;
  });
  let tracks;
  if (mode === "multi_track_tournament") {
    const mid = Math.max(1, Math.ceil(arms.length / 2));
    tracks = [
      { name: trackName + "-1", track_kind: "exploration", waves: [{ wave_no: 1, arms: arms.slice(0, mid) }] },
      { name: trackName + "-2", track_kind: "exploration", waves: [{ wave_no: 1, arms: arms.slice(mid).length ? arms.slice(mid) : [{ label: "B1", role: "challenger" }] }] },
      { name: "finals", track_kind: "finals", waves: [{ wave_no: 1, arms: [] }] },
    ];
  } else {
    tracks = [{ name: trackName, track_kind: "exploration", waves: [{ wave_no: 1, arms }] }];
  }
  const spec = { name: ($("sc-name") && $("sc-name").value.trim()) || "未命名对照实验", topology_mode: mode, tracks };
  if (atoms.length) spec.suite_spec = { atoms };
  return spec;
}

function renderWizardArms() {
  const host = $("sc-arms-list");
  if (!host) return;
  host.innerHTML = studyUi.wizardArms.map((arm, idx) =>
    '<div class="study-arm-edit-row" data-arm-idx="' + idx + '">' +
      '<input type="text" data-arm-field="label" value="' + studyEsc(arm.label) + '" placeholder="A0" aria-label="臂标签" />' +
      '<select data-arm-field="role" aria-label="臂角色"><option value="control"' + (arm.role === "control" ? " selected" : "") + '>基准组 (control)</option><option value="challenger"' + (arm.role !== "control" ? " selected" : "") + '>实验组 (challenger)</option></select>' +
      '<input type="text" data-arm-field="notes" value="' + studyEsc(arm.notes || "") + '" placeholder="参数/变量说明（如 fp8 kv-cache）" aria-label="变量说明" />' +
      '<button class="btn btn--ghost btn--small" type="button" data-remove-arm="' + idx + '"' + (studyUi.wizardArms.length <= 2 ? " disabled" : "") + ' aria-label="删除臂">×</button></div>'
  ).join("");
}

async function openCreateStudyDialog() {
  const dlg = $("create-study-dialog");
  if (!dlg) return;
  if ($("study-create-error")) { $("study-create-error").hidden = true; $("study-create-error").textContent = ""; }
  renderWizardArms();
  try {
    const res = await fetchJson("/v1/services");
    studyUi.services = Array.isArray(res && res.services) ? res.services : (Array.isArray(res && res.items) ? res.items : []);
    if ($("sc-service")) $("sc-service").innerHTML = '<option value="">不限定 / 按臂指定</option>' + studyUi.services.map((s) => '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.name || s.service_id) + '</option>').join("");
  } catch (_) {}
  dlg.showModal();
}

function setCreateMode(mode) {
  studyUi.createMode = mode;
  document.querySelectorAll("[data-create-mode]").forEach((b) => { const on = b.dataset.createMode === mode; b.classList.toggle("is-active", on); b.setAttribute("aria-selected", on ? "true" : "false"); });
  if ($("study-create-visual")) $("study-create-visual").hidden = mode !== "visual";
  if ($("study-create-yaml")) $("study-create-yaml").hidden = mode !== "yaml";
  if (mode === "yaml" && $("study-yaml")) $("study-yaml").value = JSON.stringify(buildSpecFromWizard(), null, 2);
}

async function submitCreateStudy() {
  const errEl = $("study-create-error");
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  try {
    let spec;
    if (studyUi.createMode === "yaml") spec = studyParseYamlSubset($("study-yaml") ? $("study-yaml").value : "");
    else {
      if (!($("sc-name") && $("sc-name").value.trim())) throw new Error("请填写实验名称");
      spec = buildSpecFromWizard();
    }
    const created = await fetchJson("/v1/studies", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(Object.assign({}, spec, { validate: true })),
    });
    const study = (created && created.study) ? created.study : created;
    if ($("create-study-dialog") && $("create-study-dialog").open) $("create-study-dialog").close();
    if (study && study.study_id) studyUi.current = study.study_id;
    studySetMessage("已创建对照实验：" + (study && (study.name || study.study_id) || ""), "ok");
    await loadStudies();
  } catch (err) {
    if (errEl) { errEl.hidden = false; errEl.textContent = "创建失败: " + studyErrMsg(err); }
  }
}

function handleStudyEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  const evType = String(ev.event_type || ev.type || "");
  if (!evType.startsWith("study.")) return;
  studyUi.eventLog.unshift(Object.assign({}, ev, { event_type: evType, ts: ev.ts || new Date().toLocaleTimeString() }));
  if (studyUi.eventLog.length > 60) studyUi.eventLog.length = 60;
  renderStudyEvents();
  if (studyUi.current && (!ev.study_id || String(ev.study_id) === studyUi.current) && typeof loadStudy === "function") void loadStudy(studyUi.current);
}

function refreshStudiesLive() { if (typeof state !== "undefined" && state.connected && state.view === "studies") void loadStudies(); }

function wireStudiesEvents() {
  if (studyUi.bound) return;
  studyUi.bound = true;
  const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
  on("btn-open-create-study", "click", openCreateStudyDialog);
  on("study-empty-create", "click", openCreateStudyDialog);
  on("study-refresh", "click", () => { void loadStudies(); });
  on("study-score-btn", "click", () => { void loadStudyScorecard(studyUi.current, false); });
  on("study-create", "click", () => { void submitCreateStudy(); });
  on("study-search", "input", () => { studyUi.search = $("study-search").value.trim(); renderStudyList(); });
  on("sc-mode", "change", () => { if ($("sc-mode").value === "multi_arm_matrix" && studyUi.wizardArms.length < 3) { studyUi.wizardArms.push({ label: "B1", role: "challenger", notes: "" }); renderWizardArms(); } });
  on("study-filter-pills", "click", (e) => {
    const btn = e.target.closest("[data-study-filter]");
    if (!btn) return;
    studyUi.filter = btn.dataset.studyFilter;
    $("study-filter-pills").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b === btn ? "true" : "false"));
    renderStudyList();
  });
  on("study-list", "click", (e) => { const b = e.target.closest("[data-select-study]"); if (b) void loadStudy(b.dataset.selectStudy); });
  on("view-studies", "click", (e) => {
    const view = $("view-studies"), tab = e.target.closest("[data-study-tab]");
    if (tab) {
      studyUi.activeTab = tab.dataset.studyTab;
      view.querySelectorAll("[data-study-tab]").forEach((t) => { const active = t === tab; t.classList.toggle("is-active", active); t.setAttribute("aria-selected", active ? "true" : "false"); });
      view.querySelectorAll("[data-study-pane]").forEach((p) => { p.hidden = p.dataset.studyPane !== studyUi.activeTab; });
      if (studyUi.activeTab === "scorecard" && !studyUi.scorecard && studyUi.current) void loadStudyScorecard(studyUi.current, false);
      return;
    }
    const expBtn = e.target.closest("[data-study-export]");
    if (expBtn && studyUi.current && typeof navigateToOffline === "function") { navigateToOffline({ tab: "export", mode: "studies", study_ids: studyUi.current }); return; }
    const direct = e.target.closest("[data-study-direct]");
    if (direct) { direct.dataset.studyDirect === "refresh" ? void loadStudy(studyUi.current) : void studyRunAction(direct.dataset.studyDirect, {}); return; }
    const modalBtn = e.target.closest("[data-study-modal]");
    if (modalBtn) { const m = modalBtn.closest("details"); if (m) m.open = false; openStudyActionModal(modalBtn.dataset.studyModal, { track: modalBtn.dataset.track || "" }); return; }
    if (e.target.closest("[data-study-focus-gate]")) { const g = $("study-gate"); if (g) g.scrollIntoView({ behavior: "smooth", block: "center" }); return; }
    if (e.target.closest("#btn-gate-approve")) {
      const payload = {}, tok = $("gate-inline-token") && $("gate-inline-token").value.trim(), arm = $("gate-inline-arm") && $("gate-inline-arm").value.trim(), raw = $("gate-inline-wave-arms") && $("gate-inline-wave-arms").value.trim();
      if (tok) payload.token = tok;
      if (arm) payload.arm = arm;
      if (raw) { try { payload.approved_wave_arms = JSON.parse(raw); } catch (_) { studySetMessage("批准波次臂 JSON 格式无效", "error"); return; } }
      void studyRunAction("resume", payload);
      return;
    }
    const trBtn = e.target.closest("[data-arm-trace]");
    if (trBtn) { void inspectArmTrace(trBtn.dataset.armTrace); return; }
    const armBtn = e.target.closest("[data-arm-act]");
    if (armBtn) openStudyActionModal(armBtn.dataset.armAct, { arm: armBtn.dataset.arm, track: armBtn.dataset.track || "" });
  });
  document.querySelectorAll("[data-create-mode]").forEach((b) => b.addEventListener("click", () => setCreateMode(b.dataset.createMode)));
  document.querySelectorAll("[data-close-dialog]").forEach((b) => b.addEventListener("click", () => { const d = $(b.dataset.closeDialog); if (d && d.open) d.close(); }));
  on("sc-atoms", "click", (e) => { const c = e.target.closest(".study-chip"); if (c) c.classList.toggle("is-selected"); });
  on("sc-presets", "click", (e) => { const c = e.target.closest("[data-study-preset]"); if (c) applyStudyPreset(c.dataset.studyPreset); });
  on("sc-add-arm", "click", () => { studyUi.wizardArms.push({ label: "B" + Math.max(0, studyUi.wizardArms.length - 1), role: "challenger", notes: "" }); renderWizardArms(); });
  const syncArm = (e) => { const r = e.target.closest("[data-arm-idx]"); if (r && e.target.dataset.armField) studyUi.wizardArms[Number(r.dataset.armIdx)][e.target.dataset.armField] = e.target.value; };
  on("sc-arms-list", "input", syncArm);
  on("sc-arms-list", "change", syncArm);
  on("sc-arms-list", "click", (e) => { const rm = e.target.closest("[data-remove-arm]"); if (!rm || studyUi.wizardArms.length <= 2) return; studyUi.wizardArms.splice(Number(rm.dataset.removeArm), 1); renderWizardArms(); });
  on("study-action-form", "submit", (e) => {
    e.preventDefault();
    if (!studyUi.pendingAction) return;
    const payload = {};
    new FormData($("study-action-form")).forEach((v, k) => { if (String(v).trim()) payload[k] = String(v).trim(); });
    if ($("study-action-form").querySelector('[name="dry_run"]')) payload.dry_run = $("study-action-form").querySelector('[name="dry_run"]').checked;
    if (payload.node_ids) payload.node_ids = payload.node_ids.split(",").map((s) => s.trim()).filter(Boolean);
    if ($("study-action-dialog") && $("study-action-dialog").open) $("study-action-dialog").close();
    void studyRunAction(studyUi.pendingAction.action, payload);
  });
  renderStudyDetail();
}

if (typeof window !== "undefined") Object.assign(window, { wireStudiesEvents, loadStudies, loadStudy, refreshStudiesLive, handleStudyEvent });
if (typeof globalThis !== "undefined") globalThis.__studyTest = { handleStudyEvent, studyRequirePublishOk, studyUi };
