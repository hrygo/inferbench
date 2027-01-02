"use strict";
// Focus-safe DOM patching for SSE-driven UI updates. Existing nodes are mutated
// in place so scroll position, text selection, focus, and <details> state survive.

function morphDomNode(current, next) {
  if (!current || !next) return current;
  if (current.nodeType !== next.nodeType) return next.cloneNode(true);
  if (current.nodeType === 3 || current.nodeType === 8) {
    if (current.nodeValue !== next.nodeValue) current.nodeValue = next.nodeValue;
    return current;
  }
  if (current.nodeType !== 1) return current;
  if (current.nodeName !== next.nodeName) return next.cloneNode(true);
  // Intentionally preserve user-controlled <details> open/closed state across silent
  // refreshes instead of letting server-rendered `open` attributes collapse or expand cards.
  const keepOpen = current.nodeName === "DETAILS";
  const nextAttrs = next.attributes || [];
  for (let i = 0; i < nextAttrs.length; i += 1) {
    const attr = nextAttrs[i];
    if (keepOpen && attr.name === "open") continue;
    if (current.getAttribute(attr.name) !== attr.value) current.setAttribute(attr.name, attr.value);
  }
  const currentAttrs = Array.from(current.attributes || []);
  for (const attr of currentAttrs) {
    if (keepOpen && attr.name === "open") continue;
    if (!next.hasAttribute(attr.name)) current.removeAttribute(attr.name);
  }
  const nextChildren = next.childNodes;
  for (let i = 0; i < nextChildren.length; i += 1) {
    if (i < current.childNodes.length) {
      const before = current.childNodes[i];
      const after = morphDomNode(before, nextChildren[i]);
      if (after !== before) current.replaceChild(after, before);
    } else {
      current.appendChild(nextChildren[i].cloneNode(true));
    }
  }
  while (current.childNodes.length > nextChildren.length) {
    current.removeChild(current.lastChild);
  }
  return current;
}

function morphDomChildren(container, source) {
  const nextChildren = source.childNodes;
  for (let i = 0; i < nextChildren.length; i += 1) {
    if (i < container.childNodes.length) {
      const before = container.childNodes[i];
      const after = morphDomNode(before, nextChildren[i]);
      if (after !== before) container.replaceChild(after, before);
    } else {
      container.appendChild(nextChildren[i].cloneNode(true));
    }
  }
  while (container.childNodes.length > nextChildren.length) {
    container.removeChild(container.lastChild);
  }
}

function morphDomHtml(container, html) {
  if (!container) return false;
  const nextHtml = String(html === undefined || html === null ? "" : html);
  if (container.__ibMorphHtml === nextHtml) return false;
  if (typeof document === "undefined" || !document.createElement) {
    container.innerHTML = nextHtml;
    container.__ibMorphHtml = nextHtml;
    return true;
  }
  const template = document.createElement("template");
  template.innerHTML = nextHtml;
  if (!template.content || !template.content.childNodes) {
    container.innerHTML = nextHtml;
    container.__ibMorphHtml = nextHtml;
    return true;
  }
  morphDomChildren(container, template.content);
  container.__ibMorphHtml = nextHtml;
  return true;
}

function morphDomElementFromHtml(current, html) {
  if (!current || typeof document === "undefined" || !document.createElement) return current;
  const template = document.createElement("template");
  template.innerHTML = String(html === undefined || html === null ? "" : html);
  const next = template.content && template.content.firstElementChild;
  if (!next) return current;
  const result = morphDomNode(current, next);
  if (result !== current && current.parentNode) current.parentNode.replaceChild(result, current);
  return result;
}

function detailStageToolbarHtml(summary) {
  return '<div class="stage-toolbar">' +
    '<span class="stage-toolbar-summary">' + esc(summary) + '</span>' +
    '<button class="btn btn--ghost btn--small" type="button" data-stages-toggle-all="1">全部展开</button>' +
    '</div>';
}

