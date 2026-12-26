"use strict";
// Isolated offline snapshot mirror manager, global isolation banner, and dual-snapshot diff view.
// Uses strictly /v1/offline-snapshots/* endpoints and isolated state.offline namespace.

if (typeof state === "object" && state && !state.offline) {
  state.offline = {
    activeSnapshotId: "",
    snapshots: [],
    overview: null,
    cache: {},
    pendingNodeId: ""
  };
}

let _offSnapshotsLoadPromise = null;
let _offEditTargetId = "";
let _offDeleteTargetId = "";
let _offChartSeq = 0;
let _offDiffSeq = 0;
const _offChartRegistry = Object.create(null);

function _offEsc(val) {
  if (typeof escapeHtml === "function") return escapeHtml(val);
  return String(val === undefined || val === null ? "" : val)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function _offFmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
  return (n / (1024 * 1024)).toFixed(2) + " MiB";
}

function _offFmtNs(ns) {
  const v = Number(ns || 0);
  if (!Number.isFinite(v) || v <= 0) return "—";
  const d = new Date(v / 1e6);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n) => (n < 10 ? "0" + n : String(n));
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
    pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
}

function _offFmtIso(iso) {
  if (!iso) return "—";
  const ms = Date.parse(String(iso));
  if (!Number.isFinite(ms)) return String(iso).slice(0, 19);
  return _offFmtNs(ms * 1e6);
}

function _offFmtNum(val, suffix, digits) {
  if (val === null || val === undefined || val === "") return "—";
  const n = Number(val);
  if (!Number.isFinite(n)) return "—";
  const dec = typeof digits === "number" ? digits : 2;
  const text = Number.isInteger(n) && dec === 0 ? String(n) : n.toFixed(dec).replace(/\.?0+$/, "");
  return text + (suffix || "");
}

function _offFmtDelta(val, suffix, invertGood) {
  if (val === null || val === undefined || val === "") return "—";
  const n = Number(val);
  if (!Number.isFinite(n)) return "—";
  if (Math.abs(n) < 1e-6) return "0" + (suffix || "");
  const sign = n > 0 ? "+" : "";
  const cls = invertGood === "neutral"
    ? "off-delta--neutral"
    : ((n > 0) ? (invertGood ? "off-delta--down" : "off-delta--up") : (invertGood ? "off-delta--up" : "off-delta--down"));
  return '<span class="' + cls + '">' + sign + _offEsc(_offFmtNum(n, suffix, 2)) + '</span>';
}

function getActiveOfflineSnapshot() {
  const list = (state.offline && state.offline.snapshots) || [];
  const sid = (state.offline && state.offline.activeSnapshotId) || "";
  return list.find((s) => String(s.snapshot_id) === sid) || null;
}

function renderOfflineIsolationBanner() {
  const banner = $("offline-isolation-banner");
  if (!banner) return;
  const view = String(state.view || "");
  const isOfflineView = view.startsWith("offline-");
  banner.hidden = !isOfflineView;
  if (!isOfflineView) return;
  banner.querySelectorAll(".offline-tab-btn[data-view-target]").forEach((btn) => {
    const active = btn.getAttribute("data-view-target") === view;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-current", active ? "page" : "false");
  });
  const snap = getActiveOfflineSnapshot();
  const sel = $("offline-banner-select");
  if (sel) {
    const list = (state.offline && state.offline.snapshots) || [];
    sel.innerHTML = list.length
      ? list.map((s) => '<option value="' + _offEsc(s.snapshot_id) + '"' +
          (snap && s.snapshot_id === snap.snapshot_id ? " selected" : "") + '>' +
          _offEsc(s.display_name) + ' (' + _offEsc(s.source_cluster) + ')</option>').join("")
      : '<option value="">尚未导入离线镜像</option>';
  }
  const metaEl = $("offline-banner-meta");
  const ipBadge = $("offline-banner-ip-badge");
  if (snap) {
    if (metaEl) {
      metaEl.textContent = "来源集群 " + snap.source_cluster + " · 数据窗口 " +
        _offFmtNs(snap.data_min_ts_ns) + " ~ " + _offFmtNs(snap.data_max_ts_ns);
    }
    if (ipBadge) {
      ipBadge.textContent = snap.contains_real_ips ? "含真实 IP（内网）" : "已脱敏";
      ipBadge.className = "offline-badge " + (snap.contains_real_ips ? "offline-badge--warn" : "offline-badge--ok");
    }
  } else {
    if (metaEl) metaEl.textContent = "请先在「离线镜像中心」导入 .tar.gz 快照包";
    if (ipBadge) {
      ipBadge.textContent = "无活跃镜像";
      ipBadge.className = "offline-badge";
    }
  }
}

