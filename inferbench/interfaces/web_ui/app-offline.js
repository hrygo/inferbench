"use strict";
// Unified Offline Analysis & Mirror Export/Import workspace (#offline).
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
  batchesLoaded: false,
  mirrors: [],
  activeBatchId: "",
  metrics: { batchId: "", q: "", role: "", sortBy: "output_tok_s_avg", sortDir: "desc", page: 1, pageSize: 20, total: 0, items: [], expanded: {}, seriesCache: {} }
};
function isOfflineRuntime() {
  return String((state.health && state.health.runtime_mode) || "online").toLowerCase() === "offline";
}
function syncHealthActiveMirrorBatch(batchOrNull) {
  if (state && state.health && typeof state.health === "object") state.health.active_mirror_batch = batchOrNull || null;
}
function getActiveMirrorBatch() {
  if (offlineState.batchesLoaded) return offlineState.batches.find((b) => b && b.is_active) || null;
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
  const tbody = ui.ledgerBody || ui.expsTbody || $("exps-tbody");
  if (state.selectedExperiments instanceof Set) { const v = new Set(state.experiments.map((e) => String(e.experiment_id || ""))); state.selectedExperiments.forEach((id) => { if (!v.has(id)) state.selectedExperiments.delete(id); }); }
  const n = state.selectedExperiments ? state.selectedExperiments.size : 0;
  if (bar) bar.hidden = n === 0;
  if (countEl) countEl.textContent = String(n);
  const bStudy = $("btn-batch-create-study");
  if (bStudy && typeof syncRunsBulkBarHtml === "function") {
    const bulkInfo = syncRunsBulkBarHtml(state.selectedExperiments || state.selectedExpIds, state.experiments);
    bStudy.hidden = n === 0;
    bStudy.disabled = !bulkInfo.canCreateStudy;
    bStudy.title = bulkInfo.canCreateStudy ? "基于所选已完成实验发起 A/B/N 对照" : "需至少勾选 2 个已完成实验发起对比";
  }
  if (selectAll && tbody) {
    const boxes = Array.from(tbody.querySelectorAll("input.ledger-row-check"));
    const checked = boxes.filter((b) => b.checked).length;
    selectAll.checked = boxes.length > 0 && checked === boxes.length;
    selectAll.indeterminate = checked > 0 && checked < boxes.length;
  }
}
function syncOfflineBatchCounts() {
  const count = offlineState.batches.length;
  const tabBadge = $("offline-tab-batch-count");
  if (tabBadge) {
    tabBadge.textContent = String(count);
    tabBadge.hidden = count === 0;
  }
  const drawerCount = $("offline-drawer-batch-count");
  if (drawerCount) drawerCount.textContent = String(count);
}
function setOfflineBatchesDrawerOpen(open) {
  const drawer = $("offline-batches-drawer");
  const btn = $("btn-offline-toggle-batches");
  if (!drawer) return;
  const next = Boolean(open);
  drawer.hidden = !next;
  if (btn) {
    btn.setAttribute("aria-expanded", next ? "true" : "false");
    btn.classList.toggle("is-active", next);
  }
}
function syncImportStepper(stepNum) {
  const stepper = $("offline-import-stepper");
  if (!stepper) return;
  stepper.querySelectorAll("[data-import-step]").forEach((el) => {
    const n = Number(el.getAttribute("data-import-step") || 0);
    el.classList.toggle("is-done", n < stepNum);
    el.classList.toggle("is-active", n === stepNum);
  });
}
function renderMirrorBanner() {
  const banner = $("mirror-context-banner");
  if (!banner) return;
  const active = getActiveMirrorBatch();
  banner.hidden = false;
  banner.classList.toggle("is-empty", !active);
  const badgeEl = $("mirror-banner-badge");
  const titleEl = $("mirror-banner-title");
  const metaEl = $("mirror-banner-meta");
  const selectEl = $("mirror-banner-batch-select");
  if (active) {
    if (badgeEl) {
      badgeEl.textContent = "只读快照";
      badgeEl.classList.remove("is-empty");
    }
    if (titleEl) titleEl.textContent = active.bundle_label || active.batch_id;
    const snap = active.snapshot_at ? formatDateTime(active.snapshot_at) : "未知时间";
    const src = active.source_cluster_id || "未知源集群";
    if (metaEl) metaEl.textContent = "批次 " + active.batch_id + " · 来源 " + src + " · 快照 " + snap;
    offlineState.activeBatchId = active.batch_id;
  } else {
    if (badgeEl) {
      badgeEl.textContent = "待导入";
      badgeEl.classList.add("is-empty");
    }
    if (titleEl) titleEl.textContent = "尚未选择离线镜像切片";
    if (metaEl) metaEl.textContent = "点击右侧「导入新镜像」上传 .tar.gz 包，或展开「管理批次」选择历史时间切片。";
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
  syncOfflineBatchCounts();
  const airEl = $("offline-airgap-banner");
  const isOff = isOfflineRuntime();
  if (airEl && typeof renderAirGappedBannerHtml === "function") { const ah = renderAirGappedBannerHtml(isOff, active); airEl.innerHTML = ah; airEl.hidden = !ah; }
  ["btn-offline-export-now", "btn-offline-export-preview"].forEach((id) => { const b = $(id); if (b) { b.disabled = isOff; b.title = isOff ? "纯离线只读模式不支持导出在线集群" : ""; } });
  const expTab = (typeof document !== "undefined" && typeof document.querySelector === "function") ? document.querySelector('[data-offline-tab="export"]') : null;
  if (expTab) expTab.classList.toggle("is-offline-locked", isOff);
}
async function activateMirrorBatchById(batchId) {
  if (!batchId) return;
  try {
    const act = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId) + "/activate", { method: "POST" });
    if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
    offlineState.batches.forEach((b) => { if (b) b.is_active = b.batch_id === batchId; });
    if (act && act.batch_id) syncHealthActiveMirrorBatch(act);
    showToast("已切换活跃镜像批次：" + batchId, "ok");
    if (offlineState.staged) { offlineState.staged = null; renderStagedImportCard(); }
    if (state.offline) { state.offline.activeSnapshotId = String(batchId); state.offline.cache = {}; }
    Object.assign(offlineState.metrics, { batchId, page: 1, expanded: {}, seriesCache: {} });
    await Promise.all([loadOfflineHistory(batchId), typeof refreshOfflineReadonlyContext === "function" ? refreshOfflineReadonlyContext() : null]);
    if (typeof refreshAll === "function") void refreshAll();
    if (offlineState.tab === "import") setOfflineTab("history");
  } catch (err) { showToast("切换批次失败：" + friendlyError(err), "error"); }
}
function syncOfflineDiagSlot() {
  const el = $("offline-diag-summary-slot");
  if (!el || typeof renderOfflineDiagHeroHtml !== "function") return;
  const active = getActiveMirrorBatch();
  el.hidden = offlineState.tab !== "history";
  if (!el.hidden) el.innerHTML = renderOfflineDiagHeroHtml(active, offlineState.metrics.items, null, null);
}
function setOfflineTab(tabName) {
  const valid = ["export", "import", "history", "compare"];
  const next = valid.includes(tabName) ? tabName : (isOfflineRuntime() ? (getActiveMirrorBatch() ? "history" : "import") : "export");
  offlineState.tab = next;
  document.querySelectorAll("[data-offline-tab]").forEach((b) => { const a = b.getAttribute("data-offline-tab") === next; b.classList.toggle("is-active", a); b.setAttribute("aria-selected", a ? "true" : "false"); });
  document.querySelectorAll("[data-offline-pane]").forEach((p) => { const k = p.getAttribute("data-offline-pane"); p.hidden = next === "compare" ? k !== "history" : k !== next; });
  const dt = document.querySelector(".offline-detail-tabs"); if (dt) dt.hidden = next === "compare";
  if (next === "export") { renderOfflineExportPickers(); updateConventionCapsules(); }
  else if (next === "history" || next === "compare") {
    void loadOfflineHistory();
    if (typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab(next === "compare" ? "compare" : "metrics");
    if (next === "history" && typeof refreshOfflineReadonlyContext === "function") void refreshOfflineReadonlyContext();
    syncOfflineDiagSlot();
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
    offlineState.studies = Array.isArray(data) ? data : (data && Array.isArray(data.studies) ? data.studies : (data && Array.isArray(data.items) ? data.items : []));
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
    const meta = (st) => (typeof InferBenchStudyRender !== "undefined" ? InferBenchStudyRender.studyStatusMeta(st) : { label: st || "—", tone: "draft" });
    studyList.innerHTML = items.length ? items.map((s) => {
      const id = String(s.study_id || ""), m = meta(s.status), checked = offlineState.selectedStudyIds.has(id) ? " checked" : "";
      return '<label class="offline-pick-row"><input type="checkbox" data-pick-study="' + esc(id) + '"' + checked + ' /><span class="offline-pick-name">' + esc(s.name || id) + '</span><span class="status-pill" data-tone="' + esc(m.tone) + '">' + esc(m.label) + '</span><span class="offline-pick-meta" translate="no">' + esc(id) + '</span></label>';
    }).join("") : '<p class="empty-note">暂无 A/B/N 对照实验。</p>';
    const cnt = $("offline-study-picker-count");
    if (cnt) cnt.textContent = "已选 " + offlineState.selectedStudyIds.size + " / 共 " + offlineState.studies.length;
    const firstChecked = typeof studyList.querySelector === "function" ? studyList.querySelector("input[data-pick-study]:checked") : null;
    if (firstChecked && firstChecked.scrollIntoView) try { firstChecked.scrollIntoView({ block: "nearest" }); } catch (_) {}
  }
}
function buildMirrorExportPayload(dryRun) {
  const includeCluster = $("offline-opt-cluster") ? $("offline-opt-cluster").checked : true;
  const includeMetrics = $("offline-opt-metrics") ? $("offline-opt-metrics").checked : true;
  const autoRedact = $("offline-opt-redact") ? $("offline-opt-redact").checked : true;
  const profile = ($("offline-opt-profile") && $("offline-opt-profile").value) || "standard";
  const metricsWindow = ($("offline-opt-window") && $("offline-opt-window").value) || "24h";
  const granularity = ($("offline-opt-granularity") && $("offline-opt-granularity").value) || "auto";
  const sensitivityMode = ($("offline-opt-sensitivity") && $("offline-opt-sensitivity").value) || "internal_raw";
  const includeOfflineNodes = $("offline-opt-offline-nodes") ? $("offline-opt-offline-nodes").checked : false;
  const includeStaleServices = $("offline-opt-stale-services") ? $("offline-opt-stale-services").checked : false;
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
    sensitivity_mode: sensitivityMode,
    include_offline_nodes: includeOfflineNodes,
    include_stale_services: includeStaleServices,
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
  if (gran === "rollup") return "聚合";
  return "自动";
}
function updateConventionCapsules() {
  const clusterOn = $("offline-opt-cluster") ? $("offline-opt-cluster").checked : true;
  const metricsOn = $("offline-opt-metrics") ? $("offline-opt-metrics").checked : true;
  const gran = ($("offline-opt-granularity") && $("offline-opt-granularity").value) || "auto";
  const redactOn = $("offline-opt-redact") ? $("offline-opt-redact").checked : true;
  const prof = ($("offline-opt-profile") && $("offline-opt-profile").value) || "standard";
  const profLabel = prof === "lightweight" ? "精简" : "标准";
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
function formatMirrorBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return Math.round(n) + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
  if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + " MiB";
  return (n / (1024 * 1024 * 1024)).toFixed(2) + " GiB";
}
function renderExportProgress(statusEl, pct, label) {
  if (!statusEl) return;
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  statusEl.innerHTML =
    '<span class="offline-export-progress">' +
      '<span class="offline-export-progress-text">' + esc(label) + ' <b>' + clamped + '%</b></span>' +
      '<span class="offline-export-progress-track"><i class="offline-export-progress-fill" style="width:' + clamped + '%"></i></span>' +
    '</span>';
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
  box.innerHTML = '<div class="offline-preview-loading">正在预估镜像内容与体积…</div>';
  try {
    const res = await fetchJson("/v1/mirrors/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(buildMirrorExportPayload(true))
    });
    const estBytes = Number(res.estimated_bytes ?? res.estimated_size_bytes ?? 0);
    const estText = estBytes > 0 ? formatMirrorBytes(estBytes) : "< 1 KiB";
    const c = res.counts || {};
    const metricRows = c.instance_metric_rows ?? res.instance_metric_rows ?? c.instances ?? 0;
    box.innerHTML =
      '<div class="offline-preview-head"><strong>导出预估摘要</strong><span>以下为按当前范围采样估算的压缩包规模</span></div>' +
      '<div class="offline-preview-kpis">' +
        '<div class="offline-preview-kpi"><span>实验记录</span><b>' + esc(String(c.experiments ?? res.experiment_count ?? 0)) + '</b></div>' +
        '<div class="offline-preview-kpi"><span>算力节点</span><b>' + esc(String(c.nodes ?? res.node_count ?? 0)) + '</b></div>' +
        '<div class="offline-preview-kpi"><span>推理服务</span><b>' + esc(String(c.services ?? res.service_count ?? 0)) + '</b></div>' +
        '<div class="offline-preview-kpi"><span>实例指标行</span><b>' + esc(String(metricRows)) + '</b></div>' +
        '<div class="offline-preview-kpi is-highlight"><span>预计压缩体积</span><b>' + esc(estText) + '</b></div>' +
      '</div>';
  } catch (err) {
    box.innerHTML = '<div class="offline-preview-error">预估失败：' + esc(friendlyError(err)) + '</div>';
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
  renderExportProgress(statusEl, 0, "准备导出任务…");
  try {
    const job = await fetchJson("/v1/mirrors/export?async=true", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(buildMirrorExportPayload(false))
    });
    const exportId = job.export_id;
    let rec = job;
    for (let i = 0; i < 1200; i++) {
      if (rec.status === "completed" || rec.status === "failed") break;
      renderExportProgress(statusEl, rec.progress_pct || 0, rec.stage_label || rec.stage || rec.status);
      await new Promise((r) => window.setTimeout(r, 500));
      rec = await fetchJson("/v1/mirrors/exports/" + encodeURIComponent(exportId));
    }
    if (rec.status !== "completed") {
      throw new Error(rec.status === "running" || rec.status === "pending" ? "导出耗时较长，仍在后台打包中，请稍后在历史记录中查看" : (rec.error || "镜像导出失败"));
    }
    renderExportProgress(statusEl, 100, "镜像打包完成，开始下载");
    if (typeof downloadExport === "function") {
      await downloadExport(exportId, rec.filename || (exportId + ".tar.gz"));
    } else {
      showToast("镜像包已生成", "ok");
    }
    if (typeof renderOfflineExportDone === "function") renderOfflineExportDone(statusEl, rec, exportId);
    else { if (statusEl) statusEl.textContent = "导出完成：" + (rec.filename || exportId); void loadOfflineHistory(); }
  } catch (err) {
    const msg = /409|OFFLINE_MODE_UNSUPPORTED/i.test(String(err && (err.status || err.message || err))) ? "纯离线只读模式下已锁定写操作 (409)" : friendlyError(err);
    if (statusEl) statusEl.textContent = "导出失败：" + msg;
    showToast("镜像导出失败：" + msg, "error");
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
  const dropzone = $("offline-import-dropzone");
  const hints = $("offline-import-hints");
  if (!card) return;
  const st = offlineState.staged;
  clearStageTimer();
  if (!st) {
    card.hidden = true;
    if (dropzone) dropzone.classList.remove("is-compact");
    if (hints) hints.hidden = false;
    syncImportStepper(1);
    return;
  }
  card.hidden = false;
  if (dropzone) dropzone.classList.add("is-compact");
  if (hints) hints.hidden = true;
  syncImportStepper(2);
  const meta = st.header || st.manifest_summary || st.summary || {};
  const counts = st.domain_counts || st.counts || {};
  const dupId = st.duplicate_of_batch_id || "";
  const isDup = Boolean(st.already_imported || dupId);
  const dupBanner = isDup
    ? '<div class="offline-dup-alert">' +
        '<div class="offline-dup-alert-body"><svg class="ui-icon ui-icon--sm" aria-hidden="true"><use href="#ic-alert"></use></svg>' +
        '<span>该镜像包此前已导入为批次 <strong>' + esc(dupId || "") + '</strong>，可直接切换查看，无需重复导入。</span></div>' +
        '<button class="btn btn--secondary btn--small" type="button" data-activate-batch="' + esc(dupId || "") + '">立即切换到该批次</button>' +
      '</div>'
    : '';
  card.innerHTML =
    '<div class="offline-stage-head">' +
      '<div class="offline-stage-title">' +
        '<span class="offline-stage-icon"><svg class="ui-icon ui-icon--sm" aria-hidden="true"><use href="#ic-package"></use></svg></span>' +
        '<div><strong>' + esc(st.filename || st.staged_token || "待导入镜像包") + '</strong>' +
        '<span class="offline-stage-sub">已完成流式完整性校验，请核对以下域摘要与冲突策略</span></div>' +
      '</div>' +
      '<span id="offline-stage-ttl" class="offline-ttl-pill">有效期内</span>' +
    '</div>' +
    dupBanner +
    '<div class="offline-stage-grid">' +
      '<div><span>镜像格式</span><b>' + esc(st.schema_version || meta.schema_version || "inferbench.mirror.v2") + '</b></div>' +
      '<div><span>来源集群</span><b>' + esc(st.source_cluster_id || meta.source_cluster_id || meta.bundle_label || (meta.source_meta && meta.source_meta.inferbench_version ? "InferBench " + meta.source_meta.inferbench_version : "—")) + '</b></div>' +
      '<div><span>实验 / 对照</span><b>' + esc(String(counts.experiments ?? st.experiment_count ?? 0)) + ' / ' + esc(String(counts.studies ?? 0)) + '</b></div>' +
      '<div><span>节点 / 服务 / 实例</span><b>' + esc(String(counts.nodes ?? 0)) + ' / ' + esc(String(counts.services ?? 0)) + ' / ' + esc(String(counts.instance_metrics ?? counts.instance_metric_rows ?? counts.instance_metrics_rows ?? counts.instances ?? 0)) + '</b></div>' +
    '</div>' +
    '<div class="offline-stage-footer">' +
      '<div class="offline-stage-controls">' +
        '<label><span>遇到同名记录</span><select id="offline-commit-policy"><option value="skip">跳过已存在记录（推荐）</option><option value="overwrite">覆盖已有记录</option><option value="error">遇到重复时中止导入</option></select></label>' +
      '</div>' +
      '<div class="offline-stage-actions">' +
        '<button class="btn btn--ghost" id="btn-offline-cancel-stage" type="button">取消并清理暂存</button>' +
        '<button class="btn btn--primary" id="btn-offline-commit-stage" type="button"' + (isDup ? ' disabled' : '') + '>' +
          '<svg class="ui-icon ui-icon--xs" aria-hidden="true"><use href="#ic-check"></use></svg><span>确认导入</span>' +
        '</button>' +
      '</div>' +
    '</div>';
  if (st.expires_at) {
    const updateTtl = () => {
      const el = $("offline-stage-ttl");
      if (!el) return;
      const rem = Math.max(0, Math.floor((Date.parse(st.expires_at) - Date.now()) / 1000));
      el.classList.toggle("is-expiring", rem > 0 && rem <= 60);
      el.classList.toggle("is-expired", rem <= 0);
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
        conflict_policy: ($("offline-commit-policy") && $("offline-commit-policy").value) || "skip"
      })
    });
    if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
    if (res && res.is_active && res.batch_id) syncHealthActiveMirrorBatch(res);
    syncImportStepper(3); offlineState.staged = null; renderStagedImportCard();
    if (statusEl) statusEl.textContent = "导入完成，批次：" + (res.batch_id || "—");
    showToast("镜像导入成功：" + (res.batch_id || ""), "ok");
    if (res.batch_id) Object.assign(offlineState.metrics, { batchId: res.batch_id, page: 1, expanded: {}, seriesCache: {} });
    if (typeof handleOfflineCommitSuccess === "function") await handleOfflineCommitSuccess(res);
    else { if (typeof refreshAll === "function") void refreshAll(); setOfflineBatchesDrawerOpen(false); setOfflineTab("history"); }
  } catch (err) {
    if (statusEl) statusEl.textContent = "提交失败：" + friendlyError(err);
    showToast("提交失败：" + friendlyError(err), "error");
    if (btn) btn.disabled = false;
  }
}
async function cancelStagedMirror() {
  const st = offlineState.staged; offlineState.staged = null; renderStagedImportCard();
  if (st && st.staged_token) { try { await fetchJson("/v1/mirrors/import/stage/" + encodeURIComponent(st.staged_token), { method: "DELETE" }); } catch (_err) {} }
}
async function loadOfflineHistory(preferredBatchId) {
  try {
    const activeHint = getActiveMirrorBatch();
    const hintId = preferredBatchId || (activeHint && activeHint.batch_id) || offlineState.metrics.batchId || "";
    if (hintId && hintId !== offlineState.metrics.batchId) Object.assign(offlineState.metrics, { batchId: hintId, page: 1, expanded: {}, seriesCache: {} });
    const fetchBatches = typeof fetchMirrorBatchesShared === "function" ? fetchMirrorBatchesShared() : fetchJson("/v1/mirrors/batches?limit=50");
    const [mirrorsResp, batchesResp] = await Promise.all([fetchJson("/v1/mirrors?kind=all&limit=50"), fetchBatches, hintId ? loadInstanceMetrics() : null]);
    offlineState.mirrors = (mirrorsResp && Array.isArray(mirrorsResp.items)) ? mirrorsResp.items : [];
    offlineState.batches = (batchesResp && Array.isArray(batchesResp.items)) ? batchesResp.items : [];
    offlineState.batchesLoaded = true;
    const liveAct = offlineState.batches.find((b) => b && b.is_active) || null;
    syncHealthActiveMirrorBatch(liveAct);
    renderMirrorBanner(); renderOfflineBatchesList();
    const targetBatch = preferredBatchId || (liveAct && liveAct.batch_id) || (offlineState.batches[0] && offlineState.batches[0].batch_id) || "";
    if (!targetBatch) {
      Object.assign(offlineState.metrics, { batchId: "", items: [], total: 0, loading: false, expanded: {}, seriesCache: {} });
      renderInstanceMetricsTable();
    } else if (targetBatch !== hintId) {
      Object.assign(offlineState.metrics, { batchId: targetBatch, page: 1, expanded: {}, seriesCache: {} });
      await loadInstanceMetrics();
    } else if (typeof renderMetricsCoverageBanner === "function") { renderMetricsCoverageBanner(); }
    syncOfflineDiagSlot();
  } catch (err) {
    const listEl = $("offline-batches-list");
    if (listEl) listEl.innerHTML = '<p class="empty-note">加载批次历史失败：' + esc(friendlyError(err)) + '</p>';
  }
}
async function loadInstanceMetrics() {
  const m = offlineState.metrics;
  if (!m.batchId) { m.items = []; m.total = 0; m.loading = false; renderInstanceMetricsTable(); return; }
  const reqSeq = (offlineState.metricsReqSeq = (offlineState.metricsReqSeq || 0) + 1);
  m.loading = true; renderInstanceMetricsTable();
  const qs = new URLSearchParams({ sort_by: m.sortBy, sort_dir: m.sortDir, page: String(m.page), page_size: String(m.pageSize) });
  if (m.q) qs.set("q", m.q);
  if (m.role) qs.set("role", m.role);
  try {
    const data = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(m.batchId) + "/metrics/instances?" + qs.toString());
    if (reqSeq !== offlineState.metricsReqSeq) return;
    m.loading = false; m.items = Array.isArray(data.items) ? data.items : [];
    m.total = Number(data.total || m.items.length || 0); renderInstanceMetricsTable(); syncOfflineDiagSlot();
  } catch (err) {
    if (reqSeq !== offlineState.metricsReqSeq) return;
    m.loading = false;
    const tbody = $("offline-instance-tbody");
    if (tbody) {
      if (tbody.classList && typeof tbody.classList.remove === "function") tbody.classList.remove("is-loading");
      tbody.innerHTML = '<tr><td colspan="8" class="empty-note">加载分实例指标失败：' + esc(friendlyError(err)) + '</td></tr>';
    }
  }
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
  const btnToggleBatches = $("btn-offline-toggle-batches");
  if (btnToggleBatches) {
    btnToggleBatches.addEventListener("click", () => {
      const drawer = $("offline-batches-drawer");
      setOfflineBatchesDrawerOpen(drawer ? drawer.hidden : false);
    });
  }
  const btnBarExport = $("btn-batch-export-selected");
  if (btnBarExport) {
    btnBarExport.addEventListener("click", () => navigateToOffline({ tab: "export", preset: "selected" }));
  }
  const btnBarClear = $("btn-batch-clear");
  if (btnBarClear) {
    btnBarClear.addEventListener("click", () => {
      if (state.selectedExperiments) state.selectedExperiments.clear();
      const tbody = ui.ledgerBody || ui.expsTbody || $("exps-tbody");
      if (tbody) tbody.querySelectorAll("input.ledger-row-check").forEach((b) => { b.checked = false; });
      syncLedgerSelectionUi();
    });
  }
  const ledgerTbody = ui.ledgerBody || ui.expsTbody || $("exps-tbody");
  if (ledgerTbody) {
    ledgerTbody.addEventListener("change", (ev) => {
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
      const tbody = ui.ledgerBody || ui.expsTbody || $("exps-tbody");
      if (!tbody || !state.selectedExperiments) return;
      tbody.querySelectorAll("input.ledger-row-check").forEach((b) => {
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
      const cnt = $("offline-study-picker-count");
      if (cnt) cnt.textContent = "已选 " + offlineState.selectedStudyIds.size + " / 共 " + offlineState.studies.length;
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
