"use strict";
// Unified Offline Analysis & Mirror Export/Import workspace (#offline) + Sticky Mirror Banner.
const offlineState = {
  tab: "export",
  mode: "recent_or_all",
  selectedExpIds: new Set(),
  selectedStudyIds: new Set(),
  studies: [],
  studiesLoaded: false,
  exportBusy: false,
  staged: null,
  ttlTimer: 0,
  batches: [],
  mirrors: [],
  activeBatchId: "",
  metrics: {
    batchId: "",
    q: "",
    role: "",
    sortBy: "output_tok_s_avg",
    sortDir: "desc",
    page: 1,
    pageSize: 20,
    total: 0,
    items: [],
    expanded: {},
    seriesCache: {}
  }
};
function isOfflineRuntime() {
  return String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
}
function getActiveMirrorBatch() {
  return (state.health && state.health.active_mirror_batch) || null;
}
function parseOfflineHashParams() {
  const raw = String(window.location.hash || "").replace(/^#/, "");
  const qIdx = raw.indexOf("?");
  if (qIdx < 0) return {};
  const params = new URLSearchParams(raw.slice(qIdx + 1));
  const out = {};
  params.forEach((v, k) => { out[k] = v; });
  return out;
}
function navigateToOffline(params) {
  const qs = new URLSearchParams();
  Object.keys(params || {}).forEach((k) => {
    if (params[k] !== undefined && params[k] !== null && params[k] !== "") qs.set(k, String(params[k]));
  });
  const suffix = qs.toString();
  const nextUrl = window.location.pathname + window.location.search + "#offline" + (suffix ? "?" + suffix : "");
  window.history.replaceState(null, "", nextUrl);
  if (typeof setView === "function") setView("offline", { skipHistory: true });
  applyOfflineRouteParams(params || {});
}
function syncLedgerSelectionUi() {
  const bar = $("runs-batch-bar");
  const countEl = $("runs-batch-count");
  const selectAll = $("exp-select-all");
  const tbody = ui.ledgerBody;
  if (state.selectedExperiments && state.selectedExperiments instanceof Set) {
    const valid = new Set(state.experiments.map((e) => String(e.experiment_id || "")));
    Array.from(state.selectedExperiments).forEach((id) => {
      if (!valid.has(id)) state.selectedExperiments.delete(id);
    });
  }
  const n = state.selectedExperiments ? state.selectedExperiments.size : 0;
  if (bar) bar.hidden = n === 0;
  if (countEl) countEl.textContent = String(n);
  if (selectAll && tbody) {
    const boxes = Array.from(tbody.querySelectorAll("input.ledger-row-check"));
    const checked = boxes.filter((b) => b.checked).length;
    selectAll.checked = boxes.length > 0 && checked === boxes.length;
    selectAll.indeterminate = checked > 0 && checked < boxes.length;
  }
}
function renderMirrorBanner() {
  const banner = $("mirror-context-banner");
  if (!banner) return;
  const offline = isOfflineRuntime();
  const active = getActiveMirrorBatch();
  if (!offline && !active) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  const titleEl = $("mirror-banner-title");
  const metaEl = $("mirror-banner-meta");
  const selectEl = $("mirror-banner-batch-select");
  if (active) {
    if (titleEl) titleEl.textContent = "离线镜像上下文 · " + (active.bundle_label || active.batch_id);
    const snap = active.snapshot_at ? formatDateTime(active.snapshot_at) : "未知时间";
    const src = active.source_cluster_id || "未知源集群";
    if (metaEl) metaEl.textContent = "批次 " + active.batch_id + " · 来源 " + src + " · 快照 " + snap;
    offlineState.activeBatchId = active.batch_id;
  } else {
    if (titleEl) titleEl.textContent = "离线分析模式（尚未导入镜像批次）";
    if (metaEl) metaEl.textContent = "请上传 A 机导出的全维镜像包以恢复集群态势与实验数据。";
  }
  if (selectEl) {
    const batches = offlineState.batches.length ? offlineState.batches : (active ? [active] : []);
    if (!batches.length) {
      selectEl.innerHTML = '<option value="">暂无已导入批次</option>';
      selectEl.disabled = true;
    } else {
      selectEl.disabled = false;
      selectEl.innerHTML = batches.map((b) => {
        const label = (b.bundle_label || b.batch_id) + " (" + (b.snapshot_at ? formatDateTime(b.snapshot_at) : b.batch_id) + ")";
        const sel = active && b.batch_id === active.batch_id ? " selected" : "";
        return '<option value="' + esc(b.batch_id) + '"' + sel + '>' + esc(label) + '</option>';
      }).join("");
    }
  }
}
async function activateMirrorBatchById(batchId) {
  if (!batchId) return;
  try {
    await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId) + "/activate", { method: "POST" });
    showToast("已切换活跃镜像批次：" + batchId, "ok");
    if (typeof refreshAll === "function") await refreshAll();
    await loadOfflineHistory();
    offlineState.metrics.batchId = batchId;
    offlineState.metrics.page = 1;
    offlineState.metrics.expanded = {};
    await loadInstanceMetrics();
  } catch (err) {
    showToast("切换批次失败：" + friendlyError(err), "error");
  }
}
function setOfflineTab(tabName) {
  const valid = ["export", "import", "history"];
  const next = valid.includes(tabName) ? tabName : (isOfflineRuntime() ? (getActiveMirrorBatch() ? "history" : "import") : "export");
  offlineState.tab = next;
  document.querySelectorAll("[data-offline-tab]").forEach((btn) => {
    const active = btn.getAttribute("data-offline-tab") === next;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll("[data-offline-pane]").forEach((pane) => {
    pane.hidden = pane.getAttribute("data-offline-pane") !== next;
  });
  if (next === "export") {
    renderOfflineExportPickers();
    updateConventionCapsules();
  } else if (next === "history") {
    void loadOfflineHistory();
  }
}
function applyOfflineRouteParams(params) {
  const p = params || parseOfflineHashParams();
  if (p.preset === "selected" && state.selectedExperiments && state.selectedExperiments.size) {
    offlineState.mode = "experiments";
    offlineState.selectedExpIds = new Set(state.selectedExperiments);
  }
  if (p.exp_ids) {
    offlineState.mode = "experiments";
    offlineState.selectedExpIds = new Set(String(p.exp_ids).split(",").map((s) => s.trim()).filter(Boolean));
  }
  if (p.study_ids) {
    offlineState.mode = "studies";
    offlineState.selectedStudyIds = new Set(String(p.study_ids).split(",").map((s) => s.trim()).filter(Boolean));
  }
  if (p.mode) offlineState.mode = p.mode;
  selectMirrorMode(offlineState.mode);
  const defaultTab = isOfflineRuntime() ? (getActiveMirrorBatch() ? "history" : "import") : "export";
  setOfflineTab(p.tab || defaultTab);
}
function selectMirrorMode(mode) {
  const valid = ["recent_or_all", "studies", "experiments", "cluster_metrics_only"];
  offlineState.mode = valid.includes(mode) ? mode : "recent_or_all";
  document.querySelectorAll("[data-mirror-mode]").forEach((card) => {
    const active = card.getAttribute("data-mirror-mode") === offlineState.mode;
    card.classList.toggle("is-selected", active);
    card.setAttribute("aria-pressed", active ? "true" : "false");
  });
  const expBox = $("offline-scope-experiments");
  const studyBox = $("offline-scope-studies");
  const recentBox = $("offline-scope-recent");
  if (expBox) expBox.hidden = offlineState.mode !== "experiments";
  if (studyBox) studyBox.hidden = offlineState.mode !== "studies";
  if (recentBox) recentBox.hidden = offlineState.mode !== "recent_or_all";
  if (offlineState.mode === "studies" && !offlineState.studiesLoaded) void loadOfflineStudies();
  renderOfflineExportPickers();
  updateConventionCapsules();
}
async function loadOfflineStudies() {
  try {
    const data = await fetchJson("/v1/studies");
    offlineState.studies = Array.isArray(data) ? data : (data && Array.isArray(data.items) ? data.items : []);
    offlineState.studiesLoaded = true;
    renderOfflineExportPickers();
  } catch (_err) {
    offlineState.studies = [];
  }
}
function renderOfflineExportPickers() {
  const expList = $("offline-exp-picker");
  if (expList) {
    const q = String(($("offline-exp-search") && $("offline-exp-search").value) || "").trim().toLowerCase();
    const items = (state.experiments || []).filter((e) => {
      if (!q) return true;
      return (String(e.experiment_id || "") + " " + String(e.name || "")).toLowerCase().includes(q);
    }).slice(0, 60);
    expList.innerHTML = items.length ? items.map((e) => {
      const id = String(e.experiment_id || "");
      const checked = offlineState.selectedExpIds.has(id) ? " checked" : "";
      return '<label class="offline-pick-row"><input type="checkbox" data-pick-exp="' + esc(id) + '"' + checked + ' />' +
        '<span class="offline-pick-name">' + esc(e.name || id) + '</span>' +
        '<span class="offline-pick-meta">' + esc(id) + ' · ' + esc(e.status || "") + '</span></label>';
    }).join("") : '<p class="empty-note">暂无可选实验。</p>';
  }
  const studyList = $("offline-study-picker");
  if (studyList) {
    const items = offlineState.studies.slice(0, 40);
    studyList.innerHTML = items.length ? items.map((s) => {
      const id = String(s.study_id || "");
      const checked = offlineState.selectedStudyIds.has(id) ? " checked" : "";
      return '<label class="offline-pick-row"><input type="checkbox" data-pick-study="' + esc(id) + '"' + checked + ' />' +
        '<span class="offline-pick-name">' + esc(s.name || id) + '</span>' +
        '<span class="offline-pick-meta">' + esc(id) + ' · ' + esc(s.status || "") + '</span></label>';
    }).join("") : '<p class="empty-note">暂无 A/B/N 对照实验。</p>';
  }
}
function buildMirrorExportPayload(dryRun) {
  const includeCluster = $("offline-opt-cluster") ? $("offline-opt-cluster").checked : true;
  const includeMetrics = $("offline-opt-metrics") ? $("offline-opt-metrics").checked : true;
  const autoRedact = $("offline-opt-redact") ? $("offline-opt-redact").checked : true;
  const profile = ($("offline-opt-profile") && $("offline-opt-profile").value) || "standard";
  const metricsWindow = ($("offline-opt-window") && $("offline-opt-window").value) || "24h";
  const granularity = ($("offline-opt-granularity") && $("offline-opt-granularity").value) || "auto";
  const recentDaysRaw = ($("offline-opt-recent-days") && $("offline-opt-recent-days").value) || "7";
  const label = (($("offline-opt-label") && $("offline-opt-label").value) || "").trim();
  const payload = {
    mode: offlineState.mode,
    profile: profile,
    bundle_label: label,
    include_cluster_state: includeCluster,
    include_metrics: includeMetrics,
    include_experiments: offlineState.mode !== "cluster_metrics_only",
    include_preflight: true,
    metrics_window: metricsWindow,
    metrics_granularity: granularity,
    include_instance_wide_table: true,
    auto_redact: autoRedact,
    dry_run: Boolean(dryRun)
  };
  if (offlineState.mode === "recent_or_all") {
    payload.recent_days = recentDaysRaw === "all" ? null : Number(recentDaysRaw || 7);
  } else if (offlineState.mode === "experiments") {
    payload.experiment_ids = Array.from(offlineState.selectedExpIds);
  } else if (offlineState.mode === "studies") {
    payload.study_ids = Array.from(offlineState.selectedStudyIds);
  }
  return payload;
}
function formatGranularityLabel(gran) {
  if (gran === "raw") return "原始点";
  if (gran === "1m") return "1 分钟";
  if (gran === "5m") return "5 分钟";
  return "自动";
}
function updateConventionCapsules() {
  const clusterOn = $("offline-opt-cluster") ? $("offline-opt-cluster").checked : true;
  const metricsOn = $("offline-opt-metrics") ? $("offline-opt-metrics").checked : true;
  const gran = ($("offline-opt-granularity") && $("offline-opt-granularity").value) || "auto";
  const redactOn = $("offline-opt-redact") ? $("offline-opt-redact").checked : true;
  const prof = ($("offline-opt-profile") && $("offline-opt-profile").value) || "standard";
  const profLabel = prof === "lite" ? "轻量" : (prof === "full" ? "完整" : "标准");
  const cCluster = $("offline-cap-cluster");
  const cMetrics = $("offline-cap-metrics");
  const cRedact = $("offline-cap-redact");
  const cProfile = $("offline-cap-profile");
  if (cCluster) cCluster.textContent = "实时态势: " + (clusterOn ? "开" : "关");
  if (cMetrics) cMetrics.textContent = "指标: " + (metricsOn ? formatGranularityLabel(gran) : "关");
  if (cRedact) cRedact.textContent = "脱敏: " + (redactOn ? "开" : "关");
  if (cProfile) cProfile.textContent = "规格: " + profLabel;
}
function validateExportSelection() {
  if (offlineState.mode === "experiments" && offlineState.selectedExpIds.size === 0) {
    return "请至少勾选 1 条实验记录后再执行导出。";
  }
  if (offlineState.mode === "studies" && offlineState.selectedStudyIds.size === 0) {
    return "请至少勾选 1 个 A/B/N 对照实验后再执行导出。";
  }
  return "";
}
function jumpToExportOption(controlId) {
  const details = $("offline-export-advanced");
  if (details) details.open = true;
  const el = $(controlId);
  if (el) {
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.focus();
  }
}
async function runMirrorDryRun() {
  const box = $("offline-export-preview");
  if (!box) return;
  const guardErr = validateExportSelection();
  if (guardErr) {
    box.hidden = false;
    box.textContent = guardErr;
    showToast(guardErr, "error");
    return;
  }
  box.hidden = false;
  box.textContent = "正在预估镜像内容与体积…";
  try {
    const res = await fetchJson("/v1/mirrors/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(buildMirrorExportPayload(true))
    });
    const estMb = res.estimated_size_bytes ? (res.estimated_size_bytes / (1024 * 1024)).toFixed(2) + " MiB" : "< 1 MiB";
    box.innerHTML =
      '<strong>预估结果：</strong>' +
      '实验 <b>' + esc(String((res.counts && res.counts.experiments) ?? res.experiment_count ?? 0)) + '</b> · ' +
      '节点 <b>' + esc(String((res.counts && res.counts.nodes) ?? res.node_count ?? 0)) + '</b> · ' +
      '服务 <b>' + esc(String((res.counts && res.counts.services) ?? res.service_count ?? 0)) + '</b> · ' +
      '实例指标行 <b>' + esc(String((res.counts && res.counts.instance_metric_rows) ?? res.instance_metric_rows ?? 0)) + '</b> · ' +
      '预计压缩体积 <b>' + esc(estMb) + '</b>';
  } catch (err) {
    box.textContent = "预估失败：" + friendlyError(err);
  }
}
async function runMirrorExportNow() {
  if (offlineState.exportBusy) return;
  const statusEl = $("offline-export-status");
  const guardErr = validateExportSelection();
  if (guardErr) {
    if (statusEl) statusEl.textContent = guardErr;
    showToast(guardErr, "error");
    return;
  }
  const btn = $("btn-offline-export-now");
  offlineState.exportBusy = true;
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "正在后台打包全维镜像…";
  try {
    const job = await fetchJson("/v1/mirrors/export?async=true", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(buildMirrorExportPayload(false))
    });
    const exportId = job.export_id;
    let rec = job;
    for (let i = 0; i < 180; i++) {
      if (rec.status === "completed" || rec.status === "failed") break;
      if (statusEl) statusEl.textContent = "打包进度：" + (rec.stage_label || rec.stage || rec.status) + " (" + (rec.progress_pct || 0) + "%)";
      await new Promise((r) => window.setTimeout(r, 500));
      rec = await fetchJson("/v1/mirrors/exports/" + encodeURIComponent(exportId));
    }
    if (rec.status !== "completed") throw new Error(rec.error || "镜像导出失败");
    if (typeof downloadExport === "function") {
      await downloadExport(exportId, rec.filename || (exportId + ".tar.gz"));
    }
    if (statusEl) statusEl.textContent = "导出完成：" + (rec.filename || exportId);
    showToast("镜像包已生成并开始下载", "ok");
    void loadOfflineHistory();
  } catch (err) {
    if (statusEl) statusEl.textContent = "导出失败：" + friendlyError(err);
    showToast("镜像导出失败：" + friendlyError(err), "error");
  } finally {
    offlineState.exportBusy = false;
    if (btn) btn.disabled = false;
  }
}
function clearStageTimer() {
  if (offlineState.ttlTimer) {
    window.clearInterval(offlineState.ttlTimer);
    offlineState.ttlTimer = 0;
  }
}
function renderStagedImportCard() {
  const card = $("offline-stage-card");
  if (!card) return;
  const st = offlineState.staged;
  clearStageTimer();
  if (!st) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const meta = st.header || st.manifest_summary || st.summary || {};
  const counts = st.domain_counts || st.counts || {};
  const dupId = st.duplicate_of_batch_id || "";
  const isDup = Boolean(st.already_imported || dupId);
  const dupBanner = isDup
    ? '<div class="offline-dup-alert"><span>该镜像包此前已导入为批次 <strong>' + esc(dupId || "") + '</strong>，可直接切换查看，无需重复导入。</span>' +
      '<button class="btn btn--secondary btn--small" type="button" data-activate-batch="' + esc(dupId || "") + '">立即切换到该批次</button></div>'
    : '';
  card.innerHTML =
    '<div class="offline-stage-head"><strong>待导入镜像预览 · ' + esc(st.filename || st.staged_token || "") + '</strong>' +
    '<span id="offline-stage-ttl" class="offline-ttl-pill">有效期内</span></div>' +
    dupBanner +
    '<div class="offline-stage-grid">' +
      '<div><span>镜像格式</span><b>' + esc(st.schema_version || meta.schema_version || "inferbench.mirror.v2") + '</b></div>' +
      '<div><span>来源集群</span><b>' + esc(st.source_cluster_id || meta.source_cluster_id || "—") + '</b></div>' +
      '<div><span>实验 / 对照</span><b>' + esc(String(counts.experiments ?? st.experiment_count ?? 0)) + ' / ' + esc(String(counts.studies ?? 0)) + '</b></div>' +
      '<div><span>节点 / 服务 / 实例指标</span><b>' + esc(String(counts.nodes ?? 0)) + ' / ' + esc(String(counts.services ?? 0)) + ' / ' + esc(String(counts.instance_metrics ?? 0)) + '</b></div>' +
    '</div>' +
    '<div class="offline-stage-controls">' +
      '<label><span>遇到同名记录</span><select id="offline-commit-policy"><option value="skip">跳过已存在记录</option><option value="overwrite">覆盖已有记录</option><option value="fail">遇到重复时中止导入</option></select></label>' +
      '<label class="offline-check"><input id="offline-commit-cluster" type="checkbox" checked /><span>恢复集群态势与拓扑</span></label>' +
      '<label class="offline-check"><input id="offline-commit-metrics" type="checkbox" checked /><span>恢复分实例时序指标</span></label>' +
    '</div>' +
    '<div class="offline-stage-actions">' +
      '<button class="btn btn--primary" id="btn-offline-commit-stage" type="button"' + (isDup ? ' disabled' : '') + '>确认导入</button>' +
      '<button class="btn btn--ghost" id="btn-offline-cancel-stage" type="button">取消</button>' +
    '</div>';
  if (st.expires_at) {
    const updateTtl = () => {
      const el = $("offline-stage-ttl");
      if (!el) return;
      const rem = Math.max(0, Math.floor((Date.parse(st.expires_at) - Date.now()) / 1000));
      el.textContent = rem > 0 ? ("暂存剩余 " + Math.floor(rem / 60) + "m " + (rem % 60) + "s") : "暂存已过期，请重新上传";
      if (rem <= 0) {
        const cBtn = $("btn-offline-commit-stage");
        if (cBtn) cBtn.disabled = true;
        clearStageTimer();
      }
    };
    updateTtl();
    offlineState.ttlTimer = window.setInterval(updateTtl, 1000);
  }
}
async function stageMirrorFile(file) {
  if (!file) return;
  const statusEl = $("offline-import-status");
  if (statusEl) statusEl.textContent = "正在流式校验并暂存 " + file.name + " …";
  try {
    const token = getToken();
    const headers = { "Content-Type": "application/gzip", "X-Filename": encodeURIComponent(file.name) };
    if (token) headers.Authorization = "Bearer " + token;
    const resp = await fetch("/v1/mirrors/import/stage?filename=" + encodeURIComponent(file.name), {
      method: "POST",
      headers: headers,
      body: file
    });
    const text = await resp.text();
    const data = text ? JSON.parse(text) : {};
    if (!resp.ok) throw new Error((data.detail && (data.detail.message || data.detail)) || ("HTTP " + resp.status));
    offlineState.staged = data;
    renderStagedImportCard();
    if (statusEl) statusEl.textContent = "暂存校验通过，请确认后提交。";
  } catch (err) {
    if (statusEl) statusEl.textContent = "校验失败：" + friendlyError(err);
    showToast("镜像暂存失败：" + friendlyError(err), "error");
  }
}
async function commitStagedMirror() {
  const st = offlineState.staged;
  if (!st || !st.staged_token) return;
  const statusEl = $("offline-import-status");
  const btn = $("btn-offline-commit-stage");
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "正在提交镜像入库…";
  try {
    const res = await fetchJson("/v1/mirrors/import/commit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        staged_token: st.staged_token,
        conflict_policy: ($("offline-commit-policy") && $("offline-commit-policy").value) || "skip",
        restore_cluster_state: $("offline-commit-cluster") ? $("offline-commit-cluster").checked : true,
        restore_metrics: $("offline-commit-metrics") ? $("offline-commit-metrics").checked : true,
        auto_analyze: true
      })
    });
    offlineState.staged = null;
    renderStagedImportCard();
    if (statusEl) statusEl.textContent = "导入完成，批次：" + (res.batch_id || "—");
    showToast("镜像导入成功：" + (res.batch_id || ""), "ok");
    if (typeof refreshAll === "function") await refreshAll();
    setOfflineTab("history");
  } catch (err) {
    if (statusEl) statusEl.textContent = "提交失败：" + friendlyError(err);
    showToast("提交失败：" + friendlyError(err), "error");
    if (btn) btn.disabled = false;
  }
}
async function cancelStagedMirror() {
  const st = offlineState.staged;
  offlineState.staged = null;
  renderStagedImportCard();
  if (st && st.staged_token) {
    try {
      await fetchJson("/v1/mirrors/import/stage/" + encodeURIComponent(st.staged_token), { method: "DELETE" });
    } catch (_err) {}
  }
}
async function loadOfflineHistory() {
  try {
    const [mirrorsResp, batchesResp] = await Promise.all([
      fetchJson("/v1/mirrors?kind=all&limit=50"),
      fetchJson("/v1/mirrors/batches?limit=50")
    ]);
    offlineState.mirrors = (mirrorsResp && Array.isArray(mirrorsResp.items)) ? mirrorsResp.items : [];
    offlineState.batches = (batchesResp && Array.isArray(batchesResp.items)) ? batchesResp.items : [];
    renderMirrorBanner();
    renderOfflineBatchesList();
    const active = getActiveMirrorBatch();
    const targetBatch = (active && active.batch_id) || (offlineState.batches[0] && offlineState.batches[0].batch_id) || "";
    if (targetBatch) {
      offlineState.metrics.batchId = targetBatch;
      await loadInstanceMetrics();
    } else {
      renderInstanceMetricsTable();
    }
  } catch (err) {
    const listEl = $("offline-batches-list");
    if (listEl) listEl.innerHTML = '<p class="empty-note">加载批次历史失败：' + esc(friendlyError(err)) + '</p>';
  }
}
function renderOfflineBatchesList() {
  const listEl = $("offline-batches-list");
  if (!listEl) return;
  const active = getActiveMirrorBatch();
  const activeId = active ? active.batch_id : "";
  if (!offlineState.batches.length) {
    listEl.innerHTML = '<p class="empty-note">暂无已导入的离线镜像批次。请前往「导入镜像」上传 .tar.gz 包。</p>';
    return;
  }
  listEl.innerHTML = offlineState.batches.map((b) => {
    const isAct = b.batch_id === activeId || Boolean(b.is_active);
    return '<div class="offline-batch-row' + (isAct ? ' is-active' : '') + '">' +
      '<div class="offline-batch-main">' +
        '<strong>' + esc(b.bundle_label || b.batch_id) + (isAct ? ' <span class="badge badge--ok">当前活跃</span>' : '') + '</strong>' +
        '<span>批次 ' + esc(b.batch_id) + ' · 来源 ' + esc(b.source_cluster_id || "—") + ' · 快照 ' + esc(formatDateTime(b.snapshot_at)) + '</span>' +
      '</div>' +
      '<div class="offline-batch-actions">' +
        (offlineState.pendingDeleteBatchId === b.batch_id
          ? '<span class="offline-delete-confirm-note">确认删除该批次及其关联记录？</span>' +
            '<button class="btn btn--danger btn--small" type="button" data-confirm-delete-batch="' + esc(b.batch_id) + '">确认删除</button>' +
            '<button class="btn btn--ghost btn--small" type="button" data-cancel-delete-batch="1">取消</button>'
          : (isAct ? '' : '<button class="btn btn--secondary btn--small" type="button" data-activate-batch="' + esc(b.batch_id) + '">切换查看</button>') +
            '<button class="btn btn--ghost btn--small" type="button" data-delete-batch="' + esc(b.batch_id) + '">删除</button>') +
      '</div>' +
    '</div>';
  }).join("");
}
async function deleteMirrorBatchById(batchId) {
  if (!batchId) return;
  offlineState.pendingDeleteBatchId = "";
  try {
    await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId), { method: "DELETE" });
    showToast("已删除镜像批次：" + batchId, "ok");
    if (typeof refreshAll === "function") await refreshAll();
    await loadOfflineHistory();
  } catch (err) {
    showToast("删除批次失败：" + friendlyError(err), "error");
  }
}
async function loadInstanceMetrics() {
  const m = offlineState.metrics;
  if (!m.batchId) {
    m.items = [];
    m.total = 0;
    renderInstanceMetricsTable();
    return;
  }
  const reqSeq = (offlineState.metricsReqSeq = (offlineState.metricsReqSeq || 0) + 1);
  const qs = new URLSearchParams({
    sort_by: m.sortBy,
    sort_dir: m.sortDir,
    page: String(m.page),
    page_size: String(m.pageSize)
  });
  if (m.q) qs.set("q", m.q);
  if (m.role) qs.set("role", m.role);
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(m.batchId) + "/metrics/instances?" + qs.toString());
    if (reqSeq !== offlineState.metricsReqSeq) return;
    m.items = Array.isArray(data.items) ? data.items : [];
    m.total = Number(data.total || m.items.length || 0);
    renderInstanceMetricsTable();
  } catch (err) {
    if (reqSeq !== offlineState.metricsReqSeq) return;
    const tbody = $("offline-instance-tbody");
    if (tbody) tbody.innerHTML = '<tr><td colspan="7" class="empty-note">加载分实例指标失败：' + esc(friendlyError(err)) + '</td></tr>';
  }
}
function buildSparklineSvg(points, field, color) {
  const vals = (points || []).map((p) => Number(p[field])).filter((v) => Number.isFinite(v));
  if (vals.length < 2) return '<span class="empty-note">样本不足</span>';
  const min = Math.min.apply(null, vals);
  const max = Math.max.apply(null, vals);
  const span = max - min || 1;
  const w = 220;
  const h = 44;
  const coords = vals.map((v, idx) => {
    const x = (idx / (vals.length - 1)) * (w - 8) + 4;
    const y = h - 4 - ((v - min) / span) * (h - 8);
    return x.toFixed(1) + "," + y.toFixed(1);
  }).join(" ");
  return '<svg class="offline-sparkline" viewBox="0 0 ' + w + ' ' + h + '" width="' + w + '" height="' + h + '" aria-hidden="true">' +
    '<polyline fill="none" stroke="' + color + '" stroke-width="1.8" points="' + coords + '" /></svg>';
}
function renderInstanceMetricsTable() {
  const m = offlineState.metrics;
  const tbody = $("offline-instance-tbody");
  const pagerInfo = $("offline-metrics-pager-info");
  const prevBtn = $("btn-offline-metrics-prev");
  const nextBtn = $("btn-offline-metrics-next");
  if (!tbody) return;
  if (!m.batchId || !m.items.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty-note">当前批次暂无分实例指标记录。</td></tr>';
    if (pagerInfo) pagerInfo.textContent = "0 条记录";
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    return;
  }
  const fmt = (v, d) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(d));
  tbody.innerHTML = m.items.map((row) => {
    const key = [row.service_id || "", row.instance_id || "", row.node_id || "", row.role || ""].join("|");
    const isExp = Boolean(m.expanded[key]);
    const series = m.seriesCache[key];
    let detailRow = "";
    if (isExp) {
      const content = !series
        ? '<span class="empty-note">正在按需加载时序曲线…</span>'
        : (series.error
          ? '<span class="empty-note">曲线加载失败：' + esc(series.error) + '</span>'
          : '<div class="offline-series-grid">' +
              '<div><span>输出吞吐 (tok/s)</span>' + buildSparklineSvg(series.points, "output_tok_s", "var(--accent)") + '</div>' +
              '<div><span>TTFT P99 (ms)</span>' + buildSparklineSvg(series.points, "ttft_p99_ms", "var(--warn-solid)") + '</div>' +
              '<div><span>KV Cache (%)</span>' + buildSparklineSvg(series.points, "kv_cache_pct", "var(--success-solid)") + '</div>' +
            '</div>');
      detailRow = '<tr class="offline-series-row"><td colspan="7">' + content + '</td></tr>';
    }
    return '<tr>' +
      '<td><button class="btn btn--ghost btn--small" type="button" data-expand-instance="' + esc(key) + '" data-inst-id="' + esc(row.instance_id || "") + '" data-svc-id="' + esc(row.service_id || "") + '" data-node-id="' + esc(row.node_id || "") + '" data-role="' + esc(row.role || "") + '">' + (isExp ? "收起" : "曲线") + '</button></td>' +
      '<td><strong>' + esc(row.instance_id || "—") + '</strong><br><small>' + esc(row.service_id || "") + '</small></td>' +
      '<td>' + esc(row.node_id || "—") + ' · ' + esc(row.role || "—") + '</td>' +
      '<td>' + fmt(row.output_tok_s_avg, 1) + '</td>' +
      '<td>' + fmt(row.ttft_p99_ms_p95, 1) + '</td>' +
      '<td>' + fmt(row.kv_cache_pct_max, 1) + '%</td>' +
      '<td>' + fmt(row.running_reqs_max, 0) + ' / ' + fmt(row.waiting_reqs_max, 0) + '</td>' +
    '</tr>' + detailRow;
  }).join("");
  const totalPages = Math.max(1, Math.ceil(m.total / m.pageSize));
  if (pagerInfo) pagerInfo.textContent = "第 " + m.page + " / " + totalPages + " 页 · 共 " + m.total + " 个实例";
  if (prevBtn) prevBtn.disabled = m.page <= 1;
  if (nextBtn) nextBtn.disabled = m.page >= totalPages;
}
async function toggleInstanceSeries(btn) {
  const m = offlineState.metrics;
  const key = btn.getAttribute("data-expand-instance") || "";
  if (!key) return;
  m.expanded[key] = !m.expanded[key];
  renderInstanceMetricsTable();
  if (!m.expanded[key] || m.seriesCache[key]) return;
  const instId = btn.getAttribute("data-inst-id") || "";
  const qs = new URLSearchParams({ max_points: "300" });
  if (btn.getAttribute("data-svc-id")) qs.set("service_id", btn.getAttribute("data-svc-id"));
  if (btn.getAttribute("data-node-id")) qs.set("node_id", btn.getAttribute("data-node-id"));
  if (btn.getAttribute("data-role")) qs.set("role", btn.getAttribute("data-role"));
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(m.batchId) + "/metrics/instances/" + encodeURIComponent(instId) + "/series?" + qs.toString());
    m.seriesCache[key] = { points: Array.isArray(data.points) ? data.points : [] };
  } catch (err) {
    m.seriesCache[key] = { error: friendlyError(err), points: [] };
  }
  renderInstanceMetricsTable();
}
function wireOfflineMirrorEvents() {
  const bannerSelect = $("mirror-banner-batch-select");
  if (bannerSelect) {
    bannerSelect.addEventListener("change", () => {
      if (bannerSelect.value) void activateMirrorBatchById(bannerSelect.value);
    });
  }
  const btnBannerImport = $("btn-mirror-banner-import");
  if (btnBannerImport) btnBannerImport.addEventListener("click", () => navigateToOffline({ tab: "import" }));
  const btnBarExport = $("btn-batch-export-selected");
  if (btnBarExport) {
    btnBarExport.addEventListener("click", () => navigateToOffline({ tab: "export", preset: "selected" }));
  }
  const btnBarClear = $("btn-batch-clear");
  if (btnBarClear) {
    btnBarClear.addEventListener("click", () => {
      if (state.selectedExperiments) state.selectedExperiments.clear();
      if (ui.ledgerBody) ui.ledgerBody.querySelectorAll("input.ledger-row-check").forEach((b) => { b.checked = false; });
      syncLedgerSelectionUi();
    });
  }
  if (ui.ledgerBody) {
    ui.ledgerBody.addEventListener("change", (ev) => {
      const box = ev.target instanceof HTMLInputElement && ev.target.classList.contains("ledger-row-check") ? ev.target : null;
      if (!box || !state.selectedExperiments) return;
      const id = box.getAttribute("data-exp-id") || "";
      if (box.checked) state.selectedExperiments.add(id);
      else state.selectedExperiments.delete(id);
      syncLedgerSelectionUi();
    });
  }
  const selectAll = $("exp-select-all");
  if (selectAll) {
    selectAll.addEventListener("change", () => {
      if (!ui.ledgerBody || !state.selectedExperiments) return;
      ui.ledgerBody.querySelectorAll("input.ledger-row-check").forEach((b) => {
        b.checked = selectAll.checked;
        const id = b.getAttribute("data-exp-id") || "";
        if (selectAll.checked) state.selectedExperiments.add(id);
        else state.selectedExperiments.delete(id);
      });
      syncLedgerSelectionUi();
    });
  }
  document.querySelectorAll("[data-offline-tab]").forEach((btn) => {
    btn.addEventListener("click", () => setOfflineTab(btn.getAttribute("data-offline-tab")));
  });
  document.querySelectorAll("[data-mirror-mode]").forEach((card) => {
    card.addEventListener("click", () => selectMirrorMode(card.getAttribute("data-mirror-mode")));
  });
  document.querySelectorAll("[data-cap-jump]").forEach((cap) => {
    cap.addEventListener("click", () => jumpToExportOption(cap.getAttribute("data-cap-jump")));
  });
  ["offline-opt-cluster", "offline-opt-metrics", "offline-opt-granularity", "offline-opt-redact", "offline-opt-profile"].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("change", updateConventionCapsules);
  });
  const expSearch = $("offline-exp-search");
  if (expSearch) expSearch.addEventListener("input", renderOfflineExportPickers);
  const expPicker = $("offline-exp-picker");
  if (expPicker) {
    expPicker.addEventListener("change", (ev) => {
      const box = ev.target instanceof HTMLInputElement ? ev.target : null;
      if (!box || !box.hasAttribute("data-pick-exp")) return;
      const id = box.getAttribute("data-pick-exp");
      if (box.checked) offlineState.selectedExpIds.add(id);
      else offlineState.selectedExpIds.delete(id);
    });
  }
  const studyPicker = $("offline-study-picker");
  if (studyPicker) {
    studyPicker.addEventListener("change", (ev) => {
      const box = ev.target instanceof HTMLInputElement ? ev.target : null;
      if (!box || !box.hasAttribute("data-pick-study")) return;
      const id = box.getAttribute("data-pick-study");
      if (box.checked) offlineState.selectedStudyIds.add(id);
      else offlineState.selectedStudyIds.delete(id);
    });
  }
  const btnPreview = $("btn-offline-export-preview");
  if (btnPreview) btnPreview.addEventListener("click", () => { void runMirrorDryRun(); });
  const btnExportNow = $("btn-offline-export-now");
  if (btnExportNow) btnExportNow.addEventListener("click", () => { void runMirrorExportNow(); });
  const fileInput = $("offline-import-file");
  const btnPickFile = $("btn-offline-pick-file");
  if (btnPickFile && fileInput) btnPickFile.addEventListener("click", () => { fileInput.value = ""; fileInput.click(); });
  if (fileInput) {
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files[0]) void stageMirrorFile(fileInput.files[0]);
    });
  }
  const dropzone = $("offline-import-dropzone");
  if (dropzone) {
    dropzone.addEventListener("dragover", (ev) => { ev.preventDefault(); dropzone.classList.add("is-dragover"); });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("is-dragover"));
    dropzone.addEventListener("drop", (ev) => {
      ev.preventDefault();
      dropzone.classList.remove("is-dragover");
      const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (file) void stageMirrorFile(file);
    });
  }
  const offlineView = $("view-offline");
  if (offlineView) {
    offlineView.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      if (el.closest("#btn-offline-commit-stage")) { void commitStagedMirror(); return; }
      if (el.closest("#btn-offline-cancel-stage")) { void cancelStagedMirror(); return; }
      const actBtn = el.closest("[data-activate-batch]");
      if (actBtn) { void activateMirrorBatchById(actBtn.getAttribute("data-activate-batch")); return; }
      const delBtn = el.closest("[data-delete-batch]");
      if (delBtn) {
        offlineState.pendingDeleteBatchId = delBtn.getAttribute("data-delete-batch") || "";
        renderOfflineBatchesList();
        return;
      }
      const confirmDelBtn = el.closest("[data-confirm-delete-batch]");
      if (confirmDelBtn) { void deleteMirrorBatchById(confirmDelBtn.getAttribute("data-confirm-delete-batch")); return; }
      if (el.closest("[data-cancel-delete-batch]")) {
        offlineState.pendingDeleteBatchId = "";
        renderOfflineBatchesList();
        return;
      }
      const expBtn = el.closest("[data-expand-instance]");
      if (expBtn) { void toggleInstanceSeries(expBtn); return; }
    });
  }
  const mSearch = $("offline-metrics-q");
  if (mSearch) {
    let mSearchTimer = 0;
    mSearch.addEventListener("input", () => {
      window.clearTimeout(mSearchTimer);
      mSearchTimer = window.setTimeout(() => {
        offlineState.metrics.q = mSearch.value.trim();
        offlineState.metrics.page = 1;
        void loadInstanceMetrics();
      }, 250);
    });
  }
  const mSort = $("offline-metrics-sort");
  if (mSort) {
    mSort.addEventListener("change", () => {
      offlineState.metrics.sortBy = mSort.value || "output_tok_s_avg";
      offlineState.metrics.page = 1;
      void loadInstanceMetrics();
    });
  }
  const prevBtn = $("btn-offline-metrics-prev");
  if (prevBtn) prevBtn.addEventListener("click", () => { if (offlineState.metrics.page > 1) { offlineState.metrics.page -= 1; void loadInstanceMetrics(); } });
  const nextBtn = $("btn-offline-metrics-next");
  if (nextBtn) nextBtn.addEventListener("click", () => { offlineState.metrics.page += 1; void loadInstanceMetrics(); });
}