function renderOfflineActiveKpis() {
  const host = $("offline-active-kpis");
  if (!host) return;
  const snap = getActiveOfflineSnapshot();
  if (!snap) {
    host.innerHTML = '<div class="muted-note">尚未选择离线镜像。</div>';
    return;
  }
  const summary = (snap.stats && snap.stats.summary) || {};
  const fs = snap.filter_summary || summary.filter_stats || {};
  const granLabel = summary.summary_granularity ? "（" + summary.summary_granularity + " 加权）" : "";
  host.innerHTML =
    '<div class="fe-preview-grid offline-kpi-grid">' +
      '<div><strong>' + _offEsc(summary.online_nodes || 0) + ' / ' + _offEsc(summary.node_count || 0) + '</strong><span>在线 / 节点</span></div>' +
      '<div><strong>' + _offEsc(summary.total_cards || 0) + ' 卡</strong><span>HBM ' + _offEsc(summary.total_hbm_gib || "—") + ' GiB</span></div>' +
      '<div><strong>' + _offEsc(_offFmtNum(summary.avg_hbm_peak_pct, "%")) + '</strong><span>加权 HBM 峰值均值' + _offEsc(granLabel) + '</span></div>' +
      '<div><strong>' + _offEsc(_offFmtNum(summary.avg_kv_cache_pct, "%")) + '</strong><span>加权 KV Cache 均值' + _offEsc(granLabel) + '</span></div>' +
      '<div><strong>' + _offEsc(summary.highlight_window_count || 0) + ' 窗</strong><span>异常切片 · Retracted ' + _offEsc(_offFmtNum(summary.retracted_delta_total, "", 0)) + '</span></div>' +
      '<div><strong>' + _offEsc(fs.pruned_false_instances || 0) + ' / ' + _offEsc(fs.pruned_noise_containers || 0) + '</strong><span>剔除虚假实例 / 噪音容器</span></div>' +
    '</div>';
}

async function selectOfflineSnapshot(snapshotId) {
  state.offline.activeSnapshotId = String(snapshotId || "");
  state.offline.cache = {};
  state.offline.overview = null;
  renderOfflineIsolationBanner();
  renderOfflineActiveKpis();
  if (state.view === "offline-snapshots") renderOfflineSnapshotList();
  else if (state.view === "offline-nodes" && typeof loadOfflineNodesView === "function") void loadOfflineNodesView();
  else if (state.view === "offline-services" && typeof loadOfflineServicesView === "function") void loadOfflineServicesView();
  else if (state.view === "offline-topology" && typeof loadOfflineTopologyView === "function") void loadOfflineTopologyView();
}

async function loadOfflineSnapshots() {
  if (!state.connected) return [];
  if (_offSnapshotsLoadPromise) return _offSnapshotsLoadPromise;
  _offSnapshotsLoadPromise = (async () => {
    try {
      const resp = await fetchJson("/v1/offline-snapshots");
      const list = Array.isArray(resp.snapshots) ? resp.snapshots : [];
      state.offline.snapshots = list;
      const badge = $("nav-offline-badge");
      if (badge) {
        badge.textContent = String(list.length);
        badge.hidden = list.length === 0;
      }
      if (!state.offline.activeSnapshotId && list.length) {
        state.offline.activeSnapshotId = String(list[0].snapshot_id);
      } else if (state.offline.activeSnapshotId && !list.some((s) => s.snapshot_id === state.offline.activeSnapshotId)) {
        state.offline.activeSnapshotId = list.length ? String(list[0].snapshot_id) : "";
      }
      renderOfflineIsolationBanner();
      renderOfflineActiveKpis();
      renderOfflineSnapshotList();
      renderOfflineDiffSelectors();
      return list;
    } catch (err) {
      const box = $("offline-snapshot-list");
      if (box) box.innerHTML = '<div class="muted-note">加载离线镜像列表失败：' + _offEsc(err.message || err) + '</div>';
      return [];
    } finally {
      _offSnapshotsLoadPromise = null;
    }
  })();
  return _offSnapshotsLoadPromise;
}

function renderOfflineSnapshotList() {
  const box = $("offline-snapshot-list");
  if (!box) return;
  const list = state.offline.snapshots || [];
  if (!list.length) {
    box.innerHTML = '<div class="offline-empty-state">尚未导入任何离线算力/服务/拓扑镜像。<br/>可在「算力节点 / 推理服务 / 集群拓扑」点击「导出离线分析包」生成 <code>inferbench_fleet_mirror_*.tar.gz</code> 后在此导入。</div>';
    return;
  }
  const activeId = state.offline.activeSnapshotId;
  box.innerHTML = list.map((s) => {
    const st = s.stats || {};
    const fs = s.filter_summary || {};
    const isAct = s.snapshot_id === activeId;
    return '<article class="offline-snap-card' + (isAct ? " is-active" : "") + '" data-snap-id="' + _offEsc(s.snapshot_id) + '">' +
      '<div class="offline-snap-head">' +
        '<div><strong>' + _offEsc(s.display_name) + '</strong> ' +
          '<span class="offline-badge offline-badge--ro">离线只读</span> ' +
          '<span class="offline-badge ' + (s.contains_real_ips ? "offline-badge--warn" : "offline-badge--ok") + '">' +
            (s.contains_real_ips ? "含真实 IP" : "已脱敏") + '</span></div>' +
        '<div class="offline-snap-actions">' +
          '<button class="btn btn--small ' + (isAct ? "btn--accent" : "btn--secondary") + '" type="button" data-off-activate="' + _offEsc(s.snapshot_id) + '">' + (isAct ? "当前分析" : "设为当前") + '</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-off-open-view="offline-nodes" data-off-snap-id="' + _offEsc(s.snapshot_id) + '">节点</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-off-open-view="offline-services" data-off-snap-id="' + _offEsc(s.snapshot_id) + '">服务</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-off-open-view="offline-topology" data-off-snap-id="' + _offEsc(s.snapshot_id) + '">拓扑</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-off-edit="' + _offEsc(s.snapshot_id) + '">编辑</button>' +
          '<button class="btn btn--danger-ghost btn--small" type="button" data-off-del="' + _offEsc(s.snapshot_id) + '">删除</button>' +
        '</div>' +
      '</div>' +
      '<div class="offline-snap-meta">' +
        '<span>集群 <code>' + _offEsc(s.source_cluster) + '</code></span>' +
        '<span>窗口 ' + _offEsc(_offFmtNs(s.data_min_ts_ns)) + ' ~ ' + _offEsc(_offFmtNs(s.data_max_ts_ns)) + '</span>' +
        '<span>体积 ' + _offEsc(_offFmtBytes(s.size_bytes)) + '</span>' +
      '</div>' +
      '<div class="offline-snap-stats">' +
        '<span>节点 ' + _offEsc(st.nodes || 0) + '</span>' +
        '<span>服务 ' + _offEsc(st.services || 0) + '</span>' +
        '<span>合规实例 ' + _offEsc(st.topology_instances || 0) + ' (剔除虚假 ' + _offEsc(fs.pruned_false_instances || 0) + ')</span>' +
        '<span>节点 15m/1m 桶 ' + _offEsc(st.rollup_15m_rows || 0) + ' / ' + _offEsc(st.rollup_1m_rows || 0) + '</span>' +
        '<span>服务桶 ' + _offEsc(st.service_rollup_rows || 0) + '</span>' +
        '<span>异常切片 ' + _offEsc(st.highlight_windows || 0) + '窗</span>' +
        '<span>关联实验 ' + _offEsc(st.linked_experiments || 0) + '</span>' +
      '</div>' +
      (s.notes ? '<div class="offline-snap-notes">备注：' + _offEsc(s.notes) + '</div>' : "") +
    '</article>';
  }).join("");
}

