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
  return new Date(v / 1e6).toISOString().replace("T", " ").slice(0, 19) + "Z";
}

function getActiveOfflineSnapshot() {
  const list = (state.offline && state.offline.snapshots) || [];
  const sid = (state.offline && state.offline.activeSnapshotId) || "";
  return list.find((s) => String(s.snapshot_id) === sid) || null;
}

function renderOfflineIsolationBanner() {
  const banner = $("offline-isolation-banner");
  if (!banner) return;
  const isOfflineView = String(state.view || "").startsWith("offline-");
  banner.hidden = !isOfflineView;
  if (!isOfflineView) return;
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
  if (!snap) { host.innerHTML = ""; return; }
  const summary = (snap.stats && snap.stats.summary) || {};
  const fs = snap.filter_summary || summary.filter_stats || {};
  host.innerHTML =
    '<div class="fe-preview-grid offline-kpi-grid">' +
      '<div><strong>' + _offEsc(summary.online_nodes || 0) + ' / ' + _offEsc(summary.node_count || 0) + '</strong><span>在线 / 节点</span></div>' +
      '<div><strong>' + _offEsc(summary.total_cards || 0) + ' 卡</strong><span>HBM ' + _offEsc(summary.total_hbm_gib || "—") + ' GiB</span></div>' +
      '<div><strong>' + _offEsc(summary.avg_hbm_peak_pct !== null && summary.avg_hbm_peak_pct !== undefined ? summary.avg_hbm_peak_pct + "%" : "—") + '</strong><span>长期 HBM 均值</span></div>' +
      '<div><strong>' + _offEsc(summary.avg_kv_cache_pct !== null && summary.avg_kv_cache_pct !== undefined ? summary.avg_kv_cache_pct + "%" : "—") + '</strong><span>长期 KV 均值</span></div>' +
      '<div><strong>' + _offEsc(summary.highlight_window_count || 0) + ' 窗</strong><span>异常切片 · Retracted ' + _offEsc(summary.retracted_delta_total || 0) + '</span></div>' +
      '<div><strong>' + _offEsc(fs.pruned_false_instances || 0) + ' / ' + _offEsc(fs.pruned_noise_containers || 0) + '</strong><span>剔除虚假实例 / 噪音容器</span></div>' +
    '</div>';
}

async function selectOfflineSnapshot(snapshotId) {
  state.offline.activeSnapshotId = String(snapshotId || "");
  state.offline.cache = {};
  state.offline.overview = null;
  renderOfflineIsolationBanner();
  renderOfflineActiveKpis();
  if (state.offline.activeSnapshotId) {
    try {
      state.offline.overview = await fetchJson("/v1/offline-snapshots/" + encodeURIComponent(state.offline.activeSnapshotId) + "/overview");
    } catch (_err) {
      state.offline.overview = null;
    }
  }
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
          '<button class="btn btn--ghost btn--small" type="button" data-off-edit="' + _offEsc(s.snapshot_id) + '">备注</button>' +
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
        '<span>节点指标 ' + _offEsc((st.rollup_15m_rows || 0) + (st.rollup_1m_rows || 0)) + '</span>' +
        '<span>服务指标 ' + _offEsc(st.service_rollup_rows || 0) + '</span>' +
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
  if (!leftSel || !rightSel) return;
  const list = state.offline.snapshots || [];
  const opts = list.map((s) => '<option value="' + _offEsc(s.snapshot_id) + '">' + _offEsc(s.display_name) + ' (' + _offEsc(s.source_cluster) + ')</option>').join("");
  leftSel.innerHTML = opts;
  rightSel.innerHTML = opts;
  if (list.length >= 2) {
    leftSel.value = list[1].snapshot_id;
    rightSel.value = list[0].snapshot_id;
  }
}

