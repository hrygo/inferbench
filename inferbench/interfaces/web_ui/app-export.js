"use strict";
// Flexible batch snapshot export modal and ledger multi-select bar.

const BATCH_EXP_RENDER_LIMIT = 120;
const BATCH_STUDIES_TTL_MS = 30000;
const BATCH_TABS = ["filter", "selected", "studies"];

const batchExportState = {
  tab: "filter",
  expIds: new Set(),
  studyIds: new Set(),
  studies: [],
  studiesFetchedAt: 0,
  studiesLoading: false,
  expQuery: "",
  studyQuery: "",
  timePreset: "7",
  sinceLocal: "",
  untilLocal: "",
  origin: "all",
  statuses: new Set(),
  nodeIds: new Set(),
  includeStudyArms: true,
  includeCompat: true,
  previewSeq: 0,
  previewTimer: 0,
  previewAbort: null,
  searchTimer: 0,
  lastValid: false,
  openerEl: null
};

function ensureSelectedExpSet() {
  if (!(state.selectedExpIds instanceof Set)) state.selectedExpIds = new Set();
  return state.selectedExpIds;
}

function formatLocalDatetimeInput(dateObj) {
  const pad = (n) => String(n).padStart(2, "0");
  return dateObj.getFullYear() + "-" + pad(dateObj.getMonth() + 1) + "-" + pad(dateObj.getDate()) +
    "T" + pad(dateObj.getHours()) + ":" + pad(dateObj.getMinutes());
}

function syncLedgerSelectionUi() {
  const selected = ensureSelectedExpSet();
  const validIds = new Set((state.experiments || []).map((e) => String(e.experiment_id || "")));
  Array.from(selected).forEach((id) => { if (!validIds.has(id)) selected.delete(id); });

  const tbody = ui.expsTbody || $("exps-tbody");
  let visibleChecked = 0;
  let visibleTotal = 0;
  if (tbody && typeof tbody.querySelectorAll === "function") {
    const boxes = Array.from(tbody.querySelectorAll("input.ledger-select-cb[data-select-exp]"));
    visibleTotal = boxes.length;
    visibleChecked = boxes.filter((b) => {
      const id = b.getAttribute("data-select-exp") || "";
      const isSel = selected.has(id);
      if (b.checked !== isSel) b.checked = isSel;
      return isSel;
    }).length;
  }

  const bar = $("runs-batch-bar");
  const countEl = $("runs-batch-count");
  const hiddenCount = Math.max(0, selected.size - visibleChecked);
  if (countEl) {
    countEl.textContent = hiddenCount > 0
      ? (selected.size + "（其中 " + hiddenCount + " 个被当前筛选隐藏）")
      : String(selected.size);
  }
  if (bar) bar.hidden = selected.size === 0;

  const selectAll = $("exp-select-all");
  if (selectAll) {
    selectAll.checked = visibleTotal > 0 && visibleChecked === visibleTotal;
    selectAll.indeterminate = visibleChecked > 0 && visibleChecked < visibleTotal;
  }
}

