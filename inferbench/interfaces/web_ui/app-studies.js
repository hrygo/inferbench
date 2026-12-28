"use strict";
// Human-first A/B/N Controlled Study Workbench controller.

const studyUi = {
  studies: [], current: "", currentStudy: null, scorecard: null, services: [],
  atomCatalog: null, aggRuns: [], aggSelected: {},
  filter: "all", search: "", activeTab: "tracks", createMode: "visual", wizardDirtySource: "form",
  wizardArms: [
    { label: "A0", role: "control", service_id: "", cli_params_text: "", notes: "", parent_label: "" },
    { label: "B0", role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "" },
  ],
  pendingAction: null, pendingIdempotency: {}, eventLog: [], busy: false, bound: false, sseTimer: 0,
};

const IDEMPOTENT_ACTIONS = new Set([
  "confirm", "resume", "retry", "finals", "s4",
  "promote-seal", "promote-publish", "promote-all", "rollback",
]);

function _studyRender() { return typeof InferBenchStudyRender !== "undefined" ? InferBenchStudyRender : null; }
function _studyCharts() { return typeof InferBenchStudyCharts !== "undefined" ? InferBenchStudyCharts : null; }
function _studyWizard() { return typeof InferBenchStudyWizard !== "undefined" ? InferBenchStudyWizard : null; }

function studyCanMutate(study) {
  if (!study || String(study.origin || "local") === "imported") return false;
  if (typeof canControlExperiment === "function") return canControlExperiment(study);
  return (typeof isAdmin === "function" && isAdmin()) || Boolean(study && study.owner_name && typeof state !== "undefined" && String(study.owner_name).trim() === String(state.currentUser || "").trim());
}

