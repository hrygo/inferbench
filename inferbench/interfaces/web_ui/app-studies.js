"use strict";
// Multi-arm Study wizard, scorecard table, ghost Pareto SVG and SSE integration.
const STUDY_STATUS_LABELS = {
  DRAFT: "草稿", PREFLIGHT: "预检中", RUNNING: "运行中", WAITING_GATE: "等待门禁", ANALYZING: "分析中",
  COMPLETED: "已完成", PROMOTED: "已晋级", ROLLED_BACK: "已回滚", FAILED: "失败", ABORTED: "已中止", ARCHIVED: "已归档"
};
const studyUi = { studies: [], current: "", scorecard: null, eventLog: [], busy: false, pendingIdempotency: {} };

function studyEsc(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function studyFlowValue(raw) {
  const text = String(raw).trim();
  if (!text) return null;
  if (text === "null" || text === "~") return null;
  if (text === "true") return true;
  if (text === "false") return false;
  if (/^[-+]?\d+$/.test(text)) return Number(text);
  if (/^[-+]?(?:\d+\.\d*|\d*\.\d+)(?:[eE][-+]?\d+)?$/.test(text)) return Number(text);
  if (text[0] === "\"" || text[0] === "'") {
    try { return text[0] === "\"" ? JSON.parse(text) : text.slice(1, -1).replace(/''/g, "'"); } catch (_err) { return text.slice(1, -1); }
  }
  if (text[0] === "{" && text[text.length - 1] === "}") {
    const out = {}; const parts = studySplitTop(text.slice(1, -1), ",");
    parts.forEach((part) => { const idx = studyFindColon(part); if (idx < 0) return;
      const key = String(studyFlowValue(part.slice(0, idx).trim())); out[key] = studyFlowValue(part.slice(idx + 1)); });
    return out;
  }
  if (text[0] === "[" && text[text.length - 1] === "]") {
    return studySplitTop(text.slice(1, -1), ",").filter((p) => p.trim()).map((p) => studyFlowValue(p));
  }
  return text;
}

function studySplitTop(text, sep) {
  const out = []; let start = 0, quote = "", depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) { if (ch === quote && text[i - 1] !== "\\") quote = ""; continue; }
    if (ch === "\"" || ch === "'") { quote = ch; continue; }
    if (ch === "{" || ch === "[") depth += 1;
    else if (ch === "}" || ch === "]") depth -= 1;
    else if (ch === sep && depth === 0) { out.push(text.slice(start, i)); start = i + 1; }
  }
  out.push(text.slice(start)); return out;
}

function studyFindColon(text) {
  let quote = "", depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) { if (ch === quote && text[i - 1] !== "\\") quote = ""; continue; }
    if (ch === "\"" || ch === "'") { quote = ch; continue; }
    if (ch === "{" || ch === "[") depth += 1;
    else if (ch === "}" || ch === "]") depth -= 1;
    else if (ch === ":" && depth === 0 && (i + 1 === text.length || /\s/.test(text[i + 1]))) return i;
  }
  return -1;
}

