"use strict";
// SSE event scope routing. High-chatter experiment events only refresh the
// matching ledger row/detail; node and topology events stay in their domains.
// refreshAll() remains reserved for explicit refresh and reconnect recovery.

const scopedExperimentIds = new Set();
let scopedExperimentFull = false;
let scopedExperimentTimer = 0;
let scopedNodeTimer = 0;
let scopedTopologyTimer = 0;
let scopedServiceTimer = 0;
let scopedNodePending = false;
let scopedTopologyPending = false;
let scopedServicePending = false;
let scopedNodePromise = null;
let scopedServicePromise = null;

function resolveSseRefreshScope(typeValue) {
  const type = String(typeValue || "");
  if (type === "telemetry_sample" || type === "stage_progress" || type === "node_telemetry") return "live";
  if (type === "topology_changed" || type === "topology_refreshed") return "topology";
  if (type === "observability_alert") return "alert";
  if (type === "export_created" || type === "export_reconciled") return "export";
  if (type === "snapshot_imported") return "experiment";
  if (type === "safety_gate_tripped" || type === "job_reconciled" || type.startsWith("stage_") || type.startsWith("experiment_") || type === "run_started" || type === "run_finished") return "experiment";
  if (type === "preflight_collected" || type === "agent_package_uploaded" || type.startsWith("enrollment_code_") || type.startsWith("node_") || type.startsWith("lease_")) return "node";
  if (type.startsWith("service_") || type === "services_synced") return "service";
  // Activity-only/audit events (e.g. user_*, telemetry_persistence_warning, upgrade/study)
  // rely on their own panel callbacks or explicit refresh rather than global refreshAll().
  return "activity";
}

function scopedSetTimeout(fn, ms) {
  if (typeof window !== "undefined" && window.setTimeout) return window.setTimeout(fn, ms);
  return setTimeout(fn, ms);
}

function scopedClearTimeout(timer) {
  if (typeof window !== "undefined" && window.clearTimeout) window.clearTimeout(timer);
  else clearTimeout(timer);
}

function scheduleScopedNodeRefresh() {
  scopedNodePending = true;
  if (scopedNodeTimer) return;
  scopedNodeTimer = scopedSetTimeout(() => {
    scopedNodeTimer = 0;
    scopedNodePending = false;
    void refreshNodeScope();
  }, 200);
}

function scheduleScopedTopologyRefresh() {
  scopedTopologyPending = true;
  if (scopedTopologyTimer) return;
  scopedTopologyTimer = scopedSetTimeout(() => {
    scopedTopologyTimer = 0;
    scopedTopologyPending = false;
    void refreshTopologyScope();
  }, 200);
}

function scheduleScopedServiceRefresh() {
  scopedServicePending = true;
  if (scopedServiceTimer) return;
  scopedServiceTimer = scopedSetTimeout(() => {
    scopedServiceTimer = 0;
    scopedServicePending = false;
    void refreshServiceScope();
  }, 200);
}

function scheduleScopedRefresh(parsed) {
  const ev = parsed || {};
  const scope = resolveSseRefreshScope(ev.type);
  if (scope === "experiment") {
    const expId = ev.experiment_id ? String(ev.experiment_id) : "";
    if (expId) scopedExperimentIds.add(expId);
    else scopedExperimentFull = true;
    if (!scopedExperimentTimer) {
      scopedExperimentTimer = scopedSetTimeout(() => {
        scopedExperimentTimer = 0;
        void flushScopedExperiments();
      }, 200);
    }
  } else if (scope === "node") {
    scheduleScopedNodeRefresh();
  } else if (scope === "topology") {
    scheduleScopedTopologyRefresh();
  } else if (scope === "service") {
    scheduleScopedServiceRefresh();
  } else if (scope === "alert") {
    const dialog = typeof $ === "function" ? $("node-observe-dialog") : null;
    if (dialog && dialog.open && typeof refreshNodeObserveDialog === "function") void refreshNodeObserveDialog();
    else if (state.view === "nodes") scheduleScopedNodeRefresh();
  }
  return scope;
}

async function refreshExperimentListScoped() {
  try {
    const exps = await fetchJson("/v1/experiments");
    state.experiments = Array.isArray(exps) ? exps : [];
    if (typeof renderLedger === "function") renderLedger();
  } catch (_err) {
    /* scoped refresh failure stays local; explicit refresh can recover */
  }
}

async function flushScopedExperiments() {
  const ids = Array.from(scopedExperimentIds);
  scopedExperimentIds.clear();
  const full = scopedExperimentFull;
  scopedExperimentFull = false;
  if (!state.connected || (!ids.length && !full)) return;
  if (full || !ids.length) {
    await refreshExperimentListScoped();
    return;
  }
  let activeId = "";
  let activeData = null;
  for (const id of ids) {
    try {
      const data = await fetchJson("/v1/experiments/" + encodeURIComponent(id));
      const exp = data && data.experiment ? data.experiment : null;
      if (exp) {
        const eid = String(exp.experiment_id || id);
        const idx = state.experiments.findIndex((e) => String(e.experiment_id) === eid);
        if (idx >= 0) state.experiments[idx] = Object.assign({}, state.experiments[idx], exp);
        else state.experiments.unshift(exp);
      }
      if (typeof patchLedgerExperimentRow === "function") patchLedgerExperimentRow(id);
      if (ui.detailPanel && ui.detailPanel.open && String(state.activeDetailExpId) === id) {
        activeId = id;
        activeData = data;
      }
    } catch (_err) {
      /* keep the rest of the scoped batch moving */
    }
  }
  if (activeData && typeof loadExperimentDetail === "function") {
    await loadExperimentDetail(activeId, { silent: true, data: activeData });
  }
}

