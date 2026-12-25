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
  const chartFallback = { soakWindows: insights.soak_windows, stages };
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