function studyReadYamlBlock(lines, state, indent) {
  const first = lines[state.pos];
  if (!first) return null;
  if (first.text[0] === "-") {
    const list = [];
    while (state.pos < lines.length && lines[state.pos].indent === indent && lines[state.pos].text[0] === "-") {
      const rest = lines[state.pos].text.slice(1).trim(); state.pos += 1; let item = null;
      if (!rest) { if (lines[state.pos] && lines[state.pos].indent > indent) item = studyReadYamlBlock(lines, state, lines[state.pos].indent); }
      else if (rest[0] === "{" || rest[0] === "[") item = studyFlowValue(rest);
      else if (studyFindColon(rest) >= 0) {
        const idx = studyFindColon(rest); const key = String(studyFlowValue(rest.slice(0, idx))); const tail = rest.slice(idx + 1).trim(); item = {};
        if (tail) item[key] = studyFlowValue(tail);
        else if (lines[state.pos] && lines[state.pos].indent > indent) item[key] = studyReadYamlBlock(lines, state, lines[state.pos].indent);
        if (lines[state.pos] && lines[state.pos].indent > indent) { const extra = studyReadYamlBlock(lines, state, lines[state.pos].indent); if (extra && typeof extra === "object" && !Array.isArray(extra)) Object.assign(item, extra); }
      } else item = studyFlowValue(rest);
      list.push(item);
    }
    return list;
  }
  const obj = {};
  while (state.pos < lines.length && lines[state.pos].indent === indent && lines[state.pos].text[0] !== "-") {
    const text = lines[state.pos].text; const idx = studyFindColon(text);
    if (idx < 0) throw new Error("YAML 行无法解析: " + text);
    const key = String(studyFlowValue(text.slice(0, idx))); const tail = text.slice(idx + 1).trim(); state.pos += 1;
    if (tail) obj[key] = studyFlowValue(tail);
    else if (lines[state.pos] && lines[state.pos].indent > indent) obj[key] = studyReadYamlBlock(lines, state, lines[state.pos].indent);
    else obj[key] = null;
  }
  return obj;
}

function studyStripYamlComment(line) {
  let quote = "";
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (quote) { if (ch === quote && line[i - 1] !== "\\") quote = ""; continue; }
    if (ch === "\"" || ch === "'") { quote = ch; continue; }
    if (ch === "#" && (i === 0 || /\s/.test(line[i - 1]))) return line.slice(0, i);
  }
  return line;
}

function parseStudyYaml(text) {
  const raw = String(text || "");
  if (!raw.trim()) throw new Error("请输入 Canonical Study Spec");
  try { return JSON.parse(raw); } catch (_jsonErr) { /* YAML subset below */ }
  const lines = [];
  raw.replace(/\r\n?/g, "\n").split("\n").forEach((line) => {
    const trimmed = line.trim(); if (!trimmed || trimmed === "---" || trimmed === "...") return;
    lines.push({ indent: line.length - line.replace(/^ +/, "").length, text: studyStripYamlComment(trimmed).trim() });
  });
  if (!lines.length) throw new Error("Study Spec 为空");
  const state = { pos: 0 }; const data = studyReadYamlBlock(lines, state, lines[0].indent);
  if (state.pos !== lines.length) throw new Error("Study Spec YAML 存在未解析内容");
  return data;
}

async function loadStudies() {
  if (typeof state !== "undefined" && !state.connected) return;
  try {
    const data = await fetchJson("/v1/studies");
    studyUi.studies = Array.isArray(data && data.studies) ? data.studies : [];
    if (!studyUi.current && studyUi.studies.length) studyUi.current = String(studyUi.studies[0].study_id);
    if (studyUi.current && !studyUi.studies.some((s) => s.study_id === studyUi.current)) studyUi.current = studyUi.studies.length ? String(studyUi.studies[0].study_id) : "";
    renderStudyPanel(); if (studyUi.current) await loadStudy(studyUi.current);
  } catch (err) { studySetMessage(friendlyError(err), true); }
}

async function loadStudy(studyId) {
  if (!studyId) return;
  studyUi.current = String(studyId);
  try {
    const detail = await fetchJson("/v1/studies/" + encodeURIComponent(studyId));
    const idx = studyUi.studies.findIndex((s) => s.study_id === studyId);
    if (idx >= 0) studyUi.studies[idx] = detail.study; else studyUi.studies.unshift(detail.study);
    if (detail.study.status === "ANALYZING" || detail.study.status === "COMPLETED" || detail.study.status === "PROMOTED" || detail.arms.some((a) => a.verdict !== "PENDING")) {
      await loadStudyScorecard(studyId, true);
    } else { studyUi.scorecard = null; }
    renderStudyPanel();
    const panel = $("study-detail");
    if (panel) { panel.classList.remove("study-loading"); }
  } catch (err) { studySetMessage(friendlyError(err), true); }
}

