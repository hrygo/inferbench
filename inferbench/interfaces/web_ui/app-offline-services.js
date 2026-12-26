"use strict";
// Isolated read-only offline InferenceService & service-level long-term metrics view.

let _offSvcActiveId = "";
let _offSvcWindow = "all";

async function loadOfflineServicesView() {
  let sid = state.offline && state.offline.activeSnapshotId;
  if (!sid && state.connected && typeof loadOfflineSnapshots === "function") {
    await loadOfflineSnapshots();
    sid = state.offline && state.offline.activeSnapshotId;
  }
  const listEl = $("offline-services-table-body");
  const detailEl = $("offline-service-detail");
  if (!sid) {
    if (listEl) listEl.innerHTML = '<tr><td colspan="6">请先在「离线镜像中心」导入或选择一个快照。</td></tr>';
    if (detailEl) detailEl.innerHTML = "";
    return;
  }
  try {
    const resp = await fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/services");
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
        return '<tr class="' + (active ? "is-selected" : "") + '" data-off-svc-row="' + _offEsc(s.service_id) + '">' +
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
    if (detailEl) detailEl.innerHTML = '<div class="muted-note">加载离线推理服务失败：' + _offEsc(err.message || err) + '</div>';
  }
}

async function loadOfflineServiceDetail(sid, serviceId) {
  const detailEl = $("offline-service-detail");
  if (!detailEl || !sid || !serviceId) return;
  try {
    const [detail, tel, linked] = await Promise.all([
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/services/" + encodeURIComponent(serviceId)),
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/services/" + encodeURIComponent(serviceId) + "/telemetry?window=" + encodeURIComponent(_offSvcWindow) + "&limit=360"),
      fetchJson("/v1/offline-snapshots/" + encodeURIComponent(sid) + "/linked-experiments?service_id=" + encodeURIComponent(serviceId))
    ]);
    const svc = detail.service || {};
    const tsnap = detail.telemetry_snapshot || {};
    const points = Array.isArray(tel.points) ? tel.points : [];
    const hbmChart = renderOfflineSvgChart(
      points,
      [
        { key: "hbm_peak_pct_max", label: "服务归属 HBM%", color: "#f59e0b" },
        { key: "card_util_avg_pct_avg", label: "服务归属卡利用率%", color: "#3b82f6" },
        { key: "engine_kv_cache_usage_pct_max", label: "KV Cache%", color: "#10b981" }
      ],
      "bucket_ts_ns"
    );
    const reqChart = renderOfflineSvgChart(
      points,
      [
        { key: "engine_running_requests_avg", label: "运行请求", color: "#6366f1", autoScale: true },
        { key: "engine_queue_depth_max", label: "队列深度峰值", color: "#ef4444", autoScale: true },
        { key: "engine_retracted_delta", label: "Retracted 增量", color: "#f97316", autoScale: true }
      ],
      "bucket_ts_ns"
    );
    const members = Array.isArray(svc.members) ? svc.members : [];
    const memberHtml = members.map((m) =>
      '<tr><td><code>' + _offEsc(m.node_id) + '</code></td><td>' + _offEsc(m.role || "unified") +
      '</td><td><code>' + _offEsc((m.physical_device_indices || []).join(",")) + '</code></td>' +
      '<td>' + _offEsc(m.device_attribution_source || "unknown") + '</td></tr>'
    ).join("");
    const exps = Array.isArray(linked.experiments) ? linked.experiments : [];
    const localExpIds = new Set((Array.isArray(state.experiments) ? state.experiments : []).map((x) => String(x.experiment_id || "")));
    const expHtml = exps.length
      ? '<table class="data-table"><thead><tr><th>实验</th><th>Run</th><th>引擎</th><th>状态</th><th>时间</th><th>操作</th></tr></thead><tbody>' +
        exps.slice(0, 20).map((e) => {
          const eid = String(e.experiment_id || "");
          const hasLocal = e.exists_locally !== undefined ? Boolean(e.exists_locally) : localExpIds.has(eid);
          const actionHtml = hasLocal
            ? '<button class="btn btn--secondary btn--small" type="button" data-off-open-exp="' + _offEsc(eid) + '">查看完整实验详情</button>'
            : '<span class="muted-note">仅摘要</span>';
          return '<tr><td>' + _offEsc(e.experiment_name || eid) + '</td><td><code>' + _offEsc(e.run_id) +
            '</code></td><td>' + _offEsc(e.engine) + '</td><td>' + _offEsc(e.status) + '</td><td>' +
            _offEsc(String(e.started_at || "").slice(0, 19)) + '</td><td>' + actionHtml + '</td></tr>';
        }).join("") + '</tbody></table>'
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
      '</div>' +
      '<h4>服务级长期资源指标（HBM / 卡利用率 / KV Cache）</h4>' + hbmChart +
      '<h4>服务级负载与退化指标（并发请求 / 队列 / Retracted）</h4>' + reqChart +
      '<h4>成员节点与物理卡归属</h4><table class="data-table"><thead><tr><th>节点</th><th>角色</th><th>物理卡</th><th>归属来源</th></tr></thead><tbody>' + memberHtml + '</tbody></table>' +
      '<h4>关联实验记录</h4>' + expHtml;
  } catch (err) {
    detailEl.innerHTML = '<div class="muted-note">加载服务详情失败：' + _offEsc(err.message || err) + '</div>';
  }
}

function wireOfflineServicesUi() {
  const tbody = $("offline-services-table-body");
  if (tbody) {
    tbody.addEventListener("click", (ev) => {
      const tr = ev.target instanceof Element ? ev.target.closest("[data-off-svc-row]") : null;
      if (!tr) return;
      _offSvcActiveId = tr.getAttribute("data-off-svc-row") || "";
      void loadOfflineServicesView();
    });
  }
  const detail = $("offline-service-detail");
  if (detail) {
    detail.addEventListener("click", (ev) => {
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