function renderOfflineDiffSelectors() {
  const leftSel = $("offline-diff-left");
  const rightSel = $("offline-diff-right");
  const diffBtn = $("btn-offline-diff-run");
  const out = $("offline-diff-result");
  if (!leftSel || !rightSel) return;
  const prevLeft = leftSel.value;
  const prevRight = rightSel.value;
  const list = state.offline.snapshots || [];
  const idSet = new Set(list.map((s) => String(s.snapshot_id)));
  const opts = list.map((s) => '<option value="' + _offEsc(s.snapshot_id) + '">' + _offEsc(s.display_name) + ' (' + _offEsc(s.source_cluster) + ')</option>').join("");
  leftSel.innerHTML = opts;
  rightSel.innerHTML = opts;
  const canDiff = list.length >= 2;
  leftSel.disabled = !canDiff;
  rightSel.disabled = !canDiff;
  if (diffBtn) diffBtn.disabled = !canDiff;
  if (canDiff) {
    if (prevLeft && prevRight && prevLeft !== prevRight && idSet.has(prevLeft) && idSet.has(prevRight)) {
      leftSel.value = prevLeft;
      rightSel.value = prevRight;
    } else {
      leftSel.value = list[1].snapshot_id;
      rightSel.value = list[0].snapshot_id;
    }
    if (out && out.dataset.offDiffHint === "1") {
      out.innerHTML = "";
      delete out.dataset.offDiffHint;
    }
  } else if (out && (!out.innerHTML.trim() || out.dataset.offDiffHint === "1")) {
    out.dataset.offDiffHint = "1";
    out.innerHTML = '<div class="muted-note">至少导入 2 个离线镜像后可执行对比。</div>';
  }
}

function _renderDiffChangeSection(title, block, idKey) {
  const added = (block && block.added) || [];
  const removed = (block && block.removed) || [];
  const changed = (block && block.changed) || [];
  if (!added.length && !removed.length && !changed.length) return "";
  const lines = [];
  added.forEach((it) => {
    const label = typeof it === "string" ? it : (it.display_name || it[idKey] || JSON.stringify(it));
    lines.push('<li><span class="offline-badge offline-badge--ok">新增</span> <code>' + _offEsc(label) + '</code></li>');
  });
  removed.forEach((it) => {
    const label = typeof it === "string" ? it : (it.display_name || it[idKey] || JSON.stringify(it));
    lines.push('<li><span class="offline-badge offline-badge--warn">移除</span> <code>' + _offEsc(label) + '</code></li>');
  });
  changed.forEach((it) => {
    const label = it.display_name || it[idKey] || "";
    const diffs = it.changes || it.fields || {};
    const detail = Object.keys(diffs).map((k) => {
      const c = diffs[k];
      return c && typeof c === "object" && ("left" in c || "right" in c)
        ? k + ": " + _offEsc(c.left) + " → " + _offEsc(c.right)
        : k + ": " + _offEsc(JSON.stringify(c));
    }).join("；");
    lines.push('<li><span class="offline-badge offline-badge--ro">变更</span> <code>' + _offEsc(label) + '</code>' + (detail ? ' — ' + detail : '') + '</li>');
  });
  return '<details open><summary>' + _offEsc(title) + '变更明细（+' + added.length + ' / -' + removed.length + ' / ~' + changed.length + '）</summary>' +
    '<ul class="off-event-list">' + lines.join("") + '</ul></details>';
}