async function loadStudyScorecard(studyId, quiet) {
  try { studyUi.scorecard = await fetchJson("/v1/studies/" + encodeURIComponent(studyId || studyUi.current) + "/scorecard"); renderStudyScorecard(); }
  catch (err) { if (!quiet) studySetMessage(friendlyError(err), true); }
}

function studySetMessage(message, isError) {
  const el = $("study-message"); if (!el) return;
  el.textContent = String(message || ""); el.classList.toggle("study-error", Boolean(isError));
}

function renderStudyPanel() {
  const select = $("study-select");
  if (select) {
    select.innerHTML = studyUi.studies.map((s) => "<option value=\"" + studyEsc(s.study_id) + "\"" + (s.study_id === studyUi.current ? " selected" : "") + ">" + studyEsc((s.name || s.study_id) + " · " + (STUDY_STATUS_LABELS[s.status] || s.status)) + "</option>").join("");
  }
  const current = studyUi.studies.find((s) => s.study_id === studyUi.current);
  const badge = $("study-status-badge");
  if (badge) { badge.textContent = current ? (STUDY_STATUS_LABELS[current.status] || current.status) : "未选择"; badge.dataset.status = current ? current.status : ""; }
  const summary = $("study-summary");
  if (summary) {
    if (!current) summary.textContent = "尚无 Study。可在下方粘贴 Canonical YAML/JSON 创建，或从 CLI aggregate 历史 Run。";
    else summary.innerHTML = "<div class=\"study-kv\"><span>study_id</span><b>" + studyEsc(current.study_id) + "</b></div><div class=\"study-kv\"><span>topology</span><b>" + studyEsc(current.topology_mode) + "</b></div><div class=\"study-kv\"><span>resource_version</span><b>" + studyEsc(current.resource_version) + "</b></div><div class=\"study-kv\"><span>publication</span><b>" + studyEsc(current.publication_status || "UNSEALED") + "</b></div><div class=\"study-kv\"><span>final_verdict</span><b>" + studyEsc(current.final_verdict_type) + "</b></div>";
  }
  const gate = $("study-gate");
  if (gate) {
    if (current && current.status === "WAITING_GATE") {
      gate.hidden = false;
      gate.textContent = "WAITING_GATE · " + String(current.pending_gate_kind || "") + " · target=" + String(current.pending_target_id || "") + " · 需 gate_token 回调或人工审批后 resume";
    } else gate.hidden = true;
  }
}

