"use strict";
// Client-side memory-indexed ⌘K command palette, cross-view hash handoff bar, and sidebar collapse/tooltip wiring.

const _HANDOFF_SOURCE_LABELS = {
  "best-practices": "最佳实践",
  overview: "总览",
  nodes: "算力节点",
  services: "推理服务",
  topology: "集群拓扑",
  runs: "实验记录",
  studies: "A/B/N 对照",
  compose: "单次压测",
  activity: "实时动态",
  offline: "离线分析"
};

let _cmdkActiveIdx = 0;
let _cmdkCurrentItems = [];
let _cmdkWired = false;
let _activeHandoff = null;

function parseHashRoute(rawHash) {
  const cleaned = String(rawHash === undefined ? (typeof window !== "undefined" ? window.location.hash : "") : rawHash)
    .replace(/^#/, "");
  const qIdx = cleaned.indexOf("?");
  const viewPart = (qIdx >= 0 ? cleaned.slice(0, qIdx) : cleaned).trim();
  const queryPart = qIdx >= 0 ? cleaned.slice(qIdx + 1) : "";
  const params = {};
  if (queryPart) {
    const sp = new URLSearchParams(queryPart);
    sp.forEach((v, k) => { params[k] = v; });
  }
  return { view: viewPart || "overview", params };
}

function buildHashUrl(view, params) {
  const v = String(view || "overview").replace(/^#/, "") || "overview";
  const entries = Object.entries(params || {}).filter(([, val]) => val !== undefined && val !== null && String(val) !== "");
  if (!entries.length) return "#" + v;
  const sp = new URLSearchParams();
  entries.forEach(([k, val]) => sp.set(k, String(val)));
  return "#" + v + "?" + sp.toString();
}

function setActiveHandoff(targetView, params) {
  const p = params && typeof params === "object" ? params : {};
  if (!p.from && !p.clone && !p.node_id && !p.observe && !p.baseline && !p.model_id) {
    _activeHandoff = null;
    renderHandoffBar(targetView);
    return;
  }
  _activeHandoff = { targetView: String(targetView || ""), params: Object.assign({}, p) };
  renderHandoffBar(targetView);
}

function clearHandoffBar() {
  _activeHandoff = null;
  const host = typeof $ === "function" ? $("view-handoff-bar") : null;
  if (host) {
    host.hidden = true;
    host.innerHTML = "";
  }
}

function _buildHandoffSummaryParts(params) {
  const parts = [];
  if (params.model_id) parts.push("模型 " + params.model_id);
  if (params.platform_id) parts.push("平台 " + params.platform_id);
  if (params.recipe_id) parts.push("配方 " + params.recipe_id);
  if (params.node_id) parts.push("节点 " + params.node_id);
  if (params.port) parts.push("端口 :" + params.port);
  if (params.clone) parts.push("克隆实验 " + params.clone);
  if (params.max_concurrency_cap) parts.push("并发上限 c<=" + params.max_concurrency_cap);
  if (params.baseline) parts.push("基线 " + params.baseline);
  if (params.observe) parts.push("定位节点 " + params.observe);
  if (params.filter) parts.push("筛选 " + params.filter);
  return parts;
}

function renderHandoffBar(targetView) {
  const host = typeof $ === "function" ? $("view-handoff-bar") : null;
  if (!host) return;
  if (!_activeHandoff || (_activeHandoff.targetView && _activeHandoff.targetView !== targetView)) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }
  const params = _activeHandoff.params || {};
  const fromKey = String(params.from || "");
  const fromLabel = _HANDOFF_SOURCE_LABELS[fromKey] || (fromKey || "跨模块");
  const summary = _buildHandoffSummaryParts(params);
  const escFn = typeof escapeHtml === "function" ? escapeHtml : (v) => String(v == null ? "" : v);
  const backBtn = fromKey && _HANDOFF_SOURCE_LABELS[fromKey]
    ? '<button type="button" class="btn btn--secondary btn--small" data-handoff-back="' + escFn(fromKey) + '">← 返回' + escFn(fromLabel) + '</button>'
    : "";
  host.innerHTML =
    '<div class="ib-handoff-main">' +
      '<span class="ib-handoff-badge">来自 · ' + escFn(fromLabel) + '</span>' +
      '<span>' + escFn(summary.length ? summary.join(" · ") : "已透传上下文参数") + '</span>' +
    '</div>' +
    '<div class="ib-handoff-actions">' +
      backBtn +
      '<button type="button" class="btn btn--ghost btn--small" data-handoff-clear="1">清除</button>' +
    '</div>';
  host.hidden = false;
  if (!host.dataset.handoffWired) {
    host.dataset.handoffWired = "1";
    host.addEventListener("click", (ev) => {
      const el = ev.target instanceof Element ? ev.target : null;
      if (!el) return;
      const back = el.closest("[data-handoff-back]");
      if (back) {
        const src = back.getAttribute("data-handoff-back");
        clearHandoffBar();
        if (src && typeof setView === "function") setView(src);
        return;
      }
      if (el.closest("[data-handoff-clear]")) {
        clearHandoffBar();
      }
    });
  }
}

function _isOfflineRuntimeMode() {
  const mode = typeof state !== "undefined" && state && state.health && state.health.runtime_mode;
  return String(mode || "online").toLowerCase() === "offline";
}

function _collectCommandPaletteItems(query) {
  const q = String(query || "").trim().toLowerCase();
  const offline = _isOfflineRuntimeMode();
  const groups = [];
  const metaMap = typeof VIEW_META !== "undefined" && VIEW_META ? VIEW_META : {};

  const navItems = Object.keys(metaMap).map((key) => {
    const meta = metaMap[key] || {};
    const locked = offline && key !== "offline" && key !== "activity";
    return {
      group: "页面导航",
      id: "nav:" + key,
      title: meta.title || key,
      sub: locked ? "离线只读模式受限" : (meta.subtitle || ""),
      tag: locked ? "离线锁定" : "#" + key,
      run: () => { if (typeof setView === "function") setView(key); }
    };
  });

  const actionItems = [
    {
      group: "快捷动作",
      id: "act:refresh",
      title: "刷新集群状态",
      sub: "同步节点、实验、拓扑与场景目录",
      tag: "动作",
      run: () => { if (typeof handleManualRefresh === "function") void handleManualRefresh(); }
    },
    {
      group: "快捷动作",
      id: "act:offline-import",
      title: "导入离线镜像包",
      sub: "跳转到离线分析 Upload-Once 导入页",
      tag: "离线",
      run: () => {
        if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
        else if (typeof setView === "function") setView("offline");
      }
    },
    {
      group: "快捷动作",
      id: "act:offline-compare",
      title: "双快照对比",
      sub: "打开离线分析双批次差异诊断",
      tag: "离线",
      run: () => {
        if (typeof navigateToOffline === "function") navigateToOffline({ tab: "compare" });
        else if (typeof setView === "function") setView("offline");
      }
    }
  ];
  if (!offline) {
    actionItems.unshift({
      group: "快捷动作",
      id: "act:new-compose",
      title: "发起单次压测",
      sub: "进入原子实验工作台生成零流量草稿",
      tag: "压测",
      run: () => { if (typeof setView === "function") setView("compose"); }
    });
  }

  const nodeList = typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : [];
  const nodeItems = nodeList.slice(0, 40).map((n) => ({
    group: "算力节点",
    id: "node:" + n.node_id,
    title: String(n.node_id || ""),
    sub: [n.vendor || "", n.arch || "", n.host_ip || "", n.status || ""].filter(Boolean).join(" · "),
    tag: n.health === "degraded" ? "告警" : (n.health === "warn" ? "预警" : (n.status || "节点")),
    run: () => {
      if (typeof setView === "function") setView("nodes");
      if (typeof openNodeObserve === "function") void openNodeObserve(n.node_id);
      else if (typeof highlightNode === "function") highlightNode(n.node_id);
    }
  }));

  const expList = typeof state !== "undefined" && state && Array.isArray(state.experiments) ? state.experiments : [];
  const expItems = expList.slice(0, 40).map((e) => ({
    group: "实验与服务",
    id: "exp:" + e.experiment_id,
    title: String(e.name || e.experiment_id || ""),
    sub: [e.experiment_id || "", e.model || "", e.status || ""].filter(Boolean).join(" · "),
    tag: e.overall_verdict || "实验",
    run: () => {
      if (typeof setView === "function") setView("runs");
      if (typeof loadExperimentDetail === "function") void loadExperimentDetail(e.experiment_id);
    }
  }));

  const svcList = typeof SVC_STATE !== "undefined" && SVC_STATE && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const svcItems = svcList.slice(0, 30).map((s) => ({
    group: "实验与服务",
    id: "svc:" + s.service_id,
    title: String(s.display_name || s.service_id || ""),
    sub: [s.service_id || "", (s.models || []).join(", "), s.lock_state === "exclusive" ? "整机锁" : ""].filter(Boolean).join(" · "),
    tag: "服务",
    run: () => { if (typeof setView === "function") setView("services"); }
  }));

  const allGroups = [
    ["页面导航", navItems],
    ["快捷动作", actionItems],
    ["算力节点", nodeItems],
    ["实验与服务", expItems.concat(svcItems)]
  ];

  for (const [label, items] of allGroups) {
    const filtered = q
      ? items.filter((it) => (it.title + " " + it.sub + " " + it.tag).toLowerCase().includes(q))
      : items.slice(0, label === "页面导航" ? 10 : 5);
    if (filtered.length) groups.push({ label, items: filtered });
  }
  return groups;
}

function renderCommandPaletteResults(query) {
  const host = typeof $ === "function" ? $("cmdk-results") : null;
  if (!host) return;
  const groups = _collectCommandPaletteItems(query);
  _cmdkCurrentItems = [];
  if (!groups.length) {
    _cmdkActiveIdx = 0;
    host.innerHTML =
      '<div class="cmdk-empty">' +
        '<div>未找到与输入匹配的导航、节点、服务或实验。</div>' +
        '<div style="margin-top:10px;"><button type="button" class="btn btn--secondary btn--small" id="btn-cmdk-reset">清空搜索词</button></div>' +
      '</div>';
    const rst = $("btn-cmdk-reset");
    if (rst) rst.addEventListener("click", () => {
      const inp = $("cmdk-input");
      if (inp) { inp.value = ""; inp.focus(); }
      renderCommandPaletteResults("");
    });
    return;
  }
  const escFn = typeof escapeHtml === "function" ? escapeHtml : (v) => String(v == null ? "" : v);
  const parts = [];
  groups.forEach((g) => {
    parts.push('<div class="cmdk-group-title">' + escFn(g.label) + '</div>');
    g.items.forEach((it) => {
      const idx = _cmdkCurrentItems.length;
      _cmdkCurrentItems.push(it);
      parts.push(
        '<button type="button" role="option" class="cmdk-item' + (idx === _cmdkActiveIdx ? " is-active" : "") + '" data-cmdk-idx="' + idx + '" aria-selected="' + (idx === _cmdkActiveIdx ? "true" : "false") + '">' +
          '<span class="cmdk-item-main">' +
            '<span class="cmdk-item-title">' + escFn(it.title) + '</span>' +
            (it.sub ? '<span class="cmdk-item-sub">' + escFn(it.sub) + '</span>' : '') +
          '</span>' +
          '<span class="cmdk-item-tag">' + escFn(it.tag) + '</span>' +
        '</button>'
      );
    });
  });
  host.innerHTML = parts.join("");
}

function openCommandPalette() {
  const dlg = typeof $ === "function" ? $("cmd-palette-dialog") : null;
  if (!dlg || (typeof state !== "undefined" && !state.connected)) return false;
  _cmdkActiveIdx = 0;
  const inp = $("cmdk-input");
  if (inp) inp.value = "";
  renderCommandPaletteResults("");
  if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
  if (inp && typeof inp.focus === "function") inp.focus();
  return true;
}

function closeCommandPalette() {
  const dlg = typeof $ === "function" ? $("cmd-palette-dialog") : null;
  if (!dlg || !dlg.open) return;
  if (typeof closeDialogSmooth === "function") void closeDialogSmooth(dlg);
  else if (typeof dlg.close === "function") dlg.close();
}

function _executeCommandPaletteIndex(idx) {
  const item = _cmdkCurrentItems[idx];
  if (!item || typeof item.run !== "function") return;
  closeCommandPalette();
  item.run();
}

function initCommandPalette() {
  if (_cmdkWired || typeof document === "undefined") return;
  _cmdkWired = true;
  const trigger = $("btn-open-cmdk");
  if (trigger) trigger.addEventListener("click", () => { openCommandPalette(); });
  const closeBtn = $("btn-cmdk-close");
  if (closeBtn) closeBtn.addEventListener("click", closeCommandPalette);
  const inp = $("cmdk-input");
  if (inp) {
    inp.addEventListener("input", () => {
      _cmdkActiveIdx = 0;
      renderCommandPaletteResults(inp.value);
    });
    inp.addEventListener("keydown", (ev) => {
      if (ev.isComposing) return;
      if (ev.key === "ArrowDown" && _cmdkCurrentItems.length) {
        ev.preventDefault();
        _cmdkActiveIdx = (_cmdkActiveIdx + 1) % _cmdkCurrentItems.length;
        renderCommandPaletteResults(inp.value);
      } else if (ev.key === "ArrowUp" && _cmdkCurrentItems.length) {
        ev.preventDefault();
        _cmdkActiveIdx = (_cmdkActiveIdx - 1 + _cmdkCurrentItems.length) % _cmdkCurrentItems.length;
        renderCommandPaletteResults(inp.value);
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        closeCommandPalette();
      } else if (ev.key === "Enter" && _cmdkCurrentItems.length) {
        ev.preventDefault();
        _executeCommandPaletteIndex(_cmdkActiveIdx);
      }
    });
  }
  const results = $("cmdk-results");
  if (results) {
    results.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-cmdk-idx]") : null;
      if (!btn) return;
      _executeCommandPaletteIndex(Number(btn.getAttribute("data-cmdk-idx")));
    });
  }
}

