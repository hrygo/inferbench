"use strict";
// Filtered fleet/service/topology/long-term telemetry export dialog (ALL authenticated users).

const fleetExportState = {
  selectedNodes: new Set(),
  selectedServices: new Set(),
  nodesTouched: false,
  servicesTouched: false,
  pollTimer: 0,
  previewTimer: 0,
  previewAbort: null,
  lastExportId: ""
};

function _captureFleetExportSelections() {
  const nodeBoxes = Array.from(document.querySelectorAll("#fleet-export-node-list input[data-fe-node]"));
  if (nodeBoxes.length) {
    fleetExportState.selectedNodes = new Set(
      nodeBoxes.filter((el) => el.checked).map((el) => el.getAttribute("data-fe-node") || "").filter(Boolean)
    );
  }
  const svcBoxes = Array.from(document.querySelectorAll("#fleet-export-service-list input[data-fe-service]"));
  if (svcBoxes.length) {
    fleetExportState.selectedServices = new Set(
      svcBoxes.filter((el) => el.checked).map((el) => el.getAttribute("data-fe-service") || "").filter(Boolean)
    );
  }
}

function _feEsc(val) {
  if (typeof escapeHtml === "function") return escapeHtml(val);
  return String(val === undefined || val === null ? "" : val)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function _feFormatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
  return (n / (1024 * 1024)).toFixed(2) + " MiB";
}

function renderFleetExportSelectors() {
  const nodeWrap = $("fleet-export-node-list");
  const svcWrap = $("fleet-export-service-list");
  const incOffline = Boolean($("fleet-export-inc-offline") && $("fleet-export-inc-offline").checked);
  const incStale = Boolean($("fleet-export-inc-stale") && $("fleet-export-inc-stale").checked);
  if (nodeWrap) {
    const nodes = Array.isArray(state.nodes) ? state.nodes : [];
    if (!nodes.length) {
      nodeWrap.innerHTML = '<div class="muted-note">当前无已注册节点</div>';
    } else {
      nodeWrap.innerHTML = nodes.map((n) => {
        const nid = String(n.node_id || "");
        const isOffline = String(n.status || "").toLowerCase() !== "online";
        const defaultOn = incOffline || !isOffline;
        const checked = !fleetExportState.nodesTouched ? defaultOn : fleetExportState.selectedNodes.has(nid);
        return '<label class="fe-check-item"><input type="checkbox" data-fe-node="' + _feEsc(nid) + '"' +
          (isOffline ? ' data-fe-node-offline="1"' : "") +
          (checked ? " checked" : "") + ' /><span><code>' + _feEsc(nid) + '</code> ' +
          '<small>' + _feEsc(n.vendor || "") + ' · ' + _feEsc(n.card_count || 0) + '卡 · ' + _feEsc(n.status || "") + '</small></span></label>';
      }).join("");
    }
  }
  if (svcWrap) {
    const svcs = (typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items)) ? SVC_STATE.items : (Array.isArray(state.services) ? state.services : []);
    if (!svcs.length) {
      svcWrap.innerHTML = '<div class="muted-note">默认自动纳入当前全部有效推理服务（active/degraded）</div>';
    } else {
      svcWrap.innerHTML = svcs.map((s) => {
        const sid = String(s.service_id || "");
        const st = String(s.status || "active").toLowerCase();
        const isStale = st === "stale" || st === "archived";
        const defaultOn = incStale || !isStale;
        const checked = !fleetExportState.servicesTouched ? defaultOn : fleetExportState.selectedServices.has(sid);
        return '<label class="fe-check-item"><input type="checkbox" data-fe-service="' + _feEsc(sid) + '"' +
          (isStale ? ' data-fe-svc-stale="1"' : "") +
          (checked ? " checked" : "") + ' /><span>' + _feEsc(s.display_name || sid) + ' ' +
          '<small>' + _feEsc((s.models || []).join(", ")) + ' · ' + _feEsc(st) + '</small></span></label>';
      }).join("");
    }
  }
}