function studyParetoSvg(card) {
  const views = (card && card.pareto_views) || [];
  if (!views.length) return "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"640\" height=\"70\"><text x=\"10\" y=\"36\">暂无 Pareto 视图</text></svg>";
  const view = views[0]; const axes = view.axes || []; const points = view.points || [];
  const mx = axes[0] ? axes[0].metric : "", my = axes[1] ? axes[1].metric : mx;
  const valsX = points.map((p) => Number((p.metrics || {})[mx])).filter(Number.isFinite);
  const valsY = points.map((p) => Number((p.metrics || {})[my])).filter(Number.isFinite);
  const minX = valsX.length ? Math.min.apply(null, valsX) : 0, maxX = valsX.length ? Math.max.apply(null, valsX) : 1;
  const minY = valsY.length ? Math.min.apply(null, valsY) : 0, maxY = valsY.length ? Math.max.apply(null, valsY) : 1;
  const px = (v) => 54 + ((v - minX) / ((maxX - minX) || 1)) * 540;
  const py = (v) => 330 - ((v - minY) / ((maxY - minY) || 1)) * 265;
  let body = "<rect x=\"1\" y=\"1\" width=\"638\" height=\"368\" fill=\"#0b1220\" rx=\"10\"/><text x=\"16\" y=\"24\" fill=\"#e5e7eb\" font-size=\"13\">" + studyEsc(mx + " vs " + my) + "</text>";
  points.forEach((p) => {
    const m = p.metrics || {}; const x = Number(m[mx]), y = Number(m[my]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return;
    const color = p.ghost ? "#6b7280" : (p.hollow ? "#9ca3af" : "#38bdf8");
    const dash = p.ghost || p.hollow ? " stroke-dasharray=\"6 4\"" : "";
    body += "<circle cx=\"" + px(x).toFixed(1) + "\" cy=\"" + py(y).toFixed(1) + "\" r=\"6\" fill=\"" + (p.hollow || p.ghost ? "none" : color) + "\" stroke=\"" + color + "\"" + dash + "/>";
    body += "<text x=\"" + (px(x) + 9).toFixed(1) + "\" y=\"" + (py(y) - 7).toFixed(1) + "\" fill=\"#e5e7eb\" font-size=\"12\">" + studyEsc(p.label || p.arm_id) + (p.ghost ? " · 违例" : "") + "</text>";
  });
  return "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"640\" height=\"390\" role=\"img\" aria-label=\"Ghost Pareto Overlay\">" + body + "</svg>";
}

function renderStudyScorecard() {
  const host = $("study-scorecard"); if (!host) return;
  const card = studyUi.scorecard;
  if (!card) { host.innerHTML = "<div class=\"study-muted\">暂无记分卡</div>"; const svg = $("study-svg"); if (svg) svg.innerHTML = ""; return; }
  const rows = (card.rows || []).map((row) => {
    const m = row.metrics || {};
    return "<tr><td>" + studyEsc(row.label || row.arm_id) + "</td><td>" + studyEsc(row.role || "") + "</td><td class=\"study-verdict study-verdict-" + studyEsc(row.verdict || "PENDING") + "\">" + studyEsc(row.verdict || "PENDING") + "</td><td>" + studyEsc(m.goodput_tok_s_per_gpu == null ? "not_measured" : m.goodput_tok_s_per_gpu) + "</td><td>" + studyEsc(m.s2b_tpot_p95_ms == null ? (m.tpot_p95_ms == null ? "not_measured" : m.tpot_p95_ms) : m.s2b_tpot_p95_ms) + "</td><td>" + studyEsc(m.error_count == null ? "—" : m.error_count) + "</td></tr>";
  }).join("");
  host.innerHTML = "<div class=\"study-card-head\"><b>终局裁决: " + studyEsc(card.final_verdict || "PENDING") + "</b><span>CI: " + studyEsc(card.ci_status || "not_available") + "</span><span>baseline: " + studyEsc(card.baseline_arm_id || "—") + "</span></div><div class=\"study-table-wrap\"><table class=\"study-table\"><thead><tr><th>Arm</th><th>Role</th><th>Verdict</th><th>Goodput tok/s/GPU</th><th>TPOT P95 ms</th><th>Error</th></tr></thead><tbody>" + (rows || "<tr><td colspan=\"6\">暂无臂数据</td></tr>") + "</tbody></table></div>";
  const svg = $("study-svg"); if (svg) svg.innerHTML = studyParetoSvg(card);
}

function studyRequirePublishOk(result) {
  if (result && result.ok === true) return result;
  const detail = result && (result.error || (result.publish_result && result.publish_result.error));
  throw new Error(detail || "Study 发布失败");
}

function studyIdempotencyKey(action, studyId, version, body) {
  const text = [action, studyId, version, String(body || "")].join("|");
  let h1 = 2166136261, h2 = 2246822519;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ code, 16777619) >>> 0;
    h2 = Math.imul(h2 ^ code, 3266489917) >>> 0;
  }
  return "ui-" + h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0");
}