function studyEsc(value) {
  const r = _studyRender();
  if (r) return r.studyEsc(value);
  if (typeof esc === "function") return esc(value);
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function studyErrMsg(err) {
  if (typeof friendlyError === "function") return friendlyError(err);
  return String((err && err.message) || err || "未知错误");
}

function studySetMessage(text, tone) {
  const el = $("study-message");
  if (!el) return;
  el.hidden = !text;
  el.textContent = text || "";
  if (text) {
    el.dataset.tone = tone === true ? "error" : (tone === false ? "ok" : (tone || "info"));
    if (el.dataset.tone === "error" && typeof el.scrollIntoView === "function") {
      try { el.scrollIntoView({ behavior: "smooth", block: "nearest" }); } catch (_) {}
    }
  }
}

function studyStatusMeta(status) { const r = _studyRender(); return r ? r.studyStatusMeta(status) : { label: String(status || "DRAFT"), tone: "draft" }; }
function studyField(label, controlHtml) { const r = _studyRender(); return r ? r.studyField(label, controlHtml) : ('<label class="study-field"><span>' + label + '</span>' + controlHtml + '</label>'); }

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

function studyCollectArms(study) { return collectStudyArms(study); }

function studyUpdateNavBadge() {
  const badge = $("nav-studies-badge");
  if (!badge) return;
  const pending = studyUi.studies.filter((s) => ["WAITING_GATE", "RUNNING", "PREFLIGHT", "ANALYZING"].includes(String(s.status || "").toUpperCase())).length;
  badge.hidden = pending === 0;
  badge.textContent = String(pending);
}

function studyFilterMatches(item) {
  const st = String(item.status || "DRAFT").toUpperCase();
  if (studyUi.filter === "active" && !["DRAFT", "PREFLIGHT", "RUNNING", "ANALYZING"].includes(st)) return false;
  if (studyUi.filter === "gate" && st !== "WAITING_GATE") return false;
  if (studyUi.filter === "done" && !["COMPLETED", "PROMOTED", "ROLLED_BACK", "ABORTED", "FAILED", "ARCHIVED"].includes(st)) return false;
  if (studyUi.search && !`${item.name || ""} ${item.study_id || ""} ${item.topology_mode || ""}`.toLowerCase().includes(studyUi.search.toLowerCase())) return false;
  return true;
}

function renderStudyList() {
  const list = $("study-list"), cnt = $("study-list-count");
  if (!list) return;
  const filtered = studyUi.studies.filter(studyFilterMatches);
  if (cnt) cnt.textContent = String(filtered.length);
  studyUpdateNavBadge();
  const r = _studyRender();
  if (r) list.innerHTML = r.renderStudyListHtml(studyUi.studies, filtered, studyUi.current);
}

function synthesizeBundleEvents(study) {
  if (!study) return [];
  const items = [];
  if (study.created_at) items.push({ event_type: "study.created", study_id: study.study_id, detail: study.name || study.study_id, ts: String(study.created_at).replace("T", " ").slice(0, 19) });
  studyCollectArms(study).forEach((a) => {
    if (a.started_at) items.push({ event_type: "study.arm.started", study_id: study.study_id, detail: a.label + " 开始执行", ts: String(a.started_at).replace("T", " ").slice(0, 19) });
    if (a.finished_at) items.push({ event_type: "study.arm.finished", study_id: study.study_id, detail: a.label + " · " + studyStatusMeta(a.status).label, ts: String(a.finished_at).replace("T", " ").slice(0, 19) });
  });
  (study.waivers || []).forEach((w) => {
    items.push({ event_type: "study.waiver.recorded", study_id: study.study_id, detail: (w.waiver_code || "") + " " + (w.reason || ""), ts: String(w.created_at || "").replace("T", " ").slice(0, 19) });
  });
  if (study.status === "WAITING_GATE") items.push({ event_type: "study.waiting_gate", study_id: study.study_id, detail: study.pending_gate_kind || "arm_switch", ts: String(study.gate_opened_at || study.updated_at || "").replace("T", " ").slice(0, 19) });
  return items.reverse();
}

function renderStudyStepper(status) { const r = _studyRender(); if (r && $("study-stepper")) $("study-stepper").innerHTML = r.renderStudyStepperHtml(status); }
function renderStudyCtaBar(study) { const r = _studyRender(); if (r && $("study-cta-bar")) $("study-cta-bar").innerHTML = r.renderStudyCtaBarHtml(study, studyCanMutate(study)); }
function renderStudyGate(study) { const r = _studyRender(); if (r && $("study-gate")) { const html = r.renderStudyGateHtml(study, studyCanMutate(study), studyUi.services); $("study-gate").hidden = !html; $("study-gate").innerHTML = html; } }
function renderStudyTracks(study) { const r = _studyRender(); if (r && $("study-tracks-container")) $("study-tracks-container").innerHTML = r.renderStudyTracksHtml(study, studyUi.services, studyCanMutate(study)); }
function renderStudyParetoSvg(card) { const c = _studyCharts(); if (c && $("study-svg")) $("study-svg").innerHTML = c.renderStudyParetoSvgHtml(card); }
function renderStudyScorecard(card) {
  const r = _studyRender();
  if (r && $("study-l1-banner") && typeof r.renderStudyL1BannerHtml === "function") $("study-l1-banner").innerHTML = r.renderStudyL1BannerHtml(card, studyUi.currentStudy);
  if (r && $("study-scorecard")) $("study-scorecard").innerHTML = r.renderStudyScorecardHtml(card);
  renderStudyParetoSvg(card);
}
function renderStudyEvents() {
  const r = _studyRender();
  if (!r || !$("study-events")) return;
  const sid = studyUi.current;
  const live = studyUi.eventLog.filter((ev) => !sid || String(ev.study_id || "") === sid);
  const merged = live.length ? live : synthesizeBundleEvents(studyUi.currentStudy);
  $("study-events").innerHTML = r.renderStudyEventsHtml(merged);
}

function switchStudyTab(tabName) {
  studyUi.activeTab = tabName;
  const view = $("view-studies");
  if (!view) return;
  view.querySelectorAll("[data-study-tab]").forEach((t) => {
    const active = t.dataset.studyTab === tabName;
    t.classList.toggle("is-active", active);
    t.setAttribute("aria-selected", active ? "true" : "false");
    t.setAttribute("tabindex", active ? "0" : "-1");
  });
  view.querySelectorAll("[data-study-pane]").forEach((p) => { p.hidden = p.dataset.studyPane !== tabName; });
}

function renderStudyDetail() {
  const empty = $("study-empty-state"), active = $("study-active-view"), study = studyUi.currentStudy;
  if ($("study-empty-create")) $("study-empty-create").hidden = false;
  if (!study) { if (empty) empty.hidden = false; if (active) active.hidden = true; return; }
  if (empty) empty.hidden = true;
  if (active) active.hidden = false;
  const r = _studyRender();
  const stMeta = studyStatusMeta(study.status);
  const modeLabels = r ? r.MODE_LABELS : {};
  if ($("study-status-badge")) { $("study-status-badge").textContent = stMeta.label; $("study-status-badge").dataset.tone = stMeta.tone; }
  if ($("study-id-chip")) $("study-id-chip").textContent = study.study_id || "";
  if ($("study-mode-chip")) $("study-mode-chip").textContent = modeLabels[study.topology_mode] || study.topology_mode || "A/B/N";
  if ($("study-title")) $("study-title").textContent = study.name || study.study_id;
  if ($("study-meta-line")) {
    const parts = [study.owner_name ? ("创建者 " + study.owner_name) : "", study.resource_version != null ? ("v" + study.resource_version) : "",
      study.created_at ? ("创建于 " + String(study.created_at).replace("T", " ").slice(0, 19)) : "",
      study.updated_at ? ("更新于 " + String(study.updated_at).replace("T", " ").slice(0, 19)) : ""].filter(Boolean);
    $("study-meta-line").textContent = parts.join(" · ") || "受控对照实验工作台";
  }
  renderStudyStepper(study.status);
  renderStudyCtaBar(study);
  if (r && $("study-guidance")) {
    const [tone, msg] = r.getStudyGuidance(study);
    const pausedHtml = (typeof r.renderStudyPausedBannerHtml === "function") ? r.renderStudyPausedBannerHtml(study, studyCanMutate(study)) : "";
    const hideDupGateGuidance = String(study.status || "").toUpperCase() === "WAITING_GATE" && !pausedHtml;
    $("study-guidance").hidden = hideDupGateGuidance;
    if (!hideDupGateGuidance) {
      $("study-guidance").dataset.tone = tone;
      $("study-guidance").innerHTML = pausedHtml + "<span>" + studyEsc(msg) + "</span>";
    }
  }
  renderStudyGate(study);

  const arms = studyCollectArms(study), tracks = Array.isArray(study.tracks) ? study.tracks : [];
  const labelById = {};
  arms.forEach((a) => { labelById[a.arm_id] = a.label || a.arm_id; });
  const waivers = Array.isArray(study.waivers) ? study.waivers : [];
  const winners = tracks.map((t) => labelById[t.winner_arm_id] || t.winner_arm_label || t.winner_arm_id).filter(Boolean);
  if ($("study-kpis")) {
    $("study-kpis").innerHTML =
      '<div class="study-kpi"><span>当前阶段</span><strong>' + studyEsc(stMeta.label) + '</strong></div>' +
      '<div class="study-kpi"><span>轨道 / 实验臂</span><strong>' + tracks.length + ' 轨 · ' + arms.length + ' 臂</strong></div>' +
      '<div class="study-kpi"><span>已锁定胜出方案</span><strong>' + studyEsc(winners.length ? winners.join("、") : "待判定") + '</strong></div>' +
      '<div class="study-kpi"><span>可比性豁免</span><strong>' + waivers.length + ' 条</strong></div>';
  }
  const baseSel = $("study-baseline-select");
  if (baseSel) {
    const prev = baseSel.value;
    const validValues = arms.map((a) => a.label || a.arm_id);
    baseSel.innerHTML = '<option value="">自动识别基准方案</option>' + arms.map((a) => '<option value="' + studyEsc(a.label || a.arm_id) + '">' + studyEsc(a.label || a.arm_id) + ' (' + studyEsc((r && r.STUDY_ROLE_LABELS[a.role]) || a.role || "arm") + ')</option>').join("");
    baseSel.value = validValues.includes(prev) ? prev : "";
  }
  const stageSel = $("study-stage-filter");
  if (stageSel) {
    const prevSt = stageSel.value;
    const atomSet = Array.isArray(study.suite_spec && study.suite_spec.atoms) ? study.suite_spec.atoms : [];
    const atomTitle = (id) => {
      const hit = studyUi.atomCatalog && Array.isArray(studyUi.atomCatalog.atoms) ? studyUi.atomCatalog.atoms.find((x) => x.atom_id === id) : null;
      const t = hit ? String(hit.title || hit.display_name || id) : id;
      return t.replace(/\s*\([^)]*\)\s*$/, "").trim() || id;
    };
    stageSel.innerHTML = '<option value="">全部阶段</option>' + atomSet.map((a) => '<option value="' + studyEsc(a) + '">' + studyEsc(atomTitle(a)) + '</option>').join("");
    stageSel.value = atomSet.includes(prevSt) ? prevSt : "";
  }
  renderStudyTracks(study);
  renderStudyScorecard(studyUi.scorecard);
  if ($("study-waivers-list")) {
    $("study-waivers-list").innerHTML = waivers.length ? '<h3 class="study-subhead">已记录豁免 (' + waivers.length + ')</h3>' + waivers.map((w) => '<div class="study-event-row"><code>' + studyEsc(w.waiver_code || w.code || "WAIVER") + '</code><span>' + studyEsc(w.reason || "") + '</span></div>').join("") : "";
  }
  if ($("study-raw-json")) $("study-raw-json").textContent = JSON.stringify(study, null, 2);
  renderStudyEvents();
}