function _syncFleetExportSensitivityUi() {
  const sensEl = $("fleet-export-sensitivity");
  const incExpsEl = $("fleet-export-inc-exps");
  const embedEl = $("fleet-export-embed-exps");
  if (!embedEl) return;
  const isRedacted = Boolean(sensEl && String(sensEl.value || "") === "redacted");
  const incExps = !incExpsEl || Boolean(incExpsEl.checked);
  if (isRedacted) {
    embedEl.checked = false;
    embedEl.disabled = true;
    embedEl.title = "匿名脱敏模式下禁止内嵌关联实验包，以防泄露真实节点 ID";
  } else if (!incExps) {
    embedEl.checked = false;
    embedEl.disabled = true;
    embedEl.title = "请先勾选「附带关联实验摘要」后再内嵌实验完整包";
  } else {
    embedEl.disabled = false;
    embedEl.title = "";
  }
}

function openFleetExportDialog() {
  const dlg = $("fleet-export-dialog");
  if (!dlg) return;
  if (fleetExportState.pollTimer) { window.clearTimeout(fleetExportState.pollTimer); fleetExportState.pollTimer = 0; }
  if (fleetExportState.previewTimer) { window.clearTimeout(fleetExportState.previewTimer); fleetExportState.previewTimer = 0; }
  if (fleetExportState.previewAbort) { try { fleetExportState.previewAbort.abort(); } catch (_e) {} fleetExportState.previewAbort = null; }
  fleetExportState.selectedNodes.clear();
  fleetExportState.selectedServices.clear();
  fleetExportState.nodesTouched = false;
  fleetExportState.servicesTouched = false;
  const subBtn = $("btn-fleet-export-submit");
  if (subBtn) subBtn.disabled = false;
  const statusEl = $("fleet-export-status");
  if (statusEl) statusEl.textContent = "可先点击「预估范围」查看剪枝后的数据量与预计包体大小。";
  const prevBox = $("fleet-export-preview-box");
  if (prevBox) prevBox.innerHTML = "";
  const dlLink = $("fleet-export-download-link");
  if (dlLink) {
    dlLink.hidden = true;
    dlLink.href = "#";
    dlLink.onclick = null;
  }
  _syncFleetExportSensitivityUi();
  renderFleetExportSelectors();
  if (typeof dlg.showModal === "function") dlg.showModal();
  else dlg.open = true;
  const hasNodes = Array.isArray(state.nodes) && state.nodes.length > 0;
  if (!hasNodes && typeof loadNodes === "function") {
    void Promise.resolve(loadNodes()).then(() => {
      if (dlg.open) {
        _captureFleetExportSelections();
        renderFleetExportSelectors();
      }
    }).catch(() => {});
  }
  const hasSvcs = (typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) && SVC_STATE.items.length > 0);
  if (!hasSvcs && typeof loadServices === "function") {
    void Promise.resolve(loadServices()).then(() => {
      if (dlg.open) {
        _captureFleetExportSelections();
        renderFleetExportSelectors();
      }
    }).catch(() => {});
  }
}

function validateFleetExportSelection() {
  const nodeBoxes = Array.from(document.querySelectorAll("#fleet-export-node-list input[data-fe-node]"));
  const checkedNodes = nodeBoxes.filter((el) => el.checked);
  if (nodeBoxes.length > 0 && checkedNodes.length === 0) {
    return "请至少勾选 1 个导出节点。";
  }
  const svcBoxes = Array.from(document.querySelectorAll("#fleet-export-service-list input[data-fe-service]"));
  const checkedSvcs = svcBoxes.filter((el) => el.checked);
  if (svcBoxes.length > 0 && checkedSvcs.length === 0) {
    return "请至少勾选 1 个推理服务（取消全部服务会导致范围歧义）。";
  }
  return "";
}