async function studyAction(action) {
  const studyId = studyUi.current;
  if (!studyId) { studySetMessage("请先选择一个 Study", true); return; }
  if (studyUi.busy) return; studyUi.busy = true;
  try {
    const current = studyUi.studies.find((s) => s.study_id === studyId);
    let version = current ? Number(current.resource_version || 1) : 1;
    // Refresh latest resource_version before optimistic-lock mutations.
    if (!["validate", "scorecard"].includes(action)) {
      const detail = await fetchJson("/v1/studies/" + encodeURIComponent(studyId));
      version = Number(detail.study.resource_version || version); current && Object.assign(current, detail.study);
    }
    const headers = { "Content-Type": "application/json", "X-Actor": "human", "If-Match": String(version) };
    const arm = ($("study-arm") && $("study-arm").value.trim()) || "";
    const track = ($("study-track") && $("study-track").value.trim()) || "";
    const winner = ($("study-winner") && $("study-winner").value.trim()) || arm;
    const baseline = ($("study-baseline") && $("study-baseline").value.trim()) || "";
    const reason = ($("study-reason") && $("study-reason").value.trim()) || "operator action";
    const token = ($("study-token") && $("study-token").value.trim()) || "";
    const waiverCode = ($("study-waiver-code") && $("study-waiver-code").value.trim()) || "COMPARABILITY_SUITE_MISMATCH";
    let url = "", options = { method: "POST", headers };
    if (action === "validate") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/validate"; options = { method: "POST", headers: { "X-Actor": "human", "Content-Type": "application/json" } }; }
    else if (action === "preflight" || action === "preflight-dry-run") { if (!arm) throw new Error("preflight 需要 arm"); url = "/v1/studies/" + encodeURIComponent(studyId) + "/arms/" + encodeURIComponent(arm) + "/preflight" + (action === "preflight-dry-run" ? "?dry_run=true" : ""); options.body = JSON.stringify({ node_ids: (($("study-node-ids") && $("study-node-ids").value) || "").split(",").map((x) => x.trim()).filter(Boolean), atoms: (($("study-atoms") && $("study-atoms").value) || "").split(",").map((x) => x.trim()).filter(Boolean) }); }
    else if (action === "scorecard") { await loadStudyScorecard(studyId, false); return; }
    else if (action === "confirm") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/confirm"; options.body = JSON.stringify({ switch_mode_override: (($("study-switch-mode") && $("study-switch-mode").value.trim()) || null), auto_resume_if_idle: Boolean($("study-auto-resume") && $("study-auto-resume").checked) }); }
    else if (action === "resume") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/resume"; options.body = JSON.stringify({ target_arm_ref: arm || null, token: token || null, switch_mode_override: (($("study-switch-mode") && $("study-switch-mode").value.trim()) || null), approved_wave_arms: (JSON.parse((($("study-approved-wave-arms") && $("study-approved-wave-arms").value.trim()) || "[]")) || null) }); }
    else if (action === "retry") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/arms/" + encodeURIComponent(arm) + "/retry"; }
    else if (action === "skip") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/arms/" + encodeURIComponent(arm) + "/skip"; options.body = JSON.stringify({ reason }); }
    else if (action === "abort") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/abort"; options.body = JSON.stringify({ reason }); }
    else if (action === "waiver") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/waivers"; options.body = JSON.stringify({ waiver_code: waiverCode, reason, arm_ref: arm || null, auto_resume: Boolean($("study-auto-resume") && $("study-auto-resume").checked) }); }
    else if (action === "select-winner") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/tracks/" + encodeURIComponent(track) + "/select-winner"; const finalType = (($("study-final-verdict-type") && $("study-final-verdict-type").value.trim()) || null); const rawRouting = (($("study-routing-policy") && $("study-routing-policy").value.trim()) || ""); options.body = JSON.stringify({ winner_arm_refs: [...new Set(winner.split(",").map((x) => x.trim()).filter(Boolean))], reason, final_verdict_type: finalType, routing_split_policy: rawRouting ? JSON.parse(rawRouting) : null }); }
    else if (action === "finals") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/finals"; options.body = JSON.stringify({ inherit_track_winners: true }); }
    else if (action === "s4") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/s4"; options.body = JSON.stringify({ arm_ref: arm }); }
    else if (action === "promote-seal" || action === "promote-publish" || action === "promote-all") {
      url = "/v1/studies/" + encodeURIComponent(studyId) + "/promote"; const phase = action === "promote-seal" ? "seal" : (action === "promote-publish" ? "publish" : "all");
      options.body = JSON.stringify({ phase, winner_arm_refs: winner ? winner.split(",").map((x) => x.trim()).filter(Boolean) : [], rollback_baseline_arm_ref: baseline || null });
    } else if (action === "rollback") { url = "/v1/studies/" + encodeURIComponent(studyId) + "/rollback"; options.body = JSON.stringify({ reason }); }
    else return;
    const operation = action + "|" + studyId + "|" + String(options.body || "");
    if (!["validate", "scorecard"].includes(action)) {
      if (!studyUi.pendingIdempotency[operation]) studyUi.pendingIdempotency[operation] = studyIdempotencyKey(action, studyId, version, options.body);
      headers["Idempotency-Key"] = studyUi.pendingIdempotency[operation];
    }
    const result = await fetchJson(url, options);
    if (action.startsWith("promote-")) studyRequirePublishOk(result);
    delete studyUi.pendingIdempotency[operation];
    studySetMessage(action + " 完成", false);
    if (result && result.result && result.result.study) studyUi.studies = studyUi.studies.map((s) => s.study_id === studyId ? result.result.study : s);
    await loadStudies();
  } catch (err) { studySetMessage(friendlyError(err), true); } finally { studyUi.busy = false; }
}