async function runOfflineSnapshotDiff() {
  const leftId = ($("offline-diff-left") && $("offline-diff-left").value) || "";
  const rightId = ($("offline-diff-right") && $("offline-diff-right").value) || "";
  const out = $("offline-diff-result");
  const diffBtn = $("btn-offline-diff-run");
  if (!out) return;
  if (!leftId || !rightId) {
    out.innerHTML = '<div class="muted-note">请先选择两个需要对比的离线镜像。</div>';
    return;
  }
  if (leftId === rightId) {
    out.innerHTML = '<div class="offline-warn-line">左右两侧选择了同一个离线镜像，请选择两个不同的镜像执行对比。</div>';
    return;
  }
  const seq = ++_offDiffSeq;
  if (diffBtn) diffBtn.disabled = true;
  out.innerHTML = '<div class="muted-note">正在计算双快照差异…</div>';
  try {
    const d = await fetchJson("/v1/offline-snapshots/compare?left=" + encodeURIComponent(leftId) + "&right=" + encodeURIComponent(rightId));
    if (seq !== _offDiffSeq) return;
    const nm = (d.nodes && d.nodes.metrics) || [];
    const sm = (d.services && d.services.metrics) || [];
    const topo = d.topology || {};
    const changeDetails = _renderDiffChangeSection("节点", d.nodes, "node_id") +
      _renderDiffChangeSection("服务", d.services, "service_id");
    const fmtHitPct = (v) => (v === null || v === undefined || !Number.isFinite(Number(v))) ? "—" : (Number(v) * 100).toFixed(1) + "%";
    const fmtHitDelta = (l, r) => {
      if (l === null || l === undefined || r === null || r === undefined) return "—";
      const dl = (Number(r) - Number(l)) * 100;
      return _offFmtDelta(dl, "%", true);
    };
    const spanHours = (meta) => {
      const s = Number(meta && meta.data_min_ts_ns || 0);
      const e = Number(meta && meta.data_max_ts_ns || 0);
      return e > s ? (e - s) / 3.6e12 : 0;
    };
    const lHrs = spanHours(d.left);
    const rHrs = spanHours(d.right);
    const fmtSpan = (hrs) => hrs >= 48 ? (hrs / 24).toFixed(1) + " 天" : (hrs > 0 ? hrs.toFixed(1) + " 小时" : "—");
    const spanMismatch = lHrs > 0 && rHrs > 0 && (Math.max(lHrs, rHrs) / Math.min(lHrs, rHrs) > 1.25);
    const spanWarnHtml = spanMismatch
      ? '<div class="offline-warn-line">提示：左右镜像数据窗口跨度不同（左 ' + _offEsc(fmtSpan(lHrs)) + ' vs 右 ' + _offEsc(fmtSpan(rHrs)) + '），Retracted 累计差值受时长影响，请结合加权均值判断。</div>'
      : "";
    const mixedGran = nm.concat(sm).some((r) => r.granularity_left && r.granularity_right && r.granularity_left !== r.granularity_right);
    const granWarnHtml = mixedGran
      ? '<div class="offline-warn-line">提示：左右镜像部分节点或服务采用不同统计粒度（15m vs 1m），峰值极值对比受时间桶粒度影响。</div>'
      : "";
    const granTag = (r) => (r.granularity_left && r.granularity_right && r.granularity_left !== r.granularity_right)
      ? ' <span class="offline-badge offline-badge--warn">' + _offEsc(r.granularity_left) + ' vs ' + _offEsc(r.granularity_right) + '</span>'
      : "";
    out.innerHTML =
      '<div class="offline-diff-summary">' +
        '<span>节点 +<strong>' + _offEsc((d.nodes.added || []).length) + '</strong> / -<strong>' + _offEsc((d.nodes.removed || []).length) + '</strong> / 变更 <strong>' + _offEsc((d.nodes.changed || []).length) + '</strong></span>' +
        '<span>服务 +<strong>' + _offEsc((d.services.added || []).length) + '</strong> / -<strong>' + _offEsc((d.services.removed || []).length) + '</strong> / 变更 <strong>' + _offEsc((d.services.changed || []).length) + '</strong></span>' +
        '<span>拓扑集群 Δ<strong>' + _offEsc(topo.clusters_delta || 0) + '</strong> · 边 Δ<strong>' + _offEsc(topo.edges_delta || 0) + '</strong></span>' +
        '<span>窗口跨度：左 ' + _offEsc(fmtSpan(lHrs)) + ' vs 右 ' + _offEsc(fmtSpan(rHrs)) + '</span>' +
      '</div>' +
      spanWarnHtml +
      granWarnHtml +
      (changeDetails ? '<div class="offline-diff-changes">' + changeDetails + '</div>' : "") +
      '<h4>节点长期指标对比（加权均值与极值）</h4>' +
      '<table class="data-table"><thead><tr><th>节点</th><th>HBM 峰值均值 (左 → 右 / Δ)</th><th>HBM 极值</th><th>卡利用率均值</th><th>KV Cache 均值</th><th>Retracted Δ</th></tr></thead><tbody>' +
      (nm.length ? nm.map((r) => '<tr><td><code>' + _offEsc(r.node_id) + '</code>' + granTag(r) + '</td>' +
        '<td>' + _offEsc(_offFmtNum(r.hbm_peak_avg_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.hbm_peak_avg_right, "%")) + ' (' + _offFmtDelta(r.hbm_peak_avg_delta, "%", false) + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.hbm_peak_max_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.hbm_peak_max_right, "%")) + ' (' + _offFmtDelta(r.hbm_peak_max_delta, "%", false) + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.card_util_avg_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.card_util_avg_right, "%")) + ' (' + _offFmtDelta(r.card_util_avg_delta, "%", true) + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.kv_cache_avg_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.kv_cache_avg_right, "%")) + ' (' + _offFmtDelta(r.kv_cache_avg_delta, "%", false) + ')</td>' +
        '<td>' + _offFmtDelta(r.retracted_diff, "", false) + '</td></tr>').join("") : '<tr><td colspan="6">无共同节点</td></tr>') +
      '</tbody></table>' +
      '<h4>推理服务长期指标对比（加权均值与极值）</h4>' +
      '<table class="data-table"><thead><tr><th>服务</th><th>HBM 峰值均值</th><th>KV 均值</th><th>前缀命中率</th><th>并发请求均值</th><th>队列峰值</th><th>Retracted Δ</th></tr></thead><tbody>' +
      (sm.length ? sm.map((r) => '<tr><td>' + _offEsc(r.display_name) + granTag(r) + '</td>' +
        '<td>' + _offEsc(_offFmtNum(r.hbm_peak_avg_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.hbm_peak_avg_right, "%")) + ' (' + _offFmtDelta(r.hbm_peak_avg_delta, "%", false) + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.kv_cache_avg_left, "%")) + ' → ' + _offEsc(_offFmtNum(r.kv_cache_avg_right, "%")) + ' (' + _offFmtDelta(r.kv_cache_avg_delta, "%", false) + ')</td>' +
        '<td>' + _offEsc(fmtHitPct(r.cache_hit_avg_left)) + ' → ' + _offEsc(fmtHitPct(r.cache_hit_avg_right)) + ' (' + fmtHitDelta(r.cache_hit_avg_left, r.cache_hit_avg_right) + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.running_req_avg_left, "")) + ' → ' + _offEsc(_offFmtNum(r.running_req_avg_right, "")) + ' (' + _offFmtDelta(r.running_req_avg_delta, "", "neutral") + ')</td>' +
        '<td>' + _offEsc(_offFmtNum(r.queue_depth_max_left, "")) + ' → ' + _offEsc(_offFmtNum(r.queue_depth_max_right, "")) + ' (' + _offFmtDelta(r.queue_depth_max_delta, "", false) + ')</td>' +
        '<td>' + _offFmtDelta(r.retracted_diff, "", false) + '</td></tr>').join("") : '<tr><td colspan="7">无共同服务</td></tr>') +
      '</tbody></table>';
  } catch (err) {
    if (seq !== _offDiffSeq) return;
    out.innerHTML = '<div class="muted-note">对比失败：' + _offEsc(err.message || err) + '</div>';
  } finally {
    if (seq === _offDiffSeq && diffBtn) {
      diffBtn.disabled = (state.offline.snapshots || []).length < 2;
    }
  }
}