// Keyed stage card patch: full mount only on first/different experiment, then
// reuse each <details>/<article> and morph only changed fields.
function patchDetailStages(container, model) {
  if (!container) return false;
  const m = model || {};
  const expId = String(m.expId || "");
  const cards = Array.isArray(m.cards) ? m.cards : [];
  const sameExp = container.getAttribute("data-detail-exp") === expId;
  const stageNodes = container.querySelectorAll ? Array.from(container.querySelectorAll("[data-stage-key]")) : [];
  if (!cards.length || !sameExp || !stageNodes.length) {
    const fullHtml = cards.length
      ? String(m.summaryErrorHtml || "") +
        (m.toolbarSummary ? detailStageToolbarHtml(m.toolbarSummary) : "") +
        cards.map((card) => card.html).join("")
      : String(m.fallbackHtml || "");
    if (sameExp && container.__ibStagesHtml === fullHtml) return false;
    if (typeof morphDomHtml === "function") morphDomHtml(container, fullHtml);
    else container.innerHTML = fullHtml;
    container.setAttribute("data-detail-exp", expId);
    container.__ibStagesHtml = fullHtml;
    return true;
  }

  let top = container.querySelector("[data-detail-summary-error]");
  if (m.summaryErrorHtml) {
    if (!top) {
      top = document.createElement("div");
      top.setAttribute("data-detail-summary-error", "1");
      container.insertBefore(top, container.firstChild);
    }
    morphDomHtml(top, m.summaryErrorHtml);
  } else if (top) {
    top.remove();
    top = null;
  }

  let toolbar = container.querySelector(".stage-toolbar");
  if (m.toolbarSummary) {
    if (!toolbar) {
      const tpl = document.createElement("template");
      tpl.innerHTML = detailStageToolbarHtml(m.toolbarSummary);
      toolbar = tpl.content.firstElementChild;
      container.insertBefore(toolbar, top ? top.nextSibling : container.firstChild);
    }
    const summaryEl = toolbar.querySelector(".stage-toolbar-summary");
    if (summaryEl && summaryEl.textContent !== String(m.toolbarSummary)) summaryEl.textContent = String(m.toolbarSummary);
  } else if (toolbar) {
    toolbar.remove();
    toolbar = null;
  }

  const existing = Array.from(container.querySelectorAll("[data-stage-key]"));
  const byKey = new Map();
  existing.forEach((el) => byKey.set(String(el.getAttribute("data-stage-key") || ""), el));
  const desired = [];
  for (let i = 0; i < cards.length; i += 1) {
    const card = cards[i];
    const key = String(card.key);
    let el = byKey.get(key);
    if (el) {
      byKey.delete(key);
      if (typeof morphDomElementFromHtml === "function") el = morphDomElementFromHtml(el, card.html);
    } else {
      const tpl = document.createElement("template");
      tpl.innerHTML = card.html;
      el = tpl.content.firstElementChild;
    }
    if (el) desired.push(el);
  }
  byKey.forEach((el) => { if (el.remove) el.remove(); else if (el.parentNode) el.parentNode.removeChild(el); });
  const anchor = toolbar || top || null;
  let ref = anchor ? anchor.nextSibling : container.firstChild;
  for (const el of desired) {
    if (ref === el) { ref = el.nextSibling; continue; }
    container.insertBefore(el, ref);
  }
  container.setAttribute("data-detail-exp", expId);
  container.__ibStagesHtml = "";
  container.__ibMorphHtml = "";
  return true;
}