function collectFleetExportPayload() {
  const nodeBoxes = Array.from(document.querySelectorAll("#fleet-export-node-list input[data-fe-node]"));
  const checkedNodes = nodeBoxes.filter((el) => el.checked).map((el) => el.getAttribute("data-fe-node") || "").filter(Boolean);
  const svcBoxes = Array.from(document.querySelectorAll("#fleet-export-service-list input[data-fe-service]"));
  const checkedSvcs = svcBoxes.filter((el) => el.checked).map((el) => el.getAttribute("data-fe-service") || "").filter(Boolean);
  const incOffline = Boolean($("fleet-export-inc-offline") && $("fleet-export-inc-offline").checked);
  const incStale = Boolean($("fleet-export-inc-stale") && $("fleet-export-inc-stale").checked);
  const allNodesChecked = nodeBoxes.length > 0 && checkedNodes.length === nodeBoxes.length;
  const allSvcsChecked = svcBoxes.length > 0 && checkedSvcs.length === svcBoxes.length;
  const sensitivityMode = String(($("fleet-export-sensitivity") && $("fleet-export-sensitivity").value) || "internal_raw");
  return {
    source_cluster: String(($("fleet-export-cluster") && $("fleet-export-cluster").value) || "production").trim() || "production",
    display_name: String(($("fleet-export-name") && $("fleet-export-name").value) || "").trim(),
    window: String(($("fleet-export-window") && $("fleet-export-window").value) || "30d"),
    telemetry_preset: String(($("fleet-export-preset") && $("fleet-export-preset").value) || "high_value"),
    sensitivity_mode: sensitivityMode,
    include_offline_nodes: incOffline,
    include_stale_services: incStale,
    include_linked_experiments: Boolean(!$("fleet-export-inc-exps") || $("fleet-export-inc-exps").checked),
    embed_linked_experiments_bundle: sensitivityMode === "redacted" ? false : Boolean($("fleet-export-embed-exps") && $("fleet-export-embed-exps").checked),
    node_ids: allNodesChecked ? [] : checkedNodes,
    service_ids: allSvcsChecked ? [] : checkedSvcs,
    thresholds: {
      hbm_peak_pct: Number(($("fleet-export-thr-hbm") && $("fleet-export-thr-hbm").value) || 85),
      kv_cache_pct: Number(($("fleet-export-thr-kv") && $("fleet-export-thr-kv").value) || 80)
    }
  };
}

function scheduleFleetExportPreview() {
  if (fleetExportState.previewTimer) window.clearTimeout(fleetExportState.previewTimer);
  fleetExportState.previewTimer = window.setTimeout(() => { void runFleetExportPreview(); }, 250);
}

async function runFleetExportPreview() {
  const statusEl = $("fleet-export-status");
  const prevBox = $("fleet-export-preview-box");
  const selErr = validateFleetExportSelection();
  if (selErr) {
    if (statusEl) statusEl.textContent = selErr;
    if (prevBox) prevBox.innerHTML = "";
    return;
  }
  if (fleetExportState.previewAbort) {
    try { fleetExportState.previewAbort.abort(); } catch (_e) {}
  }
  const ac = typeof AbortController === "function" ? new AbortController() : null;
  fleetExportState.previewAbort = ac;
  if (statusEl) statusEl.textContent = "正在计算筛选范围与剪枝统计…";
  try {
    const data = await fetchJson("/v1/fleet-exports/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(collectFleetExportPayload()),
      signal: ac ? ac.signal : undefined
    });
    const c = data.counts || {};
    const f = data.filter_stats || {};
    const warnHtml = (data.warnings || []).length
      ? '<div class="offline-warn-line">' + _feEsc(data.warnings.join("；")) + '</div>' : "";
    if (prevBox) {
      prevBox.innerHTML =
        '<div class="fe-preview-grid">' +
          '<div><strong>' + _feEsc(c.nodes || 0) + '</strong><span>节点 (剔除 ' + _feEsc(f.pruned_nodes || 0) + ')</span></div>' +
          '<div><strong>' + _feEsc(c.services || 0) + '</strong><span>有效服务 (剔除 ' + _feEsc(f.pruned_services || 0) + ')</span></div>' +
          '<div><strong>' + _feEsc(c.topology_instances || 0) + '</strong><span>合规实例 (剔除虚假 ' + _feEsc(f.pruned_false_instances || 0) + ')</span></div>' +
          '<div><strong>' + _feEsc(c.rollup_15m_rows || 0) + ' / ' + _feEsc(c.rollup_1m_rows || 0) + '</strong><span>节点 15m/1m 行</span></div>' +
          '<div><strong>' + _feEsc(c.service_rollup_rows || 0) + '</strong><span>服务级指标行</span></div>' +
          '<div><strong>' + _feEsc(c.raw_highlight_rows || 0) + '</strong><span>高价值 5s 切片 (' + _feEsc(c.highlight_windows || 0) + '窗)</span></div>' +
        '</div>' +
        '<div class="fe-preview-foot">预计归档大小：<strong>' + _feEsc(_feFormatBytes(data.estimated_archive_bytes)) +
        '</strong> · 模式：' + (data.contains_real_ips ? '<code>internal_raw（保留真实 IP，剥离凭据）</code>' : '<code>redacted（已匿名脱敏）</code>') +
        ' · 已剪枝空桶 ' + _feEsc(f.pruned_empty_rollups || 0) + ' · 噪音容器 ' + _feEsc(f.pruned_noise_containers || 0) + '</div>' + warnHtml;
    }
    if (statusEl) statusEl.textContent = "预估完成，确认无误后点击「生成并下载离线包」。";
  } catch (err) {
    if (err && err.name === "AbortError") return;
    if (statusEl) statusEl.textContent = "预估失败：" + (err && err.message ? err.message : String(err));
  }
}