function buildBatchExportPayload() {
  const payload = { include_handback_compat: Boolean(batchExportState.includeCompat) };
  const tab = batchExportState.tab;
  if (tab === "selected") {
    const ids = Array.from(batchExportState.expIds);
    if (!ids.length) return { error: "请至少勾选 1 个实验。" };
    payload.experiment_ids = ids;
    return { payload, label: "重点 / 勾选实验（" + ids.length + " 项）" };
  }
  if (tab === "studies") {
    const sids = Array.from(batchExportState.studyIds);
    if (!sids.length) return { error: "请至少选择 1 个 A/B/N 对照实验。" };
    payload.study_ids = sids;
    return { payload, label: "A/B/N 对照实验（" + sids.length + " 项）" };
  }
  // Combined time range + multi-dimensional filters ("filter" tab)
  const desc = [];
  if (batchExportState.timePreset === "custom") {
    const sinceVal = batchExportState.sinceLocal ? new Date(batchExportState.sinceLocal) : null;
    const untilVal = batchExportState.untilLocal ? new Date(batchExportState.untilLocal) : null;
    if (!sinceVal && !untilVal) return { error: "请设置自定义开始时间或结束时间。" };
    if (sinceVal && Number.isNaN(sinceVal.getTime())) return { error: "开始时间格式无效。" };
    if (untilVal && Number.isNaN(untilVal.getTime())) return { error: "结束时间格式无效。" };
    if (sinceVal && untilVal && sinceVal.getTime() > untilVal.getTime()) return { error: "开始时间不能晚于结束时间。" };
    if (sinceVal) payload.since = sinceVal.toISOString();
    if (untilVal) payload.until = untilVal.toISOString();
    desc.push("自定义时间");
  } else if (batchExportState.timePreset !== "all") {
    const days = Number(batchExportState.timePreset) || 7;
    payload.recent_days = days;
    desc.push(days === 1 ? "最近 24 小时" : ("最近 " + days + " 天"));
  } else {
    desc.push("全部时间");
  }
  if (batchExportState.origin && batchExportState.origin !== "all") {
    payload.origin = batchExportState.origin;
    desc.push(batchExportState.origin === "local" ? "仅本机" : "仅外部导入");
  }
  const sts = Array.from(batchExportState.statuses);
  if (sts.length) { payload.statuses = sts; desc.push("状态 " + sts.join("/")); }
  const nids = Array.from(batchExportState.nodeIds);
  if (nids.length) { payload.node_ids = nids; desc.push("节点 " + nids.length + " 个"); }
  if (!batchExportState.includeStudyArms) {
    payload.include_study_arms = false;
    desc.push("排除对照臂");
  }
  return { payload, label: desc.join(" · ") };
}