function renderDetailObserve(expId, statusUp, latestRun, summary, stages, planStages, liveSnap) {
  if (!ui.detailObserve || typeof renderLiveMissionControl !== "function") return;
  const insights = summary.atomic_insights && typeof summary.atomic_insights === "object" ? summary.atomic_insights : {};
  const runId = latestRun && latestRun.run_id ? String(latestRun.run_id) : "";
  const liveActive = statusUp === "RUNNING" || statusUp === "CONFIRMED";
  const driftHtml = typeof renderSoakDriftSection === "function" ? renderSoakDriftSection(insights.soak_windows, insights.soak_drift) : "";
  const hasObserve = liveActive || Boolean(runId) || Boolean(driftHtml);
  const obs = ui.detailObserve;
  if (!hasObserve) {
    if (detailObserveMountKey) { obs.innerHTML = ""; detailObserveMountKey = ""; }
    obs.hidden = true;
    return;
  }
  const mountKey = expId + "|" + runId;
  const needReset = detailObserveMountKey !== mountKey;
  if (needReset) { obs.innerHTML = ""; detailObserveMountKey = mountKey; }
  obs.hidden = false;
  const chartFallback = { soakWindows: insights.soak_windows, stages, isStaticCompleted: !liveActive };
  let liveSlot = obs.querySelector("[data-live-mission-slot]");
  if (liveActive) {
    if (!liveSlot) {
      liveSlot = document.createElement("div");
      liveSlot.setAttribute("data-live-mission-slot", "1");
      obs.insertBefore(liveSlot, obs.firstChild);
    }
    if (typeof patchLiveMissionControl === "function") patchLiveMissionControl(liveSlot, liveSnap, stages, planStages);
    else if (typeof morphDomHtml === "function") morphDomHtml(liveSlot, renderLiveMissionControl(liveSnap, stages, planStages));
    else liveSlot.innerHTML = renderLiveMissionControl(liveSnap, stages, planStages);
  } else if (liveSlot) {
    if (typeof liveSlot.remove === "function") liveSlot.remove();
    else if (liveSlot.parentNode) liveSlot.parentNode.removeChild(liveSlot);
  }
  let telemetrySlot = obs.querySelector("[data-telemetry-slot]");
  let createdTelemetry = false;
  if (runId) {
    if (!telemetrySlot) {
      telemetrySlot = document.createElement("div");
      telemetrySlot.setAttribute("data-telemetry-slot", "1");
      const driftRef = obs.querySelector("[data-soak-drift-slot]");
      obs.insertBefore(telemetrySlot, driftRef || null);
      createdTelemetry = true;
      const placeholder = typeof renderTelemetryCharts === "function" ? renderTelemetryCharts([], chartFallback) : "";
      if (typeof morphDomHtml === "function") morphDomHtml(telemetrySlot, placeholder);
      else telemetrySlot.innerHTML = placeholder;
    }
  } else if (telemetrySlot) {
    if (typeof telemetrySlot.remove === "function") telemetrySlot.remove();
    else if (telemetrySlot.parentNode) telemetrySlot.parentNode.removeChild(telemetrySlot);
    telemetrySlot = null;
  }
  let driftSlot = obs.querySelector("[data-soak-drift-slot]");
  if (driftHtml) {
    if (!driftSlot) {
      driftSlot = document.createElement("div");
      driftSlot.setAttribute("data-soak-drift-slot", "1");
      obs.appendChild(driftSlot);
    }
    if (typeof morphDomHtml === "function") morphDomHtml(driftSlot, driftHtml);
    else driftSlot.innerHTML = driftHtml;
  } else if (driftSlot) {
    if (typeof driftSlot.remove === "function") driftSlot.remove();
    else if (driftSlot.parentNode) driftSlot.parentNode.removeChild(driftSlot);
  }
  if (!runId) return;
  if (needReset || createdTelemetry) {
    if (typeof fetchAndRenderRunTelemetry === "function") void fetchAndRenderRunTelemetry(runId, expId, obs, chartFallback);
  } else if (typeof renderLiveRunTelemetry === "function") {
    renderLiveRunTelemetry(obs, runId, expId, chartFallback);
  }
}

