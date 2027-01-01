"use strict";
// Shared zero-global-state Host-Grouped Swimlane topology renderer.
// Used by both live (#view-topology) and offline read-only (#view-offline) views.
// Must NOT reference global runtime stores (state, topoData, SVC_STATE, ui, offlineState).

(function initTopoSwimlane(root) {
  function defaultEsc(v) {
    return String(v === undefined || v === null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function attrsToString(attrs) {
    if (!attrs || typeof attrs !== "object") return "";
    const parts = [];
    Object.keys(attrs).forEach((k) => {
      const v = attrs[k];
      if (v === undefined || v === null || v === false) return;
      if (v === true) parts.push(" " + k);
      else parts.push(" " + k + '="' + defaultEsc(v) + '"');
    });
    return parts.join("");
  }

  function processHealth(inst) {
    if (!inst || typeof inst !== "object") {
      return { level: "neutral", dotCls: "is-idle", label: "待探测", reasons: [] };
    }
    const hs = String(inst.health_status || "unknown").toLowerCase();
    const life = String(inst.lifecycle_state || "").toLowerCase();
    const fresh = String(inst.freshness || "").toLowerCase();
    const reasons = [];
    let level = "neutral";
    if (hs === "unhealthy" || hs === "offline" || hs === "failed" || hs === "critical" || hs === "error") {
      level = "danger";
      reasons.push("实例进程异常 (" + hs + ")");
    } else if (hs === "degraded" || hs === "warn" || hs === "warning") {
      level = "warn";
      reasons.push("实例状态降级");
    } else if (hs === "healthy" || hs === "ok" || hs === "online" || hs === "active") {
      level = "ok";
    }
    if (life === "stale" || fresh === "stale") {
      if (level !== "danger") level = "warn";
      reasons.push("拓扑探测已过期");
    } else if (fresh === "aging") {
      if (level !== "danger") level = "warn";
      reasons.push("拓扑探测老化");
    }
    const dotCls = level === "danger" ? "is-danger" : (level === "warn" ? "is-warn" : (level === "ok" ? "is-ok" : "is-idle"));
    const label = level === "danger" ? "异常" : (level === "warn" ? (life === "stale" || fresh === "stale" ? "过期" : "降级") : (level === "ok" ? "健康" : "待探测"));
    return { level, dotCls, label, reasons };
  }

  function deviceIndices(inst) {
    const raw = Array.isArray(inst && inst.physical_device_indices) && inst.physical_device_indices.length
      ? inst.physical_device_indices
      : (Array.isArray(inst && inst.allocated_devices) ? inst.allocated_devices : []);
    const out = [];
    raw.forEach((v) => {
      const m = String(v).match(/\d+/);
      const n = m ? Number(m[0]) : NaN;
      if (Number.isInteger(n) && n >= 0 && n < 64 && !out.includes(n)) out.push(n);
    });
    return out.sort((a, b) => a - b);
  }

  function formatGpuRange(indices) {
    if (!indices || !indices.length) return "";
    const ranges = [];
    let start = indices[0];
    let prev = indices[0];
    for (let i = 1; i < indices.length; i += 1) {
      if (indices[i] === prev + 1) {
        prev = indices[i];
      } else {
        ranges.push(start === prev ? String(start) : (start + "–" + prev));
        start = indices[i];
        prev = indices[i];
      }
    }
    ranges.push(start === prev ? String(start) : (start + "–" + prev));
    return "GPU " + ranges.join(",");
  }

  function parLabel(par) {
    const p = par || {};
    const bits = [];
    if ((p.tp_size || 1) > 1) bits.push("TP" + p.tp_size);
    if ((p.pp_size || 1) > 1) bits.push("PP" + p.pp_size);
    if ((p.dp_size || 1) > 1) bits.push("DP" + p.dp_size);
    if ((p.ep_size || 1) > 1) bits.push("EP" + p.ep_size);
    if (p.dp_rank !== null && p.dp_rank !== undefined) bits.push("r" + p.dp_rank);
    return bits.length ? bits.join("·") : "单卡";
  }

  function roleBucket(inst) {
    const role = String((inst && inst.role) || "unified").toLowerCase();
    const eng = String((inst && inst.engine) || "").toLowerCase();
    if (role.includes("router") || role.includes("gateway") || eng.includes("router")) return "router";
    if (role.includes("prefill")) return "prefill";
    if (role.includes("decode")) return "decode";
    return "unified";
  }

  function sortInstances(arr) {
    return (arr || []).slice().sort((a, b) => {
      const ar = ((a.parallelism || {}).dp_rank ?? 0);
      const br = ((b.parallelism || {}).dp_rank ?? 0);
      if (ar !== br) return ar - br;
      const na = String(a.node_id || "").localeCompare(String(b.node_id || ""));
      if (na !== 0) return na;
      return String(a.instance_id || "").localeCompare(String(b.instance_id || ""));
    });
  }

  function groupByHost(insts) {
    const map = new Map();
    sortInstances(insts).forEach((inst) => {
      const nid = String(inst.node_id || "unknown");
      if (!map.has(nid)) map.set(nid, []);
      map.get(nid).push(inst);
    });
    return Array.from(map.entries()).sort((a, b) => a[0].localeCompare(b[0]));
  }

  function resolveActualCardCount(rawCards, insts) {
    const n = Number(rawCards);
    if (Number.isFinite(n) && n > 0) return Math.floor(n);
    let maxIdx = -1;
    (insts || []).forEach((it) => {
      deviceIndices(it).forEach((d) => { if (d > maxIdx) maxIdx = d; });
    });
    return maxIdx >= 0 ? maxIdx + 1 : 0;
  }

  function renderGpuRackHtml(inst, actualCards, tone, escFn) {
    const e = typeof escFn === "function" ? escFn : defaultEsc;
    const indices = deviceIndices(inst);
    if (!indices.length) {
      const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
      const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target);
      const fallbackTags = [];
      if (hasLg) fallbackTags.push('<span class="topo-micro-pill is-accent">压测入口</span>');
      if (hasMet) fallbackTags.push('<span class="topo-micro-pill">Metrics</span>');
      return fallbackTags.length ? ('<div class="topo-gpu-rack topo-gpu-rack--tags">' + fallbackTags.join("") + '</div>') : "";
    }
    const maxInstIdx = indices[indices.length - 1];
    const needed = Math.max(Number(actualCards) || 0, maxInstIdx + 1);
    const slotCount = Math.min(16, Math.max(1, needed));
    const activeSet = new Set(indices);
    const slotCls = tone === "prefill" ? "is-prefill" : (tone === "decode" ? "is-decode" : "is-unified");
    const slots = [];
    for (let i = 0; i < slotCount; i += 1) {
      slots.push('<span class="topo-gpu-slot' + (activeSet.has(i) ? (" is-on " + slotCls) : "") + '"></span>');
    }
    const highIndices = indices.filter((d) => d >= 16);
    const overflowCount = needed > 16 ? needed - 16 : 0;
    const overflowHtml = overflowCount > 0
      ? ('<span class="topo-gpu-overflow' + (highIndices.length ? (" is-active " + slotCls) : "") + '" title="' +
          e("共 " + needed + " 卡；已分配：[" + indices.join(", ") + "]" + (highIndices.length ? ("（含高位卡 " + formatGpuRange(highIndices) + "）") : "")) +
          '">+' + e(overflowCount) + '</span>')
      : "";
    return '<div class="topo-gpu-rack" title="物理卡归属：[' + e(indices.join(", ")) + ']">' +
      '<span class="topo-gpu-label">' + e(formatGpuRange(indices)) + '</span>' +
      '<div class="topo-gpu-slots" aria-hidden="true">' + slots.join("") + overflowHtml + '</div>' +
    '</div>';
  }

  function renderRouterCardHtml(inst, opts) {
    const o = opts || {};
    const e = typeof o.escFn === "function" ? o.escFn : defaultEsc;
    const ph = typeof o.processHealthFn === "function" ? o.processHealthFn(inst) : processHealth(inst);
    const hi = typeof o.hostInfoFn === "function" ? o.hostInfoFn(inst.node_id, [inst]) : { level: "neutral", hbmTone: "neutral", hbmBadgeText: "", reasons: [] };
    const isStale = inst.lifecycle_state === "stale";
    const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
    const engName = String(inst.engine || "router");
    const hasLg = (inst.endpoints || []).some((ep) => ep.is_loadgen_target);
    const hasMet = (inst.endpoints || []).some((ep) => ep.is_metrics_target);
    const hbmCls = hi.hbmTone === "danger" ? "is-danger" : (hi.hbmTone === "warn" ? "is-warn" : (hi.hbmTone === "ok" ? "is-ok" : ""));
    const hbmTip = (hi.reasons && hi.reasons.length) ? ("宿主 " + inst.node_id + "：" + hi.reasons.join(" · ")) : ("宿主 " + inst.node_id + " 显存峰值");
    const procCls = ph.level === "danger" ? " is-proc-danger" : (ph.level === "warn" ? " is-proc-warn" : "");
    const selected = Boolean(o.selectedId && inst.instance_id === o.selectedId);
    const tip = engName + " · " + inst.node_id + portTxt + (ph.reasons && ph.reasons.length ? (" · " + ph.reasons.join("；")) : "");
    const extra = typeof o.cardAttrsFn === "function" ? o.cardAttrsFn(inst, "router", { selected, ph, hi }) : {};
    const extraCls = extra && extra.className ? (" " + extra.className) : "";
    const attrMap = Object.assign({ "data-trunk-src": inst.instance_id, title: tip }, extra && extra.attrs ? extra.attrs : {});
    return '<article class="topo-swim-card' + procCls + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + extraCls + '"' + attrsToString(attrMap) + '>' +
      '<div class="topo-swim-card-head">' +
        '<div class="topo-swim-card-title"><span class="topo-inst-dot ' + e(ph.dotCls) + '" aria-hidden="true"></span><strong>' + e(engName) + '</strong></div>' +
        (hi.hbmBadgeText ? ('<span class="topo-hbm-pill ' + hbmCls + '" title="' + e(hbmTip) + '">' + e(hi.hbmBadgeText) + '</span>') : "") +
      '</div>' +
      '<div class="topo-swim-card-addr">' + e(inst.node_id + portTxt) + '</div>' +
      '<div class="topo-swim-card-tags">' +
        (hasLg ? '<span class="topo-micro-pill is-accent">压测入口</span>' : "") +
        (hasMet ? '<span class="topo-micro-pill">Metrics</span>' : "") +
        (ph.level === "danger" || ph.level === "warn" ? ('<span class="topo-micro-pill ' + (ph.level === "danger" ? "is-danger" : "is-warn") + '">' + e(ph.label) + '</span>') : "") +
      '</div>' +
    '</article>';
  }

  function renderWorkerCardHtml(inst, actualCards, tone, opts) {
    const o = opts || {};
    const e = typeof o.escFn === "function" ? o.escFn : defaultEsc;
    const ph = typeof o.processHealthFn === "function" ? o.processHealthFn(inst) : processHealth(inst);
    const isStale = inst.lifecycle_state === "stale";
    const par = inst.parallelism || {};
    const portTxt = (inst.listen_ports && inst.listen_ports[0]) ? (":" + inst.listen_ports[0]) : "";
    const hasRank = par.dp_rank !== null && par.dp_rank !== undefined;
    const eng = String(inst.engine || "engine");
    const title = hasRank ? (eng + " · r" + par.dp_rank) : (portTxt ? (eng + " · " + portTxt) : eng);
    const parNoRank = parLabel(Object.assign({}, par, { dp_rank: null }));
    const metaLine = hasRank && portTxt ? (parNoRank + " · " + portTxt) : parNoRank;
    const procCls = ph.level === "danger" ? " is-proc-danger" : (ph.level === "warn" ? " is-proc-warn" : "");
    const selected = Boolean(o.selectedId && inst.instance_id === o.selectedId);
    const statusTag = selected
      ? '<span class="topo-worker-state is-selected">已选中</span>'
      : ('<span class="topo-worker-state is-' + e(ph.level) + '">' + e(ph.label) + '</span>');
    const tip = title + " · " + inst.node_id + portTxt + (ph.reasons && ph.reasons.length ? (" · " + ph.reasons.join("；")) : "");
    const extra = typeof o.cardAttrsFn === "function" ? o.cardAttrsFn(inst, tone, { selected, ph }) : {};
    const extraCls = extra && extra.className ? (" " + extra.className) : "";
    const attrMap = Object.assign({ title: tip }, extra && extra.attrs ? extra.attrs : {});
    return '<article class="topo-worker-card' + procCls + (selected ? " is-selected" : "") + (isStale ? " is-stale" : "") + extraCls + '"' + attrsToString(attrMap) + '>' +
      '<div class="topo-worker-head">' +
        '<div class="topo-worker-title"><span class="topo-inst-dot ' + e(ph.dotCls) + '" aria-hidden="true"></span><strong>' + e(title) + '</strong></div>' +
        statusTag +
      '</div>' +
      '<div class="topo-worker-meta">' + e(metaLine) + '</div>' +
      renderGpuRackHtml(inst, actualCards, tone, e) +
    '</article>';
  }

  function renderHostGroupHtml(nodeId, items, roleTag, tone, opts) {
    const o = opts || {};
    const e = typeof o.escFn === "function" ? o.escFn : defaultEsc;
    const hi = typeof o.hostInfoFn === "function"
      ? o.hostInfoFn(nodeId, items)
      : { nodeId: String(nodeId || "unknown"), level: "neutral", pillText: "", actualCards: resolveActualCardCount(0, items), reasons: [] };
    const actualCards = hi.actualCards !== undefined ? hi.actualCards : resolveActualCardCount(hi.totalCards, items);
    const hostMod = hi.level === "danger" ? " is-host-danger" : (hi.level === "warn" ? " is-host-warn" : (hi.level === "ok" ? " is-host-ok" : ""));
    const hasSelected = Boolean(o.selectedId && items.some((it) => it.instance_id === o.selectedId));
    const metaParts = [items.length + " 实例"];
    if (actualCards > 0) metaParts.push(actualCards + "× GPU");
    const pillCls = hi.level === "danger" ? "is-danger" : (hi.level === "warn" ? "is-warn" : (hi.level === "ok" ? "is-ok" : ""));
    const pillTip = (hi.reasons && hi.reasons.length) ? ("宿主 " + hi.nodeId + "：" + hi.reasons.join(" · ")) : ("宿主 " + hi.nodeId);
    const serverIcon = '<svg class="topo-host-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2" y="4" width="20" height="7" rx="1.5"/><rect x="2" y="13" width="20" height="7" rx="1.5"/></svg>';
    const singleCls = items.length === 1 ? " is-single" : "";
    const hostExtra = typeof o.hostAttrsFn === "function" ? o.hostAttrsFn(hi.nodeId, hi) : {};
    const hostExtraCls = hostExtra && hostExtra.className ? (" " + hostExtra.className) : "";
    const headAttrs = attrsToString(hostExtra && hostExtra.headAttrs ? hostExtra.headAttrs : {});
    const cards = items.map((inst) => renderWorkerCardHtml(inst, actualCards, tone, o)).join("");
    return '<section class="topo-host-group' + hostMod + (hasSelected ? " has-selected" : "") + '" data-trunk-dst="' + e((roleTag || tone) + ":" + hi.nodeId) + '" data-host-id="' + e(hi.nodeId) + '">' +
      '<header class="topo-host-group-head' + hostExtraCls + '"' + headAttrs + '>' +
        '<div class="topo-host-group-id">' + serverIcon + '<strong>' + e(hi.nodeId) + '</strong><span>· ' + e(metaParts.join(" · ")) + '</span></div>' +
        (hi.pillText ? ('<span class="topo-host-alert-pill ' + pillCls + '" title="' + e(pillTip) + '">' + e(hi.pillText) + '</span>') : "") +
      '</header>' +
      '<div class="topo-host-group-body' + singleCls + '">' + cards + '</div>' +
    '</section>';
  }

  function renderTrunkColHtml(srcCount, dstCount, cfg, escFn) {
    const e = typeof escFn === "function" ? escFn : defaultEsc;
    const o = cfg || {};
    const kind = o.kind === "kv" ? "kv" : "http";
    const label = o.label || (kind === "kv" ? "KV 总线" : "HTTP");
    const W = kind === "kv" ? 104 : 72;
    const H = Math.max(180, Math.max(srcCount, dstCount, 1) * 116);
    const cx = Math.round(W / 2);
    const ys = (n) => {
      if (n <= 1) return [Math.round(H / 2)];
      const pad = Math.round(H * 0.24);
      const step = (H - pad * 2) / (n - 1);
      return Array.from({ length: n }, (_, i) => Math.round(pad + i * step));
    };
    const srcYs = ys(Math.max(1, srcCount));
    const dstYs = ys(Math.max(1, dstCount));
    const allYs = srcYs.concat(dstYs);
    const minY = Math.min(...allYs);
    const maxY = Math.max(...allYs);
    const strokeMain = kind === "kv" ? "var(--cyan)" : "var(--accent)";
    const strokeMuted = "var(--border-strong)";
    const activeSrc = new Set(Array.isArray(o.activeSrcIdx) ? o.activeSrcIdx : []);
    const activeDst = new Set(Array.isArray(o.activeDstIdx) ? o.activeDstIdx : []);
    const srcPaths = srcYs.map((y, idx) => {
      const hi = activeSrc.has(idx) || (activeSrc.size === 0 && idx === 0);
      return '<path data-src-idx="' + idx + '" d="M 0 ' + y + ' L ' + cx + ' ' + y + '" stroke="' + (hi ? strokeMain : strokeMuted) + '" stroke-width="' + (hi ? "2.1" : "1.6") + '" fill="none" />' +
        '<circle data-src-dot="' + idx + '" cx="' + cx + '" cy="' + y + '" r="' + (hi ? "3.5" : "2.8") + '" fill="' + (hi ? strokeMain : "var(--ink-tertiary)") + '" />';
    }).join("");
    const dstPaths = dstYs.map((y, idx) => {
      const hi = activeDst.has(idx) || (activeDst.size === 0 && idx === 0);
      const col = hi ? strokeMain : strokeMuted;
      return '<path data-dst-idx="' + idx + '" d="M ' + cx + ' ' + y + ' L ' + W + ' ' + y + '" stroke="' + col + '" stroke-width="' + (hi ? "2.1" : "1.6") + '" fill="none" />' +
        '<polygon data-dst-arr="' + idx + '" points="' + (W - 6) + ',' + (y - 4) + ' ' + W + ',' + y + ' ' + (W - 6) + ',' + (y + 4) + '" fill="' + col + '" />';
    }).join("");
    const spineDash = kind === "kv" ? ' stroke-dasharray="5 4"' : "";
    const linkCount = Math.max(1, srcCount) * Math.max(1, dstCount);
    const tip = o.title || (label + " · 聚合 " + linkCount + " 组逻辑链路");
    return '<div class="topo-trunk-col topo-trunk-col--' + kind + '" data-trunk-col="' + kind + '" data-trunk-src-side="' + e(o.srcSide || "") + '" data-trunk-dst-side="' + e(o.dstSide || "") + '" data-trunk-w="' + W + '" title="' + e(tip) + '">' +
      '<svg class="topo-trunk-svg" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" aria-hidden="true">' +
        '<line class="topo-trunk-spine" x1="' + cx + '" y1="' + minY + '" x2="' + cx + '" y2="' + maxY + '" stroke="' + (kind === "kv" ? "var(--cyan-border)" : "var(--border-strong)") + '" stroke-width="2.5"' + spineDash + ' />' +
        srcPaths + dstPaths +
      '</svg>' +
      '<span class="topo-trunk-pill topo-trunk-pill--' + kind + '">' + e(label) + '</span>' +
    '</div>';
  }

  function renderClusterStageHtml(group, opts) {
    const o = opts || {};
    const e = typeof o.escFn === "function" ? o.escFn : defaultEsc;
    const routers = sortInstances(group.routers || []);
    const prefills = sortInstances(group.prefills || []);
    const decodes = sortInstances(group.decodes || []);
    const unified = sortInstances(group.unified || []);
    const isPD = prefills.length > 0 || decodes.length > 0;
    const totalInsts = routers.length + prefills.length + decodes.length + unified.length;
    const stageRole = o.stageRole || (group.title || "集群") + " 拓扑关系图";
    const headerHtml = o.showStageHeader
      ? '<div class="topo-stage-head">' +
          '<div class="topo-stage-title-row"><strong>' + e(group.title || "逻辑集群") + '</strong>' +
          (group.archLabel ? ('<span class="topo-micro-pill is-accent">' + e(group.archLabel) + '</span>') : "") +
          (group.backend ? ('<span class="topo-micro-pill">' + e(String(group.backend).toUpperCase()) + '</span>') : "") +
          '</div>' +
          '<span class="topo-stage-meta">' + e(group.subtitle || (totalInsts + " 实例")) + '</span>' +
        '</div>'
      : "";

    const rActiveSrc = o.selectedId ? routers.map((r, i) => (r.instance_id === o.selectedId ? i : -1)).filter((i) => i >= 0) : [];
    const routerCol = routers.length
      ? '<div class="topo-swim-col topo-swim-col--router" data-side="router">' +
          '<div class="topo-col-head"><span><span class="topo-col-dot is-router"></span><span>北向路由 / 网关 (' + routers.length + ')</span></span></div>' +
          '<div class="topo-router-stack">' + routers.map((r) => renderRouterCardHtml(r, o)).join("") + '</div>' +
        '</div>'
      : "";

    let gridHtml = "";
    let hybridHtml = "";
    if (isPD) {
      const pHosts = groupByHost(prefills);
      const dHosts = groupByHost(decodes);
      const pActiveDst = o.selectedId ? pHosts.map(([, its], i) => (its.some((x) => x.instance_id === o.selectedId) ? i : -1)).filter((i) => i >= 0) : [];
      const dActiveDst = o.selectedId ? dHosts.map(([, its], i) => (its.some((x) => x.instance_id === o.selectedId) ? i : -1)).filter((i) => i >= 0) : [];
      const kvLbl = (group.backend ? String(group.backend).toUpperCase() + " " : (group.hasRdma ? "RDMA " : "")) + "KV 总线";
      const pCol = prefills.length
        ? '<div class="topo-swim-col" data-side="prefill">' +
            '<div class="topo-col-head"><span><span class="topo-col-dot is-prefill"></span><span>Prefill 计算池 (' + prefills.length + ')</span></span></div>' +
            '<div class="topo-host-stack">' + pHosts.map(([nid, its]) => renderHostGroupHtml(nid, its, "prefill", "prefill", o)).join("") + '</div>' +
          '</div>'
        : "";
      const dCol = decodes.length
        ? '<div class="topo-swim-col" data-side="decode">' +
            '<div class="topo-col-head"><span><span class="topo-col-dot is-decode"></span><span>Decode 生成池 (' + decodes.length + ')</span></span></div>' +
            '<div class="topo-host-stack">' + dHosts.map(([nid, its]) => renderHostGroupHtml(nid, its, "decode", "decode", o)).join("") + '</div>' +
          '</div>'
        : "";
      const parts = [];
      if (routerCol) parts.push(routerCol);
      if (routerCol && pCol) parts.push(renderTrunkColHtml(routers.length, pHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "prefill", activeSrcIdx: rActiveSrc, activeDstIdx: pActiveDst }, e));
      if (pCol) parts.push(pCol);
      if (pCol && dCol) parts.push(renderTrunkColHtml(pHosts.length, dHosts.length, { kind: "kv", label: kvLbl, srcSide: "prefill", dstSide: "decode", activeSrcIdx: pActiveDst, activeDstIdx: dActiveDst }, e));
      if (dCol) parts.push(dCol);
      if (!pCol && routerCol && dCol) {
        parts.splice(1, 0, renderTrunkColHtml(routers.length, dHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "decode", activeSrcIdx: rActiveSrc, activeDstIdx: dActiveDst }, e));
      }
      const laneCount = (routerCol ? 1 : 0) + (pCol ? 1 : 0) + (dCol ? 1 : 0);
      let gridCls = "topo-swim-grid topo-swim-grid--single";
      if (laneCount === 3) gridCls = "topo-swim-grid topo-swim-grid--pd";
      else if (laneCount === 2 && !routerCol) gridCls = "topo-swim-grid topo-swim-grid--pd is-no-router";
      else if (laneCount === 2) gridCls = "topo-swim-grid";
      gridHtml = '<div class="' + gridCls + '">' + parts.join("") + '</div>';

      if (unified.length) {
        const uHosts = groupByHost(unified);
        hybridHtml = '<div class="topo-swim-hybrid-unified" data-side="unified-hybrid">' +
          '<div class="topo-col-head"><span><span class="topo-col-dot is-unified"></span><span>统一推理补充池 (' + unified.length + ')</span></span><span class="topo-col-hint">混合 PD 集群内保留展示</span></div>' +
          '<div class="topo-host-stack">' + uHosts.map(([nid, its]) => renderHostGroupHtml(nid, its, "unified", "unified", o)).join("") + '</div>' +
        '</div>';
      }
    } else {
      const uHosts = groupByHost(unified);
      const uTitle = group.unifiedTitle || "工作池";
      const uActiveDst = o.selectedId ? uHosts.map(([, its], i) => (its.some((x) => x.instance_id === o.selectedId) ? i : -1)).filter((i) => i >= 0) : [];
      const uCol = uHosts.length
        ? '<div class="topo-swim-col" data-side="unified">' +
            '<div class="topo-col-head"><span><span class="topo-col-dot is-unified"></span><span>' + e(uTitle) + ' (' + unified.length + ') · 按物理宿主机分组</span></span><span class="topo-col-hint">宿主告警已上提至主机头栏</span></div>' +
            '<div class="topo-host-stack">' + uHosts.map(([nid, its]) => renderHostGroupHtml(nid, its, "unified", "unified", o)).join("") + '</div>' +
          '</div>'
        : "";
      const gridCls = (routerCol && uCol) ? "topo-swim-grid" : "topo-swim-grid topo-swim-grid--single";
      gridHtml = '<div class="' + gridCls + '">' +
        routerCol +
        (routerCol && uCol ? renderTrunkColHtml(routers.length, uHosts.length, { kind: "http", label: "HTTP", srcSide: "router", dstSide: "unified", activeSrcIdx: rActiveSrc, activeDstIdx: uActiveDst }, e) : "") +
        uCol +
      '</div>';
    }

    return '<div class="topo-swim-stage" role="group"' + (o.roleDesc ? (' aria-roledescription="' + e(o.roleDesc) + '"') : "") + ' aria-label="' + e(stageRole) + '">' +
      headerHtml + gridHtml + hybridHtml +
    '</div>';
  }

  function alignTrunkSvgs(rootEl) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return;
    rootEl.querySelectorAll("[data-trunk-col]").forEach((col) => {
      const grid = col.closest(".topo-swim-grid");
      const svg = col.querySelector(".topo-trunk-svg");
      if (!grid || !svg || typeof col.getBoundingClientRect !== "function") return;
      const cRect = col.getBoundingClientRect();
      if (!cRect.width || !cRect.height) return;
      const srcSide = col.getAttribute("data-trunk-src-side");
      const dstSide = col.getAttribute("data-trunk-dst-side");
      const srcCol = srcSide ? grid.querySelector('[data-side="' + srcSide + '"]') : null;
      const dstCol = dstSide ? grid.querySelector('[data-side="' + dstSide + '"]') : null;
      if (!srcCol || !dstCol) return;
      const relMidY = (el) => {
        const r = el.getBoundingClientRect();
        return Math.round(r.top + r.height / 2 - cRect.top);
      };
      const srcYs = Array.from(srcCol.querySelectorAll("[data-trunk-src], .topo-host-group")).map(relMidY);
      const dstYs = Array.from(dstCol.querySelectorAll("[data-trunk-dst], .topo-host-group")).map(relMidY);
      if (!srcYs.length || !dstYs.length) return;
      const W = Math.round(cRect.width);
      const H = Math.round(cRect.height);
      const cx = Math.round(W / 2);
      svg.setAttribute("viewBox", "0 0 " + W + " " + H);
      const minY = Math.min(...srcYs, ...dstYs);
      const maxY = Math.max(...srcYs, ...dstYs);
      const spine = svg.querySelector(".topo-trunk-spine");
      if (spine) { spine.setAttribute("x1", String(cx)); spine.setAttribute("x2", String(cx)); spine.setAttribute("y1", String(minY)); spine.setAttribute("y2", String(maxY)); }
      srcYs.forEach((y, i) => {
        const p = svg.querySelector('[data-src-idx="' + i + '"]');
        const d = svg.querySelector('[data-src-dot="' + i + '"]');
        if (p) p.setAttribute("d", "M 0 " + y + " L " + cx + " " + y);
        if (d) { d.setAttribute("cx", String(cx)); d.setAttribute("cy", String(y)); }
      });
      dstYs.forEach((y, i) => {
        const p = svg.querySelector('[data-dst-idx="' + i + '"]');
        const a = svg.querySelector('[data-dst-arr="' + i + '"]');
        if (p) p.setAttribute("d", "M " + cx + " " + y + " L " + W + " " + y);
        if (a) a.setAttribute("points", (W - 6) + "," + (y - 4) + " " + W + "," + y + " " + (W - 6) + "," + (y + 4));
      });
      const pill = col.querySelector(".topo-trunk-pill");
      if (pill) pill.style.top = Math.round((minY + maxY) / 2) + "px";
    });
  }

  function observeTrunkAlignment(rootEl) {
    if (!rootEl) return;
    const schedule = () => {
      if (rootEl.__topoTrunkRaf) return;
      const run = () => {
        rootEl.__topoTrunkRaf = 0;
        alignTrunkSvgs(rootEl);
      };
      if (typeof requestAnimationFrame === "function") {
        rootEl.__topoTrunkRaf = requestAnimationFrame(run);
      } else {
        rootEl.__topoTrunkRaf = setTimeout(run, 0);
      }
    };
    schedule();
    if (rootEl.__topoTrunkRO) return;
    if (typeof ResizeObserver === "function") {
      const ro = new ResizeObserver(schedule);
      ro.observe(rootEl);
      rootEl.__topoTrunkRO = ro;
    } else if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      const onResize = () => schedule();
      window.addEventListener("resize", onResize);
      rootEl.__topoTrunkRO = { disconnect: () => window.removeEventListener("resize", onResize) };
    }
  }

  const api = {
    processHealth,
    deviceIndices,
    formatGpuRange,
    parLabel,
    roleBucket,
    sortInstances,
    groupByHost,
    resolveActualCardCount,
    renderGpuRackHtml,
    renderRouterCardHtml,
    renderWorkerCardHtml,
    renderHostGroupHtml,
    renderTrunkColHtml,
    renderClusterStageHtml,
    alignTrunkSvgs,
    observeTrunkAlignment,
  };
  root.InferBenchTopoSwimlane = api;
  if (typeof globalThis !== "undefined") globalThis.InferBenchTopoSwimlane = api;
})(typeof window !== "undefined" ? window : globalThis);
