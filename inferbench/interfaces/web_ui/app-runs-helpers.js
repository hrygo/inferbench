"use strict";
// Insight classification and rendering helpers for the experiment detail view.

function classifyInsight(key, rawValue) {
  const n = Number(rawValue);
  if (!Number.isFinite(n)) return { tone: "", tag: "" };
  if (key === "cold_vs_warm_speedup") {
    if (n < 0.98) return { tone: "warn", tag: "未见加速" };
    if (n >= 1.05) return { tone: "good", tag: "加速有效" };
  }
  if (key === "tool_call_valid_rate") {
    if (n >= 0.99) return { tone: "good", tag: "达标" };
    if (n < 0.95) return { tone: "warn", tag: "偏低" };
  }
  return { tone: "", tag: "" };
}

function renderInsightChip(label, valueText, desc, status) {
  const toneClass = status && status.tone ? (" is-" + status.tone) : "";
  const tagHtml = status && status.tag ? ('<em class="insight-chip-tag">' + esc(status.tag) + '</em>') : "";
  const descHtml = desc ? ('<small class="insight-chip-desc" title="' + esc(desc) + '">' + esc(desc) + '</small>') : "";
  return '<div class="insight-chip' + toneClass + '">' +
    '<div class="insight-chip-head"><span title="' + esc(label) + '">' + esc(label) + '</span>' + tagHtml + '</div>' +
    '<strong title="' + esc(valueText) + '">' + esc(valueText) + '</strong>' +
    descHtml +
    '</div>';
}

function renderInsightsSection(insights, latestRun, summaryErr) {
  if (!insights || typeof insights !== "object") return '<p class="insight-empty">暂无专项洞察指标。</p>';
  const chips = [];
  const seen = new Set();
  for (const [key, label, kind, desc] of INSIGHT_DEFS) {
    if (insights[key] === null || insights[key] === undefined || insights[key] === "") continue;
    seen.add(key);
    chips.push(renderInsightChip(label, formatInsightValue(insights[key], kind), desc, classifyInsight(key, insights[key])));
  }
  let goodputHtml = "";
  if (Array.isArray(insights.goodput_stages) && insights.goodput_stages.length) {
    seen.add("goodput_stages");
    goodputHtml = '<div class="goodput-table-wrap"><table class="goodput-table"><thead><tr><th>阶段</th><th>Goodput RPS</th><th>达标率</th><th>并发</th></tr></thead><tbody>' +
      insights.goodput_stages.map((g) =>
        '<tr><td>' + esc(g.stage_name || "—") + '</td><td>' + esc(formatNumber(g.goodput_rps, 2)) + '</td>' +
        '<td>' + esc(g.slo_pass_rate !== undefined ? (Number(g.slo_pass_rate) * 100).toFixed(1) + "%" : "—") + '</td>' +
        '<td>' + esc(g.concurrency !== undefined ? g.concurrency : "—") + '</td></tr>'
      ).join("") + '</tbody></table></div>';
  }
  for (const key of Object.keys(insights)) {
    if (seen.has(key) || insights[key] === null || insights[key] === undefined || insights[key] === "") continue;
    chips.push(renderInsightChip(key, formatInsightValue(insights[key], ""), "", null));
  }
  if (!chips.length && !goodputHtml) {
    if (!latestRun) return '<p class="insight-empty">实验尚未运行，确认启动后将在这里汇总专项洞察指标。</p>';
    if (summaryErr) return '<p class="insight-empty">运行在产出专项洞察前失败，请查看下方诊断信息。</p>';
    return '<p class="insight-empty">本次运行暂无额外专项洞察指标。</p>';
  }
  const headHtml = chips.length
    ? '<div class="detail-section-head"><h3>专项洞察指标</h3><span>' + esc(chips.length) + ' 项</span></div>'
    : "";
  const gridMod = chips.length >= 1 && chips.length <= 6 ? (" insight-grid--" + chips.length) : "";
  return headHtml + (chips.length ? '<div class="insight-grid' + gridMod + '">' + chips.join("") + '</div>' : "") + goodputHtml;
}

function detailStageKey(stage, index) {
  const s = stage || {};
  const seq = s.seq_no === null || s.seq_no === undefined ? "" : String(s.seq_no);
  const name = String(s.stage_name || "");
  return (seq || ("i" + String(index || 0))) + "|" + name;
}

