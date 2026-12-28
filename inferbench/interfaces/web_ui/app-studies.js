"use strict";
// Human-first A/B/N Controlled Study Workbench controller.

const studyUi = {
  studies: [], current: "", currentStudy: null, scorecard: null, services: [],
  filter: "all", search: "", activeTab: "tracks", createMode: "visual",
  wizardArms: [
    { label: "A0", role: "control", notes: "" },
    { label: "B0", role: "challenger", notes: "" },
  ],
  pendingAction: null, pendingIdempotency: {}, eventLog: [], busy: false, bound: false,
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
  if (text) el.dataset.tone = tone === true ? "error" : (tone === false ? "ok" : (tone || "info"));
}

function studyStatusMeta(status) {
  const r = _studyRender();
  return r ? r.studyStatusMeta(status) : { label: String(status || "DRAFT"), tone: "draft" };
}

function studyField(label, controlHtml) {
  const r = _studyRender();
  return r ? r.studyField(label, controlHtml) : ('<label class="study-field"><span>' + label + '</span>' + controlHtml + '</label>');
}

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
  const r = _studyRender();
  if (r) list.innerHTML = r.renderStudyListHtml(studyUi.studies, filtered, studyUi.current);
}

function renderStudyStepper(status) { const r = _studyRender(); if (r && $("study-stepper")) $("study-stepper").innerHTML = r.renderStudyStepperHtml(status); }
function renderStudyCtaBar(study) { const r = _studyRender(); if (r && $("study-cta-bar")) $("study-cta-bar").innerHTML = r.renderStudyCtaBarHtml(study, studyCanMutate(study)); }
function renderStudyGate(study) { const r = _studyRender(); if (r && $("study-gate")) { const html = r.renderStudyGateHtml(study, studyCanMutate(study)); $("study-gate").hidden = !html; $("study-gate").innerHTML = html; } }
function renderStudyTracks(study) { const r = _studyRender(); if (r && $("study-tracks-container")) $("study-tracks-container").innerHTML = r.renderStudyTracksHtml(study, studyUi.services, studyCanMutate(study)); }
function renderStudyParetoSvg(card) { const c = _studyCharts(); if (c && $("study-svg")) $("study-svg").innerHTML = c.renderStudyParetoSvgHtml(card); }
function renderStudyScorecard(card) { const r = _studyRender(); if (r && $("study-scorecard")) $("study-scorecard").innerHTML = r.renderStudyScorecardHtml(card); renderStudyParetoSvg(card); }
function renderStudyEvents() { const r = _studyRender(); if (r && $("study-events")) $("study-events").innerHTML = r.renderStudyEventsHtml(studyUi.eventLog); }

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
    $("study-guidance").hidden = false;
    $("study-guidance").dataset.tone = tone;
    $("study-guidance").innerHTML = "<span>" + studyEsc(msg) + "</span>";
  }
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
  } catch (err) {
    studySetMessage("加载对照实验列表失败: " + studyErrMsg(err), "error");
  }
}