function wireSidebarCollapseAndTooltip() {
  if (typeof ui === "undefined" || typeof document === "undefined") return;
  const hideSidebarTooltip = () => {
    if (!ui.sidebarTooltip) return;
    ui.sidebarTooltip.classList.remove("is-visible");
    ui.sidebarTooltip.hidden = true;
  };
  const showSidebarTooltip = (el) => {
    if (!ui.sidebarTooltip || document.documentElement.dataset.sidebar !== "collapsed") return;
    const text = el.getAttribute("data-tooltip");
    if (!text) return;
    const badge = el.querySelector(".nav-badge:not([hidden])");
    const meta = badge && badge.textContent ? badge.textContent.trim() : "";
    ui.sidebarTooltip.textContent = "";
    const labelNode = document.createElement("span");
    labelNode.textContent = text;
    ui.sidebarTooltip.appendChild(labelNode);
    if (meta) {
      const metaNode = document.createElement("span");
      metaNode.className = "sidebar-tooltip-meta";
      metaNode.textContent = meta;
      ui.sidebarTooltip.appendChild(metaNode);
    }
    const rect = el.getBoundingClientRect();
    ui.sidebarTooltip.style.top = Math.round(rect.top + rect.height / 2) + "px";
    ui.sidebarTooltip.hidden = false;
    window.requestAnimationFrame(() => {
      if (ui.sidebarTooltip && !ui.sidebarTooltip.hidden) ui.sidebarTooltip.classList.add("is-visible");
    });
  };
  if (ui.btnSidebarToggle) {
    const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || "");
    const shortcutHint = isMac ? "⌘B" : "Ctrl+B";
    const syncSidebarToggle = (collapsed) => {
      document.documentElement.dataset.sidebar = collapsed ? "collapsed" : "expanded";
      ui.btnSidebarToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      const label = collapsed ? "展开左侧菜单" : "收起左侧菜单";
      ui.btnSidebarToggle.setAttribute("aria-label", label);
      ui.btnSidebarToggle.title = label + " (" + shortcutHint + ")";
      if (!collapsed) hideSidebarTooltip();
    };
    const toggleSidebar = () => {
      const next = document.documentElement.dataset.sidebar !== "collapsed";
      syncSidebarToggle(next);
      try { window.localStorage.setItem("inferbench.sidebarCollapsed", next ? "1" : "0"); } catch (_e) {}
    };
    let savedCollapsed = false;
    try { savedCollapsed = window.localStorage.getItem("inferbench.sidebarCollapsed") === "1"; } catch (_e) {}
    syncSidebarToggle(savedCollapsed);
    ui.btnSidebarToggle.addEventListener("click", toggleSidebar);
    document.addEventListener("keydown", (ev) => {
      if (!(ev.metaKey || ev.ctrlKey) || ev.altKey || ev.shiftKey || ev.key.toLowerCase() !== "b") return;
      const t = ev.target;
      if (t instanceof Element && (t.matches("input, textarea, select") || t.isContentEditable)) return;
      if (typeof state !== "undefined" && !state.connected) return;
      ev.preventDefault();
      toggleSidebar();
    });
  }
  if (ui.sidebarRuntimeCard) {
    ui.sidebarRuntimeCard.addEventListener("click", () => {
      if (typeof state !== "undefined" && !state.connected) { if (typeof openConnectScreen === "function") openConnectScreen(); return; }
      const mode = ui.sidebarRuntimeCard.dataset.mode;
      if (typeof setView === "function") setView(mode === "offline" ? "offline" : "activity");
    });
  }
  const sidebarRoot = document.querySelector(".sidebar");
  if (sidebarRoot) {
    sidebarRoot.addEventListener("mouseover", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("[data-tooltip]") : null;
      if (target) showSidebarTooltip(target);
      else hideSidebarTooltip();
    });
    sidebarRoot.addEventListener("mouseleave", hideSidebarTooltip);
    sidebarRoot.addEventListener("focusin", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("[data-tooltip]") : null;
      if (target) showSidebarTooltip(target);
    });
    sidebarRoot.addEventListener("focusout", hideSidebarTooltip);
    const sidebarScroll = sidebarRoot.querySelector(".sidebar-scroll");
    if (sidebarScroll) sidebarScroll.addEventListener("scroll", hideSidebarTooltip, { passive: true });
  }
}

if (typeof globalThis !== "undefined") {
  globalThis.__commandPalette = {
    parseHashRoute,
    buildHashUrl,
    setActiveHandoff,
    renderHandoffBar,
    clearHandoffBar,
    collectItems: _collectCommandPaletteItems,
    renderResults: renderCommandPaletteResults,
    openCommandPalette,
    closeCommandPalette,
  };
}