function renderDetailSlot(el, html) {
  if (!el) return false;
  const next = String(html === undefined || html === null ? "" : html);
  if (typeof morphDomHtml === "function") return morphDomHtml(el, next);
  if (el.__ibHtml === next) return false;
  el.innerHTML = next;
  el.__ibHtml = next;
  return true;
}

// Also invoked by app-node-observe.js inside event/async render callbacks after all scripts load.
function renderErrorCallout(prefix, errVal) {
  const env = parseErrorEnvelope(errVal);
  if (!env) return "";
  const tags = [];
  if (env.layer) tags.push('<span class="error-tag">' + esc(env.layer) + '</span>');
  if (env.code) tags.push('<span class="error-tag">' + esc(env.code) + '</span>');
  if (env.retryable) tags.push('<span class="error-tag">可重试</span>');
  return '<div class="stage-error error-envelope-card" role="alert">' +
    '<div class="error-envelope-head"><strong>' + esc(prefix) + '</strong>' + tags.join("") + '</div>' +
    '<div>' + esc(env.message) + '</div>' +
    (env.hint ? ('<div class="error-hint">建议：' + esc(env.hint) + '</div>') : "") +
  '</div>';
}

function renderStageCard(stage, planStage, maxVals, opts) {
  const options = opts || {};
  const st = String(stage.status || "UNKNOWN");
  const stUp = st.toUpperCase();
  const seqNo = stage.seq_no === null || stage.seq_no === undefined ? "—" : pad2(stage.seq_no);
  const metrics = stage.metrics && typeof stage.metrics === "object" ? stage.metrics : {};
  const engine = stage.engine || metrics.engine || (planStage && planStage.engine) || "—";
  const profile = stage.profile || metrics.profile || (planStage && planStage.profile) || "—";
  const gateVerdict = String(stage.gate_verdict || "").toUpperCase();
  const gateClass = stage.gate_verdict ? gateTone(stage.gate_verdict) : "";
  const stageKey = options.key || detailStageKey(stage);

  const metricHtml = STAGE_METRICS.map(([key, label]) => {
    const val = metrics[key];
    let bar = "";
    const n = Number(val);
    if (Number.isFinite(n) && n >= 0) {
      if (key === "cache_hit_rate") {
        bar = '<div class="metric-bar metric-bar--ok"><i style="width:' + Math.min(100, Math.round(n * 100)) + '%"></i></div>';
      } else if (key === "ttft_p95_ms" && maxVals.ttft > 0) {
        bar = '<div class="metric-bar metric-bar--warn"><i style="width:' + Math.min(100, Math.round((n / maxVals.ttft) * 100)) + '%"></i></div>';
      } else if (key === "agg_output_tps" && maxVals.tps > 0) {
        bar = '<div class="metric-bar"><i style="width:' + Math.min(100, Math.round((n / maxVals.tps) * 100)) + '%"></i></div>';
      }
    }
    return '<div class="stage-metric" data-metric-key="' + esc(key) + '"><dt>' + esc(label) + '</dt><dd>' + esc(formatStageMetric(key, val)) + '</dd>' + bar + '</div>';
  }).join("");

  const teleBits = [];
  if (metrics.hbm_peak_pct !== undefined && metrics.hbm_peak_pct !== null) teleBits.push("HBM 峰值 " + formatNumber(metrics.hbm_peak_pct, 1) + "%");
  if (metrics.ram_peak_pct !== undefined && metrics.ram_peak_pct !== null) teleBits.push("RAM 峰值 " + formatNumber(metrics.ram_peak_pct, 1) + "%");
  if (metrics.wall_sec !== undefined && metrics.wall_sec !== null) teleBits.push("耗时 " + formatDuration(metrics.wall_sec));

  const gateHtml = stage.gate_verdict
    ? '<span class="badge badge--' + gateClass + '">门禁 ' + esc(stage.gate_verdict) + '</span>' : "";
  const gateChecksHtml = typeof renderStageGateChecks === "function" ? renderStageGateChecks(metrics.gate_checks) : "";
  const bodyHtml =
    '<p class="stage-sub">' + esc(stage.node_id || "—") + ' · ' + esc(engine) + ' / ' + esc(profile) + (teleBits.length ? ' · ' + esc(teleBits.join(" · ")) : "") + '</p>' +
    gateChecksHtml +
    renderErrorCallout("阶段错误", stage.error) +
    '<dl class="stage-metric-grid">' + metricHtml + '</dl>';

  if (!options.collapsible) {
    return '<article class="stage-card" data-gate="' + esc(gateClass) + '" data-stage-key="' + esc(stageKey) + '">' +
      '<div class="stage-head">' +
        '<div>' +
          '<div class="stage-title-row"><span class="stage-seq">' + esc(seqNo) + '</span><h3 class="stage-title">' + esc(stage.stage_name || "未命名阶段") + '</h3></div>' +
        '</div>' +
        '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
      '</div>' +
      bodyHtml +
    '</article>';
  }

  const autoOpen = Boolean(stage.error) || stUp === "FAILED" || stUp === "RUNNING" || gateVerdict === "FAIL" || gateVerdict === "WARN";
  const quickBits = [];
  if (metrics.ttft_p95_ms !== undefined && metrics.ttft_p95_ms !== null) quickBits.push("TTFT " + formatNumber(metrics.ttft_p95_ms, 0) + "ms");
  if (metrics.tpot_p95_ms !== undefined && metrics.tpot_p95_ms !== null) quickBits.push("TPOT " + formatNumber(metrics.tpot_p95_ms, 1) + "ms");
  if (metrics.agg_output_tps !== undefined && metrics.agg_output_tps !== null) quickBits.push("TPS " + formatNumber(metrics.agg_output_tps, 1));

  return '<details class="stage-card stage-disclosure" data-gate="' + esc(gateClass) + '" data-stage-key="' + esc(stageKey) + '"' + (autoOpen ? " open" : "") + '>' +
    '<summary class="stage-disclosure-summary">' +
      '<div class="stage-disclosure-main">' +
        '<span class="stage-seq">' + esc(seqNo) + '</span>' +
        '<strong class="stage-title" title="' + esc(stage.stage_name || "未命名阶段") + '">' + esc(stage.stage_name || "未命名阶段") + '</strong>' +
      '</div>' +
      (quickBits.length ? '<span class="stage-quick-metrics">' + esc(quickBits.join(" · ")) + '</span>' : "") +
      '<div class="stage-badges">' + expBadge(st) + gateHtml + '</div>' +
    '</summary>' +
    '<div class="stage-disclosure-body">' + bodyHtml + '</div>' +
  '</details>';
}

