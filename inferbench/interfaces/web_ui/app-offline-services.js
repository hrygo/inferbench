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
    return '<span class="off-status-pill off-status-pill--warn"><i class="off-status-dot"></i>共享宿主节点整机口径（多服务混布）</span>';
  }
  if (b === "node_level_proxy") {
    return '<span class="off-status-pill off-status-pill--accent"><i class="off-status-dot"></i>宿主节点整机口径 · 末态按卡切片</span>';
  }
  if (b === "whole_member_nodes") {
    return '<span class="off-status-pill off-status-pill--accent"><i class="off-status-dot"></i>宿主节点整机口径</span>';
  }
  return "";
}

function _renderDeviceSlots(indices) {
  const arr = Array.isArray(indices) ? indices : [];
  if (!arr.length) return '<span class="off-panel-meta">—</span>';
  return '<div class="off-slot-strip">' + arr.map((idx) =>
    '<span class="off-slot-pill">#' + _offEsc(idx) + '</span>'
  ).join("") + '</div>';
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
      listEl.innerHTML = '<tr><td colspan="6"><div class="offline-empty-state"><span>请先在「导入镜像」上传或选择一个快照。</span>' +
        '<button class="btn btn--secondary btn--small" type="button" data-off-goto-center="1">前往导入镜像</button></div></td></tr>';
    }
    if (detailEl) detailEl.innerHTML = "";
    return;
  }
  try {
    const resp = await fetchJson("/v1/mirrors/batches/" + encodeURIComponent(sid) + "/services");
    if (viewSeq !== _offServicesViewSeq || sid !== (state.offline && state.offline.activeSnapshotId)) return;
    const svcs = Array.isArray(resp.services) ? resp.services : [];
    if (!svcs.length) {
      if (listEl) listEl.innerHTML = '<tr><td colspan="6"><div class="offline-empty-state">该快照不包含有效推理服务记录。</div></td></tr>';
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
        const svcName = s.display_name || s.service_id;
        const modelsStr = (s.models || []).join(", ") || "—";
        const epHint = (Array.isArray(s.entry_urls) && s.entry_urls[0])
          ? String(s.entry_urls[0]).replace(/^https?:\/\//, "")
          : (Array.isArray(s.members) && s.members[0] && s.members[0].node_id ? String(s.members[0].node_id) : "");
        const hbmVal = snap.hbm_peak_pct !== undefined ? snap.hbm_peak_pct : (snap.hbm_pct !== undefined ? snap.hbm_pct : s.hbm_peak_pct);
        const kvVal = snap.engine_kv_cache_usage_pct !== undefined ? snap.engine_kv_cache_usage_pct : (snap.kv_cache_pct_peak !== undefined ? snap.kv_cache_pct_peak : s.kv_cache_pct_peak);
        return '<tr tabindex="0" aria-selected="' + (active ? "true" : "false") + '" class="' + (active ? "is-selected" : "") + '" data-off-svc-row="' + _offEsc(s.service_id) + '">' +
          '<td><div class="off-cell-stack"><strong class="off-cell-clamp" title="' + _offEsc(svcName) + '">' + _offEsc(svcName) + '</strong><span class="off-cell-clamp" title="' + _offEsc(s.service_id + (epHint ? " · " + epHint : "")) + '">' + _offEsc(s.service_id) + (epHint ? (' · <code class="off-inline-host">' + _offEsc(epHint) + '</code>') : '') + '</span></div></td>' +
          '<td><span class="off-mono-text off-cell-clamp" title="' + _offEsc(modelsStr) + '">' + _offEsc(modelsStr) + '</span></td>' +
          '<td><span class="off-code-chip">' + _offEsc(s.architecture || "—") + ' · DP=' + _offEsc(s.effective_dp_size || 1) + '</span></td>' +
          '<td>' + _offPercentBar(hbmVal) + '</td>' +
          '<td>' + _offPercentBar(kvVal) + '</td>' +
          '<td>' + _offStatusPill(s.status || "unknown") + '</td></tr>';
      }).join("");
    }
    await loadOfflineServiceDetail(sid, _offSvcActiveId);
  } catch (err) {
    if (viewSeq !== _offServicesViewSeq) return;
    if (detailEl) detailEl.innerHTML = '<div class="offline-preview-error">加载离线推理服务失败：' + _offEsc(err.message || err) + '</div>';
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
        { key: "hbm_peak_pct_max", label: "桶内 HBM 峰值%", color: "var(--warn-solid)" },
        { key: "card_util_avg_pct_avg", label: "桶内卡利用率均值%", color: "var(--accent)" },
        { key: "engine_kv_cache_usage_pct_max", label: "桶内 KV Cache 峰值%", color: "var(--success-solid)" }
      ],
      "bucket_ts_ns",
      { yMode: "percent", unit: "%" }
    );
    const reqChart = renderOfflineSvgChart(
      points,
      [
        { key: "engine_running_requests_avg", label: "全服务并发请求合计", color: "var(--accent)", autoScale: true },
        { key: "engine_queue_depth_max", label: "全服务队列峰值合计", color: "var(--danger-solid)", autoScale: true },
        { key: "engine_retracted_delta", label: "Retracted 增量合计", color: "var(--warn-solid)", autoScale: true }
      ],
      "bucket_ts_ns",
      { yMode: "count", unit: "" }
    );
    const members = Array.isArray(svc.members) ? svc.members : [];
    const memberHtml = members.length
      ? members.map((m) =>
          '<tr>' +
            '<td><button class="off-link-btn" type="button" data-off-jump-node="' + _offEsc(m.node_id) + '">' + _offEsc(m.node_id) + '</button></td>' +
            '<td><span class="off-status-pill off-status-pill--neutral">' + _offEsc(m.role || "unified") + '</span></td>' +
            '<td>' + _renderDeviceSlots(m.physical_device_indices) + '</td>' +
            '<td>' + _offEsc(m.device_attribution_source || "unknown") + '</td>' +
          '</tr>'
        ).join("")
      : '<tr><td colspan="4"><div class="off-chart-empty">无成员节点记录</div></td></tr>';
    const exps = Array.isArray(linked.experiments) ? linked.experiments : [];
    const localExpIds = new Set((Array.isArray(state.experiments) ? state.experiments : []).map((x) => String(x.experiment_id || "")));
    const expHtml = exps.length
      ? '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:24%" /><col style="width:18%" /><col style="width:10%" /><col style="width:11%" /><col style="width:11%" /><col style="width:16%" /><col style="width:10%" /></colgroup><thead><tr><th><span class="off-th-tip" title="关联实验名称与实验 ID">实验</span></th><th><span class="off-th-tip" title="对应执行轮次的 Run ID">Run</span></th><th><span class="off-th-tip" title="发压测试引擎">引擎</span></th><th><span class="off-th-tip" title="与当前服务的匹配方式（精确服务 / 同节点参考）">归属</span></th><th><span class="off-th-tip" title="实验执行状态">状态</span></th><th><span class="off-th-tip" title="实验运行完成或创建时间">时间</span></th><th class="off-col-center">操作</th></tr></thead><tbody>' +
        exps.slice(0, 20).map((e) => {
          const eid = String(e.experiment_id || "");
          const expLabel = e.experiment_name || eid;
          const hasLocal = e.exists_locally !== undefined ? Boolean(e.exists_locally) : localExpIds.has(eid);
          const matchLabel = e.match_basis === "service_id" ? "精确服务" : "同节点参考";
          const matchTone = e.match_basis === "service_id" ? "ok" : "neutral";
          const actionHtml = hasLocal
            ? '<button class="btn btn--secondary btn--small" type="button" data-off-open-exp="' + _offEsc(eid) + '">查看详情</button>'
            : '<span class="off-panel-meta">仅摘要</span>';
          const startedText = typeof _offFmtIso === "function" ? _offFmtIso(e.started_at) : String(e.started_at || "").slice(0, 19);
          return '<tr><td><strong class="off-cell-clamp" title="' + _offEsc(expLabel) + '">' + _offEsc(expLabel) + '</strong></td><td><span class="off-code-chip" title="' + _offEsc(e.run_id) + '">' + _offEsc(e.run_id) +
            '</span></td><td>' + _offEsc(e.engine || "—") + '</td><td><span class="off-status-pill off-status-pill--' + matchTone + '">' + _offEsc(matchLabel) +
            '</span></td><td>' + _offStatusPill(e.status || "—") + '</td><td class="off-mono-text off-cell-nowrap" title="' + _offEsc(startedText) + '">' +
            _offEsc(startedText) + '</td><td class="off-col-center">' + actionHtml + '</td></tr>';
        }).join("") + '</tbody></table></div>' +
        (exps.length > 20 ? '<div class="off-panel-note">仅显示前 20 / 共 ' + _offEsc(exps.length) + ' 条关联实验</div>' : "")
      : '<div class="off-chart-empty">当前时间窗无关联实验记录</div>';

    const hitRateNum = _offNum(tsnap.engine_cache_hit_rate);
    const hitRate = Number.isFinite(hitRateNum) ? (hitRateNum * 100).toFixed(1) + "%" : "—";
    const hbmNum = _offNum(tsnap.hbm_peak_pct);
    const hbmVal = Number.isFinite(hbmNum) ? hbmNum.toFixed(1) + "%" : "—";
    const kvNum = _offNum(tsnap.engine_kv_cache_usage_pct);
    const kvVal = Number.isFinite(kvNum) ? kvNum.toFixed(1) + "%" : "—";
    const retractedNum = _offNum(tsnap.engine_retracted_total);
    const retractedVal = Number.isFinite(retractedNum) ? String(retractedNum) : "—";
    const hbmT = typeof _offKpiTone === "function" ? _offKpiTone("hbm", hbmNum) : "neutral";
    const kvT = typeof _offKpiTone === "function" ? _offKpiTone("kv", kvNum) : "neutral";
    const retT = Number.isFinite(retractedNum) && retractedNum > 0 ? "danger" : (Number.isFinite(retractedNum) ? "ok" : "neutral");
    const kpiCls = (t) => (t === "danger" ? " is-danger" : (t === "warn" ? " is-warn" : ""));
    const valCls = (t) => (t === "danger" ? "is-danger-val" : (t === "warn" ? "is-warn-val" : (t === "ok" ? "is-ok-val" : "")));
    const entryUrls = (svc.entry_urls || svc.effective_entry_urls || []).join(", ") || "—";

    detailEl.innerHTML =
      '<div class="off-detail-head">' +
        '<div class="off-detail-title"><h4>' + _offEsc(svc.display_name || serviceId) + '</h4>' +
        '<span class="off-status-pill off-status-pill--neutral">' + _offEsc(tel.granularity || "auto") + ' · ' + _offEsc(tel.total_points || 0) + ' 点</span>' +
        attrBadge + '</div>' +
        '<div class="filter-bar filter-bar--compact">' +
          ["all", "30d", "7d", "24h"].map((w) => '<button type="button" data-off-svc-win="' + w + '" aria-pressed="' + (w === _offSvcWindow ? "true" : "false") + '">' + (w === "all" ? "全快照" : w) + '</button>').join("") +
        '</div>' +
      '</div>' +
      '<div class="off-kpi-grid">' +
        '<div class="off-kpi-card' + kpiCls(hbmT) + '"><span>末态 HBM 峰值</span><b class="' + valCls(hbmT) + '">' + _offEsc(hbmVal) + '</b></div>' +
        '<div class="off-kpi-card' + kpiCls(kvT) + '"><span>末态 KV Cache</span><b class="' + valCls(kvT) + '">' + _offEsc(kvVal) + '</b></div>' +
        '<div class="off-kpi-card"><span>前缀缓存命中率</span><b>' + _offEsc(hitRate) + '</b></div>' +
        '<div class="off-kpi-card' + kpiCls(retT) + '"><span>末态 Retracted</span><b class="' + valCls(retT) + '">' + _offEsc(retractedVal) + '</b></div>' +
      '</div>' +
      '<div class="off-kv-strip">' +
        '<span>入口地址：<span class="off-code-chip">' + _offEsc(entryUrls) + '</span></span>' +
        '<span>路由协议：<strong>' + _offEsc(svc.dp_routing_owner || "unknown") + '</strong> · ' + _offEsc(svc.routing_wire_protocol || "none") + '</span>' +
      '</div>' +
      '<div class="off-two-col">' +
        '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>长期资源指标</h4><span class="off-panel-meta">HBM / 卡利用率 / KV Cache</span></div>' +
          hbmChart +
        '</div>' +
        '<div class="off-panel-card">' +
          '<div class="off-panel-card-head"><h4>负载与退化指标</h4><span class="off-panel-meta">并发 / 队列 / Retracted</span></div>' +
          reqChart +
        '</div>' +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>成员节点与物理卡归属</h4><span class="off-panel-meta">' + members.length + ' 个成员</span></div>' +
        '<div class="ledger-table-wrap"><table class="ledger-table off-data-table"><colgroup><col style="width:24%" /><col style="width:16%" /><col style="width:34%" /><col style="width:26%" /></colgroup><thead><tr><th><span class="off-th-tip" title="承载该推理服务成员的算力节点 ID">节点</span></th><th><span class="off-th-tip" title="实例在服务中的角色（Prefill / Decode / Unified / Router）">角色</span></th><th><span class="off-th-tip" title="该成员占用的物理 GPU/NPU 设备槽位编号">卡槽</span></th><th><span class="off-th-tip" title="物理卡归属探测的数据来源">来源</span></th></tr></thead><tbody>' + memberHtml + '</tbody></table></div>' +
      '</div>' +
      '<div class="off-panel-card">' +
        '<div class="off-panel-card-head"><h4>关联实验记录</h4><span class="off-panel-meta">' + exps.length + ' 条关联</span></div>' +
        expHtml +
      '</div>';
  } catch (err) {
    if (reqSeq !== _offSvcDetailSeq) return;
    detailEl.innerHTML = '<div class="offline-preview-error">加载服务详情失败：' + _offEsc(err.message || err) + '</div>';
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
      void loadOfflineServiceDetail(state.offline.activeSnapshotId, sid);
    };
    tbody.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      if (target.closest("[data-off-goto-center]")) {
        if (typeof navigateToOffline === "function") navigateToOffline({ tab: "import" });
        return;
      }
      const tr = target.closest("tr[data-off-svc-row]");
      if (tr) activateRow(tr);
    });
    tbody.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const tr = ev.target instanceof Element ? ev.target.closest("tr[data-off-svc-row]") : null;
      if (tr) { ev.preventDefault(); activateRow(tr); }
    });
  }
  const detailEl = $("offline-service-detail");
  if (detailEl) {
    detailEl.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      const winBtn = target.closest("[data-off-svc-win]");
      if (winBtn) {
        _offSvcWindow = winBtn.getAttribute("data-off-svc-win") || "all";
        void loadOfflineServiceDetail(state.offline.activeSnapshotId, _offSvcActiveId);
        return;
      }
      const jumpBtn = target.closest("[data-off-jump-node]");
      if (jumpBtn) {
        const nid = jumpBtn.getAttribute("data-off-jump-node") || "";
        if (!nid) return;
        if (typeof setOfflineActiveNodeId === "function") setOfflineActiveNodeId(nid);
        if (typeof showOfflineReadonlyTab === "function") showOfflineReadonlyTab("nodes");
        return;
      }
      const expBtn = target.closest("[data-off-open-exp]");
      if (expBtn) {
        const eid = expBtn.getAttribute("data-off-open-exp") || "";
        if (!eid) return;
        if (typeof openStudyExperimentInRuns === "function") openStudyExperimentInRuns(eid);
        else {
          if (typeof setView === "function") setView("runs");
          if (typeof loadExperimentDetail === "function") void loadExperimentDetail(eid);
        }
      }
    });
  }
}
