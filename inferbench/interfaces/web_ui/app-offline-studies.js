"use strict";
// Isolated read-only offline A/B/N Study report tab + 1-click local export staging helper.

let _offStudyActiveId = "";
let _offStudiesViewSeq = 0;
let _offStudyLastDetail = null;

function _renderOfflineStudyDetailDom(detailEl, study, card, studyId) {
  if (!detailEl || !study) return;
  const r = typeof InferBenchStudyRender !== "undefined" ? InferBenchStudyRender : null;
  const c = typeof InferBenchStudyCharts !== "undefined" ? InferBenchStudyCharts : null;
  const cat = typeof InferBenchStageDisplay !== "undefined"
    ? InferBenchStageDisplay.getCatalog()
    : (typeof catalogCache !== "undefined" ? catalogCache : null);
  const meta = r ? r.studyStatusMeta(study.status) : { label: study.status || "—", tone: "draft" };
  const srcBadge = card && card.source === "snapshot" ? "记分卡快照" : "镜像本地回算";
  const l1 = r && r.renderStudyL1BannerHtml ? r.renderStudyL1BannerHtml(card, study, { readonlyMirror: true }) : "";
  const scApi = typeof InferBenchStudyScoring !== "undefined" ? InferBenchStudyScoring : null;
  const polBar = scApi && scApi.isV2Card && scApi.isV2Card(card) ? scApi.renderPolicyBarAndSandboxHtml(card, study, { readonlyMirror: true }) : "";
  const dual = c && c.renderStudyParetoSvgHtml ? c.renderStudyParetoSvgHtml(card) : "";
  const sc = r && r.renderStudyScorecardHtml ? r.renderStudyScorecardHtml(card, { atomCatalog: cat, readonlyMirror: true }) : "";
  const tracks = r && r.renderStudyTracksHtml ? r.renderStudyTracksHtml(study, [], false, { readonlyMirror: true, atomCatalog: cat }) : "";
  detailEl.innerHTML =
    '<div class="off-detail-head"><div class="off-detail-title"><h4>' + _offEsc(study.name || studyId) + '</h4>' +
    '<span class="status-pill" data-tone="' + _offEsc(meta.tone) + '">' + _offEsc(meta.label) + '</span>' +
    '<span class="off-status-pill off-status-pill--accent"><i class="off-status-dot"></i>离线只读 · ' + _offEsc(srcBadge) + '</span></div></div>' +
    l1 + polBar + dual + '<div style="margin-top:12px;">' + sc + '</div>' +
    '<div style="margin-top:14px;">' + tracks + '</div>';
}