async function triggerFleetExportDownload() {
  const statusEl = $("fleet-export-status");
  const btn = $("btn-fleet-export-submit");
  const dlLink = $("fleet-export-download-link");
  const selErr = validateFleetExportSelection();
  if (selErr) {
    if (statusEl) statusEl.textContent = selErr;
    return;
  }
  if (fleetExportState.pollTimer) {
    window.clearTimeout(fleetExportState.pollTimer);
    fleetExportState.pollTimer = 0;
  }
  if (dlLink) { dlLink.hidden = true; dlLink.onclick = null; }
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "正在后台打包离线分析镜像…";
  try {
    const started = await fetchJson("/v1/fleet-exports?async=true", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(collectFleetExportPayload())
    });
    const exportId = String(started.export_id || "");
    fleetExportState.lastExportId = exportId;
    const poll = async (attempt) => {
      fleetExportState.pollTimer = 0;
      if (attempt > 90) {
        if (statusEl) statusEl.textContent = "打包超时，请稍后查询任务 " + exportId;
        if (btn) btn.disabled = false;
        return;
      }
      try {
        const st = await fetchJson("/v1/fleet-exports/" + encodeURIComponent(exportId));
        if (st.status === "completed") {
          if (statusEl) statusEl.textContent = "导出完成：" + st.filename + "（" + _feFormatBytes(st.size_bytes) + "），正在下载…";
          if (dlLink) {
            dlLink.href = "#fleet-export-redownload";
            dlLink.textContent = "重新下载 " + (st.filename || (exportId + ".tar.gz"));
            dlLink.hidden = false;
            dlLink.onclick = (ev) => {
              ev.preventDefault();
              void downloadFleetExportFile(exportId, st.filename).catch((dlErr) => {
                if (statusEl) statusEl.textContent = "重新下载失败：" + (dlErr && dlErr.message ? dlErr.message : String(dlErr));
              });
            };
          }
          if (btn) btn.disabled = false;
          await downloadFleetExportFile(exportId, st.filename);
          if (statusEl) statusEl.textContent = "导出完成：" + st.filename + "（" + _feFormatBytes(st.size_bytes) + "），已触发下载（若未自动开始可点击重新下载）。";
        } else if (st.status === "failed") {
          if (statusEl) statusEl.textContent = "导出失败：" + (st.error || "未知错误");
          if (btn) btn.disabled = false;
        } else {
          fleetExportState.pollTimer = window.setTimeout(() => { void poll(attempt + 1); }, 800);
        }
      } catch (err) {
        if (statusEl) statusEl.textContent = "查询导出进度失败：" + (err && err.message ? err.message : String(err));
        if (btn) btn.disabled = false;
      }
    };
    await poll(0);
  } catch (err) {
    if (statusEl) statusEl.textContent = "启动导出失败：" + (err && err.message ? err.message : String(err));
    if (btn) btn.disabled = false;
  }
}