async function inspectArmTrace(arm) {
  if (!studyUi.current) return;
  try {
    const data = await fetchJson("/v1/studies/" + encodeURIComponent(studyUi.current) + "/arms/" + encodeURIComponent(arm) + "/trace");
    const a = data.arm || {};
    const runs = Array.isArray(data.runs) ? data.runs : [];
    const r = _studyRender();
    const stMeta = studyStatusMeta(a.status);
    const pfHtml = (r && typeof r.renderPreflightChecksHtml === "function") ? r.renderPreflightChecksHtml(a.preflight_report) : "";
    const runKindLabels = { primary: "主测", retry: "重试", backfill: "历史归档", s4_verification: "S4 摸顶" };
    const svcLabel = a.service_id ? (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(a.service_id, studyUi.services) : a.service_id) : "—";
    const runRows = runs.map((rn) =>
      '<tr><td translate="no">' + studyEsc(rn.run_id) + '</td><td>' + studyEsc(rn.replicate_idx || 1) + '</td><td>' + studyEsc(runKindLabels[rn.run_kind] || rn.run_kind || "主测") + '</td><td>' + studyEsc(studyStatusMeta(rn.status).label) + '</td></tr>'
    ).join("");
    studyUi.pendingAction = null;
    if ($("study-action-title")) $("study-action-title").textContent = "方案臂诊断追踪 · " + (a.label || arm);
    if ($("study-action-desc")) $("study-action-desc").textContent = "结构化查看预检结果、关联压测实验与各轮重复运行记录。";
    if ($("study-action-fields")) {
      $("study-action-fields").innerHTML =
        '<dl class="study-trace-grid">' +
          '<div><dt>状态与判定</dt><dd><span class="status-pill" data-tone="' + studyEsc(stMeta.tone) + '">' + studyEsc(stMeta.label) + '</span> · ' + studyEsc((r && r.STUDY_VERDICT_LABELS[a.verdict]) || a.verdict || "—") + '</dd></div>' +
          '<div><dt>目标服务 / 引擎</dt><dd>' + studyEsc(svcLabel + " · " + (a.engine || "—")) + '</dd></div>' +
          '<div><dt>关联实验 ID</dt><dd translate="no">' + studyEsc(a.experiment_id || "尚未创建") + '</dd></div>' +
          '<div><dt>参数差异</dt><dd translate="no">' + studyEsc(Object.keys(a.cli_params || {}).length ? JSON.stringify(a.cli_params) : "无") + '</dd></div>' +
        '</dl>' +
        (a.experiment_id ? ('<div class="study-trace-actions"><button type="button" class="btn btn--secondary btn--small" data-open-exp="' + studyEsc(a.experiment_id) + '">跳转到 Runs 详情</button></div>') : '') +
        (pfHtml ? ('<h4 class="study-subhead">最近预检明细</h4>' + pfHtml) : '') +
        '<h4 class="study-subhead">运行记录 (' + runs.length + ')</h4>' +
        '<div class="study-table-wrap"><table class="study-table"><thead><tr><th>Run ID</th><th>轮次</th><th>类型</th><th>状态</th></tr></thead><tbody>' + (runRows || '<tr><td colspan="4">暂无运行记录</td></tr>') + '</tbody></table></div>' +
        '<details style="margin-top:10px;"><summary class="study-muted" style="cursor:pointer;font-size:12px;">展开原始追踪 JSON</summary><pre class="study-trace-pre" translate="no">' + studyEsc(JSON.stringify(data, null, 2)) + '</pre></details>';
    }
    if ($("study-action-submit")) $("study-action-submit").hidden = true;
    if ($("study-action-cancel")) $("study-action-cancel").textContent = "关闭";
    if ($("study-action-dialog") && $("study-action-dialog").showModal) $("study-action-dialog").showModal();
  } catch (err) { studySetMessage("读取臂追踪失败：" + studyErrMsg(err), "error"); }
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
    const msgEl = $("study-message");
    if (msgEl && msgEl.dataset.tone === "error") studySetMessage("", "info");
    renderStudyList();
    if (studyUi.current) await loadStudy(studyUi.current);
    else { studyUi.currentStudy = null; renderStudyDetail(); }
  } catch (err) {
    studySetMessage("加载对照实验列表失败: " + studyErrMsg(err), "error");
  }
}

