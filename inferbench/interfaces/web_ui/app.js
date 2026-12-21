"use strict";
// Application bootstrap, SSE lifecycle and global keyboard shortcuts. Loaded last.

function connectSSE() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  const token = getToken();
  if (!token) {
    setSseStatus("idle");
    return;
  }
  setSseStatus("connecting");
  try {
    eventSource = new EventSource("/v1/events?token=" + encodeURIComponent(token));
  } catch (err) {
    setSseStatus("reconnecting");
    return;
  }
  const current = eventSource;
  current.onopen = function () {
    if (eventSource !== current) return;
    setSseStatus("open");
  };
  current.onmessage = function (ev) {
    if (eventSource !== current) return;
    const parsed = pushActivityEvent(ev.data);
    const evType = parsed && parsed.type ? String(parsed.type) : "";
    if (evType === "telemetry_sample" || evType === "stage_progress" || evType === "node_telemetry") {
      return;
    }
    scheduleRefresh(250);
  };
  current.onerror = function () {
    if (eventSource !== current) return;
    setSseStatus("reconnecting");
  };
}

function wireKeyboardShortcuts() {
  document.addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
      if (!state.connected) return;
      const observeDialog = $("node-observe-dialog");
      if (ui.addNodeDialog.open || ui.actionDialog.open || ui.detailPanel.open || ui.nodeDeleteDialog.open || (observeDialog && observeDialog.open)) return;
      ev.preventDefault();
      setView("runs", { preserveScroll: true });
      ui.expSearch.focus({ preventScroll: true });
      ui.expSearch.select();
    }
  });
}

function init() {
  wireThemeToggle();
  wirePasswordToggles();
  wireWorkspaceEvents();
  wireComposeEvents();
  wireRunsEvents();
  wireAddNodeEvents();
  if (typeof wireNodeObserveEvents === "function") wireNodeObserveEvents();
  if (typeof wireTopologyEvents === "function") wireTopologyEvents();
  wireActivityEvents();
  wireKeyboardShortcuts();

  setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
  ui.tokenInput.value = getToken();
  ui.qpTarget.value = getLastTargetsText();
  ui.btnRefresh.disabled = true;
  setHealthIdle("未连接");
  void probePublicHealth();

  if (ui.tokenInput.value) {
    ui.connectProgress.textContent = "正在恢复连接…";
    void attemptConnect(ui.tokenInput.value, true);
  }
}

init();