function renderScopedNodeView() {
  if (typeof renderNodeSelect === "function") renderNodeSelect();
  if (typeof renderFleet === "function") renderFleet();
  if (typeof renderMetrics === "function") renderMetrics();
  if (state.view === "overview" && typeof renderOverview === "function") renderOverview();
  if (state.view === "nodes" && ui.pageSubtitle && Array.isArray(state.nodes)) {
    const online = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
    const cards = state.nodes.reduce((sum, n) => sum + (Number.isFinite(Number(n.card_count)) ? Number(n.card_count) : 0), 0);
    ui.pageSubtitle.textContent = online + " / " + state.nodes.length + " 在线 · " + cards + " 卡";
  }
}

async function refreshNodeScope() {
  if (!state.connected) return false;
  if (scopedNodePromise) return scopedNodePromise;
  scopedNodePromise = (async () => {
    try {
      const nodes = await fetchJson("/v1/nodes");
      state.nodes = Array.isArray(nodes) ? nodes : [];
      renderScopedNodeView();
      return true;
    } catch (_err) {
      return false;
    } finally {
      scopedNodePromise = null;
    }
  })();
  return scopedNodePromise;
}

async function refreshTopologyScope() {
  if (typeof loadGlobalTopology !== "function") return null;
  return loadGlobalTopology();
}

async function refreshServiceScope() {
  if (!state.connected || typeof loadServices !== "function") return null;
  if (scopedServicePromise) return scopedServicePromise;
  scopedServicePromise = (async () => {
    try {
      return await loadServices();
    } finally {
      scopedServicePromise = null;
    }
  })();
  return scopedServicePromise;
}

// Deterministic test/visibility hook: drains any pending scoped refresh now.
async function flushScopedRefreshes() {
  if (scopedExperimentTimer) { scopedClearTimeout(scopedExperimentTimer); scopedExperimentTimer = 0; }
  if (scopedNodeTimer) { scopedClearTimeout(scopedNodeTimer); scopedNodeTimer = 0; }
  if (scopedTopologyTimer) { scopedClearTimeout(scopedTopologyTimer); scopedTopologyTimer = 0; }
  if (scopedServiceTimer) { scopedClearTimeout(scopedServiceTimer); scopedServiceTimer = 0; }
  const tasks = [];
  if (scopedExperimentIds.size || scopedExperimentFull) tasks.push(flushScopedExperiments());
  if (scopedNodePending) { scopedNodePending = false; tasks.push(refreshNodeScope()); }
  if (scopedTopologyPending) { scopedTopologyPending = false; tasks.push(refreshTopologyScope()); }
  if (scopedServicePending) { scopedServicePending = false; tasks.push(refreshServiceScope()); }
  await Promise.all(tasks);
}

function parseHashQuery() {
  const raw = String((typeof window !== "undefined" && window.location && window.location.hash) || "").replace(/^#/, "");
  const qIdx = raw.indexOf("?");
  const view = (qIdx >= 0 ? raw.slice(0, qIdx) : raw).trim();
  const params = {};
  if (qIdx >= 0) {
    new URLSearchParams(raw.slice(qIdx + 1)).forEach((v, k) => { params[k] = v; });
  }
  return { view, params };
}

function navigateToCreateStudy(prefill) {
  const opts = prefill || {};
  if (typeof setView === "function") setView("studies");
  if (typeof openCreateStudyDialog === "function") {
    void openCreateStudyDialog(opts);
  }
}

function openStudyExperimentInRuns(experimentId) {
  const eid = String(experimentId || "").trim();
  if (!eid) return;
  if (typeof window !== "undefined" && window.history && window.history.replaceState) {
    window.history.replaceState(null, "", "#runs?exp=" + encodeURIComponent(eid));
  }
  if (typeof setView === "function") setView("runs", { skipHistory: true });
  if (typeof loadExperimentDetail === "function") void loadExperimentDetail(eid);
}

function openStudyNodeObserve(nodeId) {
  const nid = String(nodeId || "").trim();
  if (!nid) return;
  if (typeof setView === "function") setView("nodes");
  if (typeof openNodeObserveDialog === "function") void openNodeObserveDialog(nid);
}

function applyHashDeepLink() {
  const parsed = parseHashQuery();
  const p = parsed.params || {};
  if (parsed.view === "runs" && p.exp && typeof loadExperimentDetail === "function") {
    void loadExperimentDetail(p.exp);
  } else if (parsed.view === "nodes" && p.observe && typeof openNodeObserveDialog === "function") {
    void openNodeObserveDialog(p.observe);
  } else if (parsed.view === "studies") {
    if (p.create && typeof openCreateStudyDialog === "function") {
      void openCreateStudyDialog({ service_id: p.service_id || "", topology_mode: p.topology_mode || "" });
    } else if (p.study && typeof loadStudy === "function") {
      void loadStudy(p.study);
    }
  } else if (parsed.view === "offline" && p.tab && typeof navigateToOffline === "function") {
    navigateToOffline({ tab: p.tab });
  }
}

if (typeof window !== "undefined") {
  Object.assign(window, { parseHashQuery, navigateToCreateStudy, openStudyExperimentInRuns, openStudyNodeObserve, applyHashDeepLink });
}
