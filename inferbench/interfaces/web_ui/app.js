"use strict";
// Application bootstrap, SSE lifecycle and global keyboard shortcuts. Loaded last.

let sseGeneration = 0;
let sseRetryTimer = 0;
let sseLastSeq = 0;
let sseReconnectPending = false;

async function connectSSE() {
  sseGeneration += 1;
  const gen = sseGeneration;
  if (sseRetryTimer) {
    window.clearTimeout(sseRetryTimer);
    sseRetryTimer = 0;
  }
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  if (!getToken()) {
    setSseStatus("idle");
    return;
  }
  setSseStatus("connecting");
  let ticket = "";
  try {
    const resp = await fetchJson("/v1/events/ticket", {
      method: "POST",
      headers: { "X-Actor": "human" }
    });
    ticket = resp && resp.ticket ? String(resp.ticket) : "";
  } catch (err) {
    if (gen === sseGeneration && err && err.status === 401) {
      setSseStatus("idle");
      return;
    }
  }
  if (gen !== sseGeneration) return;
  if (!getToken()) {
    setSseStatus("idle");
    return;
  }
  if (!ticket) {
    setSseStatus("reconnecting");
    sseRetryTimer = window.setTimeout(() => {
      if (gen === sseGeneration) void connectSSE();
    }, 5000);
    return;
  }
  try {
    const resume = sseLastSeq > 0 ? "&after_seq=" + encodeURIComponent(String(sseLastSeq)) : "";
    eventSource = new EventSource("/v1/events?ticket=" + encodeURIComponent(ticket) + "&limit=100" + resume);
  } catch (err) {
    setSseStatus("reconnecting");
    return;
  }
  const current = eventSource;
  current.onopen = function () {
    if (eventSource !== current) return;
    setSseStatus("open");
    if (sseReconnectPending) {
      sseReconnectPending = false;
      scheduleRefresh(50);
    }
  };
  current.onmessage = function (ev) {
    if (eventSource !== current) return;
    const parsed = pushActivityEvent(ev.data);
    const seq = parsed && parsed.seq !== undefined ? Number(parsed.seq) : 0;
    if (Number.isFinite(seq) && seq > sseLastSeq) sseLastSeq = seq;
    if (typeof handleStudyEvent === "function") handleStudyEvent(parsed);
    if (typeof handleUpgradeEvent === "function") handleUpgradeEvent(parsed);
    if (typeof handlePlatformUpgradeEvent === "function") handlePlatformUpgradeEvent(parsed);
    scheduleScopedRefresh(parsed);
  };
  current.onerror = function () {
    if (eventSource !== current) return;
    current.close();
    eventSource = null;
    sseReconnectPending = true;
    setSseStatus("reconnecting");
    if (sseRetryTimer) window.clearTimeout(sseRetryTimer);
    sseRetryTimer = window.setTimeout(() => {
      if (gen === sseGeneration) void connectSSE();
    }, 3000);
  };
}

function wireKeyboardShortcuts() {
  document.addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
      if (!state.connected) return;
      const observeDialog = $("node-observe-dialog");
      const usersDialog = $("users-dialog");
      if (ui.addNodeDialog.open || ui.actionDialog.open || ui.detailPanel.open || ui.nodeDeleteDialog.open || (observeDialog && observeDialog.open) || (usersDialog && usersDialog.open)) return;
      ev.preventDefault();
      setView("runs", { preserveScroll: true });
      ui.expSearch.focus({ preventScroll: true });
      ui.expSearch.select();
    }
  });
}

function wireCardArrayToggles() {
  document.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-array-toggle]") : null;
    if (!btn) return;
    ev.stopPropagation();
    const wrap = btn.closest("[data-array-wrap]");
    const extra = wrap ? wrap.querySelector("[data-array-extra]") : null;
    if (!extra) return;
    const expanded = btn.getAttribute("aria-expanded") === "true";
    const next = !expanded;
    extra.hidden = !next;
    btn.setAttribute("aria-expanded", next ? "true" : "false");
    btn.textContent = next ? "收起" : (btn.getAttribute("data-more-label") || "+");
  });
}

function init() {
  wireThemeToggle();
  wirePasswordToggles();
  wireCardArrayToggles();
  wireWorkspaceEvents();
  wireComposeEvents();
  wireRunsEvents();
  if (typeof wireBatchExportEvents === "function") wireBatchExportEvents();
  wireAddNodeEvents();
  if (typeof wireNodeObserveEvents === "function") wireNodeObserveEvents();
  if (typeof wireUpgradeEvents === "function") wireUpgradeEvents();
  if (typeof wirePlatformUpgradeEvents === "function") wirePlatformUpgradeEvents();
  if (typeof wireServicesEvents === "function") wireServicesEvents();
  if (typeof wireTopologyEvents === "function") wireTopologyEvents();
  if (typeof wireUsersEvents === "function") wireUsersEvents();
  wireActivityEvents();
  if (typeof wireStudiesEvents === "function") wireStudiesEvents();
  wireKeyboardShortcuts();
  if (typeof wireLiveRefreshVisibility === "function") wireLiveRefreshVisibility();
  window.addEventListener("inferbench:auth-expired", () => {
    sseGeneration += 1;
    if (sseRetryTimer) {
      window.clearTimeout(sseRetryTimer);
      sseRetryTimer = 0;
    }
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    setSseStatus("idle");
    if (typeof openConnectScreen === "function") openConnectScreen();
    if (typeof showConnectError === "function") showConnectError("会话已失效，请重新输入访问 Token。");
  });

  if (typeof wireFleetExportUi === "function") wireFleetExportUi();
  if (typeof wireOfflineSnapshotsUi === "function") wireOfflineSnapshotsUi();
  if (typeof wireOfflineNodesUi === "function") wireOfflineNodesUi();
  if (typeof wireOfflineServicesUi === "function") wireOfflineServicesUi();

  setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
  const savedToken = getToken();
  ui.tokenInput.value = savedToken;
  ui.qpTarget.value = getLastTargetsText();
  ui.btnRefresh.disabled = true;

  if (savedToken) {
    document.documentElement.dataset.boot = "restoring";
    if (ui.connectProgress) ui.connectProgress.textContent = "正在恢复连接…";
    void attemptConnect(savedToken, true);
  } else {
    delete document.documentElement.dataset.boot;
    setHealthIdle("未连接");
    void probePublicHealth();
  }

  window.requestAnimationFrame(() => {
    window.requestAnimationFrame(() => {
      delete document.documentElement.dataset.booting;
    });
  });
}

init();