function renderMetrics() {
  const nodes = state.nodes;
  const onlineCount = nodes.filter((n) => String(n.status || "").toLowerCase() === "online").length;
  const counts = countExperiments();
  const finished = counts.completed + counts.failed;
  const passRate = finished > 0 ? Math.round((counts.completed / finished) * 100) + "% 完成率" : "无终态记录";
  ui.metricNodes.textContent = onlineCount + " / " + nodes.length;
  ui.metricNodesSub.textContent = nodes.length ? (onlineCount === nodes.length ? "全部在线" : (nodes.length - onlineCount) + " 台离线") : "待接入";
  ui.metricExperiments.textContent = String(state.experiments.length);
  ui.metricExperimentsSub.textContent = counts.all ? ("完成 " + counts.completed + " · " + passRate) : "暂无记录";
  ui.metricDrafts.textContent = String(counts.draft);
  ui.metricDraftsSub.textContent = counts.draft ? "待复核启动" : "无待确认";
  ui.metricRunning.textContent = String(counts.running);
  ui.metricRunningSub.textContent = counts.running ? "执行中" : "空闲";
}

function recipeSchematicSvg(recipe) {
  const key = String((recipe && (recipe.recipe_id || recipe.title)) || "").toLowerCase();
  if (/soak|stability|长稳|浸泡|24h/.test(key)) {
    return '<svg class="recipe-art" viewBox="0 0 84 36" aria-hidden="true" focusable="false">' +
      '<path d="M4 26h76" stroke="currentColor" stroke-opacity="0.14" stroke-width="1" stroke-dasharray="2 3" />' +
      '<path d="M4 18h14l4-8 5 14 5-10 4 4h14l4-6 5 10 4-4h17" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" />' +
      '<circle cx="78" cy="18" r="2.4" fill="currentColor" />' +
    '</svg>';
  }
  if (/long|ctx|context|kv|长文|上下文/.test(key)) {
    return '<svg class="recipe-art" viewBox="0 0 84 36" aria-hidden="true" focusable="false">' +
      '<rect x="4" y="6" width="16" height="24" rx="3" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.2" />' +
      '<rect x="24" y="6" width="24" height="24" rx="3" fill="currentColor" fill-opacity="0.22" stroke="currentColor" stroke-width="1.2" />' +
      '<rect x="52" y="6" width="28" height="24" rx="3" fill="currentColor" fill-opacity="0.08" stroke="currentColor" stroke-width="1.2" stroke-dasharray="3 2" />' +
      '<path d="M10 18h4M30 18h12M60 18h12" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />' +
    '</svg>';
  }
  if (/smoke|quick|health|冒烟|摸底|快速/.test(key)) {
    return '<svg class="recipe-art" viewBox="0 0 84 36" aria-hidden="true" focusable="false">' +
      '<circle cx="18" cy="18" r="11" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.3" />' +
      '<path d="m13.5 18.2 3.1 3.1 6-6.2" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />' +
      '<path d="M36 13h40M36 21h28" stroke="currentColor" stroke-opacity="0.42" stroke-width="2" stroke-linecap="round" />' +
      '<path d="M36 13h22" stroke="currentColor" stroke-width="2" stroke-linecap="round" />' +
    '</svg>';
  }
  if (/sweep|concurrency|throughput|吞吐|并发|阶梯|极限/.test(key)) {
    return '<svg class="recipe-art" viewBox="0 0 84 36" aria-hidden="true" focusable="false">' +
      '<rect x="6" y="22" width="11" height="10" rx="2" fill="currentColor" fill-opacity="0.24" />' +
      '<rect x="22" y="16" width="11" height="16" rx="2" fill="currentColor" fill-opacity="0.42" />' +
      '<rect x="38" y="11" width="11" height="21" rx="2" fill="currentColor" fill-opacity="0.64" />' +
      '<rect x="54" y="6" width="11" height="26" rx="2" fill="currentColor" fill-opacity="0.88" />' +
      '<path d="M10 19 C26 17 42 9 76 5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />' +
      '<circle cx="76" cy="5" r="2.3" fill="currentColor" />' +
    '</svg>';
  }
  return '<svg class="recipe-art" viewBox="0 0 84 36" aria-hidden="true" focusable="false">' +
    '<path d="M12 18h60" stroke="currentColor" stroke-opacity="0.26" stroke-width="1.4" stroke-dasharray="3 3" />' +
    '<rect x="6" y="11" width="14" height="14" rx="4" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.3" />' +
    '<rect x="35" y="11" width="14" height="14" rx="4" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.3" />' +
    '<rect x="64" y="11" width="14" height="14" rx="4" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.3" />' +
    '<circle cx="42" cy="18" r="2.2" fill="currentColor" />' +
  '</svg>';
}