function _uploadOfflineArchiveXhr(url, file, headers, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    Object.keys(headers || {}).forEach((k) => { xhr.setRequestHeader(k, headers[k]); });
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && typeof onProgress === "function") {
        onProgress(Math.min(100, Math.round((ev.loaded / Math.max(1, ev.total)) * 100)));
      }
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch (_e) {}
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error(data.detail || ("HTTP " + xhr.status)));
    };
    xhr.onerror = () => reject(new Error("网络错误，上传中断"));
    xhr.send(file);
  });
}

async function handleOfflineSnapshotUpload(file) {
  const statusEl = $("offline-import-status");
  const actionsEl = $("offline-import-actions");
  const triggerBtn = $("btn-offline-import-trigger");
  const progWrap = $("offline-import-progress");
  const progFill = $("offline-import-progress-fill");
  const progLabel = $("offline-import-progress-label");
  if (!file) return;
  if (triggerBtn) triggerBtn.disabled = true;
  if (actionsEl) { actionsEl.innerHTML = ""; actionsEl.hidden = true; }
  if (progWrap) progWrap.hidden = false;
  if (progFill) progFill.style.width = "0%";
  if (progLabel) progLabel.textContent = "0%";
  if (statusEl) statusEl.textContent = "正在上传并自动识别校验 " + file.name + " …";
  const token = typeof getToken === "function" ? getToken() : "";
  const allowDup = Boolean($("offline-import-allow-dup") && $("offline-import-allow-dup").checked);
  const params = new URLSearchParams({ filename: file.name, conflict_policy: allowDup ? "allow_duplicate" : "skip" });
  const customName = ($("offline-import-name") && $("offline-import-name").value || "").trim();
  const customNotes = ($("offline-import-notes") && $("offline-import-notes").value || "").trim();
  if (customName) params.set("display_name", customName);
  if (customNotes) params.set("notes", customNotes);
  try {
    const data = await _uploadOfflineArchiveXhr(
      "/v1/offline/import?" + params.toString(),
      file,
      Object.assign({ "X-Filename": file.name, "X-Actor": "human" }, token ? { "X-Cluster-Token": token } : {}),
      (pct) => {
        if (progFill) progFill.style.width = pct + "%";
        if (progLabel) progLabel.textContent = pct >= 100 ? "校验入库中…" : (pct + "%");
      }
    );
    const kind = String(data.bundle_kind || "fleet_mirror");
    const quickBtns = [];
    if (statusEl) {
      if (kind === "experiment_snapshot") {
        const ei = data.experiment_import || {};
        statusEl.textContent = "已识别为实验快照并导入实验记录：新增实验 " + (ei.imported_experiment_count || 0) + " / Run " + (ei.imported_run_count || 0);
        quickBtns.push('<button class="btn btn--secondary btn--small" type="button" data-off-jump-imported-runs="1">前往查看导入实验</button>');
      } else if (kind === "unified_bundle") {
        const ei = data.experiment_import || {};
        const impExp = Number(ei.imported_experiment_count || 0);
        const skipExp = Number(ei.skipped_experiment_count || 0);
        const expText = skipExp > 0
          ? ("新增实验 " + impExp + " 个（跳过已存在 " + skipExp + " 个）")
          : ("新增实验 " + impExp + " 个");
        if (data.status === "skipped" || data.reason === "duplicate_archive") {
          statusEl.textContent = "组合包镜像已存在（已跳过重复镜像），关联实验：" + expText + "。";
        } else {
          statusEl.textContent = "已识别为单文件组合包并完成双向导入：隔离镜像 " + (data.snapshot ? data.snapshot.display_name : "") + " + " + expText + "！";
        }
        quickBtns.push('<button class="btn btn--primary btn--small" type="button" data-off-jump-view="offline-nodes">进入离线节点</button>');
        quickBtns.push('<button class="btn btn--secondary btn--small" type="button" data-off-jump-view="offline-services">进入离线服务</button>');
        quickBtns.push('<button class="btn btn--secondary btn--small" type="button" data-off-jump-imported-runs="1">查看导入实验</button>');
      } else {
        statusEl.textContent = data.status === "skipped"
          ? "已存在相同 SHA-256 镜像，已跳过重复导入（如需并存可勾选「允许重复导入」）。"
          : "导入成功（物理隔离只读）：" + (data.snapshot ? data.snapshot.display_name : "");
        quickBtns.push('<button class="btn btn--primary btn--small" type="button" data-off-jump-view="offline-nodes">进入离线节点</button>');
        quickBtns.push('<button class="btn btn--secondary btn--small" type="button" data-off-jump-view="offline-services">进入离线服务</button>');
        quickBtns.push('<button class="btn btn--secondary btn--small" type="button" data-off-jump-view="offline-topology">查看离线拓扑</button>');
      }
    }
    const nameInput = $("offline-import-name");
    const notesInput = $("offline-import-notes");
    if (nameInput) nameInput.value = "";
    if (notesInput) notesInput.value = "";
    if (actionsEl && quickBtns.length) {
      actionsEl.innerHTML = quickBtns.join("");
      actionsEl.hidden = false;
    }
    if (typeof showToast === "function") {
      showToast(statusEl ? statusEl.textContent : "离线包导入完成", "ok");
    }
    if (kind === "experiment_snapshot" || kind === "unified_bundle") {
      if (typeof refreshExperimentListScoped === "function") void refreshExperimentListScoped();
    }
    if (kind !== "experiment_snapshot") {
      await loadOfflineSnapshots();
      if (data.snapshot && data.snapshot.snapshot_id) {
        await selectOfflineSnapshot(data.snapshot.snapshot_id);
      }
    }
  } catch (err) {
    const msg = "导入失败：" + (err && err.message ? err.message : String(err));
    if (statusEl) statusEl.textContent = msg;
    if (typeof showToast === "function") showToast(msg, "error");
  } finally {
    if (triggerBtn) triggerBtn.disabled = false;
    if (progWrap) window.setTimeout(() => { progWrap.hidden = true; }, 600);
  }
}