async function loadStudy(studyId) {
  if (!studyId) return;
  const switched = studyUi.current !== studyId;
  studyUi.current = studyId;
  if (switched) {
    if ($("study-baseline-select")) $("study-baseline-select").value = "";
    if ($("study-stage-filter")) $("study-stage-filter").value = "";
    studyUi.scorecard = null;
  }
  renderStudyList();
  try {
    const data = await fetchJson("/v1/studies/" + encodeURIComponent(studyId));
    const study = normalizeStudyBundle(data);
    studyUi.currentStudy = study;
    // Sync sidebar item status/version immediately so left list never lags behind detail pane.
    const idx = studyUi.studies.findIndex((s) => s.study_id === study.study_id);
    if (idx >= 0) {
      studyUi.studies[idx] = Object.assign({}, studyUi.studies[idx], {
        status: study.status, resource_version: study.resource_version,
        final_verdict_type: study.final_verdict_type, updated_at: study.updated_at,
      });
      renderStudyList();
    }
    const msgEl = $("study-message");
    if (msgEl && msgEl.dataset.tone === "error" && /401|未连接|认证|登录/.test(msgEl.textContent || "")) studySetMessage("", "info");
    const hasSvcCache = studyUi.services.length > 0 || (typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) && SVC_STATE.items.length > 0);
    if (!hasSvcCache && studyCollectArms(study).some((a) => a && a.service_id && !a.experiment_id)) {
      try {
        const res = await fetchJson("/v1/services");
        studyUi.services = Array.isArray(res && res.services) ? res.services : (Array.isArray(res && res.items) ? res.items : []);
      } catch (_) {}
    }
    if (["ANALYZING", "COMPLETED", "PROMOTED", "ROLLED_BACK"].includes(String(study.status || "").toUpperCase())) {
      await loadStudyScorecard(studyId, true);
      if (switched) switchStudyTab("scorecard");
    } else {
      studyUi.scorecard = null;
    }
    renderStudyDetail();
  } catch (err) {
    studySetMessage("加载 Study 详情失败: " + studyErrMsg(err), "error");
  }
}

async function loadStudyScorecard(studyId, silent) {
  const sid = studyId || studyUi.current;
  if (!sid) return;
  const base = $("study-baseline-select") ? $("study-baseline-select").value : "";
  const stg = $("study-stage-filter") ? $("study-stage-filter").value : "";
  const qs = [];
  if (base) qs.push("baseline_arm_ref=" + encodeURIComponent(base));
  if (stg) qs.push("stage_filter=" + encodeURIComponent(stg));
  try {
    if (!silent) studySetMessage("正在计算多臂记分卡…", "info");
    studyUi.scorecard = await fetchJson("/v1/studies/" + encodeURIComponent(sid) + "/scorecard" + (qs.length ? ("?" + qs.join("&")) : ""));
    renderStudyScorecard(studyUi.scorecard);
    if (!silent) studySetMessage("记分卡已更新。", "ok");
  } catch (err) {
    if (!silent) studySetMessage("记分卡计算失败: " + studyErrMsg(err), "error");
  }
}