async function runOfflineSnapshotDiff() {
  const leftId = ($("offline-diff-left") && $("offline-diff-left").value) || "";
  const rightId = ($("offline-diff-right") && $("offline-diff-right").value) || "";
  const out = $("offline-diff-result");
  if (!out) return;
  if (!leftId || !rightId) {
    out.innerHTML = '<div class="muted-note">请先选择两个需要对比的离线镜像。</div>';
    return;
  }
  out.innerHTML = '<div class="muted-note">正在计算双快照差异…</div>';
  try {
    const d = await fetchJson("/v1/offline-snapshots/compare?left=" + encodeURIComponent(leftId) + "&right=" + encodeURIComponent(rightId));
    const nm = (d.nodes && d.nodes.metrics) || [];
    const sm = (d.services && d.services.metrics) || [];
    const topo = d.topology || {};
    out.innerHTML =
      '<div class="offline-diff-summary">' +
        '<span>节点 +<strong>' + _offEsc((d.nodes.added || []).length) + '</strong> / -<strong>' + _offEsc((d.nodes.removed || []).length) + '</strong> / 变更 <strong>' + _offEsc((d.nodes.changed || []).length) + '</strong></span>' +
        '<span>服务 +<strong>' + _offEsc((d.services.added || []).length) + '</strong> / -<strong>' + _offEsc((d.services.removed || []).length) + '</strong> / 变更 <strong>' + _offEsc((d.services.changed || []).length) + '</strong></span>' +
        '<span>拓扑集群 Δ<strong>' + _offEsc(topo.clusters_delta || 0) + '</strong> · 边 Δ<strong>' + _offEsc(topo.edges_delta || 0) + '</strong></span>' +
      '</div>' +
      '<h4>节点长期指标对比</h4>' +
      '<table class="data-table"><thead><tr><th>节点</th><th>HBM 均值 (左→右/Δ)</th><th>卡利用率均值</th><th>KV Cache 均值</th><th>Retracted Δ</th></tr></thead><tbody>' +
      (nm.length ? nm.map((r) => '<tr><td><code>' + _offEsc(r.node_id) + '</code></td><td>' + _offEsc(r.hbm_peak_avg_left) + ' → ' + _offEsc(r.hbm_peak_avg_right) + ' (' + _offEsc(r.hbm_peak_avg_delta) + ')</td><td>' + _offEsc(r.card_util_avg_left) + ' → ' + _offEsc(r.card_util_avg_right) + ' (' + _offEsc(r.card_util_avg_delta) + ')</td><td>' + _offEsc(r.kv_cache_avg_left) + ' → ' + _offEsc(r.kv_cache_avg_right) + ' (' + _offEsc(r.kv_cache_avg_delta) + ')</td><td>' + _offEsc(r.retracted_diff) + '</td></tr>').join("") : '<tr><td colspan="5">无共同节点</td></tr>') +
      '</tbody></table>' +
      '<h4>推理服务长期指标对比</h4>' +
      '<table class="data-table"><thead><tr><th>服务</th><th>HBM 均值</th><th>KV 均值</th><th>前缀命中率</th><th>Retracted Δ</th></tr></thead><tbody>' +
      (sm.length ? sm.map((r) => '<tr><td>' + _offEsc(r.display_name) + '</td><td>' + _offEsc(r.hbm_peak_avg_left) + ' → ' + _offEsc(r.hbm_peak_avg_right) + ' (' + _offEsc(r.hbm_peak_avg_delta) + ')</td><td>' + _offEsc(r.kv_cache_avg_left) + ' → ' + _offEsc(r.kv_cache_avg_right) + ' (' + _offEsc(r.kv_cache_avg_delta) + ')</td><td>' + _offEsc(r.cache_hit_avg_left) + ' → ' + _offEsc(r.cache_hit_avg_right) + '</td><td>' + _offEsc(r.retracted_diff) + '</td></tr>').join("") : '<tr><td colspan="5">无共同服务</td></tr>') +
      '</tbody></table>';
  } catch (err) {
    out.innerHTML = '<div class="muted-note">对比失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function handleOfflineSnapshotUpload(file) {
  const statusEl = $("offline-import-status");
  if (!file) return;
  if (statusEl) statusEl.textContent = "正在自动识别并校验导入 " + file.name + " …";
  const token = typeof getToken === "function" ? getToken() : "";
  const params = new URLSearchParams({ filename: file.name, conflict_policy: "skip" });
  const customName = ($("offline-import-name") && $("offline-import-name").value || "").trim();
  const customNotes = ($("offline-import-notes") && $("offline-import-notes").value || "").trim();
  if (customName) params.set("display_name", customName);
  if (customNotes) params.set("notes", customNotes);
  try {
    const resp = await fetch("/v1/offline/import?" + params.toString(), {
      method: "POST",
      headers: Object.assign({ "X-Filename": file.name, "X-Actor": "human" }, token ? { "X-Cluster-Token": token } : {}),
      body: file
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || ("HTTP " + resp.status));
    const kind = String(data.bundle_kind || "fleet_mirror");
    if (statusEl) {
      if (kind === "experiment_snapshot") {
        const ei = data.experiment_import || {};
        statusEl.innerHTML = "已识别为实验快照并导入实验记录：新增实验 " + _offEsc(ei.imported_experiment_count || 0) +
          " / Run " + _offEsc(ei.imported_run_count || 0) +
          ' <button class="btn btn--secondary btn--small" type="button" data-off-jump-imported-runs="1">前往查看导入实验</button>';
      } else if (kind === "unified_bundle") {
        const ei = data.experiment_import || {};
        statusEl.textContent = "已识别为单文件组合包并完成双向导入：隔离镜像 " + (data.snapshot ? data.snapshot.display_name : "") + " + 实验 " + (ei.imported_experiment_count || 0) + " 个！";
      } else {
        statusEl.textContent = data.status === "skipped"
          ? "已存在相同 SHA-256 镜像，已跳过重复导入。"
          : "导入成功（物理隔离只读）：" + (data.snapshot ? data.snapshot.display_name : "");
      }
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
    if (statusEl) statusEl.textContent = "导入失败：" + (err && err.message ? err.message : String(err));
  }
}

function renderOfflineSvgChart(points, seriesDefs, timeKey) {
  if (!Array.isArray(points) || !points.length) {
    return '<div class="muted-note">当前时间窗口无有效指标采样点</div>';
  }
  const w = 760, h = 180, padL = 44, padR = 16, padT = 16, padB = 26;
  const xs = points.map((p) => Number(p[timeKey] || p.bucket_ts_ns || p.ts_ns || 0));
  const minX = Math.min.apply(null, xs), maxX = Math.max.apply(null, xs);
  const spanX = Math.max(1, maxX - minX);
  let maxY = 100;
  seriesDefs.forEach((sd) => {
    if (sd.autoScale) {
      points.forEach((p) => {
        const v = Number(p[sd.key]);
        if (Number.isFinite(v) && v > maxY) maxY = v * 1.1;
      });
    }
  });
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
  const legend = seriesDefs.map((sd) => '<span class="off-legend-item"><i style="background:' + sd.color + '"></i>' + _offEsc(sd.label) + '</span>').join("");
  return '<div class="off-chart-wrap"><div class="off-chart-legend">' + legend + '</div>' +
    '<svg viewBox="0 0 ' + w + ' ' + h + '" class="off-svg-chart" role="img" aria-label="离线长期趋势图">' +
      '<line x1="' + padL + '" y1="' + (h - padB) + '" x2="' + (w - padR) + '" y2="' + (h - padB) + '" stroke="currentColor" stroke-opacity="0.25" />' +
      '<text x="4" y="' + (padT + 6) + '" font-size="10" fill="currentColor" opacity="0.65">' + Math.round(maxY) + '</text>' +
      '<text x="4" y="' + (h - padB) + '" font-size="10" fill="currentColor" opacity="0.65">0</text>' +
      '<text x="' + padL + '" y="' + (h - 6) + '" font-size="10" fill="currentColor" opacity="0.65">' + _offEsc(_offFmtNs(minX).slice(5, 16)) + '</text>' +
      '<text x="' + (w - padR - 72) + '" y="' + (h - 6) + '" font-size="10" fill="currentColor" opacity="0.65">' + _offEsc(_offFmtNs(maxX).slice(5, 16)) + '</text>' +
      paths +
    '</svg></div>';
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
  const importStatusEl = $("offline-import-status");
  if (importStatusEl) {
    importStatusEl.addEventListener("click", (ev) => {
      const btn = ev.target instanceof Element ? ev.target.closest("[data-off-jump-imported-runs]") : null;
      if (!btn) return;
      state.originFilter = "imported";
      if (typeof setView === "function") setView("runs");
      if (typeof renderLedger === "function") renderLedger();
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
      const edit = t.closest("[data-off-edit]");
      if (edit) {
        const sid = edit.getAttribute("data-off-edit");
        const snap = state.offline.snapshots.find((x) => x.snapshot_id === sid);
        const nextNote = window.prompt("修改离线镜像备注", snap ? (snap.notes || "") : "");
        if (nextNote !== null) {
          void fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid), {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ notes: nextNote })
          }).then(() => loadOfflineSnapshots());
        }
        return;
      }
      const del = t.closest("[data-off-del]");
      if (del) {
        const sid = del.getAttribute("data-off-del");
        if (window.confirm("确认彻底删除此离线镜像及只读 mirror.db？（不影响任何生产数据）")) {
          void fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid), {
            method: "DELETE",
            headers: { "X-Actor": "human" }
          }).then(() => {
            state.offline.overview = null;
            state.offline.cache = {};
            const diffOut = $("offline-diff-result");
            if (diffOut) diffOut.innerHTML = "";
            return loadOfflineSnapshots();
          });
        }
      }
    });
  }
}