function renderOfflineSvgChart(points, seriesDefs, timeKey, options) {
  if (!Array.isArray(points) || !points.length) {
    return '<div class="muted-note">当前时间窗口无有效指标采样点</div>';
  }
  const opts = options || {};
  const isCountMode = opts.yMode === "count" || (opts.yMode !== "percent" && seriesDefs.every((sd) => Boolean(sd.autoScale)));
  const unit = opts.unit !== undefined ? String(opts.unit) : (isCountMode ? "" : "%");
  const w = 760, h = 188, padL = 48, padR = 16, padT = 16, padB = 28;
  const xs = points.map((p) => Number(p[timeKey] || p.bucket_ts_ns || p.ts_ns || 0));
  const minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs);
  const spanX = Math.max(1, maxX - minX);
  let maxY = isCountMode ? 1 : 100;
  let observedMax = 0;
  seriesDefs.forEach((sd) => {
    points.forEach((p) => {
      const v = Number(p[sd.key]);
      if (Number.isFinite(v) && v > observedMax) observedMax = v;
    });
  });
  if (isCountMode) {
    maxY = observedMax > 0 ? Math.max(1, Math.ceil(observedMax * 1.15)) : 1;
  } else if (observedMax > 100 && seriesDefs.some((sd) => sd.autoScale)) {
    maxY = Math.ceil(observedMax * 1.1);
  }
  const sx = (x) => padL + ((x - minX) / spanX) * (w - padL - padR);
  const sy = (y) => h - padB - (Math.max(0, Math.min(maxY, y)) / maxY) * (h - padT - padB);
  const paths = seriesDefs.map((sd) => {
    const segs = [];
    points.forEach((p, idx) => {
      const val = p[sd.key];
      if (val === null || val === undefined || !Number.isFinite(Number(val))) return;
      segs.push((segs.length ? "L" : "M") + sx(xs[idx]).toFixed(1) + "," + sy(Number(val)).toFixed(1));
    });
    return segs.length ? '<path d="' + segs.join(" ") + '" fill="none" stroke="' + sd.color + '" stroke-width="2" />' : "";
  }).join("");

  const midY = maxY / 2;
  const yMidPx = sy(midY).toFixed(1);
  const grid =
    '<line x1="' + padL + '" y1="' + padT + '" x2="' + (w - padR) + '" y2="' + padT + '" stroke="currentColor" stroke-opacity="0.12" stroke-dasharray="3,3" />' +
    '<line x1="' + padL + '" y1="' + yMidPx + '" x2="' + (w - padR) + '" y2="' + yMidPx + '" stroke="currentColor" stroke-opacity="0.14" stroke-dasharray="3,3" />' +
    '<line x1="' + padL + '" y1="' + (h - padB) + '" x2="' + (w - padR) + '" y2="' + (h - padB) + '" stroke="currentColor" stroke-opacity="0.28" />';
  const fmtTick = (v) => (isCountMode ? _offFmtNum(v, unit, v < 10 ? 1 : 0) : Math.round(v) + unit);
  const legend = seriesDefs.map((sd) => '<span class="off-legend-item"><i style="background:' + sd.color + '"></i>' + _offEsc(sd.label) + '</span>').join("");
  Object.keys(_offChartRegistry).forEach((oldId) => {
    if (!document.querySelector('.off-chart-wrap[data-off-chart-id="' + oldId + '"]')) {
      delete _offChartRegistry[oldId];
    }
  });
  const chartId = "off_ch_" + (++_offChartSeq);
  _offChartRegistry[chartId] = { points, seriesDefs, xs, minX, spanX, padL, padR, w, h, padT, padB, unit };

  return '<div class="off-chart-wrap" data-off-chart-id="' + chartId + '">' +
    '<div class="off-chart-legend">' + legend + '</div>' +
    '<svg viewBox="0 0 ' + w + ' ' + h + '" class="off-svg-chart" role="img" aria-label="离线长期趋势图">' +
      grid +
      '<text x="4" y="' + (padT + 4) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(fmtTick(maxY)) + '</text>' +
      '<text x="4" y="' + (Number(yMidPx) + 4) + '" font-size="10" fill="currentColor" opacity="0.65">' + _offEsc(fmtTick(midY)) + '</text>' +
      '<text x="4" y="' + (h - padB) + '" font-size="10" fill="currentColor" opacity="0.7">0' + _offEsc(unit) + '</text>' +
      '<text x="' + padL + '" y="' + (h - 8) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(_offFmtNs(minX).slice(5, 16)) + '</text>' +
      '<text x="' + (w - padR - 78) + '" y="' + (h - 8) + '" font-size="10" fill="currentColor" opacity="0.7">' + _offEsc(_offFmtNs(maxX).slice(5, 16)) + '</text>' +
      paths +
      '<line class="off-chart-cursor" x1="0" y1="' + padT + '" x2="0" y2="' + (h - padB) + '" stroke="currentColor" stroke-opacity="0.45" stroke-dasharray="2,2" visibility="hidden" />' +
    '</svg>' +
    '<div class="off-chart-tooltip" hidden></div>' +
  '</div>';
}