async function downloadFleetExportFile(exportId, filename) {
  const dlName = filename || ("fleet_snapshot_" + exportId + ".tar.gz");
  try {
    const tk = await fetchJson("/v1/fleet-exports/" + encodeURIComponent(exportId) + "/download-ticket", {
      method: "POST",
      headers: { "X-Actor": "human" }
    });
    if (tk && tk.ticket) {
      const a = document.createElement("a");
      a.href = "/v1/fleet-exports/" + encodeURIComponent(exportId) + "/stream?ticket=" + encodeURIComponent(tk.ticket);
      a.download = dlName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      return;
    }
  } catch (_e) {
    // Fallback to authenticated blob download if ticket endpoint is unavailable.
  }
  const token = typeof getToken === "function" ? getToken() : "";
  const resp = await fetch("/v1/fleet-exports/" + encodeURIComponent(exportId) + "/download", {
    headers: token ? { "X-Cluster-Token": token } : {}
  });
  if (!resp.ok) throw new Error("下载失败 HTTP " + resp.status);
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = dlName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function wireFleetExportUi() {
  const openBtn = $("btn-open-fleet-export");
  if (openBtn) openBtn.addEventListener("click", openFleetExportDialog);
  const prevBtn = $("btn-fleet-export-preview");
  if (prevBtn) prevBtn.addEventListener("click", () => { void runFleetExportPreview(); });
  const subBtn = $("btn-fleet-export-submit");
  if (subBtn) subBtn.addEventListener("click", () => { void triggerFleetExportDownload(); });
  const closeBtn = $("btn-fleet-export-close");
  if (closeBtn) closeBtn.addEventListener("click", () => {
    const dlg = $("fleet-export-dialog");
    if (!dlg) return;
    if (typeof closeDialogSmooth === "function") closeDialogSmooth(dlg);
    else dlg.close();
  });
  const incOfflineEl = $("fleet-export-inc-offline");
  if (incOfflineEl) {
    incOfflineEl.addEventListener("change", () => {
      document.querySelectorAll("#fleet-export-node-list input[data-fe-node-offline='1']").forEach((el) => {
        el.checked = Boolean(incOfflineEl.checked);
      });
      fleetExportState.nodesTouched = true;
      _captureFleetExportSelections();
    });
  }
  const incStaleEl = $("fleet-export-inc-stale");
  if (incStaleEl) {
    incStaleEl.addEventListener("change", () => {
      document.querySelectorAll("#fleet-export-service-list input[data-fe-svc-stale='1']").forEach((el) => {
        el.checked = Boolean(incStaleEl.checked);
      });
      fleetExportState.servicesTouched = true;
      _captureFleetExportSelections();
    });
  }
  const sensEl = $("fleet-export-sensitivity");
  if (sensEl) sensEl.addEventListener("change", _syncFleetExportSensitivityUi);
  const incExpsEl = $("fleet-export-inc-exps");
  if (incExpsEl) incExpsEl.addEventListener("change", _syncFleetExportSensitivityUi);
  const dlg = $("fleet-export-dialog");
  if (dlg) {
    dlg.addEventListener("change", (ev) => {
      const target = ev.target;
      if (target instanceof HTMLInputElement) {
        if (target.hasAttribute("data-fe-node")) {
          fleetExportState.nodesTouched = true;
          _captureFleetExportSelections();
        } else if (target.hasAttribute("data-fe-service")) {
          fleetExportState.servicesTouched = true;
          _captureFleetExportSelections();
        }
      }
      scheduleFleetExportPreview();
    });
    dlg.addEventListener("close", () => {
      if (fleetExportState.pollTimer) { window.clearTimeout(fleetExportState.pollTimer); fleetExportState.pollTimer = 0; }
      if (fleetExportState.previewTimer) { window.clearTimeout(fleetExportState.previewTimer); fleetExportState.previewTimer = 0; }
      if (fleetExportState.previewAbort) { try { fleetExportState.previewAbort.abort(); } catch (_e) {} fleetExportState.previewAbort = null; }
      const btn = $("btn-fleet-export-submit");
      if (btn) btn.disabled = false;
    });
  }
}