function renderBatchExpChecklist() {
  const listEl = $("batch-exp-list");
  if (!listEl) return;
  const q = batchExportState.expQuery.trim().toLowerCase();
  const exps = (state.experiments || []).filter((e) => {
    if (!q) return true;
    const hay = [e.name, e.experiment_id, e.status, e.origin, (e.target_nodes || []).join(",")].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if (!exps.length) {
    listEl.innerHTML = '<p class="batch-export-empty">没有符合条件的实验。</p>';
    return;
  }
  const shown = exps.slice(0, BATCH_EXP_RENDER_LIMIT);
  const truncNote = exps.length > shown.length
    ? ('<p class="batch-export-empty">当前仅展示前 ' + shown.length + ' / 共 ' + exps.length + ' 个实验，请使用上方搜索缩小范围。</p>')
    : "";
  listEl.innerHTML = shown.map((exp) => {
    const id = String(exp.experiment_id || "");
    const checked = batchExportState.expIds.has(id) ? " checked" : "";
    const originTag = typeof originBadgeHtml === "function" ? originBadgeHtml(exp) : "";
    const draftHint = String(exp.status || "").toUpperCase() === "DRAFT" ? " · 草稿无运行记录" : "";
    return '<label class="batch-check-item">' +
      '<input type="checkbox" data-batch-exp="' + esc(id) + '"' + checked + ' />' +
      '<span class="batch-check-main">' +
        '<span class="batch-check-title">' + esc(exp.name || id) + originTag + '</span>' +
        '<span class="batch-check-meta"><code>' + esc(id) + '</code> · ' + esc(exp.status || "") + draftHint + ' · ' + esc(formatDateTime(exp.created_at)) + '</span>' +
      '</span>' +
    '</label>';
  }).join("") + truncNote;
}

function renderBatchStudyChecklist() {
  const listEl = $("batch-study-list");
  if (!listEl) return;
  if (batchExportState.studiesLoading) {
    listEl.innerHTML = '<p class="batch-export-empty">正在加载 A/B/N 对照实验…</p>';
    return;
  }
  const q = batchExportState.studyQuery.trim().toLowerCase();
  const filtered = batchExportState.studies.filter((st) => {
    if (!q) return true;
    return [st.name, st.study_id, st.status].join(" ").toLowerCase().includes(q);
  });
  if (!filtered.length) {
    listEl.innerHTML = '<p class="batch-export-empty">' + (batchExportState.studies.length ? "没有匹配的对照实验。" : "当前暂无 A/B/N 对照实验。") + '</p>';
    return;
  }
  listEl.innerHTML = filtered.map((st) => {
    const sid = String(st.study_id || "");
    const statusUp = String(st.status || "DRAFT").toUpperCase();
    const isDraft = statusUp === "DRAFT";
    const checked = batchExportState.studyIds.has(sid) ? " checked" : "";
    const armCount = Array.isArray(st.arms) ? st.arms.length : (st.arm_count || 0);
    return '<label class="batch-check-item">' +
      '<input type="checkbox" data-batch-study="' + esc(sid) + '"' + checked + ' />' +
      '<span class="batch-check-main">' +
        '<span class="batch-check-title">' + esc(st.name || sid) + '</span>' +
        '<span class="batch-check-meta"><code>' + esc(sid) + '</code> · ' + esc(statusUp) + (armCount ? (' · ' + armCount + ' 个对照臂') : "") + (isDraft ? " · 草稿尚无运行记录" : "") + '</span>' +
      '</span>' +
    '</label>';
  }).join("");
}

function renderBatchFilterNodes() {
  const wrap = $("batch-filter-nodes");
  if (!wrap) return;
  const nodes = state.nodes || [];
  if (!nodes.length) {
    wrap.innerHTML = '<span class="batch-export-empty">暂无已注册计算节点</span>';
    return;
  }
  wrap.innerHTML = nodes.map((n) => {
    const nid = String(n.node_id || "");
    const checked = batchExportState.nodeIds.has(nid) ? " checked" : "";
    return '<label class="batch-chip-check">' +
      '<input type="checkbox" data-batch-node="' + esc(nid) + '"' + checked + ' />' +
      '<span>' + esc(n.hostname || nid) + '</span>' +
    '</label>';
  }).join("");
}

async function loadBatchStudiesIfNeeded() {
  const fresh = batchExportState.studiesFetchedAt > 0 && (Date.now() - batchExportState.studiesFetchedAt) < BATCH_STUDIES_TTL_MS;
  if (fresh || batchExportState.studiesLoading) {
    renderBatchStudyChecklist();
    return;
  }
  batchExportState.studiesLoading = true;
  renderBatchStudyChecklist();
  try {
    const res = await fetchJson("/v1/studies");
    batchExportState.studies = Array.isArray(res) ? res : (Array.isArray(res && res.studies) ? res.studies : []);
    batchExportState.studiesFetchedAt = Date.now();
  } catch (err) {
    batchExportState.studies = [];
    const listEl = $("batch-study-list");
    if (listEl) listEl.innerHTML = '<p class="batch-export-empty">加载对照实验失败：' + esc(friendlyError(err)) + '</p>';
  } finally {
    batchExportState.studiesLoading = false;
    if (batchExportState.studiesFetchedAt > 0) renderBatchStudyChecklist();
  }
}

function scheduleBatchExportPreview() {
  if (batchExportState.previewTimer) window.clearTimeout(batchExportState.previewTimer);
  batchExportState.previewTimer = window.setTimeout(() => { void runBatchExportPreview(); }, 180);
}

async function runBatchExportPreview() {
  const previewEl = $("batch-export-preview");
  const submitBtn = $("btn-batch-export-submit");
  if (!previewEl || !submitBtn) return;

  if (batchExportState.previewAbort) {
    try { batchExportState.previewAbort.abort(); } catch (_e) { /* ignore */ }
    batchExportState.previewAbort = null;
  }

  const built = buildBatchExportPayload();
  if (built.error) {
    batchExportState.lastValid = false;
    submitBtn.disabled = true;
    previewEl.className = "batch-export-preview is-warn";
    previewEl.innerHTML = '<span>' + esc(built.error) + '</span>';
    return;
  }

  const seq = ++batchExportState.previewSeq;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  batchExportState.previewAbort = controller;
  previewEl.className = "batch-export-preview";
  previewEl.innerHTML = '<span>正在按「' + esc(built.label || "") + '」统计匹配实验…</span>';
  submitBtn.disabled = true;

  try {
    const opts = {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(Object.assign({}, built.payload, { dry_run: true }))
    };
    if (controller) opts.signal = controller.signal;
    const res = await fetchJson("/v1/exports", opts);
    if (seq !== batchExportState.previewSeq) return;
    const expCount = Number(res && res.experiment_count || 0);
    const runCount = Number(res && res.run_count || 0);
    const unrunCount = Number(res && res.unrun_candidate_count || 0);
    batchExportState.lastValid = expCount > 0;
    submitBtn.disabled = !batchExportState.lastValid;

    if (expCount === 0) {
      previewEl.className = "batch-export-preview is-warn";
      const reason = unrunCount > 0
        ? ('所选 ' + unrunCount + ' 个实验均尚无运行记录（如草稿状态），无法导出快照。')
        : '当前策略与时间范围内暂无运行记录（按运行开始时间筛选），请放宽条件后重试。';
      previewEl.innerHTML = '<strong>匹配 0 个可导出实验</strong><span>' + esc(reason) + '</span>';
      return;
    }
    const sample = Array.isArray(res && res.experiments) ? res.experiments.slice(0, 6) : [];
    const pills = sample.map((e) => '<span class="batch-preview-pill">' + esc(e.name || e.experiment_id) + '</span>').join("");
    const more = expCount > sample.length ? ('<span class="batch-preview-more">+' + (expCount - sample.length) + ' 项</span>') : "";
    const skipHint = unrunCount > 0 ? ('<span class="batch-preview-more">（已忽略 ' + unrunCount + ' 个无运行记录实验）</span>') : "";
    previewEl.className = "batch-export-preview is-ok";
    previewEl.innerHTML =
      '<div class="batch-preview-head"><strong>[' + esc(built.label || "") + '] 将导出 ' + expCount + ' 个实验 · ' + runCount + ' 条运行记录</strong></div>' +
      (pills ? '<div class="batch-preview-pills">' + pills + more + skipHint + '</div>' : "");
  } catch (err) {
    if (err && err.name === "AbortError") return;
    if (seq !== batchExportState.previewSeq) return;
    batchExportState.lastValid = false;
    submitBtn.disabled = true;
    previewEl.className = "batch-export-preview is-error";
    previewEl.innerHTML = '<span>预览失败：' + esc(friendlyError(err)) + '</span>';
  }
}

function setBatchExportTab(tab, focusTab) {
  const safeTab = BATCH_TABS.includes(tab) ? tab : "filter";
  batchExportState.tab = safeTab;
  const dlg = $("batch-export-dialog");
  if (!dlg) return;
  dlg.querySelectorAll("[data-batch-tab]").forEach((btn) => {
    const active = btn.getAttribute("data-batch-tab") === safeTab;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
    btn.setAttribute("tabindex", active ? "0" : "-1");
    if (active && focusTab) btn.focus();
  });
  dlg.querySelectorAll("[data-batch-pane]").forEach((pane) => {
    pane.hidden = pane.getAttribute("data-batch-pane") !== safeTab;
  });
  if (safeTab === "studies") void loadBatchStudiesIfNeeded();
  if (safeTab === "selected") renderBatchExpChecklist();
  if (safeTab === "filter") renderBatchFilterNodes();
  scheduleBatchExportPreview();
}

function closeBatchExportDialog() {
  const dlg = $("batch-export-dialog");
  if (!dlg) return;
  if (batchExportState.previewAbort) {
    try { batchExportState.previewAbort.abort(); } catch (_e) { /* ignore */ }
    batchExportState.previewAbort = null;
  }
  void closeDialogSmooth(dlg);
  if (batchExportState.openerEl && batchExportState.openerEl.isConnected && typeof batchExportState.openerEl.focus === "function") {
    batchExportState.openerEl.focus();
  }
}

function openBatchExportDialog(initialTab) {
  const dlg = $("batch-export-dialog");
  if (!dlg) { void handleExport(null, ui.exportStatus, ui.btnExportAll); return; }

  batchExportState.openerEl = document.activeElement instanceof HTMLElement ? document.activeElement : ui.btnExportAll;
  const selected = ensureSelectedExpSet();
  batchExportState.expIds = new Set(selected);
  const tab = initialTab || (selected.size > 0 ? "selected" : "filter");

  const tzHint = $("batch-tz-hint");
  if (tzHint) {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "本地时区";
    tzHint.textContent = "按 " + tz + " 录入，提交时自动转换为 UTC。";
  }
  const customRow = $("batch-time-custom");
  if (customRow) customRow.hidden = batchExportState.timePreset !== "custom";
  const compatCb = $("batch-opt-compat");
  if (compatCb) compatCb.checked = batchExportState.includeCompat;
  const armsCb = $("batch-filter-arms");
  if (armsCb) armsCb.checked = batchExportState.includeStudyArms;
  const originSel = $("batch-filter-origin");
  if (originSel) originSel.value = batchExportState.origin;

  setBatchExportTab(tab, false);
  if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
}

function wireBatchExportEvents() {
  const tbody = ui.expsTbody || $("exps-tbody");
  if (tbody) {
    tbody.addEventListener("change", (ev) => {
      const cb = ev.target instanceof Element ? ev.target.closest("input.ledger-select-cb[data-select-exp]") : null;
      if (!cb) return;
      const id = cb.getAttribute("data-select-exp") || "";
      const selected = ensureSelectedExpSet();
      if (cb.checked) selected.add(id); else selected.delete(id);
      syncLedgerSelectionUi();
    });
  }

  const selectAll = $("exp-select-all");
  if (selectAll && tbody) {
    selectAll.addEventListener("change", () => {
      const selected = ensureSelectedExpSet();
      tbody.querySelectorAll("input.ledger-select-cb[data-select-exp]").forEach((b) => {
        const id = b.getAttribute("data-select-exp") || "";
        if (!id) return;
        if (selectAll.checked) selected.add(id); else selected.delete(id);
      });
      syncLedgerSelectionUi();
    });
  }

  const btnBarExport = $("btn-batch-export-selected");
  if (btnBarExport) {
    btnBarExport.addEventListener("click", () => {
      const ids = Array.from(ensureSelectedExpSet());
      if (!ids.length) return;
      void handleExport(ids, ui.exportStatus, btnBarExport);
    });
  }
  const btnBarModal = $("btn-batch-export-modal");
  if (btnBarModal) btnBarModal.addEventListener("click", () => { openBatchExportDialog("selected"); });

  const btnBarClear = $("btn-batch-clear");
  if (btnBarClear) {
    btnBarClear.addEventListener("click", () => {
      ensureSelectedExpSet().clear();
      syncLedgerSelectionUi();
    });
  }

  const dlg = $("batch-export-dialog");
  if (!dlg) return;

  const closeBtn = $("btn-close-batch-export");
  if (closeBtn) closeBtn.addEventListener("click", closeBatchExportDialog);
  const cancelBtn = $("btn-cancel-batch-export");
  if (cancelBtn) cancelBtn.addEventListener("click", closeBatchExportDialog);

  dlg.addEventListener("click", (ev) => {
    if (ev.target === dlg) { closeBatchExportDialog(); return; }
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    const tabBtn = el.closest("[data-batch-tab]");
    if (tabBtn) { setBatchExportTab(tabBtn.getAttribute("data-batch-tab") || "filter", false); return; }

    const presetBtn = el.closest("[data-time-preset]");
    if (presetBtn) {
      const val = presetBtn.getAttribute("data-time-preset") || "7";
      batchExportState.timePreset = val;
      dlg.querySelectorAll("[data-time-preset]").forEach((b) => {
        const active = b.getAttribute("data-time-preset") === val;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-pressed", active ? "true" : "false");
      });
      const customRow = $("batch-time-custom");
      if (customRow) customRow.hidden = val !== "custom";
      scheduleBatchExportPreview();
      return;
    }

    if (el.closest("#btn-batch-fill-7d")) {
      const now = new Date();
      const weekAgo = new Date(now.getTime() - 7 * 24 * 3600 * 1000);
      batchExportState.sinceLocal = formatLocalDatetimeInput(weekAgo);
      batchExportState.untilLocal = formatLocalDatetimeInput(now);
      const sEl = $("batch-time-since"), uEl = $("batch-time-until");
      if (sEl) sEl.value = batchExportState.sinceLocal;
      if (uEl) uEl.value = batchExportState.untilLocal;
      scheduleBatchExportPreview();
      return;
    }

    const quick = el.closest("[data-batch-exp-quick]");
    if (quick) {
      const mode = quick.getAttribute("data-batch-exp-quick");
      if (mode === "ledger") batchExportState.expIds = new Set(ensureSelectedExpSet());
      else if (mode === "completed") {
        batchExportState.expIds = new Set((state.experiments || [])
          .filter((e) => String(e.status || "").toUpperCase() === "COMPLETED")
          .map((e) => String(e.experiment_id || "")));
      } else if (mode === "clear") batchExportState.expIds.clear();
      renderBatchExpChecklist();
      scheduleBatchExportPreview();
    }
  });

  dlg.addEventListener("keydown", (ev) => {
    const tabBtn = ev.target instanceof Element ? ev.target.closest("[data-batch-tab]") : null;
    if (!tabBtn) return;
    const idx = BATCH_TABS.indexOf(tabBtn.getAttribute("data-batch-tab") || "");
    if (idx < 0) return;
    let nextIdx = -1;
    if (ev.key === "ArrowRight") nextIdx = (idx + 1) % BATCH_TABS.length;
    else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + BATCH_TABS.length) % BATCH_TABS.length;
    else if (ev.key === "Home") nextIdx = 0;
    else if (ev.key === "End") nextIdx = BATCH_TABS.length - 1;
    if (nextIdx >= 0) {
      ev.preventDefault();
      setBatchExportTab(BATCH_TABS[nextIdx], true);
    }
  });

  const expSearch = $("batch-exp-search");
  if (expSearch) {
    expSearch.addEventListener("input", () => {
      batchExportState.expQuery = expSearch.value || "";
      if (batchExportState.searchTimer) window.clearTimeout(batchExportState.searchTimer);
      batchExportState.searchTimer = window.setTimeout(renderBatchExpChecklist, 150);
    });
  }
  const studySearch = $("batch-study-search");
  if (studySearch) {
    studySearch.addEventListener("input", () => {
      batchExportState.studyQuery = studySearch.value || "";
      if (batchExportState.searchTimer) window.clearTimeout(batchExportState.searchTimer);
      batchExportState.searchTimer = window.setTimeout(renderBatchStudyChecklist, 150);
    });
  }

  dlg.addEventListener("change", (ev) => {
    const el = ev.target instanceof Element ? ev.target : null;
    if (!el) return;
    if (el.matches("[data-batch-exp]")) {
      const id = el.getAttribute("data-batch-exp") || "";
      if (el.checked) batchExportState.expIds.add(id); else batchExportState.expIds.delete(id);
      scheduleBatchExportPreview();
    } else if (el.matches("[data-batch-study]")) {
      const sid = el.getAttribute("data-batch-study") || "";
      if (el.checked) batchExportState.studyIds.add(sid); else batchExportState.studyIds.delete(sid);
      scheduleBatchExportPreview();
    } else if (el.matches("[data-batch-status]")) {
      const st = el.getAttribute("data-batch-status") || "";
      if (el.checked) batchExportState.statuses.add(st); else batchExportState.statuses.delete(st);
      scheduleBatchExportPreview();
    } else if (el.matches("[data-batch-node]")) {
      const nid = el.getAttribute("data-batch-node") || "";
      if (el.checked) batchExportState.nodeIds.add(nid); else batchExportState.nodeIds.delete(nid);
      scheduleBatchExportPreview();
    } else if (el.id === "batch-time-since") {
      batchExportState.sinceLocal = el.value || "";
      scheduleBatchExportPreview();
    } else if (el.id === "batch-time-until") {
      batchExportState.untilLocal = el.value || "";
      scheduleBatchExportPreview();
    } else if (el.id === "batch-filter-origin") {
      batchExportState.origin = el.value || "all";
      scheduleBatchExportPreview();
    } else if (el.id === "batch-filter-arms") {
      batchExportState.includeStudyArms = Boolean(el.checked);
      scheduleBatchExportPreview();
    } else if (el.id === "batch-opt-compat") {
      batchExportState.includeCompat = Boolean(el.checked);
    }
  });

  const submitBtn = $("btn-batch-export-submit");
  if (submitBtn) {
    submitBtn.addEventListener("click", async () => {
      const built = buildBatchExportPayload();
      if (built.error) { showToast(built.error, "error"); return; }
      const res = await handleExport(built.payload, ui.exportStatus, submitBtn);
      if (res && res.export_id) closeBatchExportDialog();
    });
  }
}