async function studyRunAction(action, payload) {
  if (!studyUi.current || studyUi.busy) return;
  studyUi.busy = true;
  const sid = encodeURIComponent(studyUi.current), p = payload || {};
  try {
    let version = Number((studyUi.currentStudy && studyUi.currentStudy.resource_version) || 1);
    if (action !== "validate") {
      const latest = await fetchJson("/v1/studies/" + sid);
      if (latest && (latest.study || latest.study_id)) { studyUi.currentStudy = normalizeStudyBundle(latest); version = Number(studyUi.currentStudy.resource_version || version); }
    }
    const headers = { "Content-Type": "application/json", "X-Actor": "human", "If-Match": String(version) };
    let url = "", bodyObj = {};
    if (action === "validate") url = "/v1/studies/" + sid + "/validate";
    else if (action === "preflight") { if (!p.arm) throw new Error("执行预检前请选择实验臂"); url = "/v1/studies/" + sid + "/arms/" + encodeURIComponent(p.arm) + "/preflight" + (p.dry_run ? "?dry_run=true" : ""); bodyObj = { node_ids: p.node_ids || [], atoms: p.atoms || [] }; }
    else if (action === "confirm") { url = "/v1/studies/" + sid + "/confirm"; bodyObj = { switch_mode_override: p.switch_mode || null, auto_resume_if_idle: Boolean(p.auto_resume_if_idle) }; }
    else if (action === "resume") { url = "/v1/studies/" + sid + "/resume"; bodyObj = { target_arm_ref: p.arm || null, token: p.token || null, confirm_mode: p.confirm_mode || null, switch_mode_override: p.switch_mode || null, approved_wave_arms: p.approved_wave_arms || null }; }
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
    studySetMessage("正在执行操作…", "info");
    const result = await fetchJson(url, { method: "POST", headers, body: bodyStr });
    if (action.startsWith("promote-")) studyRequirePublishOk(result);
    delete studyUi.pendingIdempotency[opKey];
    if (action === "validate") {
      const errs = (result && result.errors) || [], warns = (result && result.warnings) || [];
      studySetMessage(errs.length ? ("校验未通过：" + errs.map((e) => e.message).join("；")) : ("静态校验通过（" + warns.length + " 条提示）"), errs.length ? "error" : "ok");
    } else if (action === "preflight") {
      const checks = (result && result.checks) || [];
      const bad = checks.filter((c) => !c.passed);
      studySetMessage(bad.length ? ("预检未通过：" + bad.map((c) => (c.name + " " + (c.code || "") + " " + (c.detail || ""))).join("；")) : ("预检全部通过（" + checks.length + " 项）"), bad.length ? "error" : "ok");
    } else {
      const doneLabels = {
        confirm: "已启动受控对照实验，调度器正在推进。",
        resume: "门禁复探通过，已放行继续执行。",
        retry: "已重新排队重试该实验臂。",
        skip: "已跳过该实验臂并继续推进。",
        abort: "对照实验已中止，关联租约已释放。",
        waiver: "已记录可比性豁免。",
        "select-winner": "已锁定轨道胜出方案。",
        finals: "已装配 Finals 决赛波次。",
        s4: "已触发 S4 摸顶验证。",
        "promote-seal": "已封存本地结论快照。",
        "promote-publish": "已发布至外部调优门户。",
        "promote-all": "已完成封存与发布。",
        rollback: "已回滚至基准配置。",
      };
      studySetMessage(doneLabels[action] || "操作已完成。", "ok");
    }
    await loadStudies();
  } catch (err) {
    studySetMessage("操作失败：" + studyErrMsg(err), "error");
  } finally {
    studyUi.busy = false;
  }
}