async function createStudyFromEditor() {
  const raw = $("study-yaml") ? $("study-yaml").value : "";
  try {
    const spec = parseStudyYaml(raw);
    const created = await fetchJson("/v1/studies", { method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" }, body: JSON.stringify({ ...spec, validate: true }) });
    studyUi.current = String(created.study.study_id); studySetMessage("已创建 Study " + studyUi.current, false);
    await loadStudies();
  } catch (err) { studySetMessage(friendlyError(err), true); }
}

function handleStudyEvent(parsed) {
  const eventType = String((parsed && (parsed.event_type || parsed.type)) || "");
  if (!eventType.startsWith("study.")) return;
  if (!parsed.event_type) parsed = Object.assign({}, parsed, { event_type: eventType });
  studyUi.eventLog.unshift(parsed); if (studyUi.eventLog.length > 60) studyUi.eventLog.pop();
  const log = $("study-events"); if (log) log.innerHTML = studyUi.eventLog.map((ev) => "<div class=\"study-event\"><code>" + studyEsc(ev.event_type) + "</code> " + studyEsc(ev.study_id || "") + " · " + studyEsc(ev.to_status || ev.pending_gate_kind || ev.arm_id || ev.wave_id || "") + "</div>").join("");
  if (String(parsed.study_id || "") === studyUi.current) { void loadStudy(studyUi.current); }
}

function refreshStudiesLive() {
  if (typeof state !== "undefined" && state.connected && state.view === "studies") void loadStudies();
}

function wireStudiesEvents() {
  const select = $("study-select"); if (select) select.addEventListener("change", () => { void loadStudy(select.value); });
  const refresh = $("study-refresh"); if (refresh) refresh.addEventListener("click", () => { void loadStudies(); });
  const create = $("study-create"); if (create) create.addEventListener("click", () => { void createStudyFromEditor(); });
  const score = $("study-score-btn"); if (score) score.addEventListener("click", () => { void loadStudyScorecard(studyUi.current, false); });
  document.querySelectorAll("[data-study-action]").forEach((btn) => btn.addEventListener("click", () => { void studyAction(btn.getAttribute("data-study-action")); }));
  renderStudyPanel();
}