function _handleOfflineChartHover(ev) {
  const wrap = ev.target instanceof Element ? ev.target.closest(".off-chart-wrap[data-off-chart-id]") : null;
  if (!wrap) return;
  const meta = _offChartRegistry[wrap.getAttribute("data-off-chart-id") || ""];
  if (!meta || !meta.points.length) return;
  const svg = wrap.querySelector("svg.off-svg-chart");
  const tip = wrap.querySelector(".off-chart-tooltip");
  const cursor = wrap.querySelector(".off-chart-cursor");
  if (!svg || !tip) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const svgX = ((ev.clientX - rect.left) / rect.width) * meta.w;
  const ratio = Math.max(0, Math.min(1, (svgX - meta.padL) / Math.max(1, meta.w - meta.padL - meta.padR)));
  const targetTs = meta.minX + ratio * meta.spanX;
  let bestIdx = 0;
  let bestDist = Infinity;
  for (let i = 0; i < meta.xs.length; i++) {
    const d = Math.abs(meta.xs[i] - targetTs);
    if (d < bestDist) { bestDist = d; bestIdx = i; }
  }
  const pt = meta.points[bestIdx];
  const snapX = meta.padL + ((meta.xs[bestIdx] - meta.minX) / meta.spanX) * (meta.w - meta.padL - meta.padR);
  if (cursor) {
    cursor.setAttribute("x1", snapX.toFixed(1));
    cursor.setAttribute("x2", snapX.toFixed(1));
    cursor.setAttribute("visibility", "visible");
  }
  const rows = meta.seriesDefs.map((sd) => {
    const val = pt[sd.key];
    return '<div><span style="color:' + sd.color + '">●</span> ' + _offEsc(sd.label) + '：<strong>' + _offEsc(_offFmtNum(val, meta.unit, 2)) + '</strong></div>';
  }).join("");
  tip.innerHTML = '<div><strong>' + _offEsc(_offFmtNs(meta.xs[bestIdx])) + '</strong></div>' + rows;
  tip.hidden = false;
  const wrapRect = wrap.getBoundingClientRect();
  const leftPx = Math.min(wrapRect.width - tip.offsetWidth - 8, Math.max(8, ev.clientX - wrapRect.left + 12));
  tip.style.left = leftPx + "px";
  tip.style.top = "26px";
}

function _openOfflineEditDialog(snapshotId) {
  const dlg = $("offline-snapshot-edit-dialog");
  const snap = (state.offline.snapshots || []).find((x) => x.snapshot_id === snapshotId);
  if (!dlg || !snap) return;
  _offEditTargetId = snapshotId;
  const nameEl = $("offline-edit-display-name");
  const notesEl = $("offline-edit-notes");
  if (nameEl) nameEl.value = snap.display_name || "";
  if (notesEl) notesEl.value = snap.notes || "";
  if (typeof dlg.showModal === "function") dlg.showModal();
  else dlg.open = true;
}

function _openOfflineDeleteDialog(snapshotId) {
  const dlg = $("offline-snapshot-delete-dialog");
  const snap = (state.offline.snapshots || []).find((x) => x.snapshot_id === snapshotId);
  if (!dlg) return;
  _offDeleteTargetId = snapshotId;
  const desc = $("offline-delete-desc");
  if (desc) {
    desc.textContent = "确认彻底删除离线镜像「" + (snap ? snap.display_name : snapshotId) + "」及其只读 mirror.db？不会影响任何生产节点与服务。";
  }
  if (typeof dlg.showModal === "function") dlg.showModal();
  else dlg.open = true;
}

function _closeDialogClean(dlg) {
  if (!dlg) return;
  if (typeof closeDialogSmooth === "function") closeDialogSmooth(dlg);
  else dlg.close();
}

