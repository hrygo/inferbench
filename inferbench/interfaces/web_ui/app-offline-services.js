"use strict";
// Isolated read-only offline InferenceService & service-level long-term metrics view.

let _offSvcActiveId = "";
let _offSvcWindow = "all";
let _offSvcDetailSeq = 0;
let _offServicesViewSeq = 0;

function _selectOfflineServiceRowDom(serviceId) {
  const listEl = $("offline-services-table-body");
  if (!listEl) return;
  listEl.querySelectorAll("tr[data-off-svc-row]").forEach((tr) => {
    const active = tr.getAttribute("data-off-svc-row") === serviceId;
    tr.classList.toggle("is-selected", active);
    tr.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function _formatAttributionNote(basis) {
  const b = String(basis || "");
  if (b === "node_level_proxy_shared") {
    return '<span class="offline-badge offline-badge--warn">历史趋势：共享宿主节点整机口径（存在多服务混布）· 末态快照按卡精确切片</span>';
  }
  if (b === "node_level_proxy") {
    return '<span class="offline-badge offline-badge--ro">历史趋势：宿主节点整机口径 · 末态快照按卡精确切片</span>';
  }
  if (b === "whole_member_nodes") {
    return '<span class="offline-badge offline-badge--ro">宿主节点整机口径</span>';
  }
  return "";
}

async function loadOfflineServicesView() {
  const viewSeq = ++_offServicesViewSeq;
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  if (viewSeq !== _offServicesViewSeq) return;
  const listEl = $("offline-services-table-body");
  const detailEl = $("offline-service-detail");
  if (!sid) {
    if (listEl) {
      listEl.innerHTML = '<tr><td colspan="6"><div class="offline-empty-state"><span>请先在「离线镜像中心」导入或选择一个快照。</span>' +
        '<button class="btn btn--secondary btn--small" type="button" data-off-goto-center="1">前往离线镜像中心</button></div></td></tr>';
    }
    if (detailEl) detailEl.innerHTML = "";
    return;
  }
  try {
    const resp = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/services");
    if (viewSeq !== _offServicesViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const svcs = Array.isArray(resp.services) ? resp.services : [];
    if (!svcs.length) {
      if (listEl) listEl.innerHTML = '<tr><td colspan="6">该快照不包含有效推理服务记录。</td></tr>';
      if (detailEl) detailEl.innerHTML = "";
      return;
    }
    if (!_offSvcActiveId || !svcs.some((s) => s.service_id === _offSvcActiveId)) {
      _offSvcActiveId = String(svcs[0].service_id);
    }
    if (listEl) {
      listEl.innerHTML = svcs.map((s) => {
        const snap = s.telemetry_snapshot || {};
        const active = s.service_id === _offSvcActiveId;
        return '<tr tabindex="0" aria-selected="' + (active ? "true" : "false") + '" class="' + (active ? "is-selected" : "") + '" data-off-svc-row="' + _offEsc(s.service_id) + '">' +
          '<td><strong>' + _offEsc(s.display_name || s.service_id) + '</strong></td>' +
          '<td>' + _offEsc((s.models || []).join(", ") || "—") + '</td>' +
          '<td>' + _offEsc(s.architecture || "") + ' · DP=' + _offEsc(s.effective_dp_size || 1) + '</td>' +
          '<td>' + _offEsc(snap.hbm_peak_pct !== undefined && snap.hbm_peak_pct !== null ? snap.hbm_peak_pct + "%" : "—") + '</td>' +
          '<td>' + _offEsc(snap.engine_kv_cache_usage_pct !== undefined && snap.engine_kv_cache_usage_pct !== null ? snap.engine_kv_cache_usage_pct + "%" : "—") + '</td>' +
          '<td>' + _offEsc(s.status || "") + '</td></tr>';
      }).join("");
    }
    await loadOfflineServiceDetail(sid, _offSvcActiveId);
  } catch (err) {
    if (viewSeq !== _offServicesViewSeq) return;
    if (detailEl) detailEl.innerHTML = '<div class="muted-note">加载离线推理服务失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadOfflineServiceDetail(sid, serviceId) {
  const detailEl = $("offline-service-detail");
  if (!detailEl || !sid || !serviceId) return;
  const reqSeq = ++_offSvcDetailSeq;
  try {
    const [detail, tel, linked] = await Promise.all([
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/services/" + encodeURIComponent(serviceId)),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/services/" + encodeURIComponent(serviceId) + "/telemetry?window=" + encodeURIComponent(_offSvcWindow) + "&limit=360"),
      fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/linked-experiments?service_id=" + encodeURIComponent(serviceId))
    ]);
    if (reqSeq !== _offSvcDetailSeq) return;
    const svc = detail.service || {};
    const tsnap = detail.telemetry_snapshot || {};
    const points = Array.isArray(tel.points) ? tel.points : [];
    const attrBasis = points.length ? (points[0].attribution_basis || "") : "";
    const attrBadge = _formatAttributionNote(attrBasis);
    const hbmChart = renderOfflineSvgChart(
      points,
      [
        { key: "hbm_peak_pct_max", label: "桶内 HBM 峰值%", color: "#f59e0b" },
        { key: "card_util_avg_pct_avg", label: "桶内卡利用率均值%", color: "#3b82f6" },
        { key: "engine_kv_cache_usage_pct_max", label: "桶内 KV Cache 峰值%", color: "#10b981" }
      ],
      "bucket_ts_ns",
      { yMode: "percent", unit: "%" }
    );
    const reqChart = renderOfflineSvgChart(
      points,
      [
        { key: "engine_running_requests_avg", label: "全服务并发请求合计", color: "#6366f1", autoScale: true },
        { key: "engine_queue_depth_max", label: "全服务队列峰值合计", color: "#ef4444", autoScale: true },
        { key: "engine_retracted_delta", label: "Retracted 增量合计", color: "#f97316", autoScale: true }
      ],
      "bucket_ts_ns",
      { yMode: "count", unit: "" }
    );
    const members = Array.isArray(svc.members) ? svc.members : [];
    const memberHtml = members.map((m) =>
      '<tr><td><button class="btn btn--ghost btn--small" type="button" data-off-jump-node="' + _offEsc(m.node_id) + '"><code>' + _offEsc(m.node_id) + '</code></button></td><td>' + _offEsc(m.role || "unified") +
      '</td><td><code>' + _offEsc((m.physical_device_indices || []).join(",")) + '</code></td>' +
      '<td>' + _offEsc(m.device_attribution_source || "unknown") + '</td></tr>'
    ).join("");
    const exps = Array.isArray(linked.experiments) ? linked.experiments : [];
    const localExpIds = new Set((Array.isArray(state.experiments) ? state.experiments : []).map((x) => String(x.experiment_id || "")));
    const expHtml = exps.length
      ? '<table class="data-table"><thead><tr><th>实验</th><th>Run</th><th>引擎</th><th>归属</th><th>状态</th><th>时间</th><th>操作</th></tr></thead><tbody>' +
        exps.slice(0, 20).map((e) => {
          const eid = String(e.experiment_id || "");
          const hasLocal = e.exists_locally !== undefined ? Boolean(e.exists_locally) : localExpIds.has(eid);
          const matchLabel = e.match_basis === "service_id" ? "精确服务" : "同节点参考";
          const actionHtml = hasLocal
            ? '<button class="btn btn--secondary btn--small" type="button" data-off-open-exp="' + _offEsc(eid) + '">查看完整实验详情</button>'
            : '<span class="muted-note">仅摘要</span>';
          const startedText = typeof _offFmtIso === "function" ? _offFmtIso(e.started_at) : String(e.started_at || "").slice(0, 19);
          return '<tr><td>' + _offEsc(e.experiment_name || eid) + '</td><td><code>' + _offEsc(e.run_id) +
            '</code></td><td>' + _offEsc(e.engine) + '</td><td><span class="offline-badge">' + _offEsc(matchLabel) +
            '</span></td><td>' + _offEsc(e.status) + '</td><td>' +
            _offEsc(startedText) + '</td><td>' + actionHtml + '</td></tr>';
        }).join("") + '</tbody></table>' +
        (exps.length > 20 ? '<div class="muted-note">仅显示前 20 / 共 ' + _offEsc(exps.length) + ' 条关联实验</div>' : "")
      : '<div class="muted-note">当前时间窗无关联实验记录</div>';

    detailEl.innerHTML =
      '<div class="off-detail-head"><h3>服务：' + _offEsc(svc.display_name || serviceId) + '（粒度 <code>' + _offEsc(tel.granularity) + '</code> · ' + _offEsc(tel.total_points || 0) + ' 点）</h3>' +
        '<div class="filter-bar filter-bar--compact">' +
          ["all", "30d", "7d", "24h"].map((w) => '<button type="button" data-off-svc-win="' + w + '" aria-pressed="' + (w === _offSvcWindow ? "true" : "false") + '">' + (w === "all" ? "全快照" : w) + '</button>').join("") +
        '</div>' +
      '</div>' +
      '<div class="off-kv-strip">' +
        '<span>入口：<code>' + _offEsc((svc.entry_urls || svc.effective_entry_urls || []).join(", ") || "—") + '</code></span>' +
        '<span>路由：' + _offEsc(svc.dp_routing_owner || "unknown") + ' · ' + _offEsc(svc.routing_wire_protocol || "none") + '</span>' +
        '<span>末态 Retracted：<strong>' + _offEsc(tsnap.engine_retracted_total === null || tsnap.engine_retracted_total === undefined ? "—" : tsnap.engine_retracted_total) + '</strong></span>' +
        '<span>前缀命中率：<strong>' + _offEsc(tsnap.engine_cache_hit_rate !== null && tsnap.engine_cache_hit_rate !== undefined ? (Number(tsnap.engine_cache_hit_rate) * 100).toFixed(1) + "%" : "—") + '</strong></span>' +
        attrBadge +
      '</div>' +
      '<h4>服务级长期资源指标（HBM / 卡利用率 / KV Cache）</h4>' + hbmChart +
      '<h4>服务级负载与退化指标（全服务并发请求 / 队列 / Retracted）</h4>' + reqChart +
      '<h4>成员节点与物理卡归属</h4><table class="data-table"><thead><tr><th>节点</th><th>角色</th><th>物理卡</th><th>归属来源</th></tr></thead><tbody>' + memberHtml + '</tbody></table>' +
      '<h4>关联实验记录</h4>' + expHtml;
  } catch (err) {
    if (reqSeq !== _offSvcDetailSeq) return;
    detailEl.innerHTML = '<div class="muted-note">加载服务详情失败：' + _offEsc(err.message || err) + '</div>';
  }
}

function wireOfflineServicesUi() {
  const tbody = $("offline-services-table-body");
  if (tbody) {
    const activateRow = (tr) => {
      const sid = tr.getAttribute("data-off-svc-row") || "";
      if (!sid) return;
      _offSvcActiveId = sid;
      _selectOfflineServiceRowDom(sid);
      void loadOfflineServiceDetail(state.offline.activeSnapshotId, _offSvcActiveId);
    };
    tbody.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      if (target.closest("[data-off-goto-center]")) {
        if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
        return;
      }
      const tr = target.closest("[data-off-svc-row]");
      if (tr) activateRow(tr);
    });
    tbody.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const tr = ev.target instanceof Element ? ev.target.closest("[data-off-svc-row]") : null;
      if (!tr) return;
      ev.preventDefault();
      activateRow(tr);
    });
  }
  const detail = $("offline-service-detail");
  if (detail) {
    detail.addEventListener("click", (ev) => {
      const jumpNode = ev.target instanceof Element ? ev.target.closest("[data-off-jump-node]") : null;
      if (jumpNode) {
        const nid = jumpNode.getAttribute("data-off-jump-node") || "";
        if (nid && typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(nid);
        if (nid && typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(nid);
        if (nid && typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab("nodes");
        return;
      }
      const openExp = ev.target instanceof Element ? ev.target.closest("[data-off-open-exp]") : null;
      if (openExp) {
        const eid = openExp.getAttribute("data-off-open-exp") || "";
        if (eid && typeof setView === "function") setView("runs");
        if (eid && typeof loadExperimentDetail === "function") void loadExperimentDetail(eid);
        return;
      }
      const btn = ev.target instanceof Element ? ev.target.closest("[data-off-svc-win]") : null;
      if (!btn) return;
      _offSvcWindow = btn.getAttribute("data-off-svc-win") || "all";
      void loadOfflineServiceDetail(state.offline.activeSnapshotId, _offSvcActiveId);
    });
  }
}