async function loadOfflineStudiesView() {
  const seq = ++_offStudiesViewSeq;
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  if (seq !== _offStudiesViewSeq) return;
  const listEl = $("offline-studies-list");
  const detailEl = $("offline-study-detail");
  const wrapEl = listEl && listEl.closest ? listEl.closest(".off-two-col") : null;
  if (!sid) {
    if (listEl) listEl.innerHTML = '<div class="offline-empty-state"><span>请先在「导入镜像」上传或从本机最近导出暂存导入快照。</span></div>';
    if (detailEl) { detailEl.innerHTML = ""; detailEl.hidden = true; }
    if (wrapEl) wrapEl.classList.add("is-empty-single");
    return;
  }
  try {
    const resp = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/studies");
    if (seq !== _offStudiesViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const studies = Array.isArray(resp.studies) ? resp.studies : [];
    const r = typeof InferBenchStudyRender !== "undefined" ? InferBenchStudyRender : null;
    if (!studies.length) {
      if (listEl) listEl.innerHTML = '<div class="offline-empty-state">当前离线镜像批次不包含 A/B/N 对照实验记录。</div>';
      if (detailEl) { detailEl.innerHTML = ""; detailEl.hidden = true; }
      if (wrapEl) wrapEl.classList.add("is-empty-single");
      return;
    }
    if (detailEl) detailEl.hidden = false;
    if (wrapEl) wrapEl.classList.remove("is-empty-single");
    if (!_offStudyActiveId || !studies.some((s) => s.study_id === _offStudyActiveId)) {
      _offStudyActiveId = String(studies[0].study_id);
    }
    if (listEl) {
      listEl.innerHTML = studies.map((item) => {
        const meta = r ? r.studyStatusMeta(item.status) : { label: item.status || "—", tone: "draft" };
        const sel = item.study_id === _offStudyActiveId ? " is-selected" : "";
        return '<button type="button" class="study-list-item' + sel + '" data-off-study-id="' + _offEsc(item.study_id) + '">' +
          '<div class="study-list-item-top"><span class="study-list-item-name">' + _offEsc(item.name || item.study_id) + '</span>' +
          '<span class="status-pill" data-tone="' + _offEsc(meta.tone) + '">' + _offEsc(meta.label) + '</span></div>' +
          '<div class="study-list-item-meta"><span translate="no">' + _offEsc(item.study_id) + '</span><span>' +
          _offEsc(item.has_scorecard ? "含记分卡快照" : "实时回算") + '</span></div></button>';
      }).join("");
    }
    await loadOfflineStudyDetail(sid, _offStudyActiveId);
  } catch (err) {
    if (seq !== _offStudiesViewSeq) return;
    if (detailEl) detailEl.innerHTML = '<div class="offline-preview-error">加载离线对照报告失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadOfflineStudyDetail(batchId, studyId) {
  const detailEl = $("offline-study-detail");
  if (!detailEl || !batchId || !studyId) return;
  try {
    const [bundleRaw, card] = await Promise.all([
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId) + "/studies/" + encodeURIComponent(studyId)),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(batchId) + "/studies/" + encodeURIComponent(studyId) + "/scorecard"),
    ]);
    const study = typeof normalizeStudyBundle === "function" ? normalizeStudyBundle(bundleRaw) : (bundleRaw.study || bundleRaw);
    _offStudyLastDetail = { batchId, studyId, study, card };
    _renderOfflineStudyDetailDom(detailEl, study, card, studyId);
  } catch (err) {
    detailEl.innerHTML = '<div class="offline-preview-error">加载离线对照详情失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadRecentLocalExportsForStage() {
  const box = $("offline-recent-exports");
  if (!box) return;
  if (typeof getToken === "function" && !getToken()) return;
  try {
    const res = await fetchJson("/v1/mirrors?kind=export&limit=10");
    const items = (Array.isArray(res.exports) ? res.exports : (Array.isArray(res.items) ? res.items : []))
      .filter((x) => String(x.status || "") === "completed");
    if (!items.length) {
      const goBtn = (typeof isOfflineRuntime === "function" && isOfflineRuntime()) ? "" : ' <button type="button" class="btn btn--secondary btn--small" data-goto-export="1">前往导出镜像</button>';
      box.innerHTML = '<div class="off-recent-empty"><span class="study-muted">暂无可一键暂存的本机导出包。</span>' + goBtn + '</div>';
      return;
    }
    box.innerHTML = items.slice(0, 6).map((ex) => {
      const eid = String(ex.export_id || "");
      const lbl = ex.bundle_label || ex.filename || eid;
      const rawTs = ex.updated_at || ex.started_at || "";
      const tsTxt = rawTs ? (typeof formatDateTime === "function" ? formatDateTime(rawTs) : String(rawTs).replace("T", " ").slice(0, 16)) : "";
      const sCnt = Number((ex.counts && ex.counts.studies) || ex.study_count || 0);
      const sz = typeof formatMirrorBytes === "function" ? formatMirrorBytes(ex.archive_bytes || ex.size_bytes) : "";
      const meta = [eid, sz, tsTxt, sCnt > 0 ? ("含 " + sCnt + " 个对照实验") : ""].filter(Boolean).join(" · ");
      return '<div class="offline-batch-row"><div class="offline-batch-main"><strong>' + _offEsc(lbl) + '</strong>' +
        '<span><code translate="no">' + _offEsc(meta) + '</code></span></div>' +
        '<button type="button" class="btn btn--secondary btn--small" data-stage-export-id="' + _offEsc(eid) + '">一键暂存</button></div>';
    }).join("");
  } catch (_) {
    box.innerHTML = "";
  }
}

async function stageMirrorFromExportId(exportId) {
  const eid = String(exportId || "").trim();
  if (!eid) return;
  const errEl = $("offline-import-error");
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  try {
    const res = await fetchJson("/v1/mirrors/import/stage?export_id=" + encodeURIComponent(eid), { method: "POST" });
    if (typeof offlineState !== "undefined") {
      offlineState.staged = res;
      if (typeof renderStagedImportCard === "function") renderStagedImportCard();
    }
    if (typeof showToast === "function") showToast("已从本机导出包暂存：" + eid, "ok");
  } catch (err) {
    if (errEl) { errEl.hidden = false; errEl.textContent = "一键暂存失败：" + (err.message || err); }
  }
}