function handleSnapshotImportFile(file, targetEl, triggerBtn) {
  if (!file) return Promise.resolve(null);
  const statusEl = targetEl || ui.exportStatus;
  const fname = String(file.name || "snapshot.tar.gz");
  if (!/\.(tar\.gz|tgz)$/i.test(fname)) {
    const msg = "仅支持 .tar.gz 或 .tgz 格式的实验快照包。";
    if (statusEl) { statusEl.hidden = false; setFeedback(statusEl, msg, "error"); }
    showToast(msg, "error");
    return Promise.resolve(null);
  }
  if (triggerBtn) {
    triggerBtn.disabled = true;
    setBtnLabel(triggerBtn, "导入中…");
  }
  if (statusEl) {
    statusEl.hidden = false;
    setFeedback(statusEl, "正在上传并校验快照：" + fname + " …", null);
  }
  const url = "/v1/offline/import?conflict_policy=skip&filename=" + encodeURIComponent(fname);
  return new Promise((resolve) => {
    const finishBtn = () => {
      if (triggerBtn && triggerBtn.isConnected) {
        triggerBtn.disabled = false;
        setBtnLabel(triggerBtn, "导入快照");
      }
    };
    try {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url, true);
      const tok = typeof getToken === "function" ? getToken() : "";
      if (tok) xhr.setRequestHeader("X-Cluster-Token", tok);
      xhr.setRequestHeader("X-Actor", "human");
      xhr.setRequestHeader("X-Filename", fname);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (ev) => {
        if (!statusEl || !ev.lengthComputable || ev.total <= 0) return;
        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
        setFeedback(statusEl, "正在上传快照 " + fname + "（" + pct + "%）…", null);
      };
      xhr.onload = async () => {
        let data = null;
        try { data = JSON.parse(xhr.responseText || "{}"); } catch (_e) { data = null; }
        if (xhr.status >= 200 && xhr.status < 300 && data) {
          const kind = String(data.bundle_kind || "experiment_snapshot");
          const expData = data.experiment_import || data;
          const snap = data.snapshot || null;
          const impExps = Number(expData.imported_experiment_count || 0);
          const skipExps = Number(expData.skipped_experiment_count || 0);
          const impRuns = Number(expData.imported_run_count || 0);
          const impArts = Number(expData.restored_artifact_files || 0);
          let msg = "";
          let actionBtns = "";
          if (kind === "fleet_mirror") {
            msg = data.status === "skipped"
              ? ("离线镜像已存在（" + fname + "），已跳过重复导入。")
              : ("已识别为离线算力镜像并导入：" + (snap ? (snap.display_name || snap.snapshot_id) : fname) + "。");
            if (snap && snap.snapshot_id) {
              actionBtns = ' <button class="btn btn--secondary btn--small" type="button" data-jump-mirror="' + esc(snap.snapshot_id) + '">前往离线镜像</button>';
            }
          } else if (kind === "unified_bundle") {
            const expParts = ["新增 " + impExps + " 项实验", impRuns + " 次运行"];
            if (skipExps > 0) expParts.push("跳过已存在 " + skipExps + " 项");
            const mirrorDup = data.status === "skipped" || data.reason === "duplicate_archive";
            const mirrorText = mirrorDup
              ? "离线镜像已存在（已跳过重复）"
              : ("离线镜像 " + (snap ? (snap.display_name || snap.snapshot_id) : ""));
            msg = "已识别为单文件组合包（" + fname + "）：" + mirrorText + " + " + expParts.join(" · ") + "。";
            actionBtns = ' <button class="btn btn--ghost btn--small" type="button" data-jump-origin="imported">仅看外部导入</button>';
            if (snap && snap.snapshot_id) {
              actionBtns += ' <button class="btn btn--secondary btn--small" type="button" data-jump-mirror="' + esc(snap.snapshot_id) + '">前往离线镜像</button>';
            }
          } else {
            const parts = ["新增 " + impExps + " 项实验", impRuns + " 次运行"];
            if (impArts > 0) parts.push(impArts + " 个遥测/明细文件");
            if (skipExps > 0) parts.push("跳过已存在 " + skipExps + " 项");
            msg = "快照导入完成（" + fname + "）：" + parts.join(" · ") + "。";
            actionBtns = ' <button class="btn btn--ghost btn--small" type="button" data-jump-origin="imported">仅看外部导入</button>';
          }
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.classList.remove("is-error");
            statusEl.classList.add("is-ok");
            statusEl.dataset.tone = "ok";
            statusEl.innerHTML = esc(msg) + actionBtns;
            const jumpBtn = statusEl.querySelector("[data-jump-origin]");
            if (jumpBtn) {
              jumpBtn.addEventListener("click", () => {
                state.originFilter = "imported";
                state.filter = "all";
                state.query = "";
                if (ui.expSearch) ui.expSearch.value = "";
                if (typeof renderLedger === "function") renderLedger();
              });
            }
            const mirrorBtn = statusEl.querySelector("[data-jump-mirror]");
            if (mirrorBtn) {
              mirrorBtn.addEventListener("click", async () => {
                const sid = mirrorBtn.getAttribute("data-jump-mirror") || "";
                if (typeof loadOfflineSnapshots === "function") await loadOfflineSnapshots();
                if (sid && typeof selectOfflineSnapshot === "function") await selectOfflineSnapshot(sid);
                if (typeof setView === "function") setView("offline-nodes");
              });
            }
          }
          showToast(msg, "ok");
          finishBtn();
          if (kind !== "experiment_snapshot" && typeof loadOfflineSnapshots === "function") {
            await loadOfflineSnapshots();
            if (snap && snap.snapshot_id && typeof selectOfflineSnapshot === "function") {
              await selectOfflineSnapshot(snap.snapshot_id);
            }
          }
          if (kind !== "fleet_mirror" && typeof refreshAll === "function") await refreshAll();
          resolve(data);
          return;
        }
        const detail = (data && (data.detail || data.message)) || ("HTTP " + xhr.status);
        const errMsg = "快照导入失败：" + detail;
        if (statusEl) { statusEl.hidden = false; setFeedback(statusEl, errMsg, "error"); }
        showToast(errMsg, "error");
        finishBtn();
        resolve(null);
      };
      xhr.onerror = () => {
        const errMsg = "快照导入失败：网络中断或连接控制面失败。";
        if (statusEl) { statusEl.hidden = false; setFeedback(statusEl, errMsg, "error"); }
        showToast(errMsg, "error");
        finishBtn();
        resolve(null);
      };
      xhr.send(file);
    } catch (err) {
      const errMsg = "快照导入失败：" + (typeof friendlyError === "function" ? friendlyError(err) : String(err));
      if (statusEl) { statusEl.hidden = false; setFeedback(statusEl, errMsg, "error"); }
      showToast(errMsg, "error");
      finishBtn();
      resolve(null);
    }
  });
}