async function loadStudy(studyId) {
  if (!studyId) return;
  studyUi.current = studyId;
  renderStudyList();
  try {
    const data = await fetchJson("/v1/studies/" + encodeURIComponent(studyId));
    const study = normalizeStudyBundle(data);
    studyUi.currentStudy = study;
    const hasSvcCache = studyUi.services.length > 0 || (typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) && SVC_STATE.items.length > 0);
    if (!hasSvcCache && studyCollectArms(study).some((a) => a && a.service_id && !a.experiment_id)) {
      try {
        const res = await fetchJson("/v1/services");
        studyUi.services = Array.isArray(res && res.services) ? res.services : (Array.isArray(res && res.items) ? res.items : []);
      } catch (_) {}
    }
    if (["ANALYZING", "COMPLETED", "PROMOTED", "ROLLED_BACK"].includes(String(study.status || "").toUpperCase())) {
      await loadStudyScorecard(studyId, true);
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
  try {
    if (!silent) studySetMessage("正在计算多臂记分卡…", "info");
    studyUi.scorecard = await fetchJson("/v1/studies/" + encodeURIComponent(sid) + "/scorecard" + (base ? ("?baseline_arm_ref=" + encodeURIComponent(base)) : ""));
    const r = _studyRender(), c = _studyCharts();
    if (r && $("study-scorecard")) $("study-scorecard").innerHTML = r.renderStudyScorecardHtml(studyUi.scorecard);
    if (c && $("study-svg")) $("study-svg").innerHTML = c.renderStudyParetoSvgHtml(studyUi.scorecard);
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
  const r = _studyRender(), waiverOpts = r ? r.WAIVER_OPTIONS : [];
  const arms = studyCollectArms(studyUi.currentStudy), tracks = (studyUi.currentStudy && Array.isArray(studyUi.currentStudy.tracks)) ? studyUi.currentStudy.tracks : [], p = preset || {};
  studyUi.pendingAction = { action, preset: p };
  const armOpts = arms.map((a) => { const v = a.label || a.arm_id || ""; return '<option value="' + studyEsc(v) + '"' + (v === p.arm ? " selected" : "") + '>' + studyEsc(v) + ' (' + studyEsc(a.role || "arm") + ')</option>'; }).join("");
  const trackOpts = tracks.map((t) => { const v = t.name || t.track_id || "exploration"; return '<option value="' + studyEsc(v) + '"' + (v === p.track ? " selected" : "") + '>' + studyEsc(v) + '</option>'; }).join("") || '<option value="exploration">exploration</option>';
  const specs = {
    preflight: ["执行臂 Preflight 预检", "校验目标实验臂的推理服务连通性、引擎指纹与硬件就绪度。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("目标节点 IDs（可选）", '<input name="node_ids" placeholder="node-1,node-2" />') + '<label class="study-inline-field"><input type="checkbox" name="dry_run" checked /> 仅 Dry-Run 预演（零副作用）</label>', false],
    retry: ["重试实验臂", "重新排队并执行所选失败实验臂。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写重试原因" />'), false],
    skip: ["跳过实验臂", "跳过所选实验臂并继续推进后续波次。", studyField("实验臂", '<select name="arm">' + armOpts + '</select>') + studyField("原因说明", '<input name="reason" placeholder="填写跳过原因" />'), false],
    waiver: ["记录可比性豁免", "当实验臂存在已知差异时，记录可审计的豁免条目。", studyField("豁免代码", '<select name="code">' + waiverOpts.map(([k, l]) => '<option value="' + k + '">' + l + '</option>').join("") + '</select>') + studyField("关联臂（可选）", '<select name="arm"><option value="">全局豁免</option>' + armOpts + '</select>') + studyField("审批原因 <em>*</em>", '<input name="reason" required placeholder="说明豁免依据与风险评估" />'), false],
    "select-winner": ["锁定轨道胜出臂", "确认该轨道的胜出实验臂，作为后续 Finals 或采纳候选。", studyField("所属轨道", '<select name="track">' + trackOpts + '</select>') + studyField("胜出臂", '<select name="winner">' + armOpts + '</select>') + studyField("终审类型", '<select name="final_verdict_type"><option value="">自动判定</option><option value="SINGLE_WINNER">单一胜出</option><option value="DUAL_POOL_COMPLEMENTARY">双池互补</option><option value="INCONCLUSIVE">结论未决</option></select>') + studyField("裁决说明", '<input name="reason" placeholder="例如：吞吐 +24%，TTFT 满足 SLA" />'), false],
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

function renderWizardArms() {
  const w = _studyWizard(), host = $("sc-arms-list");
  if (w && host) host.innerHTML = w.renderWizardArmsHtml(studyUi.wizardArms);
}

function setCreateMode(mode) {
  const w = _studyWizard();
  if (w) w.setCreateMode(mode, studyUi);
}

async function openCreateStudyDialog() {
  const dlg = $("create-study-dialog");
  if (!dlg) return;
  if ($("study-create-error")) { $("study-create-error").hidden = true; $("study-create-error").textContent = ""; }
  renderWizardArms(); setCreateMode(studyUi.createMode || "visual");
  try {
    const res = await fetchJson("/v1/services");
    studyUi.services = Array.isArray(res && res.services) ? res.services : (Array.isArray(res && res.items) ? res.items : []);
  } catch (_) { if (!studyUi.services.length && typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items)) studyUi.services = SVC_STATE.items; }
  if ($("sc-service")) {
    const w = _studyWizard();
    $("sc-service").innerHTML = w
      ? w.buildServiceOptions(studyUi.services)
      : (typeof buildServiceSelectOptionsHtml === "function" ? buildServiceSelectOptionsHtml(studyUi.services, "不限定 / 按臂指定") : ('<option value="">不限定 / 按臂指定</option>' + studyUi.services.map((s) => '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.display_name || s.name || s.service_id) + '</option>').join("")));
  }
  dlg.showModal();
}

async function submitCreateStudy() {
  const errEl = $("study-create-error"), w = _studyWizard();
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  try {
    let spec;
    if (studyUi.createMode === "yaml") spec = w ? w.studyParseYamlSubset($("study-yaml") ? $("study-yaml").value : "") : JSON.parse($("study-yaml") ? $("study-yaml").value : "");
    else {
      if (!($("sc-name") && $("sc-name").value.trim())) throw new Error("请填写实验名称");
      spec = w ? w.buildSpecFromWizard(studyUi) : { name: $("sc-name").value.trim() };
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
  const r = _studyRender();
  if (r && $("study-events")) $("study-events").innerHTML = r.renderStudyEventsHtml(studyUi.eventLog);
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
      view.querySelectorAll("[data-study-tab]").forEach((t) => { const active = t === tab; t.classList.toggle("is-active", active); t.setAttribute("aria-selected", active ? "true" : "false"); t.setAttribute("tabindex", active ? "0" : "-1"); });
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
  on("sc-presets", "click", (e) => { const c = e.target.closest("[data-study-preset]"); const w = _studyWizard(); if (c && w) w.applyStudyPreset(c.dataset.studyPreset, studyUi, renderWizardArms); });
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