function wireOfflineStudiesUi() {
  const view = $("view-offline");
  if (!view || view.dataset.offlineStudiesWired) return;
  view.dataset.offlineStudiesWired = "1";
  view.addEventListener("click", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const item = el.closest("[data-off-study-id]");
    if (item) {
      _offStudyActiveId = item.getAttribute("data-off-study-id") || "";
      view.querySelectorAll("[data-off-study-id]").forEach((b) => b.classList.toggle("is-selected", b === item));
      void loadOfflineStudyDetail(state.offline.activeSnapshotId, _offStudyActiveId);
      return;
    }
    const tog = el.closest("[data-toggle-detail]");
    if (tog) { const row = $(tog.dataset.toggleDetail); if (row) row.hidden = !row.hidden; return; }
    const stageBtn = el.closest("[data-stage-export-id]");
    if (stageBtn) { void stageMirrorFromExportId(stageBtn.getAttribute("data-stage-export-id")); return; }
    const quickBtn = el.closest("[data-quick-stage-import]");
    if (quickBtn) {
      const qid = quickBtn.getAttribute("data-quick-stage-import") || "";
      if (typeof setOfflineTab === "function") setOfflineTab("import");
      if (qid) void stageMirrorFromExportId(qid);
      return;
    }
    if (el.closest("[data-goto-export]")) { if (typeof setOfflineTab === "function") setOfflineTab("export"); return; }
    if (el.closest('[data-offline-tab="import"]')) { void loadRecentLocalExportsForStage(); }
  });
  const refreshBtn = $("btn-refresh");
  if (refreshBtn && !refreshBtn.dataset.offExportsRefreshWired) {
    refreshBtn.dataset.offExportsRefreshWired = "1";
    refreshBtn.addEventListener("click", () => { void loadRecentLocalExportsForStage(); });
  }
  if (typeof InferBenchStageDisplay !== "undefined") {
    InferBenchStageDisplay.onCatalogReady(() => {
      const detailEl = $("offline-study-detail");
      if (_offStudyLastDetail && detailEl && _offStudyLastDetail.batchId === (state.offline && state.offline.activeSnapshotId)) {
        _renderOfflineStudyDetailDom(detailEl, _offStudyLastDetail.study, _offStudyLastDetail.card, _offStudyLastDetail.studyId);
      }
    });
  }
  if (typeof getToken === "function" && getToken()) void loadRecentLocalExportsForStage();
}

async function handleOfflineCommitSuccess(res) {
  if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
  const committedId = res && res.batch_id ? String(res.batch_id) : "";
  if (committedId && !res.is_active) {
    try {
      const act = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(committedId) + "/activate", { method: "POST" });
      if (typeof invalidateMirrorBatchesCache === "function") invalidateMirrorBatchesCache();
      if (typeof syncHealthActiveMirrorBatch === "function" && act && act.batch_id) syncHealthActiveMirrorBatch(act);
      if (state.offline) { state.offline.activeSnapshotId = committedId; state.offline.cache = {}; }
    } catch (_) {}
  } else if (committedId && res.is_active) {
    if (typeof syncHealthActiveMirrorBatch === "function") syncHealthActiveMirrorBatch(res);
    if (state.offline) { state.offline.activeSnapshotId = committedId; state.offline.cache = {}; }
  }
  if (typeof refreshAll === "function") void refreshAll();
  if (typeof setOfflineBatchesDrawerOpen === "function") setOfflineBatchesDrawerOpen(false);
  if (typeof setOfflineTab === "function") setOfflineTab("history");
  const hasStudies = Boolean(
    (res && res.counts && Number(res.counts.studies) > 0) ||
    (res && Array.isArray(res.domains) && res.domains.includes("studies"))
  );
  if (hasStudies && typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab("studies");
}

function renderOfflineExportDone(statusEl, rec, exportId) {
  const eid = String(exportId || (rec && rec.export_id) || "");
  const name = (rec && rec.filename) || eid;
  const sz = (rec && rec.size_bytes && typeof formatMirrorBytes === "function") ? (" (" + formatMirrorBytes(rec.size_bytes) + ")") : "";
  if (statusEl) {
    statusEl.innerHTML = '<span class="offline-export-done"><span>导出完成：<strong>' + _offEsc(name + sz) + '</strong></span>' +
      (eid ? (' <button type="button" class="btn btn--primary btn--small" data-quick-stage-import="' + _offEsc(eid) + '">直接暂存并导入分析</button>') : '') + '</span>';
  }
  if (typeof loadOfflineHistory === "function") void loadOfflineHistory();
  if (typeof getToken === "function" && getToken()) void loadRecentLocalExportsForStage();
}

if (typeof window !== "undefined") {
  Object.assign(window, { loadOfflineStudiesView, loadOfflineStudyDetail, loadRecentLocalExportsForStage, stageMirrorFromExportId, wireOfflineStudiesUi, handleOfflineCommitSuccess, renderOfflineExportDone });
}