function isImportedExperiment(exp) {
  return Boolean(exp && String(exp.origin || "local").toLowerCase() === "imported");
}

function formatImportProvenance(exp) {
  if (!isImportedExperiment(exp)) return "";
  const meta = exp && exp.import_meta && typeof exp.import_meta === "object" ? exp.import_meta : {};
  const parts = [];
  if (meta.source_filename) parts.push("文件 " + String(meta.source_filename));
  if (meta.imported_at) parts.push("导入于 " + (typeof formatFullTime === "function" ? formatFullTime(meta.imported_at) : String(meta.imported_at)));
  if (!parts.length && meta.source_export_id) parts.push("导出批次 " + String(meta.source_export_id));
  return parts.join(" · ");
}

function originBadgeHtml(exp) {
  if (isImportedExperiment(exp)) {
    const tip = formatImportProvenance(exp) || "外部快照导入（离线只读分析）";
    return '<span class="badge badge--origin-imported" title="' + esc(tip) + '">导入</span>';
  }
  return '<span class="badge badge--origin-local" title="本机控制面创建并执行的实验">本机</span>';
}

function renderLinkedOfflineMirrorBar(exp) {
  const meta = exp && exp.import_meta && typeof exp.import_meta === "object" ? exp.import_meta : {};
  const sid = String(meta.linked_offline_snapshot_id || "").trim();
  if (!sid) return "";
  const cluster = String(meta.linked_source_cluster || "离线镜像").trim();
  return '<div class="detail-lineage-bar offline-link-bar">' +
    '<span>已关联离线算力镜像（只读隔离）</span>' +
    '<strong>' + esc(cluster) + ' · <code>' + esc(sid) + '</code></strong>' +
    '<div class="offline-link-actions">' +
      '<button class="btn btn--secondary btn--small" type="button" data-open-linked-mirror="' + esc(sid) + '" data-linked-view="offline-nodes">查看当时节点与指标</button>' +
      '<button class="btn btn--ghost btn--small" type="button" data-open-linked-mirror="' + esc(sid) + '" data-linked-view="offline-topology">查看当时拓扑</button>' +
    '</div>' +
  '</div>';
}