function wireOfflineSnapshotsUi() {
  const bannerSel = $("offline-banner-select");
  if (bannerSel) bannerSel.addEventListener("change", () => { void selectOfflineSnapshot(bannerSel.value); });
  const uploadBtn = $("btn-offline-import-trigger");
  const fileInput = $("offline-import-file");
  if (uploadBtn && fileInput) {
    uploadBtn.addEventListener("click", () => { fileInput.click(); });
    fileInput.addEventListener("change", () => {
      const f = fileInput.files && fileInput.files[0];
      fileInput.value = "";
      if (f) void handleOfflineSnapshotUpload(f);
    });
  }
  const importPanel = $("view-offline-snapshots");
  if (importPanel) {
    importPanel.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      const jumpRuns = target.closest("[data-off-jump-imported-runs]");
      if (jumpRuns) {
        state.originFilter = "imported";
        state.filter = "all";
        state.query = "";
        if (ui && ui.expSearch) ui.expSearch.value = "";
        if (typeof setView === "function") setView("runs");
        if (typeof renderLedger === "function") renderLedger();
        return;
      }
      const jumpView = target.closest("[data-off-jump-view]");
      if (jumpView) {
        const v = jumpView.getAttribute("data-off-jump-view");
        if (v && typeof setView === "function") setView(v);
      }
    });
  }
  const diffBtn = $("btn-offline-diff-run");
  if (diffBtn) diffBtn.addEventListener("click", () => { void runOfflineSnapshotDiff(); });
  const listEl = $("offline-snapshot-list");
  if (listEl) {
    listEl.addEventListener("click", (ev) => {
      const t = ev.target instanceof Element ? ev.target : null;
      if (!t) return;
      const act = t.closest("[data-off-activate]");
      if (act) { void selectOfflineSnapshot(act.getAttribute("data-off-activate")); return; }
      const openView = t.closest("[data-off-open-view]");
      if (openView) {
        const sid = openView.getAttribute("data-off-snap-id") || "";
        const targetView = openView.getAttribute("data-off-open-view") || "offline-nodes";
        void selectOfflineSnapshot(sid).then(() => {
          if (typeof setView === "function") setView(targetView);
        });
        return;
      }
      const edit = t.closest("[data-off-edit]");
      if (edit) { _openOfflineEditDialog(edit.getAttribute("data-off-edit") || ""); return; }
      const del = t.closest("[data-off-del]");
      if (del) { _openOfflineDeleteDialog(del.getAttribute("data-off-del") || ""); }
    });
  }

  // Standard <dialog> wiring for edit & delete (replaces native prompt/confirm).
  const editDlg = $("offline-snapshot-edit-dialog");
  const editClose = $("btn-offline-edit-close");
  const editCancel = $("btn-offline-edit-cancel");
  const editSave = $("btn-offline-edit-save");
  if (editClose) editClose.addEventListener("click", () => _closeDialogClean(editDlg));
  if (editCancel) editCancel.addEventListener("click", () => _closeDialogClean(editDlg));
  if (editSave) {
    editSave.addEventListener("click", async () => {
      if (!_offEditTargetId) return;
      editSave.disabled = true;
      try {
        const payload = {
          display_name: String(($("offline-edit-display-name") && $("offline-edit-display-name").value) || "").trim(),
          notes: String(($("offline-edit-notes") && $("offline-edit-notes").value) || "").trim()
        };
        await fetchJson("/v1/offline-snapshots/" + encodeURIComponent(_offEditTargetId), {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        _closeDialogClean(editDlg);
        await loadOfflineSnapshots();
        if (typeof showToast === "function") showToast("已更新离线镜像信息", "ok");
      } catch (err) {
        if (typeof showToast === "function") showToast("保存失败：" + (err.message || err), "error");
      } finally {
        editSave.disabled = false;
      }
    });
  }

  const delDlg = $("offline-snapshot-delete-dialog");
  const delClose = $("btn-offline-del-close");
  const delCancel = $("btn-offline-del-cancel");
  const delConfirm = $("btn-offline-del-confirm");
  if (delClose) delClose.addEventListener("click", () => _closeDialogClean(delDlg));
  if (delCancel) delCancel.addEventListener("click", () => _closeDialogClean(delDlg));
  if (delConfirm) {
    delConfirm.addEventListener("click", async () => {
      if (!_offDeleteTargetId) return;
      delConfirm.disabled = true;
      try {
        await fetchJson("/v1/offline-snapshots/" + encodeURIComponent(_offDeleteTargetId), {
          method: "DELETE",
          headers: { "X-Actor": "human" }
        });
        _offDiffSeq += 1;
        state.offline.overview = null;
        state.offline.cache = {};
        const diffOut = $("offline-diff-result");
        if (diffOut) diffOut.innerHTML = "";
        _closeDialogClean(delDlg);
        await loadOfflineSnapshots();
        if (typeof showToast === "function") showToast("已删除离线镜像", "ok");
      } catch (err) {
        if (typeof showToast === "function") showToast("删除失败：" + (err.message || err), "error");
      } finally {
        delConfirm.disabled = false;
      }
    });
  }

  // Scoped SVG chart hover crosshair & tooltip for offline chart containers only.
  const handleChartLeave = (ev) => {
    const wrap = ev.target instanceof Element ? ev.target.closest(".off-chart-wrap[data-off-chart-id]") : null;
    if (!wrap) return;
    const tip = wrap.querySelector(".off-chart-tooltip");
    const cursor = wrap.querySelector(".off-chart-cursor");
    if (tip) tip.hidden = true;
    if (cursor) cursor.setAttribute("visibility", "hidden");
  };
  ["view-offline-nodes", "view-offline-services"].forEach((viewId) => {
    const container = $(viewId);
    if (!container) return;
    container.addEventListener("mousemove", _handleOfflineChartHover);
    container.addEventListener("mouseleave", handleChartLeave, true);
  });
}