function openStudyActionModal(action, preset) {
  const dlg = $("study-action-dialog"), fieldsEl = $("study-action-fields"), submitEl = $("study-action-submit");
  if (!dlg || !fieldsEl) return;
  if ($("study-action-cancel")) $("study-action-cancel").textContent = "取消";
  const r = _studyRender(), waiverOpts = r ? r.WAIVER_OPTIONS : [];
  const arms = studyCollectArms(studyUi.currentStudy), tracks = (studyUi.currentStudy && Array.isArray(studyUi.currentStudy.tracks)) ? studyUi.currentStudy.tracks : [], p = preset || {};
  studyUi.pendingAction = { action, preset: p };
  const armOpts = arms.map((a) => { const v = a.label || a.arm_id || ""; return '<option value="' + studyEsc(v) + '"' + (v === p.arm ? " selected" : "") + '>' + studyEsc(v) + ' (' + studyEsc(a.role || "arm") + ')</option>'; }).join("");
  const trackOpts = tracks.map((t) => { const v = t.name || t.track_id || "exploration"; return '<option value="' + studyEsc(v) + '"' + (v === p.track ? " selected" : "") + '>' + studyEsc(v) + '</option>'; }).join("") || '<option value="exploration">exploration</option>';
  const specs = {
    preflight: ["执行臂预检", "校验目标实验臂的推理服务连通性、空闲度与参数指纹。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + '<label class="study-inline-field"><input type="checkbox" name="dry_run" checked /> 仅只读探测（零副作用）</label>', false],
    retry: ["重试实验臂", "重新排队并执行所选失败实验臂。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写重试原因" />'), false],
    skip: ["跳过实验臂", "跳过所选实验臂并继续推进后续波次。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写跳过原因" />'), false],
    waiver: ["记录可比性豁免", "当实验臂存在已知差异时，记录可审计的豁免条目。", studyField("豁免代码", '<select name="code">' + waiverOpts.map(([k, l]) => '<option value="' + k + '">' + l + '</option>').join("") + '</select>') + studyField("关联臂（可选）", '<select name="arm"><option value="">全局豁免</option>' + armOpts + '</select>') + studyField("审批原因 <em>*</em>", '<input name="reason" required placeholder="说明豁免依据与风险评估" />'), false],
    "select-winner": ["锁定轨道胜出方案", "确认该轨道的胜出实验臂，作为结论或决赛候选。", studyField("所属轨道", '<select name="track">' + trackOpts + '</select>') + studyField("胜出方案", '<select name="winner">' + armOpts + '</select>') + studyField("终审类型", '<select name="final_verdict_type"><option value="">自动判定</option><option value="SINGLE_WINNER">单一胜出</option><option value="DUAL_POOL_COMPLEMENTARY">双池互补</option><option value="INCONCLUSIVE">结论未决</option></select>') + studyField("裁决说明", '<input name="reason" placeholder="例如：吞吐 +24%，TTFT 满足 SLA" />'), false],
    finals: ["装配 Finals 决赛阶段", "继承各轨道胜出方案，进入同口径决赛对比。", '<p class="study-muted">确认后将基于当前已锁定的轨道胜者自动装配 Finals 波次。</p>', false],
    s4: ["触发 S4 摸顶验证", "对指定胜出实验臂触发 S4 满载终审验证。", studyField("目标实验臂", '<select name="arm">' + armOpts + '</select>'), false],
    "promote-seal": ["封存结论快照（本地 Phase 1）", "将胜出配置与记分卡封存归档至本地证据仓。", studyField("胜出方案（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准（可选）", '<select name="baseline"><option value="">自动识别基准方案</option>' + armOpts + '</select>'), false],
    "promote-publish": ["发布至外部调优门户（Phase 2）", "将已封存的胜出配置发布同步。", studyField("胜出方案（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准（可选）", '<select name="baseline"><option value="">自动识别基准方案</option>' + armOpts + '</select>'), false],
    "promote-all": ["封存并发布至调优门户", "两阶段封存并发布胜出配置。", studyField("胜出方案（可选）", '<select name="winner"><option value="">自动使用已锁定胜者</option>' + armOpts + '</select>') + studyField("回滚基准（可选）", '<select name="baseline"><option value="">自动识别基准方案</option>' + armOpts + '</select>'), false],
    rollback: ["回滚已发布结论", "将已发布配置回滚到采纳前的基准状态。", studyField("原因说明 <em>*</em>", '<input name="reason" required placeholder="请填写回滚原因" />'), true],
    abort: ["中止对照实验", "立即停止当前实验流程并释放租约。", studyField("原因说明 <em>*</em>", '<input name="reason" required placeholder="请填写中止原因" />'), true],
  };
  const cfg = specs[action] || ["执行操作", "", "", false];
  $("study-action-title").textContent = cfg[0];
  $("study-action-desc").textContent = cfg[1];
  fieldsEl.innerHTML = '<div class="study-create-body">' + cfg[2] + '</div>';
  if (submitEl) { submitEl.hidden = false; submitEl.className = cfg[3] ? "btn btn--danger" : "btn btn--primary"; submitEl.textContent = cfg[3] ? "确认继续" : "确认执行"; }
  dlg.showModal();
}

function renderWizardArms() {
  const w = _studyWizard(), host = $("sc-arms-list");
  if (w && host) {
    host.innerHTML = w.renderWizardArmsHtml(studyUi.wizardArms, studyUi.services, ($("sc-mode") && $("sc-mode").value) || "two_arm_ab");
    if (typeof w.updateSameServiceBanner === "function") w.updateSameServiceBanner(studyUi);
  }
}

function setCreateMode(mode) { const w = _studyWizard(); if (w) w.setCreateMode(mode, studyUi); }

function _updateAggCountBadge() {
  const el = $("sc-agg-count");
  if (!el) return;
  const n = Object.keys(studyUi.aggSelected || {}).length;
  el.textContent = n >= 2 ? ("已选 " + n + " 条 · 可创建") : ("已选 " + n + " 条 · 至少 2 条");
}

function _updateAtomsCountBadge() {
  const el = $("sc-atoms-count");
  if (!el) return;
  const n = document.querySelectorAll("#sc-atoms .study-chip.is-selected").length;
  el.textContent = "已选 " + n + " 项";
}

async function loadAggregateRuns() {
  const host = $("sc-agg-runs-list"), w = _studyWizard();
  if (!host) return;
  try {
    const res = await fetchJson("/v1/experiments?limit=100");
    const exps = Array.isArray(res) ? res : (Array.isArray(res && res.experiments) ? res.experiments : (Array.isArray(res && res.items) ? res.items : []));
    const runs = [];
    for (const e of exps) {
      if (String(e.status || "").toUpperCase() !== "COMPLETED") continue;
      if (e.latest_run_id) runs.push({ run_id: e.latest_run_id, experiment_id: e.experiment_id, experiment_name: e.name, model: e.model || "", overall_verdict: e.overall_verdict || "COMPLETED" });
    }
    studyUi.aggRuns = runs;
    if (w && typeof w.renderAggregateRunsHtml === "function") host.innerHTML = w.renderAggregateRunsHtml(runs, studyUi.aggSelected, $("sc-agg-search") ? $("sc-agg-search").value : "");
    _updateAggCountBadge();
  } catch (err) {
    host.innerHTML = '<p class="study-muted">加载运行记录失败：' + studyEsc(studyErrMsg(err)) + '</p>';
  }
}

async function openCreateStudyDialog(prefill) {
  const dlg = $("create-study-dialog");
  if (!dlg) return;
  const opts = prefill || {};
  studyUi.wizardDirtySource = "form";
  studyUi.aggSelected = {};
  _updateAggCountBadge();
  if (opts.service_id) {
    studyUi.wizardArms.forEach((a) => { a.service_id = ""; });
  }
  if ($("study-create-error")) { $("study-create-error").hidden = true; $("study-create-error").textContent = ""; }
  if (opts.topology_mode && $("sc-mode")) $("sc-mode").value = opts.topology_mode;
  setCreateMode("visual");
  try {
    const res = await fetchJson("/v1/services");
    studyUi.services = Array.isArray(res && res.services) ? res.services : (Array.isArray(res && res.items) ? res.items : []);
  } catch (_) { if (!studyUi.services.length && typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items)) studyUi.services = SVC_STATE.items; }
  if ($("sc-service")) {
    const w = _studyWizard();
    $("sc-service").innerHTML = w
      ? w.buildServiceOptions(studyUi.services, "不限定 / 按臂指定")
      : (typeof buildServiceSelectOptionsHtml === "function" ? buildServiceSelectOptionsHtml(studyUi.services, "不限定 / 按臂指定") : ('<option value="">不限定 / 按臂指定</option>' + studyUi.services.map((s) => '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.display_name || s.name || s.service_id) + '</option>').join("")));
    if (opts.service_id) $("sc-service").value = opts.service_id;
  }
  if (!studyUi.atomCatalog) {
    try { studyUi.atomCatalog = await fetchJson("/v1/catalog/atoms"); } catch (_) {}
  }
  const w = _studyWizard();
  if (w && studyUi.atomCatalog && typeof w.renderAtomAndRecipeCatalog === "function") {
    w.renderAtomAndRecipeCatalog(studyUi.atomCatalog, ["baseline_smoke"]);
  }
  renderWizardArms();
  if (dlg.showModal) dlg.showModal();
}

async function submitCreateStudy() {
  const errEl = $("study-create-error"), w = _studyWizard();
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  try {
    let created;
    if (studyUi.createMode === "aggregate") {
      const arms = Object.entries(studyUi.aggSelected).map(([run_id, meta]) => ({ run_id, label: meta.label || run_id.slice(-6), role: meta.role || "challenger" }));
      if (arms.length < 2) throw new Error("请至少勾选 2 条已完成的运行记录");
      const name = ($("sc-agg-name") && $("sc-agg-name").value.trim()) || "历史实验聚合对照";
      created = await fetchJson("/v1/studies/aggregate", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify({ name, arms }),
      });
    } else {
      let spec;
      if (studyUi.createMode === "yaml") spec = w ? w.studyParseYamlSubset($("study-yaml") ? $("study-yaml").value : "") : JSON.parse($("study-yaml") ? $("study-yaml").value : "");
      else {
        if (!($("sc-name") && $("sc-name").value.trim())) throw new Error("请填写实验名称");
        spec = w ? w.buildSpecFromWizard(studyUi) : { name: $("sc-name").value.trim() };
      }
      created = await fetchJson("/v1/studies", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify(Object.assign({}, spec, { validate: true })),
      });
    }
    const study = (created && created.study) ? created.study : created;
    if ($("create-study-dialog") && $("create-study-dialog").open) $("create-study-dialog").close();
    if (study && study.study_id) studyUi.current = study.study_id;
    studySetMessage("已创建对照实验：" + (study && (study.name || study.study_id) || ""), "ok");
    await loadStudies();
  } catch (err) {
    if (errEl) { errEl.hidden = false; errEl.textContent = "创建失败：" + studyErrMsg(err); }
  }
}

function handleStudyEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  const evType = String(ev.event_type || ev.type || "");
  if (!evType.startsWith("study.")) return;
  studyUi.eventLog.unshift(Object.assign({}, ev, { event_type: evType, ts: ev.ts || new Date().toLocaleTimeString() }));
  if (studyUi.eventLog.length > 100) studyUi.eventLog.length = 100;
  renderStudyEvents();
  if (studyUi.current && (!ev.study_id || String(ev.study_id) === studyUi.current) && typeof loadStudy === "function") {
    if (studyUi.sseTimer) clearTimeout(studyUi.sseTimer);
    studyUi.sseTimer = setTimeout(() => { studyUi.sseTimer = 0; void loadStudy(studyUi.current); }, 350);
  }
}

function refreshStudiesLive() { if (typeof state !== "undefined" && state.connected && state.view === "studies") void loadStudies(); }

function wireStudiesEvents() {
  if (studyUi.bound) return;
  studyUi.bound = true;
  const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
  on("btn-open-create-study", "click", () => { void openCreateStudyDialog(); });
  on("study-empty-create", "click", () => { void openCreateStudyDialog(); });
  on("study-refresh", "click", () => { void loadStudies(); });
  on("study-score-btn", "click", () => { void loadStudyScorecard(studyUi.current, false); });
  on("study-baseline-select", "change", () => { void loadStudyScorecard(studyUi.current, false); });
  on("study-stage-filter", "change", () => { void loadStudyScorecard(studyUi.current, false); });
  on("study-create", "click", () => { void submitCreateStudy(); });
  on("study-search", "input", () => { studyUi.search = $("study-search").value.trim(); renderStudyList(); });
  on("study-yaml", "input", () => { studyUi.wizardDirtySource = "yaml"; });
  on("sc-service", "change", () => { studyUi.wizardDirtySource = "form"; const w = _studyWizard(); if (w && w.updateSameServiceBanner) w.updateSameServiceBanner(studyUi); });
  on("sc-mode", "change", () => {
    studyUi.wizardDirtySource = "form";
    if ($("sc-mode").value === "multi_arm_matrix" && studyUi.wizardArms.length < 3) studyUi.wizardArms.push({ label: "B1", role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "" });
    renderWizardArms();
  });
  on("study-filter-pills", "click", (e) => {
    const btn = e.target.closest("[data-study-filter]");
    if (!btn) return;
    studyUi.filter = btn.dataset.studyFilter;
    $("study-filter-pills").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b === btn ? "true" : "false"));
    renderStudyList();
  });
  on("study-list", "click", (e) => { const b = e.target.closest("[data-select-study]"); if (b) void loadStudy(b.dataset.selectStudy); });
  document.addEventListener("click", (e) => {
    document.querySelectorAll("details.study-more-menu[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") document.querySelectorAll("details.study-more-menu[open]").forEach((d) => { d.open = false; });
  });
  on("view-studies", "mouseover", (e) => {
    const t = e.target.closest("[data-arm-id]");
    const id = t ? t.dataset.armId : "";
    $("view-studies").querySelectorAll("[data-arm-id]").forEach((el) => el.classList.toggle("is-hovered", Boolean(id && el.dataset.armId === id)));
  });
  on("view-studies", "click", (e) => {
    const tab = e.target.closest("[data-study-tab]");
    if (tab) {
      switchStudyTab(tab.dataset.studyTab);
      if (tab.dataset.studyTab === "scorecard" && !studyUi.scorecard && studyUi.current) void loadStudyScorecard(studyUi.current, false);
      return;
    }
    const tog = e.target.closest("[data-toggle-detail]");
    if (tog) { const row = $(tog.dataset.toggleDetail); if (row) row.hidden = !row.hidden; return; }
    const openExp = e.target.closest("[data-open-exp]");
    if (openExp && typeof openStudyExperimentInRuns === "function") { openStudyExperimentInRuns(openExp.dataset.openExp); return; }
    const expBtn = e.target.closest("[data-study-export]");
    if (expBtn && studyUi.current && typeof navigateToOffline === "function") { navigateToOffline({ tab: "export", mode: "studies", study_ids: studyUi.current }); return; }
    const direct = e.target.closest("[data-study-direct]");
    if (direct) { direct.dataset.studyDirect === "refresh" ? void loadStudy(studyUi.current) : void studyRunAction(direct.dataset.studyDirect, {}); return; }
    const modalBtn = e.target.closest("[data-study-modal]");
    if (modalBtn) { const m = modalBtn.closest("details"); if (m) m.open = false; openStudyActionModal(modalBtn.dataset.studyModal, { track: modalBtn.dataset.track || "" }); return; }
    if (e.target.closest("[data-study-focus-gate]")) { const g = $("study-gate"); if (g) g.scrollIntoView({ behavior: "smooth", block: "center" }); return; }
    if (e.target.closest("#btn-gate-live-reprobe")) { void studyRunAction("resume", { confirm_mode: "live_reprobe" }); return; }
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
  document.querySelectorAll("[data-create-mode]").forEach((b) => b.addEventListener("click", () => {
    setCreateMode(b.dataset.createMode);
    if (b.dataset.createMode === "aggregate") void loadAggregateRuns();
  }));
  document.querySelectorAll("[data-close-dialog]").forEach((b) => b.addEventListener("click", () => { const d = $(b.dataset.closeDialog); if (d && d.open) d.close(); }));
  const wireTabKeys = (sel) => {
    const bar = document.querySelector(sel);
    if (!bar) return;
    bar.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      const tabs = Array.from(bar.querySelectorAll('[role="tab"]'));
      const i = tabs.indexOf(document.activeElement);
      if (i < 0 || !tabs.length) return;
      e.preventDefault();
      const next = tabs[(i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
      next.focus(); next.click();
    });
  };
  wireTabKeys("#view-studies .study-tabbar");
  wireTabKeys("#create-study-dialog .study-create-mode-bar");
  on("sc-atoms", "click", (e) => { const c = e.target.closest(".study-chip"); if (c) { c.classList.toggle("is-selected"); studyUi.wizardDirtySource = "form"; _updateAtomsCountBadge(); } });
  on("sc-recipes", "click", (e) => {
    const c = e.target.closest("[data-study-recipe]");
    if (!c) return;
    const set = new Set(String(c.dataset.recipeAtoms || "").split(",").filter(Boolean));
    document.querySelectorAll("#sc-atoms .study-chip").forEach((ch) => ch.classList.toggle("is-selected", set.has(ch.dataset.atom)));
    studyUi.wizardDirtySource = "form";
    _updateAtomsCountBadge();
  });
  on("sc-presets", "click", (e) => { const c = e.target.closest("[data-study-preset]"); const w = _studyWizard(); if (c && w) { w.applyStudyPreset(c.dataset.studyPreset, studyUi, renderWizardArms); _updateAtomsCountBadge(); } });
  on("sc-add-arm", "click", () => { studyUi.wizardArms.push({ label: "B" + Math.max(0, studyUi.wizardArms.length - 1), role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "" }); studyUi.wizardDirtySource = "form"; renderWizardArms(); });
  const syncArm = (e) => {
    const r = e.target.closest("[data-arm-idx]");
    if (r && e.target.dataset.armField) {
      studyUi.wizardArms[Number(r.dataset.armIdx)][e.target.dataset.armField] = e.target.value;
      studyUi.wizardDirtySource = "form";
      const w = _studyWizard();
      if (w && w.updateSameServiceBanner) w.updateSameServiceBanner(studyUi);
    }
  };
  on("sc-arms-list", "input", syncArm);
  on("sc-arms-list", "change", syncArm);
  on("sc-arms-list", "click", (e) => { const rm = e.target.closest("[data-remove-arm]"); if (!rm || studyUi.wizardArms.length <= 2) return; studyUi.wizardArms.splice(Number(rm.dataset.removeArm), 1); studyUi.wizardDirtySource = "form"; renderWizardArms(); });
  on("sc-agg-search", "input", () => { const w = _studyWizard(); if (w && $("sc-agg-runs-list")) $("sc-agg-runs-list").innerHTML = w.renderAggregateRunsHtml(studyUi.aggRuns, studyUi.aggSelected, $("sc-agg-search").value); });
  on("sc-agg-runs-list", "change", (e) => {
    const row = e.target.closest("[data-agg-run-id]");
    if (!row) return;
    const rid = row.dataset.aggRunId;
    const chk = row.querySelector("[data-agg-check]");
    const lbl = row.querySelector("[data-agg-label]");
    const role = row.querySelector("[data-agg-role]");
    if (chk && chk.checked) studyUi.aggSelected[rid] = { label: (lbl && lbl.value.trim()) || rid.slice(-6), role: (role && role.value) || "challenger" };
    else delete studyUi.aggSelected[rid];
    _updateAggCountBadge();
  });
  on("study-action-form", "click", (e) => {
    const openExp = e.target.closest("[data-open-exp]");
    if (openExp && typeof openStudyExperimentInRuns === "function") {
      if ($("study-action-dialog") && $("study-action-dialog").open) $("study-action-dialog").close();
      openStudyExperimentInRuns(openExp.dataset.openExp);
    }
  });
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

if (typeof window !== "undefined") Object.assign(window, { wireStudiesEvents, loadStudies, loadStudy, refreshStudiesLive, handleStudyEvent, openCreateStudyDialog });
if (typeof globalThis !== "undefined") globalThis.__studyTest = { handleStudyEvent, studyRequirePublishOk, studyUi };