function overviewEmptySvg(kind) {
  if (kind === "nodes") {
    return '<svg class="overview-empty-svg" viewBox="0 0 120 68" aria-hidden="true" focusable="false">' +
      '<rect x="18" y="10" width="84" height="20" rx="6" fill="var(--surface-card)" stroke="var(--border-strong)" stroke-width="1.2" />' +
      '<circle cx="30" cy="20" r="3" fill="var(--accent)" fill-opacity="0.55" />' +
      '<path d="M40 20h34M82 20h10" stroke="var(--border-strong)" stroke-width="2" stroke-linecap="round" />' +
      '<rect x="18" y="38" width="84" height="20" rx="6" fill="var(--surface-subtle)" stroke="var(--border-default)" stroke-width="1.2" stroke-dasharray="4 3" />' +
      '<circle cx="30" cy="48" r="3" fill="var(--ink-tertiary)" fill-opacity="0.35" />' +
      '<path d="M40 48h26" stroke="var(--border-default)" stroke-width="2" stroke-linecap="round" />' +
    '</svg>';
  }
  return '<svg class="overview-empty-svg" viewBox="0 0 120 68" aria-hidden="true" focusable="false">' +
    '<rect x="16" y="8" width="88" height="52" rx="8" fill="var(--surface-card)" stroke="var(--border-default)" stroke-width="1.2" />' +
    '<path d="M26 44 C42 42 52 24 68 26 S86 20 96 16" fill="none" stroke="var(--accent)" stroke-width="1.8" stroke-linecap="round" stroke-opacity="0.65" />' +
    '<circle cx="68" cy="26" r="3" fill="var(--accent)" />' +
    '<path d="M26 50h68" stroke="var(--border-default)" stroke-width="1.2" stroke-linecap="round" />' +
  '</svg>';
}

function renderOverviewRecipes() {
  if (!ui.overviewRecipes) return;
  const recipes = (catalogCache.recipes || []).slice(0, 4);
  if (!recipes.length) {
    ui.overviewRecipes.innerHTML = '<p class="empty-note">暂无场景模板。</p>';
    return;
  }
  ui.overviewRecipes.innerHTML = recipes.map((r, idx) => {
    const count = Array.isArray(r.atom_ids) ? r.atom_ids.length : 0;
    const title = cleanCatalogTitle(r.title || r.recipe_id);
    const tone = ["accent", "cyan", "indigo", "success"][idx % 4];
    return '<button class="quick-recipe-card" type="button" data-recipe-tone="' + tone + '" data-quick-recipe="' + esc(r.recipe_id) + '" title="' + esc(r.title || "") + '">' +
      '<div class="quick-recipe-visual">' + recipeSchematicSvg(r) + '<span class="quick-recipe-count">' + count + ' 原子</span></div>' +
      '<div class="quick-recipe-copy"><strong>' + esc(title) + '</strong><p>' + esc(r.target_use_case || r.description || "") + '</p></div>' +
      '<div class="quick-recipe-meta"><span>一键载入编排</span><span>去编排' + iconSvg("ic-chevron-right", "ui-icon--xs") + '</span></div>' +
    '</button>';
  }).join("");
}

function pickPreferredOnlineNode() {
  const online = state.nodes.filter((n) => String(n.status || "").toLowerCase() === "online");
  if (!online.length) return "";
  const withPorts = online.find((n) => n.capabilities && Array.isArray(n.capabilities.listening_ports) && n.capabilities.listening_ports.length);
  return String((withPorts || online[0]).node_id);
}
