"use strict";
// Application bootstrap, SSE lifecycle and global keyboard shortcuts. Loaded last.

let sseGeneration = 0;
let sseRetryTimer = 0;
let sseLastSeq = 0;
let sseBootId = "";
let sseReconnectPending = false;

function resetSseCursor() { sseLastSeq = 0; sseBootId = ""; }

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
    const ticketBootId = resp && resp.boot_id ? String(resp.boot_id) : "";
    if (ticketBootId) {
      if (sseBootId && sseBootId !== ticketBootId) sseLastSeq = 0;
      sseBootId = ticketBootId;
    }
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
    const boot = sseBootId ? "&boot_id=" + encodeURIComponent(sseBootId) : "";
    const resume = sseLastSeq > 0 ? "&after_seq=" + encodeURIComponent(String(sseLastSeq)) : "";
    eventSource = new EventSource("/v1/events?ticket=" + encodeURIComponent(ticket) + "&limit=100" + boot + resume);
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
    if (parsed && parsed.boot_id) sseBootId = String(parsed.boot_id);
    const seq = parsed && parsed.seq !== undefined ? Number(parsed.seq) : 0;
    if (Number.isFinite(seq) && seq > 0) sseLastSeq = seq;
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
    if (ev.isComposing) return;
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
      if (!state.connected) return;
      const openDlg = document.querySelector("dialog[open]");
      if (openDlg && openDlg.id !== "cmd-palette-dialog") return;
      ev.preventDefault();
      if (typeof openCommandPalette === "function") {
        openCommandPalette();
      } else {
        setView("runs", { preserveScroll: true });
        ui.expSearch.focus({ preventScroll: true });
        ui.expSearch.select();
      }
      return;
    }
    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
      const t = ev.target;
      if (t instanceof Element && (t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      const openDlg = document.querySelector("dialog[open]");
      if (!openDlg || openDlg.id === "cmd-palette-dialog") return;
      const primary = openDlg.querySelector('button.btn--primary:not([hidden]):not(:disabled), button[type="submit"]:not([hidden]):not(:disabled)');
      if (primary && typeof primary.click === "function") {
        ev.preventDefault();
        primary.click();
      }
    }
  });
}

function wireTablistKeyboard() {
  document.addEventListener("keydown", (ev) => {
    if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(ev.key) || ev.altKey || ev.ctrlKey || ev.metaKey) return;
    const tab = ev.target instanceof Element ? ev.target.closest('[role="tab"]') : null;
    const list = tab ? tab.closest('[role="tablist"]') : null;
    if (!tab || !list) return;
    const tabs = Array.from(list.querySelectorAll('[role="tab"]')).filter((el) => !el.disabled && !el.hidden && !(typeof el.closest === "function" && el.closest("[hidden]")));
    const idx = tabs.indexOf(tab);
    if (idx < 0 || tabs.length < 2) return;
    let nextIdx = idx;
    if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
    else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
    else if (ev.key === "Home") nextIdx = 0;
    else if (ev.key === "End") nextIdx = tabs.length - 1;
    ev.preventDefault();
    const nextTab = tabs[nextIdx];
    const useRoving = tabs.some((el) => typeof el.hasAttribute === "function" && el.hasAttribute("tabindex"));
    if (useRoving) {
      tabs.forEach((el) => el.setAttribute("tabindex", el === nextTab ? "0" : "-1"));
    }
    if (typeof nextTab.click === "function") nextTab.click();
    let focusTarget = nextTab;
    const detached = nextTab.isConnected === false || (typeof list.contains === "function" && !list.contains(nextTab));
    if (detached) {
      const freshTabs = Array.from(list.querySelectorAll('[role="tab"]')).filter((el) => !el.disabled && !el.hidden && !(typeof el.closest === "function" && el.closest("[hidden]")));
      focusTarget = freshTabs.find((el) => typeof el.getAttribute === "function" && el.getAttribute("aria-selected") === "true") || freshTabs[nextIdx] || null;
      if (useRoving && focusTarget) {
        freshTabs.forEach((el) => el.setAttribute("tabindex", el === focusTarget ? "0" : "-1"));
      }
    }
    if (focusTarget && typeof focusTarget.focus === "function") focusTarget.focus();
  });
}