function renderEnvKvEntries(obj, maxItems) {
  if (!obj || typeof obj !== "object") return "";
  const keys = Object.keys(obj).filter((k) => obj[k] !== null && obj[k] !== undefined && obj[k] !== "");
  if (!keys.length) return "";
  const limit = Number(maxItems) > 0 ? Number(maxItems) : keys.length;
  const shown = keys.slice(0, limit);
  const rest = keys.length - shown.length;
  const itemsHtml = shown.map((k) => {
    const val = typeof obj[k] === "object" ? JSON.stringify(obj[k]) : String(obj[k]);
    return '<div class="detail-env-kv"><code>' + esc(k) + '</code><span>' + esc(val) + '</span></div>';
  }).join("");
  return itemsHtml + (rest > 0 ? '<div class="detail-env-kv detail-env-kv--more"><span>另有 ' + esc(rest) + ' 项…</span></div>' : "");
}

function renderEnvironmentSnapshotPanel(envSnap) {
  if (!envSnap || typeof envSnap !== "object") return "";
  const nodes = Array.isArray(envSnap.nodes) ? envSnap.nodes : [];
  const topos = Array.isArray(envSnap.topologies) ? envSnap.topologies : [];
  const services = Array.isArray(envSnap.services) ? envSnap.services : [];
  const instances = Array.isArray(envSnap.service_instances) ? envSnap.service_instances : [];
  if (!nodes.length && !topos.length && !services.length && !instances.length) return "";

  const timing = String(envSnap.capture_timing || "at_run_start");
  const timingLabel = timing === "at_export" ? "导出时补齐" : "运行前采集";
  const capturedText = envSnap.captured_at && typeof formatFullTime === "function" ? formatFullTime(envSnap.captured_at) : String(envSnap.captured_at || "");
  const envCount = Number(envSnap.summary && envSnap.summary.env_var_count) || 0;
  const summaryBits = [
    nodes.length ? (nodes.length + " 节点") : "",
    services.length ? (services.length + " 逻辑服务") : "",
    instances.length ? (instances.length + " 推理实例") : "",
    envCount ? (envCount + " 环境变量") : ""
  ].filter(Boolean).join(" · ");

  let bodyHtml = "";

  if (nodes.length) {
    const nodeCards = nodes.map((n) => {
      const specs = [
        n.vendor ? String(n.vendor).toUpperCase() : "",
        n.card_count ? (n.card_count + " 卡" + (n.card_model ? (" " + n.card_model) : "")) : "",
        n.hbm_per_card_gib ? (n.hbm_per_card_gib + " GiB/卡") : "",
        n.arch || "",
        n.host_ip || ""
      ].filter(Boolean).join(" · ");
      return '<div class="detail-env-item"><div class="detail-env-item-head"><strong>' + esc(n.node_id || n.hostname || "未知节点") + '</strong>' +
        (n.agent_version ? '<span class="detail-env-pill">Agent ' + esc(n.agent_version) + '</span>' : "") +
        '</div><p class="detail-env-sub">' + esc(specs || "无硬件规格") + '</p></div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>算力节点与硬件</h4><div class="detail-env-grid">' + nodeCards + '</div></div>';
  }

  if (services.length) {
    const svcCards = services.map((s) => {
      const models = Array.isArray(s.models) && s.models.length ? s.models.join(", ") : "";
      const meta = [
        s.architecture || s.target_kind || "",
        s.effective_dp_size > 1 ? ("DP=" + s.effective_dp_size) : "",
        s.dp_routing_owner ? ("路由 " + s.dp_routing_owner) : "",
        models
      ].filter(Boolean).join(" · ");
      const entries = Array.isArray(s.entry_urls) && s.entry_urls.length ? s.entry_urls.join(", ") : "";
      return '<div class="detail-env-item"><div class="detail-env-item-head"><strong>' + esc(s.display_name || s.service_id || "未命名服务") + '</strong>' +
        (s.source ? '<span class="detail-env-pill">' + esc(s.source) + '</span>' : "") +
        '</div><p class="detail-env-sub">' + esc(meta || "—") + '</p>' +
        (entries ? '<code class="detail-env-cmd">' + esc(entries) + '</code>' : "") +
        '</div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>逻辑服务拓扑</h4><div class="detail-env-grid">' + svcCards + '</div></div>';
  }

  if (instances.length) {
    const instCards = instances.map((inst) => {
      const par = inst.parallelism && typeof inst.parallelism === "object" ? inst.parallelism : {};
      const parBits = Object.keys(par).filter((k) => par[k] !== null && par[k] !== undefined && par[k] !== "").map((k) => k.toUpperCase() + "=" + par[k]);
      const devs = Array.isArray(inst.physical_device_indices) && inst.physical_device_indices.length
        ? ("卡 [" + inst.physical_device_indices.join(",") + "]") : "";
      const ports = Array.isArray(inst.listen_ports) && inst.listen_ports.length ? ("端口 " + inst.listen_ports.join(",")) : "";
      const subBits = [
        inst.node_id || "",
        inst.role || "",
        inst.deployment_pattern || "",
        parBits.join(" "),
        devs,
        ports
      ].filter(Boolean).join(" · ");
      const cmdline = Array.isArray(inst.launch_cmdline) && inst.launch_cmdline.length ? inst.launch_cmdline.join(" ") : "";
      const flagsHtml = renderEnvKvEntries(inst.key_flags, 16);
      const envHtml = renderEnvKvEntries(inst.safe_env, 24);
      const k8sTag = inst.k8s_pod_name ? ((inst.k8s_namespace ? inst.k8s_namespace + "/" : "") + inst.k8s_pod_name) : "";
      return '<div class="detail-env-item detail-env-item--full">' +
        '<div class="detail-env-item-head">' +
          '<strong>' + esc((inst.engine || "engine") + (inst.engine_version ? (" " + inst.engine_version) : "")) + '</strong>' +
          (k8sTag ? '<span class="detail-env-pill" title="' + esc(k8sTag) + '">' + esc(k8sTag) + '</span>' : "") +
        '</div>' +
        '<p class="detail-env-sub">' + esc(subBits || "—") + '</p>' +
        (cmdline ? '<div class="detail-env-block"><span class="detail-env-block-label">启动命令（已脱敏）</span><pre class="detail-env-cmd" translate="no">' + esc(cmdline) + '</pre></div>' : "") +
        (flagsHtml ? '<div class="detail-env-block"><span class="detail-env-block-label">关键启动参数</span><div class="detail-env-kv-list">' + flagsHtml + '</div></div>' : "") +
        (envHtml ? '<div class="detail-env-block"><span class="detail-env-block-label">推理环境变量（白名单脱敏）</span><div class="detail-env-kv-list">' + envHtml + '</div></div>' : "") +
      '</div>';
    }).join("");
    bodyHtml += '<div class="detail-env-group"><h4>推理服务实例、启动参数与环境变量</h4><div class="detail-env-stack">' + instCards + '</div></div>';
  }

  return '<details class="detail-env-card">' +
    '<summary class="detail-env-summary">' +
      '<div class="detail-env-summary-main">' +
        '<strong>运行环境与服务配置快照</strong>' +
        '<span class="detail-env-pill">' + esc(timingLabel) + '</span>' +
      '</div>' +
      '<span class="detail-env-summary-meta" title="' + esc(capturedText) + '">' + esc(summaryBits || "查看详情") + '</span>' +
    '</summary>' +
    '<div class="detail-env-body">' +
      (capturedText ? '<p class="detail-env-caption">采集时间：' + esc(capturedText) + ' · 结构版本 ' + esc(envSnap.schema_version || "inferbench.env_snapshot.v1") + '</p>' : "") +
      bodyHtml +
    '</div>' +
  '</details>';
}

async function downloadExport(exportId, filename, btn) {
  const dlUrl = "/v1/exports/" + encodeURIComponent(exportId) + "/download";
  const dlName = filename || "inferbench-export.tar.gz";
  const hdrs = typeof authHeaders === "function" ? authHeaders() : {};
  if (!hdrs || Object.keys(hdrs).length === 0) {
    const a = document.createElement("a");
    a.href = dlUrl; a.download = dlName;
    document.body.appendChild(a); a.click(); a.remove();
    showToast("已开始下载：" + dlName, "ok");
    return;
  }
  if (btn) { btn.disabled = true; btn.textContent = "下载中…"; }
  try {
    const resp = await fetch(dlUrl, { headers: hdrs });
    if (!resp.ok) throw new Error("下载失败（HTTP " + resp.status + "）");
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = dlName;
    document.body.appendChild(a); a.click(); a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    showToast("已开始下载：" + dlName, "ok");
  } catch (err) {
    showToast("下载失败：" + friendlyError(err), "error");
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = "下载快照包"; }
  }
}

async function pollExportUntilReady(initialRes, statusEl) {
  let cur = initialRes;
  const deadline = Date.now() + 180000;
  while (cur && cur.status === "running" && Date.now() < deadline) {
    if (statusEl) setFeedback(statusEl, "正在后台打包脱敏快照…（" + (cur.experiment_count || 0) + " 个实验）", null);
    await new Promise((r) => window.setTimeout(r, 700));
    cur = await fetchJson("/v1/exports/" + encodeURIComponent(cur.export_id));
  }
  if (cur && cur.status === "failed") throw new Error(cur.error || "后台导出任务失败。");
  if (cur && cur.status === "running") throw new Error("导出任务耗时较长，请稍后重试。");
  return cur;
}

async function handleExport(scopeOrIds, targetEl, triggerBtn) {
  const statusEl = targetEl || ui.exportStatus;
  if (Array.isArray(scopeOrIds) && scopeOrIds.length && Array.isArray(state.experiments) && state.experiments.length) {
    const expById = new Map(state.experiments.map((e) => [String(e.experiment_id || ""), e]));
    const matched = scopeOrIds.map((id) => expById.get(String(id))).filter(Boolean);
    if (matched.length && matched.every((e) => String(e.status || "").toUpperCase() === "DRAFT" && Number(e.run_count || 0) === 0)) {
      const msg = "所选实验均为未执行的草稿（DRAFT），没有可导出的运行记录。";
      if (statusEl) { statusEl.hidden = false; statusEl.dataset.tone = "warn"; setFeedback(statusEl, msg, false); }
      if (typeof showToast === "function") showToast(msg, "warn");
      return;
    }
  }
  const origHtml = triggerBtn ? triggerBtn.innerHTML : "";
  if (triggerBtn) { triggerBtn.disabled = true; triggerBtn.textContent = "生成中…"; }
  if (statusEl) { statusEl.hidden = false; statusEl.dataset.tone = "info"; setFeedback(statusEl, "正在生成脱敏快照包…", null); }
  try {
    let payload;
    if (scopeOrIds && !Array.isArray(scopeOrIds) && typeof scopeOrIds === "object") {
      payload = Object.assign({ include_handback_compat: true }, scopeOrIds);
    } else {
      payload = { include_handback_compat: true };
      if (Array.isArray(scopeOrIds) && scopeOrIds.length) payload.experiment_ids = scopeOrIds;
    }
    const initRes = await fetchJson("/v1/exports?async=true", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify(payload)
    });
    if (!initRes || !initRes.export_id) throw new Error("控制面未返回导出标识。");
    const res = initRes.status === "running" ? await pollExportUntilReady(initRes, statusEl) : initRes;
    state.flow.exported = true;
    const fname = res.filename || res.export_id;
    const countNote = (typeof res.experiment_count === "number")
      ? ('（' + res.experiment_count + ' 个实验 · ' + (res.run_count || 0) + ' 条运行）')
      : "";
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.classList.remove("is-error");
      statusEl.classList.add("is-ok");
      statusEl.dataset.tone = "ok";
      statusEl.innerHTML = '快照已生成：<code>' + esc(fname) + '</code>' + esc(countNote) + ' <button class="btn btn--primary btn--small" type="button" data-dl-id="' + esc(res.export_id) + '" data-dl-name="' + esc(fname) + '">下载快照包</button>';
      const dlBtn = statusEl.querySelector("[data-dl-id]");
      if (dlBtn) dlBtn.addEventListener("click", () => { void downloadExport(res.export_id, fname, dlBtn); });
      if (typeof statusEl.scrollIntoView === "function") statusEl.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    showToast("快照包已生成" + countNote + "，点击上方「下载快照包」保存。", "ok");
    return res;
  } catch (err) {
    if (statusEl) { statusEl.hidden = false; statusEl.dataset.tone = "error"; setFeedback(statusEl, "导出失败：" + friendlyError(err), "error"); }
    showToast("导出失败：" + friendlyError(err), "error");
    return null;
  } finally {
    if (triggerBtn && triggerBtn.isConnected) {
      triggerBtn.disabled = false;
      triggerBtn.innerHTML = origHtml || ((Array.isArray(scopeOrIds) && scopeOrIds.length) ? "导出本实验快照" : "导出快照");
    }
  }
}

function resolveDetailFirstNodeId(detailData) {
  if (!detailData) return "";
  const planStages = (detailData.plan && Array.isArray(detailData.plan.stages)) ? detailData.plan.stages : [];
  const expNodes = (detailData.experiment && Array.isArray(detailData.experiment.target_nodes)) ? detailData.experiment.target_nodes : [];
  return String(
    expNodes[0] ||
    (planStages[0] && (planStages[0].node_id || (Array.isArray(planStages[0].target_nodes) && planStages[0].target_nodes[0]))) ||
    ""
  );
}

async function openLinkedOfflineMirror(sid, view, firstNode, loader) {
  let list = (state.offline && Array.isArray(state.offline.snapshots)) ? state.offline.snapshots : [];
  if (!list.some((s) => String(s.snapshot_id) === sid) && typeof loader === "function") {
    list = await loader();
  }
  if (!list.some((s) => String(s.snapshot_id) === sid)) {
    if (typeof showToast === "function") showToast("关联的离线镜像已不存在（可能已被删除）。", "error");
    if (typeof setView === "function") setView("offline-snapshots");
    return;
  }
  if (firstNode && state.offline) state.offline.pendingNodeId = firstNode;
  if (typeof selectOfflineSnapshot === "function") await selectOfflineSnapshot(sid);
  if (typeof setView === "function") setView(view);
}