function isDialogElementTabbable(el, dlg) {
  if (!el || el.disabled || (typeof el.matches === "function" && el.matches(":disabled"))) return false;
  if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "hidden") return false;
  const ti = typeof el.tabIndex === "number" ? el.tabIndex : Number((typeof el.getAttribute === "function" && el.getAttribute("tabindex")) || 0);
  if (ti < 0) return false;
  if (typeof el.closest === "function") {
    if (el.closest("[hidden], [inert]")) return false;
    const closedDetails = el.closest("details:not([open])");
    if (closedDetails && (!dlg.contains || dlg.contains(closedDetails))) {
      const summary = typeof closedDetails.querySelector === "function" ? closedDetails.querySelector(":scope > summary") : null;
      if (el !== summary && !(summary && typeof summary.contains === "function" && summary.contains(el))) return false;
    }
  }
  if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
    let cur = el;
    while (cur && cur !== dlg && cur.nodeType === 1) {
      const cs = window.getComputedStyle(cur);
      if (cs.display === "none" || cs.visibility === "hidden") return false;
      cur = cur.parentElement;
    }
  }
  if (typeof el.getBoundingClientRect === "function") {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 && r.height <= 0) return false;
  }
  if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "radio" && el.name) {
    const scope = el.form || dlg;
    if (scope && typeof scope.querySelectorAll === "function") {
      const checked = Array.from(scope.querySelectorAll('input[type="radio"]')).find((r) => r.name === el.name && r.checked && !r.disabled);
      if (checked && checked !== el) return false;
    }
  }
  return true;
}

function getDialogTabbables(dlg) {
  if (!dlg || typeof dlg.querySelectorAll !== "function") return [];
  const raw = Array.from(dlg.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]"));
  return raw.filter((el) => isDialogElementTabbable(el, dlg));
}

function wireDialogFocusTrap() {
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Tab" || ev.altKey || ev.ctrlKey || ev.metaKey) return;
    const openDialogs = Array.from(document.querySelectorAll("dialog[open]"));
    if (!openDialogs.length) return;
    const active = document.activeElement;
    const activeDlg = active instanceof Element && typeof active.closest === "function" ? active.closest("dialog[open]") : null;
    const dlg = (activeDlg && openDialogs.includes(activeDlg)) ? activeDlg : openDialogs[openDialogs.length - 1];
    const tabbables = getDialogTabbables(dlg);
    if (!tabbables.length) {
      ev.preventDefault();
      if (typeof dlg.focus === "function") dlg.focus();
      return;
    }
    const first = tabbables[0];
    const last = tabbables[tabbables.length - 1];
    const inside = Boolean(active && typeof dlg.contains === "function" && dlg.contains(active));
    if (!inside) {
      ev.preventDefault();
      (ev.shiftKey ? last : first).focus();
      return;
    }
    if (ev.shiftKey) {
      if (active === first || active === dlg || (!tabbables.includes(active) && typeof first.compareDocumentPosition === "function" && !(first.compareDocumentPosition(active) & 4))) {
        ev.preventDefault();
        last.focus();
      }
    } else if (active === last || (active !== dlg && !tabbables.includes(active) && typeof active.compareDocumentPosition === "function" && !(active.compareDocumentPosition(last) & 4))) {
      ev.preventDefault();
      first.focus();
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
  if (typeof wireOfflineMirrorEvents === "function") wireOfflineMirrorEvents();
  if (typeof wireOfflineReadonlyUi === "function") wireOfflineReadonlyUi();
  wireAddNodeEvents();
  if (typeof wireNodeObserveEvents === "function") wireNodeObserveEvents();
  if (typeof wireUpgradeEvents === "function") wireUpgradeEvents();
  if (typeof wirePlatformUpgradeEvents === "function") wirePlatformUpgradeEvents();
  if (typeof wireServicesEvents === "function") wireServicesEvents();
  if (typeof wireTopologyEvents === "function") wireTopologyEvents();
  if (typeof wireUsersEvents === "function") wireUsersEvents();
  wireActivityEvents();
  if (typeof wireStudiesEvents === "function") wireStudiesEvents();
  if (typeof initCommandPalette === "function") initCommandPalette();
  wireKeyboardShortcuts();
  wireTablistKeyboard();
  wireDialogFocusTrap();
  if (typeof wireLiveRefreshVisibility === "function") wireLiveRefreshVisibility();
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    const syncPageHidden = () => {
      document.documentElement.dataset.pageHidden = document.hidden ? "1" : "0";
    };
    syncPageHidden();
    document.addEventListener("visibilitychange", syncPageHidden);
  }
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

if (typeof globalThis !== "undefined") globalThis.__appA11yTest = { wireTablistKeyboard, wireDialogFocusTrap, getDialogTabbables };
if (typeof document !== "undefined" && typeof ui !== "undefined") init();
